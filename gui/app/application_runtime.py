"""Application-level lifecycle for the extension bridge, tray and instance."""

from __future__ import annotations

import asyncio
import logging
import threading

from PyQt6.QtCore import QObject, pyqtSignal

from core.ipc.bridge import BridgeServer
from core.ipc.extension_service import ExtensionService
from core.ipc.models import BridgeError
from core.updater.version import read_current_version
from core.utils import (
    CONFIG,
    ensure_extension_token,
    extension_origin,
    is_valid_extension_id,
)
from gui.app.tray import TrayController

logger = logging.getLogger(__name__)


class ApplicationRuntime(QObject):
    """Owns optional long-lived components and exposes lifecycle hooks."""

    statusChanged = pyqtSignal(str)

    def __init__(self, window, engine, loop, executor, single_instance=None):
        super().__init__(window)
        self.window = window
        self.engine = engine
        self.loop = loop
        self.executor = executor
        self.single_instance = single_instance
        self.service = None
        self.bridge = None
        self.tray = None
        self.status = "disabled"
        self.shutdown_leftovers = ()
        self.shutdown_server_alive = False
        self._stopped = False
        self._extension_lock = asyncio.Lock()

    @property
    def tray_available(self) -> bool:
        return TrayController.available()

    @property
    def close_to_tray_enabled(self) -> bool:
        return bool(
            CONFIG.get("extension_enabled")
            and CONFIG.get("extension_close_to_tray", True)
            and self.tray is not None
            and self.tray_available
        )

    def start(self) -> None:
        self.window.runtime = self
        self._start_extension()
        self._start_tray()
        if self.single_instance is not None:
            self.single_instance.messageReceived.connect(self.handle_instance_message)
        start_credentials = getattr(self.engine, "start_credential_maintenance", None)
        schedule = getattr(self.loop, "call_soon", None)
        if callable(start_credentials) and callable(schedule):
            schedule(start_credentials)

    def handle_instance_message(self, payload: dict) -> None:
        action = payload.get("action")
        if action == "show":
            self.window.show_from_tray()
        elif action == "background_open":
            # The process is already running; background launch must not force
            # a foreground window. /api/v1/open is the explicit focus request.
            return

    def update_status(self, status: str) -> None:
        self.status = status
        self.statusChanged.emit(status)

    # ------------------------------------------------------------------
    # EXTENSION
    # ------------------------------------------------------------------

    def _start_extension(self) -> None:
        if not bool(CONFIG.get("extension_enabled", False)):
            self.update_status("disabled")
            return
        extension_id = str(CONFIG.get("extension_id") or "").strip()
        if not is_valid_extension_id(extension_id):
            self.update_status("origin_not_configured")
            logger.warning("[extension] bridge disabled: Chrome Extension ID is not configured")
            return

        token = ensure_extension_token(CONFIG)
        if not token:
            self.update_status("token_missing")
            return

        self.service = ExtensionService(
            engine=self.engine,
            client=self.engine.client,
            config=self.engine.config,
            ffmpeg_available=self.engine.ffmpeg_available,
            get_download_path=lambda: self.window.left.path_input.text().strip(),
            update_download_path=self._update_download_path,
            get_app_version=read_current_version,
            queue_callback=self.window.on_external_job,
            executor=self.executor,
            credential_store=getattr(self.engine, "credentials", None),
        )
        self.window.extension_service = self.service
        set_references = getattr(
            self.engine, "set_credential_references_provider", None
        )
        if callable(set_references):
            set_references(self.service.active_credential_paths)

        try:
            self.bridge = BridgeServer(
                self.service,
                token=token,
                allowed_origins={extension_origin(extension_id)},
                app_version=read_current_version(),
                open_callback=self.window.show_from_tray,
                host="127.0.0.1",
                port=int(CONFIG.get("extension_port", 47821)),
                loop=self.loop,
                allow_no_origin=False,
            )
            self.bridge.start()
            self.window.bridge = self.bridge
            self.update_status("listening")
        except BridgeError as exc:
            self.bridge = None
            self.window.bridge = None
            self.update_status(exc.code)
            logger.warning("[extension] bridge could not start: %s", exc.code)
        except Exception:
            self.bridge = None
            self.window.bridge = None
            self.update_status("internal_error")
            logger.exception("[extension] bridge startup failed")

    def _update_download_path(self, path: str) -> bool:
        self.window.left.set_path(path)
        asyncio.ensure_future(self.engine.sync_paths(path))
        return True

    def stop_accepting(self) -> None:
        bridge = self.bridge
        if bridge is not None:
            try:
                bridge.stop_accepting()
            except Exception:
                logger.exception("[extension] stopping bridge acceptance failed")

    async def cancel_resolves(self) -> None:
        service = self.service
        if service is not None:
            await service.cancel_all()

    async def shutdown_extension(self) -> None:
        async with self._extension_lock:
            await self._shutdown_extension_locked()

    async def _shutdown_extension_locked(self) -> None:
        self.stop_accepting()
        bridge, service = self.bridge, self.service
        self.bridge = None
        self.service = None
        self.window.bridge = None
        self.window.extension_service = None

        if bridge is not None:
            # stop() joins HTTP handler threads. Never do that on the qasync
            # loop: handlers may be waiting for coroutines on that same loop.
            await self._stop_bridge_off_loop(bridge)
        if service is not None:
            await service.shutdown()
        clear_references = getattr(
            self.engine, "set_credential_references_provider", None
        )
        if callable(clear_references):
            clear_references(None)
        self.update_status("disabled")

    async def _stop_bridge_off_loop(self, bridge: BridgeServer) -> None:
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def deliver(exc=None):
            if future.done():
                return
            if exc is not None:
                future.set_exception(exc)
            else:
                future.set_result(None)

        def run():
            try:
                bridge.stop()
            except BaseException as exc:  # noqa: BLE001
                loop.call_soon_threadsafe(deliver, exc)
            else:
                loop.call_soon_threadsafe(deliver)

        thread = threading.Thread(
            target=run,
            name="vdt-bridge-shutdown",
            daemon=True,
        )
        thread.start()
        try:
            await asyncio.wait_for(future, timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning("[extension] bridge shutdown timed out")
        finally:
            thread.join(timeout=2.0)
        self.shutdown_leftovers = tuple(
            getattr(bridge, "shutdown_leftovers", ())
        )
        self.shutdown_server_alive = bool(
            getattr(bridge, "shutdown_server_alive", False)
        )
        if self.shutdown_leftovers or self.shutdown_server_alive:
            logger.warning(
                "[extension] bridge shutdown incomplete: %d handler thread(s), server_alive=%s",
                len(self.shutdown_leftovers),
                self.shutdown_server_alive,
            )

    async def restart_extension(self) -> None:
        async with self._extension_lock:
            self.stop_accepting()
            await self._shutdown_extension_locked()
            self._start_extension()

    # ------------------------------------------------------------------
    # TRAY / INSTANCE
    # ------------------------------------------------------------------

    def _start_tray(self) -> None:
        if not self.tray_available:
            self.tray = None
            self.window.tray = None
            return
        try:
            self.tray = TrayController(self.window, self.engine, self)
            self.window.tray = self.tray
            self.tray.show()
        except Exception:
            self.tray = None
            self.window.tray = None
            logger.exception("[tray] could not create the tray icon")

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.stop_accepting()
        stop_credentials = getattr(self.engine, "stop_credential_maintenance", None)
        if callable(stop_credentials):
            stop_credentials()
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                logger.exception("[tray] cleanup failed")
            self.tray = None
            self.window.tray = None
        if self.single_instance is not None:
            try:
                self.single_instance.stop()
            except Exception:
                logger.exception("[single-instance] cleanup failed")
            self.single_instance = None
