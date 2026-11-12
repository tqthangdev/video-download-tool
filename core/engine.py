"""Worker pool + job orchestration (flow.md #19, #30, #50, #52).

The GUI only ever talks to the Engine; the Engine talks to the Downloader,
which talks to YtdlpClient (flow.md #52). Blocking yt-dlp work runs in the
default thread pool so the Qt event loop stays responsive (flow.md #53).
"""

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from core.download.downloader import Downloader
from core.download.ytdlp import YtdlpClient, ffmpeg_available
from core.errors import CREDENTIAL_EXPIRED, CANCELLED, OUTPUT_INVALID
from core.ipc.credentials import (
    JOB_CREDENTIAL_TTL_SECONDS,
    ORPHAN_CREDENTIAL_TTL_SECONDS,
    CredentialStore,
    normalize_origin,
    origin_for_url,
)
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
DEFAULT_CREDENTIAL_SWEEP_INTERVAL = 60 * 60


class Engine(QObject):
    # (job_key, status_text) — job_key is Job.key (url + selected format).
    progress = pyqtSignal(str, str)
    # Emitted whenever the run state changes on its own (queue finished or a
    # worker crashed) so the UI can resync its buttons without a manual pause.
    finished = pyqtSignal()
    # Tor could not be started or stopped bootstrapping (reason).
    tor_failed = pyqtSignal(str)

    def __init__(
        self,
        max_workers=3,
        config: dict | None = None,
        session_id: str | None = None,
        credential_sweep_interval: float | None = None,
    ):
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
        self.credentials = CredentialStore()
        self.client = YtdlpClient(
            self.config,
            tor=self.tor,
            credential_store=self.credentials,
        )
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
        self._worker_stop: asyncio.Event | None = None
        self._credential_sweep_interval = max(
            1.0,
            float(
                credential_sweep_interval
                if credential_sweep_interval is not None
                else DEFAULT_CREDENTIAL_SWEEP_INTERVAL
            ),
        )
        self._credential_task = None
        self._credential_references_provider = None
        self._revoked_job_keys: set[str] = set()
        self._sweep_credentials_sync()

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
    # CREDENTIAL MAINTENANCE
    # ------------------------------------------------------------------

    def set_credential_references_provider(self, provider) -> None:
        self._credential_references_provider = provider

    def start_credential_maintenance(self) -> None:
        """Start the reference-aware credential sweep on the app loop."""
        if self._credential_task is not None and not self._credential_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._credential_task = loop.create_task(self._credential_loop())

    def stop_credential_maintenance(self) -> None:
        task = self._credential_task
        self._credential_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _credential_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._credential_sweep_interval)
                try:
                    await self.sweep_credentials()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("[credentials] periodic sweep failed")
        except asyncio.CancelledError:
            return

    async def sweep_credentials(self, now: float | None = None) -> int:
        """Expire owned credentials and remove unreferenced orphan files."""
        loop = asyncio.get_running_loop()
        state = await loop.run_in_executor(
            None,
            self._collect_credential_state,
            time.time() if now is None else now,
        )
        return self._apply_credential_state(state)

    def _sweep_credentials_sync(self, now: float | None = None) -> int:
        state = self._collect_credential_state(
            time.time() if now is None else now
        )
        return self._apply_credential_state(state)

    def _all_session_jobs(self) -> tuple[list[Job], bool]:
        jobs: list[Job] = []
        scan_failed = False
        for info in self.session_store.list():
            if info.id == self.session_id:
                db = self.db
                close = False
            else:
                db = JobManager(session_db_path(info.id))
                close = True
            try:
                current = db.all_jobs()
            except sqlite3.Error as exc:
                logger.warning(
                    "Could not scan session %s for credentials: %s", info.id, exc
                )
                current = []
                scan_failed = True
            finally:
                if close:
                    db.close()
            for job in current:
                job.session_id = info.id
                jobs.append(job)
        return jobs, scan_failed

    def _credential_reference_paths(self) -> list[str]:
        paths = []
        provider = self._credential_references_provider
        if not callable(provider):
            return paths
        try:
            values = provider() or []
        except Exception:  # noqa: BLE001
            logger.exception("[credentials] reference provider failed")
            return paths
        for value in values:
            if value:
                paths.append(str(value))
        return paths

    def _collect_credential_state(self, now: float) -> dict:
        references: set[str] = set()
        expired: list[Job] = []
        missing: list[Job] = []
        active_keys = set(self.active_jobs)
        jobs, scan_failed = self._all_session_jobs()
        for job in jobs:
            path = self.credentials.validate_path(job.cookie_file)
            if path is None:
                if (
                    job.cookie_file
                    and job.status in RESTORABLE_STATUSES
                    and not (
                        job.session_id == self.session_id
                        and job.key in active_keys
                    )
                ):
                    missing.append(job)
                continue
            key = self.credentials.path_key(path)
            references.add(key)
            if job.session_id == self.session_id and job.key in active_keys:
                continue
            if job.key in self._revoked_job_keys:
                expired.append(job)
                continue
            if (
                (job.selected_format or {}).get("cookie_revoke_pending")
                and job.status in RESTORABLE_STATUSES
            ):
                expired.append(job)
                continue
            deadline = job.cookie_expires_at
            if deadline is None:
                try:
                    deadline = path.stat().st_mtime + JOB_CREDENTIAL_TTL_SECONDS
                except OSError:
                    continue
            if now >= deadline:
                expired.append(job)

        for value in self._credential_reference_paths():
            path = self.credentials.validate_path(value)
            if path is not None:
                references.add(self.credentials.path_key(path))

        return {
            "now": now,
            "references": references,
            "expired": expired,
            "missing": missing,
            "scan_failed": scan_failed,
        }

    def _apply_credential_state(self, state: dict) -> int:
        expired = state.get("expired", [])
        missing = state.get("missing", [])
        references = set(state.get("references", ()))
        changed = 0
        for job in [*expired, *missing]:
            if (
                job.session_id == self.session_id
                and job.key in self.active_jobs
            ):
                continue
            path = self.credentials.validate_path(job.cookie_file)
            if path is not None:
                references.discard(self.credentials.path_key(path))
            self._invalidate_credential_job(job)
            changed += 1

        removed = 0
        if not state.get("scan_failed"):
            removed = self.credentials.cleanup_orphans(
                ORPHAN_CREDENTIAL_TTL_SECONDS,
                referenced_paths=references,
            )
        if changed or removed:
            logger.info(
                "[credentials] expired %d job credential(s), removed %d orphan file(s)",
                changed,
                removed,
            )
        return changed + removed

    def _take_queued_job(self, key: str) -> Job | None:
        found = None
        pending = []
        while not self.queue.empty():
            queued = self.queue.get_nowait()
            if found is None and queued.key == key:
                found = queued
                continue
            pending.append(queued)
        for queued in pending:
            self.queue.put_nowait(queued)
        return found

    def _invalidate_credential_job(self, job: Job) -> None:
        job_key = job.key
        queued = self._take_queued_job(job_key)
        if queued is not None:
            job = queued
        self._revoked_job_keys.discard(job_key)
        credential_path = job.cookie_file
        job.selected_format = dict(job.selected_format or {})
        job.selected_format.pop("cookie_file", None)
        job.selected_format.pop("cookie_expires_at", None)
        job.selected_format.pop("cookie_revoke_pending", None)
        job.status = STATUS_INVALID
        job.error = CREDENTIAL_EXPIRED
        if job.id is not None:
            if job.session_id == self.session_id:
                db = self.db
                close = False
            else:
                db = JobManager(session_db_path(job.session_id))
                close = True
            try:
                db.update_format(job.id, job.selected_format)
                db.update_error(job.id, job.error)
                db.update_status(job.id, STATUS_INVALID)
            finally:
                if close:
                    db.close()
        self.credentials.delete(credential_path)
        if job.session_id == self.session_id:
            self.progress.emit(job_key, "Credential expired")

    @staticmethod
    def _job_matches_origin(job: Job, origin: str) -> bool:
        return origin in {
            origin_for_url(job.url),
            origin_for_url(job.referer),
        }

    async def revoke_credentials_for_origin(self, origin: str) -> dict:
        """Invalidate non-running jobs whose snapshot belongs to one website."""
        try:
            normalized = normalize_origin(origin)
        except ValueError:
            return {"revoked_jobs": 0, "running_jobs": 0}

        revoked = 0
        running = 0
        with self._session_lock:
            for info in self.session_store.list():
                if info.id == self.session_id:
                    db = self.db
                    close = False
                else:
                    db = JobManager(session_db_path(info.id))
                    close = True
                try:
                    try:
                        jobs = db.all_jobs()
                    except sqlite3.Error as exc:
                        logger.warning(
                            "Could not scan session %s for credential revoke: %s",
                            info.id,
                            exc,
                        )
                        continue
                    for job in jobs:
                        job.session_id = info.id
                        if not job.cookie_file:
                            continue
                        if not self._job_matches_origin(job, normalized):
                            continue
                        if (
                            info.id == self.session_id
                            and job.key in self.active_jobs
                        ):
                            self._revoked_job_keys.add(job.key)
                            pending = dict(job.selected_format or {})
                            pending["cookie_revoke_pending"] = True
                            job.selected_format = pending
                            if job.id is not None:
                                db.update_format(job.id, pending)
                            running += 1
                            continue

                        job_key = job.key
                        if info.id == self.session_id:
                            self._take_queued_job(job_key)
                        credential_path = job.cookie_file
                        job.selected_format = dict(job.selected_format or {})
                        job.selected_format.pop("cookie_file", None)
                        job.selected_format.pop("cookie_expires_at", None)
                        job.status = STATUS_INVALID
                        job.error = CREDENTIAL_EXPIRED
                        if job.id is not None:
                            db.update_format(job.id, job.selected_format)
                            db.update_error(job.id, job.error)
                            db.update_status(job.id, STATUS_INVALID)
                        self.credentials.delete(credential_path)
                        revoked += 1
                        if info.id == self.session_id:
                            self.progress.emit(job_key, "Credential expired")
                finally:
                    if close:
                        db.close()
        return {"revoked_jobs": revoked, "running_jobs": running}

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
            live_queued = self._is_queued(job.key)

            if status == STATUS_RUNNING or job.key in self.active_jobs:
                return "already_running"
            # A DB status of "waiting" is not enough: the queue may have been
            # cleared (switching sessions) while the row kept that status, so
            # check the live queue before reporting a duplicate.
            if live_queued:
                return "already_queued"

            if status == STATUS_DONE:
                # Already finished: only re-queue if the output is gone (flow.md #32).
                from core.download.downloader import verify_output

                if existing.output_file and verify_output(existing.output_file):
                    return "already_downloaded"

            # A re-enqueue with a new login snapshot replaces the old
            # credential for this job instead of leaking the old file. This
            # only runs when the job is actually being re-queued.
            new_cookie = job.cookie_file
            if new_cookie and new_cookie != existing.cookie_file:
                self._cleanup_job_cookie(existing)
                self.db.update_format(job.id, job.selected_format)
                existing.selected_format = job.selected_format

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
            self._worker_stop = asyncio.Event()
            self._run_task = asyncio.ensure_future(self._run_workers())
            return True

    def _wake_workers(self) -> None:
        stop = self._worker_stop
        if stop is not None:
            stop.set()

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
            if not was_running:
                self._cleanup_job_cookie(target)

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
                        self._cleanup_job_cookie(job)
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
                self._worker_stop = asyncio.Event()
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
                self._wake_workers()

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
            self._wake_workers()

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
            if self.queue.empty() and not self.active_jobs:
                self._wake_workers()
            await asyncio.gather(*self.workers, return_exceptions=True)
        finally:
            restart = False
            async with self._lifecycle_lock:
                self.workers.clear()
                self._run_task = None
                self.running = False
                self._worker_stop = None
                if self._state == STATE_RUNNING:
                    # A job may have been enqueued while the last worker was
                    # deciding that the queue was empty. Restart under the same
                    # lock that serializes enqueue/start.
                    restart = not self.queue.empty()
                    self._state = STATE_IDLE
            self.finished.emit()
            if restart:
                await self.start()

    async def _next_worker_job(self):
        """Wait for a queued job, or leave the pool when it is idle/stopping."""
        stop = self._worker_stop
        if not self.running:
            return None
        if stop is None:
            return await self.queue.get()
        if stop.is_set():
            return None

        get_task = asyncio.create_task(self.queue.get())
        stop_task = asyncio.create_task(stop.wait())
        try:
            done, _pending = await asyncio.wait(
                {get_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done:
                if get_task in done:
                    job = get_task.result()
                    self.queue.task_done()
                    self.queue.put_nowait(job)
                else:
                    get_task.cancel()
                    await asyncio.gather(get_task, return_exceptions=True)
                return None

            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
            job = get_task.result()
            if not self.running or stop.is_set():
                self.queue.task_done()
                self.queue.put_nowait(job)
                return None
            return job
        except asyncio.CancelledError:
            get_task.cancel()
            stop_task.cancel()
            await asyncio.gather(get_task, stop_task, return_exceptions=True)
            raise

    async def worker(self, wid: int):
        loop = asyncio.get_running_loop()

        while self.running:
            job = await self._next_worker_job()
            if job is None:
                break

            if job.key in self.deleted_keys:
                self.deleted_keys.discard(job.key)
                self.queue.task_done()
                if self.queue.empty() and not self.active_jobs:
                    self._wake_workers()
                continue

            self.active_jobs[job.key] = job
            try:
                await self.db.aupdate_status(job.id, STATUS_RUNNING)
                self.progress.emit(job.key, "Starting...")
                logger.info(f"[W{wid}] {job.title} ({job.format_label})")

                result = await loop.run_in_executor(None, self._download_sync, job)

                if job.key in self.deleted_keys:
                    self.deleted_keys.discard(job.key)
                    self._cleanup_job_cookie(job)
                    logger.info(f"[{job.title}] Job deleted mid-download, skipping.")
                    # yt-dlp has stopped by now, so its scratch folder is no
                    # longer being written and can be removed safely (flow.md #27).
                    if job.key not in self.active_jobs:
                        remove_job_temp_dir(job.save_path, job.session_id, job.id)
                elif result.ok:
                    await self.db.aupdate_output(job.id, result.output_file)
                    await self.db.aupdate_status(job.id, STATUS_DONE)
                    self._cleanup_job_cookie(job)
                    # The output was moved out of the scratch folder already;
                    # this clears whatever a resumed run left behind.
                    remove_job_temp_dir(job.save_path, job.session_id, job.id)
                    self.progress.emit(job.key, "Done")
                    logger.info(f"DONE: {job.title} -> {result.output_file}")
                elif result.error is not None and result.error.code == CANCELLED:
                    revoked = job.key in self._revoked_job_keys
                    if job.key in self.deleted_keys:
                        self.deleted_keys.discard(job.key)
                        self._cleanup_job_cookie(job)
                    if revoked:
                        self._cleanup_job_cookie(job)
                        await self.db.aupdate_error(job.id, CREDENTIAL_EXPIRED)
                        await self.db.aupdate_status(job.id, STATUS_INVALID)
                        self.progress.emit(job.key, "Credential expired")
                    else:
                        await self.db.aupdate_status(job.id, STATUS_PAUSED)
                        self.progress.emit(job.key, "Paused")
                else:
                    self._cleanup_job_cookie(job)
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
                self._cleanup_job_cookie(job)
                await self.db.aupdate_error(job.id, str(exc))
                await self.db.aupdate_status(job.id, STATUS_FAILED)
                self.progress.emit(job.key, "Failed")
            finally:
                self.active_jobs.pop(job.key, None)
                self.processing_jobs.discard(job.key)
                self.queue.task_done()
                if self.queue.empty() and not self.active_jobs:
                    self._wake_workers()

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
            self._sweep_credentials_sync()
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
                    jobs = db.all_jobs()
                    paths = {job.save_path for job in jobs}
                    for job in jobs:
                        self._cleanup_job_cookie(job)
                finally:
                    db.close()
            except sqlite3.Error as exc:
                logger.warning(f"Could not read session {session_id} before delete: {exc}")
        for path in paths:
            remove_session_temp_dirs(path, session_id)
        delete_session_files(session_id)

    def _cleanup_job_cookie(self, job: Job) -> None:
        revoked = getattr(self, "_revoked_job_keys", None)
        if revoked is not None:
            revoked.discard(job.key)
        path = job.cookie_file
        if path:
            self.credentials.delete(path)
