from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import threading
import time
from types import SimpleNamespace
from http.client import HTTPConnection

import pytest
from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication, QLineEdit

import core.utils as utils
from core.ipc import protocol
from core.ipc.bridge import BridgeServer
from core.ipc.protocol import PROTOCOL_URL, parse_protocol_url
from core.utils import (
    CONFIG,
    DEFAULT_CONFIG,
    ensure_extension_token,
    extension_origin,
    is_valid_extension_id,
    regenerate_extension_token,
)
from gui.app.single_instance import SingleInstance
from gui.app.application_runtime import ApplicationRuntime
from gui.app.main_window import MainWindow


_APP = None


def _app():
    global _APP
    _APP = QApplication.instance() or _APP or QApplication([])
    return _APP


def test_extension_config_defaults_and_id_validation():
    assert DEFAULT_CONFIG["extension_enabled"] is False
    assert DEFAULT_CONFIG["extension_port"] == 47821
    assert DEFAULT_CONFIG["extension_token"] == ""
    assert DEFAULT_CONFIG["extension_id"] == ""
    assert DEFAULT_CONFIG["extension_close_to_tray"] is True

    good = "a" * 32
    assert is_valid_extension_id(good)
    assert extension_origin(good) == f"chrome-extension://{good}"
    assert is_valid_extension_id("A" * 32) is False
    assert is_valid_extension_id("q" * 32) is False
    assert is_valid_extension_id("a" * 31) is False
    assert is_valid_extension_id("") is False


def test_token_generation_persistence_and_permissions(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(utils, "get_config_path", lambda: config_path)
    config = DEFAULT_CONFIG.copy()

    token = ensure_extension_token(config)
    assert len(token) >= 32
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["extension_token"] == token
    assert ensure_extension_token(config) == token

    if os.name != "nt":
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600

    new_token = regenerate_extension_token(config)
    assert new_token != token
    assert json.loads(config_path.read_text(encoding="utf-8"))["extension_token"] == new_token


def test_windows_config_path_uses_user_profile(monkeypatch, tmp_path):
    from pathlib import PosixPath

    monkeypatch.setattr(utils.os, "name", "nt")
    monkeypatch.setattr(utils, "Path", PosixPath)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    path = utils.get_config_path()
    assert path == tmp_path / "VideoDownloadTool" / "config.json"
    assert path.parent.is_dir()


def test_load_config_keeps_extension_defaults(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(utils, "get_config_path", lambda: config_path)
    config = utils.load_config()
    assert config["extension_enabled"] is False
    assert config["extension_port"] == 47821
    assert config_path.is_file()


def test_protocol_url_validation():
    assert parse_protocol_url(PROTOCOL_URL) == "open"
    for invalid in (
        "",
        "videodownloadtool://open/",
        "videodownloadtool://other",
        "https://open",
        "videodownloadtool://open/path",
        "videodownloadtool://open?x=1",
        "videodownloadtool://open#x",
        "videodownloadtool://user:pass@open",
        "videodownloadtool://open:1234",
    ):
        assert parse_protocol_url(invalid) is None


def test_linux_desktop_entry_quoting(monkeypatch, tmp_path):
    monkeypatch.setattr(
        protocol,
        "_launch_argv",
        lambda: [
            "/tmp/Program Files/python",
            "/tmp/Project Dir/run.py",
            "--background",
            "--url",
        ],
    )
    content = protocol._desktop_contents()
    assert '"/tmp/Program Files/python"' in content
    assert '"/tmp/Project Dir/run.py"' in content
    assert "--background --url %u" in content
    assert "MimeType=x-scheme-handler/videodownloadtool;" in content
    assert protocol.MANAGED_MARKER in content


def test_linux_register_unregister(monkeypatch, tmp_path):
    desktop = tmp_path / "videodownloadtool.desktop"
    monkeypatch.setattr(protocol, "_desktop_path", lambda: desktop)
    monkeypatch.setattr(protocol.shutil, "which", lambda _name: "/usr/bin/xdg-mime")
    calls = []

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return Done()

    monkeypatch.setattr(protocol.subprocess, "run", fake_run)
    ok, error = protocol.register_protocol()
    assert ok, error
    assert desktop.read_text(encoding="utf-8").find("X-VDT-Managed=true") >= 0
    assert calls[0][0][1:3] == [
        "default",
        "videodownloadtool.desktop",
    ]

    monkeypatch.setattr(
        protocol,
        "is_protocol_registered",
        lambda: True,
    )
    ok, error = protocol.unregister_protocol()
    assert ok, error
    assert not desktop.exists()


def test_windows_command_is_quoted(monkeypatch):
    monkeypatch.setattr(
        protocol,
        "_launch_argv",
        lambda: [
            r"C:\Program Files\VDT\VideoDownloadTool.exe",
            "--background",
            "--url",
        ],
    )
    command = protocol._windows_command()
    assert "--background" in command
    assert "--url" in command
    assert command.endswith("%1")


def test_windows_registry_registration_mocked(monkeypatch):
    class FakeKey:
        def __init__(self, registry, path):
            self.registry = registry
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class FakeWinreg:
        HKEY_CURRENT_USER = object()
        REG_SZ = 1
        registry = {}

        @classmethod
        def CreateKey(cls, parent, path):
            base = parent.path if isinstance(parent, FakeKey) else ""
            full = f"{base}\\{path}".strip("\\") if path else base
            cls.registry.setdefault(full, {})
            return FakeKey(cls.registry, full)

        @classmethod
        def SetValueEx(cls, key, name, _reserved, _kind, value):
            key.registry[key.path][name] = value

        @classmethod
        def OpenKey(cls, _root, path):
            if path not in cls.registry:
                raise OSError("missing")
            return FakeKey(cls.registry, path)

        @classmethod
        def QueryValueEx(cls, key, name):
            try:
                return key.registry[key.path][name], 1
            except KeyError as exc:
                raise OSError("missing") from exc

        @classmethod
        def DeleteKey(cls, _root, path):
            cls.registry.pop(path, None)

    import sys

    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg)
    monkeypatch.setattr(protocol.os, "name", "nt")
    monkeypatch.setattr(
        protocol,
        "_launch_argv",
        lambda: [r"C:\Program Files\VDT\VideoDownloadTool.exe", "--background", "--url"],
    )
    ok, error = protocol.register_protocol()
    assert ok, error
    data = FakeWinreg.registry[protocol.WINDOWS_KEY]
    assert data["URL Protocol"] == ""
    assert data["VDTManaged"] == "1"
    command_key = protocol.WINDOWS_KEY + r"\shell\open\command"
    assert "--url %1" in FakeWinreg.registry[command_key][""]
    assert protocol.is_protocol_registered() is True

    ok, error = protocol.unregister_protocol()
    assert ok, error
    assert protocol.WINDOWS_KEY not in FakeWinreg.registry


def test_single_instance_handoff_and_stale_socket():
    _app()
    name = f"VDTTest-{os.getpid()}-{time.time_ns()}"
    first = SingleInstance(name)
    second = SingleInstance(name)
    messages = []
    first.messageReceived.connect(messages.append)
    try:
        assert first.acquire() is True
        assert second.acquire() is False
        # Let QLocalServer process the connection before sending.
        for _ in range(50):
            _app().processEvents()
            time.sleep(0.005)
        assert second.send({"action": "show"}) is True
        deadline = time.monotonic() + 2
        while not messages and time.monotonic() < deadline:
            _app().processEvents()
            time.sleep(0.01)
        assert messages == [{"action": "show"}]
        assert second.send({"action": "nope"}) is False
        assert second.send({"action": "show", "extra": 1}) is False
        assert second.send({"action": "background_open", "url": PROTOCOL_URL}) is True
    finally:
        first.stop()
        second.stop()

    third = SingleInstance(name)
    try:
        assert third.acquire() is True
    finally:
        third.stop()


def test_single_instance_rejects_oversize_message():
    assert SingleInstance._validate_message({"action": "show"})
    assert not SingleInstance._validate_message(
        {"action": "show", "url": "x" * 5000}
    )
    assert not SingleInstance._validate_message(
        {"action": "background_open", "url": "https://evil"}
    )


class FakeWindow(QObject):
    def __init__(self):
        super().__init__()
        self.left = type("Left", (), {"path_input": QLineEdit()})()
        self.runtime = None
        self.tray = None
        self.bridge = None
        self.extension_service = None
        self.shown = 0

    def show_from_tray(self):
        self.shown += 1

    def on_external_job(self, _job, _status):
        return None

    def toggle_pause_engine(self):
        return None

    def toggle_resume_engine(self):
        return None

    def request_quit(self):
        return None


class FakeEngine:
    def __init__(self):
        self.client = object()
        self.config = {}
        self.state = "idle"
        self.is_idle = True
        self.is_paused = False
        self.is_shutting_down = False

    def ffmpeg_available(self):
        return True


class FakeBridge:
    instances = []

    def __init__(self, service, **kwargs):
        self.service = service
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        FakeBridge.instances.append(self)

    def start(self):
        self.started = True
        return 47821

    def stop_accepting(self):
        self.stop_accepting_called = True

    def stop(self):
        self.stopped = True
        self.stop_thread = threading.get_ident()


class FakeService:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.shutdown_called = False

    async def shutdown(self):
        self.shutdown_called = True

    async def cancel_all(self):
        pass


class FakeTray:
    def __init__(self, window, engine, parent=None):
        self.window = window
        self.engine = engine
        self.stopped = False

    @staticmethod
    def available():
        return True

    def show(self):
        pass

    def stop(self):
        self.stopped = True

    def retranslate(self):
        pass


def test_application_runtime_wires_bridge_with_executor(monkeypatch):
    from gui.app import application_runtime as module

    _app()
    monkeypatch.setattr(module, "BridgeServer", FakeBridge)
    monkeypatch.setattr(module, "ExtensionService", FakeService)
    monkeypatch.setattr(module, "TrayController", FakeTray)
    old = dict(CONFIG)
    try:
        CONFIG.update(
            {
                "extension_enabled": True,
                "extension_id": "a" * 32,
                "extension_token": "token",
                "extension_port": 47821,
                "extension_close_to_tray": True,
            }
        )
        window = FakeWindow()
        engine = FakeEngine()
        executor = object()
        loop = object()
        runtime = ApplicationRuntime(window, engine, loop=loop, executor=executor)
        FakeBridge.instances.clear()
        runtime.start()
        assert runtime.status == "listening"
        assert runtime.bridge.started
        assert runtime.bridge.kwargs["allowed_origins"] == {
            "chrome-extension://" + "a" * 32
        }
        assert runtime.bridge.kwargs["loop"] is loop
        assert runtime.bridge.kwargs["allow_no_origin"] is False
        assert runtime.service.kwargs["executor"] is executor
        assert window.bridge is runtime.bridge
        assert window.extension_service is runtime.service
        assert runtime.tray is not None
        assert runtime.close_to_tray_enabled is True
    finally:
        CONFIG.clear()
        CONFIG.update(old)


def test_application_runtime_bridge_disabled_and_port_conflict(monkeypatch):
    from gui.app import application_runtime as module
    from core.ipc.models import BridgeError

    _app()
    monkeypatch.setattr(module, "ExtensionService", FakeService)
    monkeypatch.setattr(module, "TrayController", FakeTray)
    old = dict(CONFIG)
    try:
        CONFIG.update(
            {
                "extension_enabled": False,
                "extension_id": "a" * 32,
                "extension_token": "token",
                "extension_close_to_tray": True,
            }
        )
        window = FakeWindow()
        runtime = ApplicationRuntime(window, FakeEngine(), loop=object(), executor=object())
        runtime.start()
        assert runtime.status == "disabled"
        assert runtime.bridge is None

        class PortBusyBridge(FakeBridge):
            def __init__(self, service, **kwargs):
                raise BridgeError("port_in_use", "Busy", 409)

        monkeypatch.setattr(module, "BridgeServer", PortBusyBridge)
        CONFIG["extension_enabled"] = True
        runtime = ApplicationRuntime(FakeWindow(), FakeEngine(), loop=object(), executor=object())
        runtime.start()
        assert runtime.status == "port_in_use"
        assert runtime.bridge is None
    finally:
        CONFIG.clear()
        CONFIG.update(old)


def test_runtime_restart_uses_new_config_and_stops_old(monkeypatch):
    from gui.app import application_runtime as module

    _app()
    monkeypatch.setattr(module, "BridgeServer", FakeBridge)
    monkeypatch.setattr(module, "ExtensionService", FakeService)
    monkeypatch.setattr(module, "TrayController", FakeTray)
    old = dict(CONFIG)
    try:
        CONFIG.update(
            {
                "extension_enabled": True,
                "extension_id": "a" * 32,
                "extension_token": "old-token",
                "extension_port": 47821,
                "extension_close_to_tray": True,
            }
        )
        FakeBridge.instances.clear()
        runtime = ApplicationRuntime(FakeWindow(), FakeEngine(), loop=object(), executor=object())
        runtime.start()
        first = runtime.bridge
        assert first is FakeBridge.instances[0]

        async def restart_with_new_config():
            CONFIG.update(
                {
                    "extension_id": "b" * 32,
                    "extension_token": "new-token",
                    "extension_port": 48000,
                }
            )
            await runtime.restart_extension()
            assert first.stop_accepting_called is True
            assert first.stopped is True
            assert len(FakeBridge.instances) == 2
            second = FakeBridge.instances[1]
            assert second.kwargs["token"] == "new-token"
            assert second.kwargs["allowed_origins"] == {
                "chrome-extension://" + "b" * 32
            }
            assert second.kwargs["port"] == 48000
            assert runtime.status == "listening"

            CONFIG["extension_enabled"] = False
            await runtime.restart_extension()
            assert second.stop_accepting_called is True
            assert second.stopped is True
            assert runtime.bridge is None
            assert runtime.status == "disabled"

        asyncio.run(restart_with_new_config())
    finally:
        CONFIG.clear()
        CONFIG.update(old)


def test_settings_dialog_has_no_extension_section():
    _app()
    from gui.dialogs.setting_dialog import SettingDialog

    dialog = SettingDialog(None, network=None)
    try:
        assert not hasattr(dialog, "extension_cb")
        assert not hasattr(dialog, "extension_id_input")
        assert not hasattr(dialog, "protocol_status_label")
    finally:
        dialog.close()


def test_application_runtime_fails_closed_and_shutdown_thread(monkeypatch):
    from gui.app import application_runtime as module

    _app()
    monkeypatch.setattr(module, "BridgeServer", FakeBridge)
    monkeypatch.setattr(module, "ExtensionService", FakeService)
    monkeypatch.setattr(module, "TrayController", FakeTray)
    old = dict(CONFIG)
    try:
        CONFIG.update(
            {
                "extension_enabled": True,
                "extension_id": "",
                "extension_token": "token",
                "extension_close_to_tray": True,
            }
        )
        window = FakeWindow()
        runtime = ApplicationRuntime(window, FakeEngine(), loop=object(), executor=object())
        runtime.start()
        assert runtime.status == "origin_not_configured"
        assert runtime.bridge is None

        CONFIG["extension_id"] = "a" * 32
        runtime._start_extension()
        assert runtime.bridge is not None

        thread_before = threading.get_ident()
        asyncio.run(runtime.shutdown_extension())
        assert runtime.bridge is None
        assert runtime.service is None
        assert runtime.status == "disabled"
        assert getattr(FakeBridge.instances[-1], "stop_thread", thread_before) != thread_before
    finally:
        CONFIG.clear()
        CONFIG.update(old)


def test_tray_menu_state_and_delegation():
    _app()
    from core.engine import STATE_PAUSED, STATE_RUNNING
    from gui.app.tray import TrayController

    class Window:
        def __init__(self):
            self.calls = []

        def show_from_tray(self):
            self.calls.append("show")

        def toggle_pause_engine(self):
            self.calls.append("pause")

        def toggle_resume_engine(self):
            self.calls.append("resume")

        def request_quit(self):
            self.calls.append("quit")

    class Engine:
        def __init__(self):
            self.state = STATE_RUNNING

    window = Window()
    engine = Engine()
    tray = TrayController(window, engine)
    try:
        assert tray.act_pause.isEnabled() is True
        assert tray.act_resume.isEnabled() is False
        engine.state = STATE_PAUSED
        tray.refresh()
        assert tray.act_pause.isEnabled() is False
        assert tray.act_resume.isEnabled() is True
        tray.act_show.trigger()
        engine.state = STATE_RUNNING
        tray.refresh()
        tray.act_pause.trigger()
        engine.state = STATE_PAUSED
        tray.refresh()
        tray.act_resume.trigger()
        tray.act_quit.trigger()
        assert window.calls == ["show", "pause", "resume", "quit"]
        tray.retranslate()
    finally:
        tray.stop()


def test_close_to_tray_condition_uses_runtime():
    fake = type("FakeWindow", (), {})()
    fake.runtime = type("R", (), {"close_to_tray_enabled": True})()
    assert MainWindow._close_to_tray_enabled(fake) is True
    fake.runtime = None
    assert MainWindow._close_to_tray_enabled(fake) is False


def test_extension_status_ui_says_listening_not_connected():
    from core.i18n import tr
    from gui.dialogs.extension_dialog import ExtensionDialog

    fake = type("Dialog", (), {})()
    fake.runtime = type("Runtime", (), {"status": "listening"})()
    fake.status_text = ExtensionDialog.status_text
    assert ExtensionDialog._status_text(fake) == tr("extension_status_listening")
    fake.runtime.status = "disabled"
    assert ExtensionDialog._status_text(fake) == tr("extension_status_disabled")
    fake.runtime.status = "origin_not_configured"
    assert ExtensionDialog._status_text(fake) == tr("extension_status_origin_missing")
    fake.runtime.status = "port_in_use"
    assert ExtensionDialog._status_text(fake) == tr("extension_status_port_in_use")


def test_extension_dialog_apply_validates_and_saves(monkeypatch):
    _app()
    from gui.dialogs import extension_dialog as module
    from PyQt6.QtWidgets import QDialog

    old = dict(CONFIG)
    saved = {}
    errors = []

    class FakeMessageBox:
        @staticmethod
        def critical(*args, **kwargs):
            errors.append((args, kwargs))

    monkeypatch.setattr(module, "save_config", lambda config: saved.update(config) or True)
    monkeypatch.setattr(module, "QMessageBox", FakeMessageBox)
    try:
        CONFIG.update(
            {
                "extension_enabled": True,
                "extension_id": "a" * 32,
                "extension_port": 47821,
                "extension_token": "old-token",
                "extension_close_to_tray": True,
            }
        )
        dialog = module.ExtensionDialog(None, runtime=None)
        dialog.extension_id_input.setText("b" * 32)
        dialog.port_input.setText("47999")
        dialog._on_apply()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert saved["extension_id"] == "b" * 32
        assert saved["extension_port"] == 47999
        assert saved["extension_enabled"] is True
        assert saved["extension_token"] == "old-token"
        dialog.close()

        saved.clear()
        invalid_id = module.ExtensionDialog(None, runtime=None)
        invalid_id.extension_id_input.setText("not-a-valid-id")
        invalid_id.port_input.setText("47999")
        invalid_id._on_apply()
        assert invalid_id.result() != QDialog.DialogCode.Accepted
        assert saved == {}
        assert errors
        invalid_id.close()

        errors.clear()
        invalid_port = module.ExtensionDialog(None, runtime=None)
        invalid_port.extension_id_input.setText("a" * 32)
        invalid_port.port_input.setText("70000")
        invalid_port._on_apply()
        assert invalid_port.result() != QDialog.DialogCode.Accepted
        assert saved == {}
        assert errors
        invalid_port.close()
    finally:
        CONFIG.clear()
        CONFIG.update(old)


def test_extension_dialog_regeneration_stops_and_restarts(monkeypatch):
    _app()
    from gui.dialogs import extension_dialog as module

    class Runtime:
        status = "listening"
        statusChanged = type(
            "Signal", (), {"connect": lambda self, _slot: None}
        )()

        def __init__(self):
            self.stopped = False
            self.restarted = False

        def stop_accepting(self):
            self.stopped = True

        async def restart_extension(self):
            self.restarted = True

    monkeypatch.setattr(
        module,
        "regenerate_extension_token",
        lambda _config: "new-token",
    )
    runtime = Runtime()

    async def run():
        dialog = module.ExtensionDialog(None, runtime=runtime)
        dialog._regenerate_token()
        await asyncio.sleep(0)
        assert dialog._token == "new-token"
        assert runtime.stopped is True
        assert runtime.restarted is True
        dialog.close()

    asyncio.run(run())


def test_background_no_tray_releases_restore_prompt(monkeypatch):
    from gui.app import main_window as module

    calls = []

    class Timer:
        @staticmethod
        def singleShot(_ms, callback):
            callback()

    class FakeWindow:
        def __init__(self):
            self.runtime = None
            self.tray = None

        def isMinimized(self):
            return False

        def showNormal(self):
            pass

        def show(self):
            pass

        def raise_(self):
            pass

        def activateWindow(self):
            pass

        def _start_restore(self):
            calls.append("restore")

    monkeypatch.setattr(module, "QTimer", Timer)
    window = FakeWindow()
    module.MainWindow.mark_background_launch(window)
    module.MainWindow.show_from_tray(window)
    assert window._restore_prompted is True
    assert window._restore_pending is False
    assert calls == ["restore"]

    # A duplicate initial timer must not prompt again.
    module.MainWindow.show_from_tray(window)
    assert calls == ["restore"]


def test_bridge_shutdown_with_blocked_handler_reports_leftovers(loop_runner):
    class BlockingService:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()

        async def get_settings(self):
            self.started.set()
            while not self.release.is_set():
                await asyncio.sleep(0.02)
            return {"download_path": "/tmp", "version": "test", "api_version": 1}

    service = BlockingService()
    bridge = BridgeServer(
        service,
        token="token",
        allowed_origins={"chrome-extension://abcdefghijklmnop"},
        loop=loop_runner.loop,
        port=0,
        action_timeout=5.0,
    )
    bridge.start()
    result = {}

    def worker():
        try:
            conn = HTTPConnection("127.0.0.1", bridge.port, timeout=10)
            conn.request(
                "GET",
                "/api/v1/settings",
                headers={
                    "Origin": "chrome-extension://abcdefghijklmnop",
                    "X-VDT-Token": "token",
                },
            )
            response = conn.getresponse()
            result["status"] = response.status
            response.read()
            conn.close()
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    request_thread = threading.Thread(target=worker, daemon=True)
    try:
        request_thread.start()
        assert service.started.wait(2)

        loop_alive = threading.Event()

        async def tick():
            await asyncio.sleep(0.1)
            loop_alive.set()

        loop_runner.loop.call_soon_threadsafe(
            lambda: loop_runner.loop.create_task(tick())
        )

        started = time.monotonic()
        bridge.stop()
        elapsed = time.monotonic() - started

        assert elapsed < 5.0
        assert loop_alive.wait(1) is True
        assert bridge.shutdown_leftovers
        assert all(item.is_alive() for item in bridge.shutdown_leftovers)
        assert bridge.shutdown_server_alive is False
        leftovers = bridge.shutdown_leftovers
    finally:
        service.release.set()
        request_thread.join(timeout=3)
    for leftover in leftovers:
        leftover.join(timeout=2)
        assert leftover.is_alive() is False
    assert request_thread.is_alive() is False
    assert result.get("status") == 200


def test_background_restore_is_deferred():
    fake = type("FakeWindow", (), {})()
    fake._background_start = True
    fake._restore_prompted = False
    fake._restore_pending = False
    fake._restore_attempted = False
    fake.engine = type("E", (), {})()
    MainWindow._start_restore(fake)
    assert fake._restore_pending is True


def test_restore_is_only_attempted_once():
    calls = []

    class Database:
        def get_restorable_jobs(self):
            calls.append("check")
            return False

    fake = type("FakeWindow", (), {})()
    fake._background_start = False
    fake._restore_prompted = False
    fake._restore_pending = False
    fake._restore_attempted = False
    fake.engine = type("E", (), {"db": Database()})()
    MainWindow._start_restore(fake)
    MainWindow._start_restore(fake)
    assert calls == ["check"]


def test_queue_buttons_disable_start_while_paused_or_running():
    class Button:
        def __init__(self):
            self.enabled = None

        def setEnabled(self, value):
            self.enabled = value

    class Right:
        def __init__(self):
            self.btn_start = Button()
            self.btn_resume = Button()
            self.btn_pause = Button()
            self.paused_status = False
            self.items = True

        def has_items(self):
            return self.items

        def has_status(self, status):
            return status == "Paused" and self.paused_status

    class Engine:
        def __init__(self, *, running=False, paused=False):
            self.running = running
            self.is_paused = paused
            self.is_idle = not running and not paused

    def update(engine, paused_status=False, items=True):
        right = Right()
        right.items = items
        right.paused_status = paused_status
        MainWindow._update_buttons(SimpleNamespace(right=right, engine=engine))
        return right

    idle = update(Engine())
    assert idle.btn_start.enabled is True
    assert idle.btn_resume.enabled is False
    assert idle.btn_pause.enabled is False

    assert update(Engine(), items=False).btn_start.enabled is False

    running = update(Engine(running=True))
    assert running.btn_start.enabled is False
    assert running.btn_resume.enabled is False
    assert running.btn_pause.enabled is True

    paused = update(Engine(paused=True), paused_status=True)
    assert paused.btn_start.enabled is False
    assert paused.btn_resume.enabled is True
    assert paused.btn_pause.enabled is False
