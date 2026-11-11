"""Business adapter between the future extension bridge and the app engine.

No HTTP, Qt widgets, tray or browser code belongs here. Dependencies are
injected so the service can be tested with fakes on the qasync loop.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from core.download.format_selector import build_choices
from core.engine import (
    ADD_ENGINE_STOPPING,
    ADD_SESSION_CHANGED,
    ADD_SHUTTING_DOWN,
    STATE_STOPPING,
)
from core.ipc.models import (
    ERROR_CHOICE_NOT_FOUND,
    ERROR_ENGINE_STOPPING,
    ERROR_INVALID_URL,
    ERROR_PATH_INVALID,
    ERROR_RESOLVE_EXPIRED,
    ERROR_RESOLVE_FAILED,
    ERROR_RESOLVE_NOT_FOUND,
    ERROR_TOO_MANY_RESOLVES,
    ERROR_SESSION_CHANGED,
    ERROR_SHUTTING_DOWN,
    RESOLVE_CANCELLED,
    RESOLVE_COMPLETED,
    RESOLVE_EXPIRED,
    RESOLVE_FAILED,
    RESOLVE_PENDING,
    RESOLVE_PROCESSING,
    BridgeError,
    EnqueueResult,
    OperationStore,
    ResolveSession,
    ResolveStore,
    new_job_id,
    validate_operation_id,
)
from core.storage.job_manager import Job

logger = logging.getLogger(__name__)

MAX_CONCURRENT_RESOLVES = 2
MAX_PENDING_RESOLVES = 10
DEFAULT_RESOLVE_TIMEOUT = 180.0
MAX_URL_LENGTH = 4096
_TERMINAL = {RESOLVE_COMPLETED, RESOLVE_FAILED, RESOLVE_CANCELLED, RESOLVE_EXPIRED}
_ACTIVE = {RESOLVE_PENDING, RESOLVE_PROCESSING}


class ExtensionService:
    """Async resolve/enqueue/settings service used by a future bridge."""

    def __init__(
        self,
        *,
        engine,
        client,
        get_download_path: Callable[[], str],
        update_download_path: Callable[[str], Any],
        get_app_version: Callable[[], str],
        config: dict | Callable[[], dict] | None = None,
        ffmpeg_available: Callable[[], bool] | None = None,
        queue_callback: Optional[Callable[[Job, str], None]] = None,
        executor=None,
        resolve_store: Optional[ResolveStore] = None,
        operation_store: Optional[OperationStore] = None,
        resolve_timeout: float = DEFAULT_RESOLVE_TIMEOUT,
        max_concurrent_resolves: int = MAX_CONCURRENT_RESOLVES,
        max_pending_resolves: int = MAX_PENDING_RESOLVES,
    ):
        self._engine = engine
        self._client = client
        self._get_download_path = get_download_path
        self._update_download_path = update_download_path
        self._get_app_version = get_app_version
        self._config_source = config
        self._ffmpeg_source = ffmpeg_available
        self._queue_callback = queue_callback
        self._executor = executor
        self._resolve_store = resolve_store or ResolveStore()
        self._operation_store = operation_store or OperationStore()
        self._resolve_timeout = max(0.001, float(resolve_timeout))
        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrent_resolves)))
        self._max_pending = max(1, int(max_pending_resolves))
        self._tasks: dict[str, asyncio.Task] = {}
        self._choice_index: dict[str, ResolveSession] = {}
        self._enqueue_lock = asyncio.Lock()
        self._shutting_down = False

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    # ------------------------------------------------------------------
    # RESOLVE
    # ------------------------------------------------------------------

    async def start_resolve(self, url: str, referer: str | None = None) -> dict:
        """Create a resolve task and return immediately with a pending view."""
        if self._shutting_down:
            raise BridgeError(ERROR_SHUTTING_DOWN, "Service is shutting down", 503)
        url = self._validate_url(url)
        referer = self._validate_referer(referer)
        self._resolve_store.cleanup()

        active = sum(
            1
            for session in self._resolve_store.sessions()
            if session.status in _ACTIVE
        )
        if active >= self._max_pending:
            raise BridgeError(
                ERROR_TOO_MANY_RESOLVES,
                "Too many pending resolve tasks",
                429,
            )

        session = self._resolve_store.create(
            self._engine.session_id,
            url,
            referer,
        )
        deadline = time.monotonic() + self._resolve_timeout
        task = asyncio.create_task(self._run_resolve(session, deadline))
        self._tasks[session.resolve_id] = task
        task.add_done_callback(
            lambda _task, rid=session.resolve_id: self._tasks.pop(rid, None)
        )
        view = self._public_view(session)
        view["poll_after_ms"] = 1000
        return view

    async def get_resolve(self, resolve_id: str) -> dict:
        session = self._resolve_store.get(str(resolve_id or ""))
        if session is None:
            raise BridgeError(ERROR_RESOLVE_NOT_FOUND, "Resolve task not found", 404)
        if session.status == RESOLVE_EXPIRED or session.is_expired():
            if session.status != RESOLVE_EXPIRED:
                session.expire()
            self._forget_choices(session)
        return self._public_view(session)

    async def cancel_resolve(self, resolve_id: str) -> dict:
        session = self._resolve_store.get(str(resolve_id or ""))
        if session is None:
            raise BridgeError(ERROR_RESOLVE_NOT_FOUND, "Resolve task not found", 404)
        if session.status in _TERMINAL:
            if session.status in (RESOLVE_EXPIRED, RESOLVE_CANCELLED):
                self._forget_choices(session)
            return self._public_view(session)

        session.cancel()
        self._forget_choices(session)
        task = self._tasks.get(session.resolve_id)
        if task is not None and not task.done():
            task.cancel()
        return self._public_view(session)

    async def _run_resolve(self, session: ResolveSession, deadline: float) -> None:
        slot_acquired = False
        future_submitted = False
        try:
            if self._shutting_down or session.status == RESOLVE_CANCELLED:
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                session.fail(
                    BridgeError(
                        ERROR_RESOLVE_FAILED,
                        "Video extraction timed out",
                        504,
                    )
                )
                return

            try:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=remaining)
            except asyncio.TimeoutError:
                if session.status not in _TERMINAL:
                    session.fail(
                        BridgeError(
                            ERROR_RESOLVE_FAILED,
                            "Video extraction timed out while waiting for a slot",
                            504,
                        )
                    )
                return
            except asyncio.CancelledError:
                if session.status not in _TERMINAL:
                    session.cancel()
                self._forget_choices(session)
                return

            slot_acquired = True
            if self._shutting_down or session.status == RESOLVE_CANCELLED:
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                session.fail(
                    BridgeError(
                        ERROR_RESOLVE_FAILED,
                        "Video extraction timed out",
                        504,
                    )
                )
                return

            session.status = RESOLVE_PROCESSING
            loop = asyncio.get_running_loop()
            executor = self._executor
            if executor is None:
                get_default = getattr(loop, "get_default_executor", None)
                executor = get_default() if callable(get_default) else None
            if executor is None:
                # Older loops expose the executor only through this attribute.
                executor = getattr(loop, "_default_executor", None)
            if executor is None:
                # Prime asyncio's lazy default executor without creating a
                # service-owned pool. run.py already sets one for qasync.
                loop.run_in_executor(None, lambda: None)
                executor = getattr(loop, "_default_executor", None)
            if executor is None:
                session.fail(
                    BridgeError(ERROR_RESOLVE_FAILED, "Extraction executor unavailable", 503)
                )
                return

            concurrent_future = executor.submit(
                self._client.extract,
                session.url,
                session.referer,
            )
            future_submitted = True
            # This callback runs on the executor thread. Release the slot only
            # when the real extraction thread has finished, not when the
            # asyncio coroutine was cancelled/timed out.
            concurrent_future.add_done_callback(
                lambda _future, _loop=loop: self._release_slot_soon(_loop)
            )
            wrapped = asyncio.wrap_future(concurrent_future, loop=loop)
            try:
                info = await asyncio.wait_for(wrapped, timeout=remaining)
            except asyncio.TimeoutError:
                if session.status not in _TERMINAL:
                    session.fail(
                        BridgeError(
                            ERROR_RESOLVE_FAILED,
                            "Video extraction timed out",
                            504,
                        )
                    )
                return
            except asyncio.CancelledError:
                if session.status not in _TERMINAL:
                    session.cancel()
                self._forget_choices(session)
                return

            if self._shutting_down or session.status == RESOLVE_CANCELLED:
                return

            current_session_id = getattr(self._engine, "session_id", None)
            if current_session_id != session.session_id:
                session.fail(
                    BridgeError(
                        ERROR_SESSION_CHANGED,
                        "Session changed while resolving",
                        409,
                    )
                )
                return

            choices = build_choices(
                info.formats,
                self._config(),
                ffmpeg_available=self._ffmpeg(),
                source_url=info.source_url,
                duration=info.duration,
            )
            if not choices:
                session.fail(
                    BridgeError(
                        ERROR_RESOLVE_FAILED,
                        "No downloadable formats were found",
                        422,
                    )
                )
                return

            session.complete(info, choices, ttl=self._resolve_store.ttl)
            for choice_id in session.choice_map:
                self._choice_index[choice_id] = session
        except asyncio.CancelledError:
            if session.status not in _TERMINAL:
                session.cancel()
            self._forget_choices(session)
            return
        except Exception as exc:  # noqa: BLE001 - map to a stable API error
            if session.status not in _TERMINAL:
                session.fail(BridgeError(ERROR_RESOLVE_FAILED, str(exc), 502))
        finally:
            if slot_acquired and not future_submitted:
                self._release_slot()
            self._tasks.pop(session.resolve_id, None)

    # ------------------------------------------------------------------
    # ENQUEUE
    # ------------------------------------------------------------------

    async def enqueue(
        self,
        session_id: str,
        choice_id: str,
        operation_id: str,
        auto_start: bool = True,
    ) -> EnqueueResult:
        operation_id = validate_operation_id(operation_id)
        fingerprint = self._fingerprint(session_id, choice_id, auto_start)

        # The lock makes lookup -> Engine.add_job -> operation-store put one
        # critical section; two retries with the same key cannot create two jobs.
        async with self._enqueue_lock:
            existing = self._operation_store.get(operation_id, fingerprint)
            if existing is not None:
                return existing

            if self._shutting_down or getattr(self._engine, "is_shutting_down", False):
                raise BridgeError(ERROR_SHUTTING_DOWN, "Application is shutting down", 503)
            if getattr(self._engine, "state", "idle") == STATE_STOPPING:
                raise BridgeError(ERROR_ENGINE_STOPPING, "Engine is stopping", 409)

            resolve_session = self._find_choice_session(session_id, choice_id)
            choice = resolve_session.choice(choice_id)
            if choice is None:
                raise BridgeError(ERROR_CHOICE_NOT_FOUND, "Format choice not found", 400)

            if getattr(self._engine, "session_id", None) != session_id:
                raise BridgeError(ERROR_SESSION_CHANGED, "Session has changed", 409)

            info = resolve_session.info
            if info is None:
                raise BridgeError(ERROR_RESOLVE_FAILED, "Resolve has no video info", 409)

            download_path = self._valid_download_path(self._get_download_path())
            fmt = choice.to_dict()
            if resolve_session.referer:
                fmt["referer"] = resolve_session.referer

            job = Job(
                url=resolve_session.url,
                title=info.title,
                save_path=Path(download_path),
                selected_format=fmt,
                thumbnail=info.thumbnail,
                extractor=info.extractor,
            )

            was_idle = bool(getattr(self._engine, "is_idle", False))
            result = await self._engine.add_job(
                job,
                auto_start=bool(auto_start),
                expected_session_id=session_id,
            )
            if result == ADD_SESSION_CHANGED:
                raise BridgeError(ERROR_SESSION_CHANGED, "Session has changed", 409)
            if result == ADD_ENGINE_STOPPING:
                raise BridgeError(ERROR_ENGINE_STOPPING, "Engine is stopping", 409)
            if result == ADD_SHUTTING_DOWN:
                raise BridgeError(ERROR_SHUTTING_DOWN, "Application is shutting down", 503)

            started = bool(
                auto_start
                and was_idle
                and result in ("queued", "resume")
                and not getattr(self._engine, "is_paused", False)
            )
            enqueue_result = EnqueueResult(
                operation_id=operation_id,
                job_id=new_job_id(),
                result=result,
                started=started,
                job_key=job.key,
            )
            self._operation_store.put(operation_id, enqueue_result, fingerprint)

            if result in ("queued", "resume"):
                self._notify_queue(job, "Starting..." if started else "Waiting")
            return enqueue_result

    # ------------------------------------------------------------------
    # SETTINGS
    # ------------------------------------------------------------------

    async def get_settings(self) -> dict:
        return {
            "download_path": str(self._get_download_path() or ""),
            "version": self._version(),
            "api_version": 1,
        }

    async def update_settings(self, download_path: str) -> dict:
        path = self._validate_download_path(download_path, create=True)
        try:
            result = self._update_download_path(path)
            if inspect.isawaitable(result):
                result = await result
        except BridgeError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BridgeError(ERROR_PATH_INVALID, str(exc), 400) from exc
        if result is False:
            raise BridgeError(ERROR_PATH_INVALID, "Could not update download path", 400)
        return {
            "download_path": path,
            "version": self._version(),
            "api_version": 1,
        }

    # ------------------------------------------------------------------
    # SHUTDOWN / CANCELLATION
    # ------------------------------------------------------------------

    async def cancel_all(self) -> None:
        """Cancel active resolves without shutting down the shared executor."""
        tasks = []
        for session in self._resolve_store.sessions():
            if session.status in _ACTIVE:
                session.cancel()
                self._forget_choices(session)
                task = self._tasks.get(session.resolve_id)
                if task is not None and not task.done():
                    tasks.append(task)
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                logger.warning("[extension] resolve cancellation timed out")

    async def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        await self.cancel_all()
        self._tasks.clear()
        self._choice_index.clear()

    # ------------------------------------------------------------------
    # INTERNALS
    # ------------------------------------------------------------------

    def _public_view(self, session: ResolveSession) -> dict:
        view = {"resolve_id": session.resolve_id}
        view.update(session.public_view())
        return view

    def _release_slot(self) -> None:
        try:
            self._semaphore.release()
        except Exception:  # noqa: BLE001 - shutdown/closed loop
            pass

    def _release_slot_soon(self, loop) -> None:
        try:
            loop.call_soon_threadsafe(self._release_slot)
        except RuntimeError:
            # The application loop is already closed; no new resolves can start.
            pass

    def _find_choice_session(
        self,
        session_id: str,
        choice_id: str,
    ) -> ResolveSession:
        session = self._choice_index.get(choice_id)
        if session is None:
            for candidate in self._resolve_store.sessions():
                if choice_id in candidate.choice_map:
                    session = candidate
                    break
        if session is None or choice_id not in session.choice_map:
            raise BridgeError(ERROR_CHOICE_NOT_FOUND, "Format choice not found", 400)

        if session.status == RESOLVE_EXPIRED or session.is_expired():
            if session.status != RESOLVE_EXPIRED:
                session.expire()
            self._forget_choices(session)
            raise BridgeError(ERROR_RESOLVE_EXPIRED, "Resolve session has expired", 410)
        if session.session_id != session_id:
            raise BridgeError(ERROR_SESSION_CHANGED, "Session has changed", 409)
        if session.status != RESOLVE_COMPLETED:
            raise BridgeError(ERROR_RESOLVE_FAILED, "Resolve is not complete", 409)
        return session

    def _forget_choices(self, session: ResolveSession) -> None:
        for choice_id in session.choice_map:
            if self._choice_index.get(choice_id) is session:
                self._choice_index.pop(choice_id, None)

    def _notify_queue(self, job: Job, status: str) -> None:
        if self._queue_callback is None:
            return
        try:
            self._queue_callback(job, status)
        except Exception:  # noqa: BLE001 - UI notification must not fail enqueue
            logger.exception("[extension] queue callback failed")

    @staticmethod
    def _fingerprint(session_id: str, choice_id: str, auto_start: bool) -> str:
        return json.dumps(
            {
                "session_id": session_id,
                "choice_id": choice_id,
                "auto_start": bool(auto_start),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _validate_url(url: str) -> str:
        value = str(url or "").strip()
        if not value or len(value) > MAX_URL_LENGTH:
            raise BridgeError(ERROR_INVALID_URL, "Invalid video URL", 400)
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise BridgeError(ERROR_INVALID_URL, "Only HTTP/HTTPS URLs are allowed", 400)
        return value

    @staticmethod
    def _validate_referer(referer: str | None) -> str | None:
        if not referer:
            return None
        value = str(referer).strip()
        if not value:
            return None
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
            raise BridgeError(ERROR_INVALID_URL, "Invalid referer", 400)
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise BridgeError(ERROR_INVALID_URL, "Invalid referer", 400)
        return value

    def _validate_download_path(self, value, *, create: bool = False) -> str:
        text = str(value or "").strip()
        if not text:
            raise BridgeError(ERROR_PATH_INVALID, "Download path is empty", 400)
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise BridgeError(ERROR_PATH_INVALID, "Download path must be absolute", 400)
        if create:
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BridgeError(ERROR_PATH_INVALID, str(exc), 400) from exc
        if not path.is_dir():
            raise BridgeError(ERROR_PATH_INVALID, "Download path is not a directory", 400)
        if create and not os.access(path, os.W_OK):
            raise BridgeError(ERROR_PATH_INVALID, "Download path is not writable", 400)
        return str(path)

    def _valid_download_path(self, value) -> str:
        return self._validate_download_path(value, create=False)

    def _config(self) -> dict:
        source = self._config_source
        if callable(source):
            return source() or {}
        if source is not None:
            return source
        return getattr(self._engine, "config", {}) or {}

    def _ffmpeg(self) -> bool:
        source = self._ffmpeg_source
        if source is None:
            source = getattr(self._engine, "ffmpeg_available", None)
        if source is None:
            return True
        try:
            return bool(source())
        except Exception:
            return False

    def _version(self) -> str:
        try:
            return str(self._get_app_version() or "")
        except Exception:
            return "unknown"
