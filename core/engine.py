"""Worker pool + job orchestration (flow.md #19, #30, #50, #52).

The GUI only ever talks to the Engine; the Engine talks to the Downloader,
which talks to YtdlpClient (flow.md #52). Blocking yt-dlp work runs in the
default thread pool so the Qt event loop stays responsive (flow.md #53).
"""

import asyncio
import sqlite3
import threading
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from core.download.downloader import Downloader
from core.download.ytdlp import YtdlpClient, ffmpeg_available
from core.errors import CANCELLED, OUTPUT_INVALID
from core.logger import logger
from core.network.manager import NetworkManager
from core.network.tor import TorManager
from core.storage.job_manager import (
    RESTORABLE_STATUSES,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_INVALID,
    STATUS_PAUSED,
    STATUS_RUNNING,
    STATUS_WAITING,
    Job,
    JobManager,
)
from core.storage.sessions import SessionStore, delete_session_files, session_db_path
from core.utils import (
    CONFIG,
    DATA_DIR,
    cleanup_orphan_temp_dirs,
    remove_job_temp_dir,
    remove_session_temp_dirs,
)

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_STOPPING = "stopping"

ADD_SESSION_CHANGED = "session_changed"
ADD_ENGINE_STOPPING = "engine_stopping"
ADD_SHUTTING_DOWN = "shutting_down"


class Engine(QObject):
    # (job_key, status_text) — job_key is Job.key (url + selected format).
    progress = pyqtSignal(str, str)
    # Emitted whenever the run state changes on its own (queue finished or a
    # worker crashed) so the UI can resync its buttons without a manual pause.
    finished = pyqtSignal()
    # Tor could not be started or stopped bootstrapping (reason).
    tor_failed = pyqtSignal(str)

    def __init__(self, max_workers=3, config: dict | None = None, session_id: str | None = None):
        super().__init__()
        self.config = config or CONFIG
        self.max_workers = max(1, int(max_workers))

        # Each session is its own database file; open the current one.
        self.session_store = SessionStore()
        if session_id and self.session_store.get(session_id):
            self.session_store.set_current(session_id)
        session = self.session_store.ensure_current()
        self.session_id = session.id
        self.db = JobManager(session_db_path(session.id))

        # Local network fallback (core.network): a per-hostname direct/frag
        # proxy. Started by run.py at launch; yt-dlp/ffmpeg go through it.
        self.network = NetworkManager(
            enabled=bool(self.config.get("network_enabled", True)),
            routing_path=DATA_DIR / "network.json",
        )
        # Tor SOCKS (core.network.tor): always-on mode starts it at launch;
        # auto mode starts it on demand for a blocked link only.
        self.tor = TorManager(
            data_dir=DATA_DIR / "tor",
            on_ready=self._on_tor_ready,
            on_failed=self._on_tor_failed,
        )
        self.client = YtdlpClient(self.config, tor=self.tor)
        self.downloader = Downloader(self.client)

        self.queue: asyncio.Queue[Job] = asyncio.Queue()
        self.running = False
        self._state = STATE_IDLE
        self._shutting_down = False
        self._shutdown_guard = threading.RLock()
        self._lifecycle_lock = asyncio.Lock()
        self._session_lock = threading.RLock()
        self._session_generation = 0
        self.workers: list[asyncio.Task] = []
        self.active_jobs: dict[str, Job] = {}
        self.deleted_keys: set[str] = set()
        self._run_task = None
        self.processing_jobs: set[str] = set()

    @property
    def state(self) -> str:
        """Lifecycle state: idle, running, paused or stopping."""
        return self._state

    @property
    def is_idle(self) -> bool:
        return self._state == STATE_IDLE

    @property
    def is_paused(self) -> bool:
        return self._state == STATE_PAUSED

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def begin_shutdown(self) -> None:
        """Reject new jobs/workers before the async shutdown starts."""
        with self._shutdown_guard:
            self._shutting_down = True

    def ffmpeg_available(self) -> bool:
        return ffmpeg_available()

    # ------------------------------------------------------------------
    # NETWORK FALLBACK
    # ------------------------------------------------------------------
    def _proxy_mode(self) -> str:
        mode = str(self.config.get("proxy_mode", "auto")).strip().lower()
        return mode if mode in ("auto", "on", "off") else "auto"

    def start_network(self) -> None:
        """Start the local fallback proxy, and Tor only in always-on mode."""
        if self.network.start():
            self.client.set_proxy(self.network.proxy_url)
        else:
            self.client.set_proxy(None)
        if self._proxy_mode() == "on":
            self.start_tor()

    def stop_network(self) -> None:
        self.stop_tor()
        self.network.stop()
        self.client.set_proxy(None)

    def start_tor(self) -> bool:
        """Start Tor unless an explicit proxy overrides it."""
        if self.client.configured_proxy():
            logger.info("[Tor] explicit proxy configured; Tor is not started")
            return False
        return self.tor.start()

    def stop_tor(self) -> None:
        self.tor.stop()
        self.client.set_tor_proxy(None)

    def set_proxy_mode(self, mode: str) -> bool:
        """Switch Auto/On/Off at runtime; returns whether Tor is running."""
        mode = mode if mode in ("auto", "on", "off") else "auto"
        if mode == "on":
            return self.start_tor()
        # Auto starts Tor on demand; Off never starts it.
        self.stop_tor()
        return False

    def _on_tor_ready(self, proxy_url: str) -> None:
        logger.info("[Tor] attached to yt-dlp at %s", proxy_url)
        self.client.set_tor_proxy(proxy_url)

    def _on_tor_failed(self, reason: str) -> None:
        logger.warning("[Tor] unavailable: %s", reason)
        self.tor_failed.emit(reason)

    def apply_network_settings(self) -> None:
        """Re-read the config after the Settings dialog changed it."""
        self.network.set_enabled(bool(self.config.get("network_enabled", True)))
        self.client.set_proxy(self.network.proxy_url if self.network.running else None)
        self.client.set_tor_proxy(self.tor.proxy_url if self.tor.running else None)
        # On-demand (auto) starts Tor from the extraction worker; only an
        # always-on preference needs it started here.
        if self._proxy_mode() == "on":
            self.start_tor()

    # ------------------------------------------------------------------
    # QUEUE MANAGEMENT
    # ------------------------------------------------------------------

    async def add_job(
        self,
        job: Job,
        *,
        auto_start: bool = False,
        expected_session_id: str | None = None,
    ) -> str:
        """Add a job to the current session's queue, resolving against the DB.

        Returns one of: queued, resume, already_queued, already_running,
        already_downloaded, session_changed, engine_stopping, shutting_down.

        `auto_start` is an atomic add/start operation for an external enqueue:
        it only starts when the lifecycle state is IDLE. It never resumes a
        paused engine.
        """
        async with self._lifecycle_lock:
            if self._state == STATE_STOPPING:
                return ADD_ENGINE_STOPPING
            if self._shutting_down:
                return ADD_SHUTTING_DOWN
            # The shutdown guard makes begin_shutdown wait for an in-flight
            # enqueue (and vice versa), so no job can pass after shutdown
            # starts. The session lock makes the check + DB/queue write atomic
            # against open_session/activate_session.
            with self._shutdown_guard:
                if self._shutting_down:
                    return ADD_SHUTTING_DOWN
                with self._session_lock:
                    if expected_session_id and expected_session_id != self.session_id:
                        return ADD_SESSION_CHANGED
                    result = self._add_job_locked(job)
                    if auto_start and result in ("queued", "resume") and self.is_idle:
                        self._start_locked()
                    return result

    def _add_job_locked(self, job: Job) -> str:
        job.session_id = self.session_id
        existing = self.db.get(job.url, job.format_key)

        if existing:
            job.id = existing.id
            # Prefer the save path currently chosen in the GUI.
            if existing.save_path != job.save_path:
                self.db.update_save_path(job.id, job.save_path)

            status = existing.status

            if status == STATUS_RUNNING:
                return "already_running"
            # A DB status of "waiting" is not enough: the queue may have been
            # cleared (switching sessions) while the row kept that status, so
            # check the live queue before reporting a duplicate.
            if status == STATUS_WAITING and self._is_queued(job.key):
                return "already_queued"

            if status == STATUS_DONE:
                # Already finished: only re-queue if the output is gone (flow.md #32).
                from core.download.downloader import verify_output

                if existing.output_file and verify_output(existing.output_file):
                    return "already_downloaded"

            self.db.update_status(job.id, STATUS_WAITING)
            self.queue.put_nowait(job)
            return "resume"

        job = self.db.add(job)
        self.queue.put_nowait(job)
        return "queued"

    def _start_locked(self) -> bool:
        """Start workers while the lifecycle lock is held."""
        with self._shutdown_guard:
            if self._shutting_down:
                return False
            if self._state != STATE_IDLE:
                return False
            self._state = STATE_RUNNING
            self.running = True
            self._run_task = asyncio.ensure_future(self._run_workers())
            return True

    async def _requeue_active_as_paused(self, active: list[Job]) -> None:
        for job in active:
            if job.key in self.processing_jobs:
                continue
            job.status = STATUS_PAUSED
            self.progress.emit(job.key, "Paused")
            await self.queue.put(job)

    def _is_queued(self, key: str) -> bool:
        """True when the job is waiting in the queue or downloading right now."""
        if key in self.active_jobs:
            return True
        return any(job.key == key for job in self.queue._queue)

    async def del_job(self, key: str) -> bool:
        """Remove a job entirely: queue, active download, DB record, temp files.

        The same URL + format may exist in another session, so the job that is
        actually queued/downloading (or in the DB) is the one removed.
        """
        # Drop it from the queue if it is only waiting.
        was_queued = False
        queued_job = None
        pending = []
        while not self.queue.empty():
            queued = self.queue.get_nowait()
            if not was_queued and queued.key == key:
                was_queued = True
                queued_job = queued
                continue
            pending.append(queued)
        for queued in pending:
            self.queue.put_nowait(queued)

        active_job = self.active_jobs.get(key)
        was_running = active_job is not None
        if was_running:
            self.deleted_keys.add(key)
            self.active_jobs.pop(key, None)

        target = queued_job or active_job
        if target is None:
            for job in self.db.all_jobs():
                if job.key == key:
                    target = job
                    break

        if target is not None:
            target.session_id = target.session_id or self.session_id

        if target is not None and target.id is not None:
            await self.db.adelete(target.id)

        # A running download still has its scratch folder open (yt-dlp keeps
        # writing until the cancel flag is seen), so the worker removes it once
        # the download has actually stopped. Idle jobs have no writer, so their
        # scratch folder can go right away (flow.md #27).
        if not was_running and target is not None:
            remove_job_temp_dir(target.save_path, target.session_id, target.id)

        return target is not None or was_queued or was_running

    async def clear_queue(self) -> int:
        """Delete every job of the current session: queue, DB rows, scratch files.

        Unlike del_job this wipes the whole session in one go, so any active
        download is stopped first (it is re-queued as Paused, then deleted) and
        the job identity is forgotten -- the session ends up empty.
        """
        generation = self._session_generation
        if self._state != STATE_IDLE:
            await self.stop()

        # Serialize the in-memory clear with add_job and block a session switch
        # during the DB/queue mutation. No await is allowed in this section.
        async with self._lifecycle_lock:
            with self._shutdown_guard:
                if self._shutting_down or self._state != STATE_IDLE:
                    return 0
                with self._session_lock:
                    if self._session_generation != generation:
                        return 0
                    jobs = self.db.all_jobs()
                    self.clear_pending()
                    for job in jobs:
                        job.session_id = job.session_id or self.session_id

                    ids = [job.id for job in jobs if job.id is not None]
                    if ids:
                        self.db.delete_bulk(ids)

                    for job in jobs:
                        remove_job_temp_dir(job.save_path, job.session_id, job.id)

                    return len(jobs)

    # ------------------------------------------------------------------
    # RUN / STOP
    # ------------------------------------------------------------------

    async def start(self) -> bool:
        """Start workers from IDLE only; never clears a user pause."""
        async with self._lifecycle_lock:
            return self._start_locked()

    async def resume(self) -> bool:
        """Continue a user-paused run. Extension code must not call this."""
        async with self._lifecycle_lock:
            with self._shutdown_guard:
                if self._shutting_down:
                    return False
                if self._state != STATE_PAUSED:
                    return False
                self._state = STATE_RUNNING
                self.running = True
                self._run_task = asyncio.ensure_future(self._run_workers())
                return True

    async def pause(self) -> bool:
        """Pause an active run without treating it as a stop/quit."""
        async with self._lifecycle_lock:
            with self._shutdown_guard:
                if self._shutting_down:
                    return False
                if self._state != STATE_RUNNING:
                    return False
                self._state = STATE_PAUSED
                self.running = False
                # Snapshot before workers remove themselves from active_jobs.
                active = list(self.active_jobs.values())
                run_task = self._run_task

        # Do NOT cancel worker tasks. yt-dlp notices running=False through
        # should_cancel() and exits while keeping its .part file.
        if run_task is not None:
            try:
                await run_task
            except asyncio.CancelledError:
                pass

        await self._requeue_active_as_paused(active)
        return True

    async def stop(self) -> bool:
        """Stop the current run for session change, clear or shutdown.

        This is not a user pause: it always ends in IDLE.
        """
        async with self._lifecycle_lock:
            if self._state == STATE_IDLE:
                return False
            if self._state == STATE_STOPPING:
                return False
            self._state = STATE_STOPPING
            self.running = False
            active = list(self.active_jobs.values())
            run_task = self._run_task

        if run_task is not None:
            try:
                await run_task
            except asyncio.CancelledError:
                pass

        await self._requeue_active_as_paused(active)
        async with self._lifecycle_lock:
            self._state = STATE_IDLE
        return True

    async def _run_workers(self):
        try:
            self.workers = [
                asyncio.create_task(self.worker(index))
                for index in range(self.max_workers)
            ]
            await asyncio.gather(*self.workers, return_exceptions=True)
        finally:
            restart = False
            async with self._lifecycle_lock:
                self.workers.clear()
                self._run_task = None
                self.running = False
                if self._state == STATE_RUNNING:
                    # A job may have been enqueued while the last worker was
                    # deciding that the queue was empty. Restart under the same
                    # lock that serializes enqueue/start.
                    restart = not self.queue.empty()
                    self._state = STATE_IDLE
            self.finished.emit()
            if restart:
                await self.start()

    async def worker(self, wid: int):
        loop = asyncio.get_running_loop()

        while self.running:
            try:
                job = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            if job.key in self.deleted_keys:
                self.deleted_keys.discard(job.key)
                self.queue.task_done()
                continue

            self.active_jobs[job.key] = job
            try:
                await self.db.aupdate_status(job.id, STATUS_RUNNING)
                self.progress.emit(job.key, "Starting...")
                logger.info(f"[W{wid}] {job.title} ({job.format_label})")

                result = await loop.run_in_executor(None, self._download_sync, job)

                if job.key in self.deleted_keys:
                    self.deleted_keys.discard(job.key)
                    logger.info(f"[{job.title}] Job deleted mid-download, skipping.")
                    # yt-dlp has stopped by now, so its scratch folder is no
                    # longer being written and can be removed safely (flow.md #27).
                    if job.key not in self.active_jobs:
                        remove_job_temp_dir(job.save_path, job.session_id, job.id)
                elif result.ok:
                    await self.db.aupdate_output(job.id, result.output_file)
                    await self.db.aupdate_status(job.id, STATUS_DONE)
                    # The output was moved out of the scratch folder already;
                    # this clears whatever a resumed run left behind.
                    remove_job_temp_dir(job.save_path, job.session_id, job.id)
                    self.progress.emit(job.key, "Done")
                    logger.info(f"DONE: {job.title} -> {result.output_file}")
                elif result.error is not None and result.error.code == CANCELLED:
                    await self.db.aupdate_status(job.id, STATUS_PAUSED)
                    self.progress.emit(job.key, "Paused")
                else:
                    message = str(result.error) if result.error else "Download failed."
                    invalid = (
                        result.error is not None
                        and result.error.code == OUTPUT_INVALID
                    )
                    await self.db.aupdate_error(job.id, message)
                    await self.db.aupdate_status(
                        job.id, STATUS_INVALID if invalid else STATUS_FAILED
                    )
                    # Failed is terminal: nothing will resume this job, so its
                    # scratch folder must not be left on disk (flow.md #27).
                    remove_job_temp_dir(job.save_path, job.session_id, job.id)
                    self.progress.emit(job.key, "Invalid stream" if invalid else "Failed")
                    logger.warning(f"[{job.title}] Failed: {message}")

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"ERROR processing job [{job.title}]: {exc}", exc_info=True)
                await self.db.aupdate_error(job.id, str(exc))
                await self.db.aupdate_status(job.id, STATUS_FAILED)
                self.progress.emit(job.key, "Failed")
            finally:
                self.active_jobs.pop(job.key, None)
                self.processing_jobs.discard(job.key)
                self.queue.task_done()

    def _download_sync(self, job):
        """Runs in the thread pool (blocking yt-dlp work)."""

        def should_cancel() -> bool:
            # Once yt-dlp has finished downloading and entered post-processing,
            # Pause must not interrupt the job.
            if job.key in self.processing_jobs:
                return job.key in self.deleted_keys

            return not self.running or job.key in self.deleted_keys

        def on_progress(event: dict):
            status = event.get("status")

            if status == "finished":
                self.processing_jobs.add(job.key)

            if self.running or job.key in self.processing_jobs:
                from core.download.downloader import format_progress

                self.progress.emit(job.key, format_progress(event))

        return self.downloader.download_job(
            job,
            progress=on_progress,
            should_cancel=should_cancel,
        )

    # ------------------------------------------------------------------
    # RESTORE / PATH SYNC
    # ------------------------------------------------------------------

    def _remove_dead_temp_dirs(self, base_path: str | None = None):
        """Drop scratch folders whose job no longer exists (flow.md #27).

        Scratch folders of restorable jobs are kept so yt-dlp can resume the
        partial download it left there (flow.md #29); the rest are dead weight.
        Every session is scanned, because a folder's owning session is not
        necessarily the one currently open.
        """
        keep: set[tuple[str, int]] = set()
        paths: set[Path] = set()
        for info in self.session_store.list():
            db = (
                self.db
                if info.id == self.session_id
                else JobManager(session_db_path(info.id))
            )
            try:
                for job in db.get_restorable_jobs():
                    keep.add((info.id, job.id))
                for job in db.all_jobs():
                    paths.add(job.save_path)
            except sqlite3.Error as exc:
                logger.warning(f"Could not scan session {info.id} for temp cleanup: {exc}")
            finally:
                if db is not self.db:
                    db.close()
        if base_path:
            paths.add(Path(base_path))

        try:
            removed = sum(cleanup_orphan_temp_dirs(p, keep) for p in paths)
        except OSError as exc:
            logger.warning(f"Could not clean up download temp folders: {exc}")
            return

        if removed:
            logger.info(f"Removed {removed} orphaned download temp folder(s)")

    async def restore_session(self, base_path: str | None = None):
        """Restore the current session's incomplete jobs (flow.md #31)."""
        self._remove_dead_temp_dirs(base_path)
        jobs = self.db.get_restorable_jobs()
        total = len(jobs)

        for current, job in enumerate(jobs, start=1):
            job.session_id = self.session_id
            if base_path:
                new_path = Path(base_path)
                if job.save_path != new_path:
                    job.save_path = new_path
                    self.db.update_save_path(job.id, new_path)

            self.db.update_status(job.id, STATUS_WAITING)
            job.status = STATUS_WAITING
            await self.queue.put(job)

            yield current, total, job

            if current % 10 == 0:
                await asyncio.sleep(0)

    async def sync_paths(self, base_path: str | None = None):
        """Apply the current save path to jobs still waiting in the queue."""
        if not base_path:
            return

        new_path = Path(base_path)
        pending = []
        while not self.queue.empty():
            job = self.queue.get_nowait()
            if job.save_path != new_path:
                job.save_path = new_path
                self.db.update_save_path(job.id, new_path)
            pending.append(job)

        for job in pending:
            self.queue.put_nowait(job)

    # ------------------------------------------------------------------
    # SESSIONS
    #
    # Each session is a self-contained queue in its own database file
    # (core/storage/sessions.py). Switching opens that file; deleting removes it.
    # ------------------------------------------------------------------

    def clear_pending(self):
        """Drop the jobs still waiting in the queue.

        The jobs themselves stay in the database; only the in-memory queue is
        emptied, so switching to a new session does not carry the old one over.
        """
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def list_sessions(self):
        return self.session_store.list()

    def current_session(self):
        return self.session_store.get(self.session_id)

    def job_count(self, session_id) -> int:
        """Number of jobs stored in a session (shown in the sessions dialog)."""
        if session_id == self.session_id:
            return self.db.count_jobs()
        db = JobManager(session_db_path(session_id))
        try:
            return db.count_jobs()
        finally:
            db.close()

    def create_session(self, name: str | None = None):
        """Register a fresh, empty session (call activate_session to use it)."""
        return self.session_store.create(name)

    def rename_session(self, session_id, name: str):
        self.session_store.rename(session_id, name)

    def _open_session_db(self, session_id: str):
        """Point the Engine at another session file and reset in-memory state."""
        with self._session_lock:
            self.db.close()
            self.session_id = session_id
            self._session_generation += 1
            self.db = JobManager(session_db_path(session_id))
            self.session_store.set_current(session_id)
            self.queue = asyncio.Queue()
            self.active_jobs.clear()
            self.deleted_keys.clear()
            self.processing_jobs.clear()

    def open_session(self, session_id) -> bool:
        """Switch to another session. The caller must have stopped the engine."""
        with self._session_lock:
            if self._state != STATE_IDLE:
                return False
            if self.session_store.get(session_id) is None:
                return False
            if session_id != self.session_id:
                self._open_session_db(session_id)
            return True

    def activate_session(self, session_id, base_path: str | None = None) -> list[Job]:
        """Switch to a session and load its jobs (incomplete ones get queued)."""
        with self._session_lock:
            if not self.open_session(session_id):
                return []
            return self._load_current_jobs(base_path)

    def _load_current_jobs(self, base_path: str | None = None) -> list[Job]:
        """Every job of the current session; incomplete ones are queued."""
        jobs = self.db.all_jobs()
        for job in jobs:
            job.session_id = self.session_id
            if base_path:
                new_path = Path(base_path)
                if job.save_path != new_path:
                    job.save_path = new_path
                    self.db.update_save_path(job.id, new_path)
            if job.status is None or job.status in RESTORABLE_STATUSES:
                self.db.update_status(job.id, STATUS_WAITING)
                job.status = STATUS_WAITING
                self.queue.put_nowait(job)
        return jobs

    def delete_session(self, session_id) -> str:
        """Delete a session file (and its scratch folders).

        Returns the id of the current session afterwards; a fresh one
        is created when the deleted session was the last one.
        """
        with self._session_lock:
            if session_id == self.session_id:
                self.db.close()  # release the file before deleting it
            self._delete_session_files(session_id)
            was_current = self.session_store.remove(session_id)
            if was_current:
                remaining = self.session_store.list()
                info = remaining[0] if remaining else self.session_store.create()
                self._open_session_db(info.id)
                return info.id
            return self.session_id

    def delete_all_sessions(self) -> str:
        """Remove every session; open a brand-new empty one."""
        self.db.close()
        for info in self.session_store.list():
            self._delete_session_files(info.id)
        self.session_store.clear()
        info = self.session_store.create()
        self._open_session_db(info.id)
        return info.id

    def _delete_session_files(self, session_id):
        """Delete one session's scratch folders and its database file."""
        db_path = session_db_path(session_id)
        paths: set[Path] = set()
        if db_path.exists():
            try:
                db = JobManager(db_path)
                try:
                    paths = {job.save_path for job in db.all_jobs()}
                finally:
                    db.close()
            except sqlite3.Error as exc:
                logger.warning(f"Could not read session {session_id} before delete: {exc}")
        for path in paths:
            remove_session_temp_dirs(path, session_id)
        delete_session_files(session_id)
