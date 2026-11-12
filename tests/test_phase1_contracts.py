from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PyQt6.QtCore import QObject, QSettings
from PyQt6.QtWidgets import QApplication

from core.download.format_selector import AUDIO, VIDEO, FormatChoice, VideoFormat, VideoInfo
import core.download.ytdlp as ytdlp_module
from core.download.ytdlp import DownloadResult, YtdlpClient
from core.engine import (
    ADD_ENGINE_STOPPING,
    ADD_SESSION_CHANGED,
    ADD_SHUTTING_DOWN,
    Engine,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPING,
)
from core.ipc.models import (
    ERROR_RESOLVE_EXPIRED,
    RESOLVE_COMPLETED,
    RESOLVE_EXPIRED,
    BridgeError,
    ChoiceView,
    EnqueueResult,
    OperationStore,
    ResolveSession,
    ResolveStore,
    validate_operation_id,
)
from core.storage.job_manager import Job, JobManager, STATUS_PAUSED
from core.utils import CONFIG


_APP = None


def _app():
    global _APP
    _APP = QApplication.instance() or _APP or QApplication([])
    return _APP


class FakeDB:
    def __init__(self):
        self.rows = {}
        self.deleted = []

    def get(self, url, format_key):
        return self.rows.get((url, format_key))

    def add(self, job):
        job.id = len(self.rows) + 1
        self.rows[(job.url, job.format_key)] = job
        return job

    def update_status(self, job_id, status):
        pass

    def update_save_path(self, job_id, path):
        pass

    async def aupdate_status(self, job_id, status):
        pass

    async def aupdate_output(self, job_id, output_file):
        pass

    async def aupdate_error(self, job_id, error):
        pass

    def all_jobs(self):
        return list(self.rows.values())

    def delete_bulk(self, ids):
        for key, job in list(self.rows.items()):
            if job.id in ids:
                self.deleted.append(job.id)
                self.rows.pop(key, None)


def _engine() -> Engine:
    _app()
    engine = Engine.__new__(Engine)
    QObject.__init__(engine)
    engine.config = {}
    engine.max_workers = 1
    engine.session_id = "session"
    engine.queue = asyncio.Queue()
    engine.running = False
    engine._state = STATE_IDLE
    engine._shutting_down = False
    engine._shutdown_guard = threading.RLock()
    engine._lifecycle_lock = asyncio.Lock()
    engine._session_lock = threading.RLock()
    engine._session_generation = 0
    engine.workers = []
    engine.active_jobs = {}
    engine.deleted_keys = set()
    engine._run_task = None
    engine.processing_jobs = set()
    engine.db = FakeDB()
    return engine


def _job(url="https://example.test/v", format_id="v") -> Job:
    return Job(
        url=url,
        title="title",
        save_path=Path("."),
        selected_format={"format_id": format_id, "output_ext": "mp4"},
    )


def test_engine_lifecycle_states_and_pause_is_not_stop():
    _app()

    async def scenario():
        engine = _engine()
        release = asyncio.Event()

        async def worker(_wid):
            await release.wait()

        engine.worker = worker

        assert engine.state == STATE_IDLE
        assert await engine.pause() is False
        assert await engine.resume() is False
        assert await engine.start() is True
        assert engine.state == STATE_RUNNING
        assert await engine.start() is False  # already running

        pause_task = asyncio.create_task(engine.pause())
        await asyncio.sleep(0)
        release.set()
        assert await pause_task is True
        assert engine.state == STATE_PAUSED
        assert engine.running is False

        # start() must not clear a user pause; only resume() may.
        assert await engine.start() is False
        assert engine.state == STATE_PAUSED
        assert await engine.stop() is True
        assert engine.state == STATE_IDLE

    asyncio.run(scenario())


def test_resume_is_explicit_and_stop_from_pause_goes_idle():
    _app()

    async def scenario():
        engine = _engine()
        release = asyncio.Event()

        async def worker(_wid):
            await release.wait()

        engine.worker = worker
        await engine.start()
        pause_task = asyncio.create_task(engine.pause())
        await asyncio.sleep(0)
        release.set()
        await pause_task
        assert engine.state == STATE_PAUSED

        release.clear()
        assert await engine.resume() is True
        assert engine.state == STATE_RUNNING
        assert engine.running is True

        stop_task = asyncio.create_task(engine.stop())
        await asyncio.sleep(0)
        release.set()
        assert await stop_task is True
        assert engine.state == STATE_IDLE
        assert not engine.is_paused

    asyncio.run(scenario())


def test_pause_requeues_active_job_as_paused():
    _app()

    async def scenario():
        engine = _engine()
        release = asyncio.Event()
        job = _job()

        async def worker(_wid):
            await release.wait()

        engine.worker = worker
        engine.active_jobs[job.key] = job
        await engine.start()

        pause_task = asyncio.create_task(engine.pause())
        await asyncio.sleep(0)
        release.set()
        await pause_task

        assert job.status == STATUS_PAUSED
        queued = engine.queue.get_nowait()
        assert queued is job
        assert engine.state == STATE_PAUSED

    asyncio.run(scenario())


def test_enqueue_at_worker_exit_is_picked_up_after_restart():
    _app()

    async def scenario():
        engine = _engine()
        at_exit = asyncio.Event()
        proceed = asyncio.Event()
        processed = []
        calls = 0

        async def worker(_wid):
            nonlocal calls
            calls += 1
            if calls == 1:
                at_exit.set()
                await proceed.wait()
                return
            try:
                item = engine.queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            processed.append(item.key)

        engine.worker = worker
        await engine.start()
        await asyncio.wait_for(at_exit.wait(), 1)

        job = _job("https://example.test/race", "race")
        assert await engine.add_job(job, auto_start=True) == "queued"
        assert engine.state == STATE_RUNNING

        proceed.set()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if processed and engine.state == STATE_IDLE:
                break

        assert processed == [job.key]
        assert engine.state == STATE_IDLE

    asyncio.run(scenario())


def test_media_scan_rejects_ad_creative_candidates():
    html = """
    <video src="https://ht-cdn2.adtng.com/a7/creatives/1/49/827210/1201555/1201555_video_low.mp4"></video>
    <script>var stream = "https://cdn.example.test/real/master.m3u8";</script>
    """
    candidates = YtdlpClient._media_candidates(
        html,
        "https://www.fpo.xxx/video/810679/example/",
    )
    assert all("adtng.com" not in url for url in candidates)
    assert any("cdn.example.test" in url for url in candidates)

    client = YtdlpClient({})
    client._formats_from_url = lambda _url, _referer=None: [
        VideoFormat(format_id="v", type=VIDEO, ext="mp4", height=720)
    ]
    resolved = client._resolve_manifest(
        [
            (
                "https://ht-cdn2.adtng.com/a7/creatives/1/49/827210/1201555/1201555_video_low.mp4",
                "https://www.fpo.xxx/video/810679/example/",
            ),
            (
                "https://cdn.example.test/real/master.m3u8",
                "https://www.fpo.xxx/video/810679/example/",
            ),
        ]
    )
    assert resolved is not None
    assert resolved[0] == "https://cdn.example.test/real/master.m3u8"


def test_wrapper_media_url_can_use_segmented_ranges():
    client = YtdlpClient({"download_connections": 8})
    fmt = {
        "type": "video",
        "format_id": "v",
        "output_ext": "mp4",
        "source_url": "https://example.test/remote_control.php?file=clip.mp4",
    }
    assert client._can_segment(
        fmt,
        "https://example.test/remote_control.php?file=clip.mp4",
        "mp4",
        8,
    ) is True


def test_download_forces_known_final_extension_for_php_media_url(
    tmp_path, monkeypatch
):
    captured = []

    class FakeYDL:
        def __init__(self, params):
            self.params = params

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, urls):
            captured.append((urls, self.params))
            return 0

    monkeypatch.setattr(ytdlp_module.yt_dlp, "YoutubeDL", FakeYDL)
    client = YtdlpClient({})
    client._move_output_out = lambda _job, _temp, _ext: DownloadResult(
        True, str(tmp_path / "out.mp4")
    )
    job = Job(
        url="https://example.test/remote_control.php?file=video.mp4&token=x",
        title="video",
        save_path=tmp_path,
        id=1,
        selected_format={
            "format_id": "best",
            "type": "video",
            "output_ext": "mp4",
        },
    )

    result = client._download(job)
    assert result.ok is True
    assert captured[0][1]["final_ext"] == "mp4"


def test_move_output_normalizes_wrapper_extension(tmp_path):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    produced = temp_dir / "video.php"
    produced.write_bytes(b"video")
    job = Job(
        url="https://example.test/remote_control.php?file=video.mp4",
        title="video",
        save_path=tmp_path,
    )

    result = YtdlpClient._move_output_out(job, temp_dir, "mp4")
    assert result.ok is True
    assert result.output_file == str(tmp_path / "video.mp4")
    assert (tmp_path / "video.mp4").read_bytes() == b"video"
    assert not temp_dir.exists()


def test_late_job_uses_idle_worker_without_waiting_for_active_job(tmp_path):
    _app()

    async def scenario():
        engine = _engine()
        engine.max_workers = 2
        engine.db = FakeDB()
        engine.credentials = type(
            "FakeCredentials",
            (),
            {"delete": lambda self, path: None},
        )()
        engine._revoked_job_keys = set()

        first_started = threading.Event()
        release = threading.Event()
        started = []

        def fake_download(job):
            started.append(job.key)
            if len(started) == 1:
                first_started.set()
            release.wait(2)
            return DownloadResult(
                True,
                output_file=str(tmp_path / f"{job.format_key}.mp4"),
            )

        engine._download_sync = fake_download
        first = _job("https://example.test/late", "v")
        second = _job("https://example.test/late", "a")
        first.save_path = tmp_path
        second.save_path = tmp_path

        assert await engine.add_job(first, auto_start=True) == "queued"
        await asyncio.wait_for(
            asyncio.to_thread(first_started.wait, 1),
            timeout=2,
        )
        assert len(started) == 1

        assert await engine.add_job(second, auto_start=True) == "queued"
        for _ in range(100):
            if len(started) >= 2:
                break
            await asyncio.sleep(0.01)
        assert len(started) == 2

        release.set()
        for _ in range(100):
            if engine.is_idle:
                break
            await asyncio.sleep(0.01)
        assert engine.is_idle

    asyncio.run(scenario())


def test_add_job_rejects_changed_session_stopping_and_shutdown():
    _app()

    async def scenario():
        engine = _engine()
        job = _job("https://example.test/guard", "v")

        assert await engine.add_job(
            job, expected_session_id="other"
        ) == ADD_SESSION_CHANGED

        engine._state = STATE_STOPPING
        assert await engine.add_job(job, expected_session_id="session") == ADD_ENGINE_STOPPING
        assert engine.queue.empty()

        engine._state = STATE_IDLE
        engine.begin_shutdown()
        assert await engine.add_job(job, expected_session_id="session") == ADD_SHUTTING_DOWN
        assert engine.is_shutting_down
        assert engine.queue.empty()

    asyncio.run(scenario())


def test_session_switch_waits_for_an_in_flight_add_job(loop_runner):
    _app()

    class BlockingDB(FakeDB):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def get(self, url, format_key):
            self.entered.set()
            assert self.release.wait(2), "test did not release the DB"
            return super().get(url, format_key)

    class FakeSessions:
        def get(self, session_id):
            return object()

        def set_current(self, session_id):
            return None

    engine = _engine()
    engine.db = BlockingDB()
    engine.session_store = FakeSessions()

    def switch(session_id):
        engine.session_id = session_id
        engine.queue = asyncio.Queue()

    engine._open_session_db = switch
    job = _job("https://example.test/session-race", "v")

    future = loop_runner.spawn(
        engine.add_job(job, expected_session_id="session")
    )
    assert engine.db.entered.wait(1), "add_job did not enter the DB critical section"

    switched = threading.Event()

    def do_switch():
        engine.open_session("other")
        switched.set()

    thread = threading.Thread(target=do_switch)
    thread.start()

    # open_session must block on the same session lock while add_job writes.
    assert not switched.wait(0.2)
    engine.db.release.set()

    assert future.result(timeout=2) == "queued"
    thread.join(timeout=2)
    assert switched.is_set()
    assert engine.session_id == "other"


def test_shutdown_guard_blocks_start_resume_and_pause():
    _app()

    async def scenario():
        engine = _engine()
        engine.begin_shutdown()
        assert await engine.start() is False
        assert await engine.resume() is False
        assert await engine.pause() is False
        assert engine.state == STATE_IDLE

        # stop() must still work after shutdown begins.
        assert await engine.stop() is False

    asyncio.run(scenario())


def test_shutdown_guard_serializes_start(loop_runner):
    _app()
    engine = _engine()

    with engine._shutdown_guard:
        future = loop_runner.spawn(engine.start())
        # Re-entrant guard: shutdown wins before the waiting start can run.
        engine.begin_shutdown()

    assert future.result(timeout=2) is False
    assert engine.state == STATE_IDLE


def test_shutdown_guard_does_not_break_stop():
    _app()

    async def scenario():
        engine = _engine()
        release = asyncio.Event()

        async def worker(_wid):
            await release.wait()

        engine.worker = worker
        await engine.start()
        engine.begin_shutdown()
        assert await engine.pause() is False
        assert await engine.resume() is False

        stop_task = asyncio.create_task(engine.stop())
        await asyncio.sleep(0)
        release.set()
        assert await stop_task is True
        assert engine.state == STATE_IDLE

    asyncio.run(scenario())


def test_clear_queue_is_atomic_with_add_job():
    _app()

    async def scenario():
        engine = _engine()
        job = _job("https://example.test/clear", "v")
        await engine.add_job(job, auto_start=False)
        assert engine.queue.qsize() == 1

        cleared = await engine.clear_queue()
        assert cleared == 1
        assert engine.queue.qsize() == 0
        assert engine.db.all_jobs() == []
        assert engine.db.deleted == [job.id]

    asyncio.run(scenario())


def test_auto_start_does_not_resume_paused_engine():
    _app()

    async def scenario():
        engine = _engine()
        engine._state = STATE_PAUSED
        job = _job("https://example.test/paused", "v")
        assert await engine.add_job(job, auto_start=True) == "queued"
        assert engine.state == STATE_PAUSED
        assert engine.running is False
        assert engine.queue.qsize() == 1

    asyncio.run(scenario())


def test_choice_views_and_resolve_expiry():
    session = ResolveSession(
        resolve_id="r",
        session_id="s",
        url="https://example.test",
    )
    info = VideoInfo(url="u", title="T")
    video = FormatChoice(group="MP4", label="720p", type=VIDEO, format_id="v", output_ext="mp4", filesize=10)
    audio = FormatChoice(group="MP3", label="128kbps", type=AUDIO, format_id="a", output_ext="mp3", filesize=2)
    session.complete(info, [video, audio], ttl=0)

    assert session.status == RESOLVE_COMPLETED
    assert len(session.choice_views) == 2
    for choice_id, choice in session.choice_map.items():
        view = session.choice_views[choice_id]
        assert isinstance(view, ChoiceView)
        assert view.choice_id == choice_id
        assert view.container == choice.output_ext
        assert session.choice(choice_id) is choice

    store = ResolveStore()
    store._sessions[session.resolve_id] = session  # simulate a cached completed session
    loaded = store.get(session.resolve_id)
    assert loaded is session
    assert loaded.status == RESOLVE_EXPIRED
    assert loaded.error is not None
    assert loaded.error.code == ERROR_RESOLVE_EXPIRED


def test_operation_store_and_bridge_error():
    store = OperationStore(ttl=0)
    result = EnqueueResult(
        operation_id="op",
        job_id="job-uuid",
        result="queued",
        started=True,
        job_key="url#v",
    )
    store.put("op", result)
    assert store.get("op") is None
    assert result.to_dict() == {
        "job_id": "job-uuid",
        "result": "queued",
        "started": True,
    }

    with pytest.raises(BridgeError) as empty:
        validate_operation_id("")
    assert empty.value.code == "invalid_request"

    with pytest.raises(BridgeError):
        validate_operation_id("x" * 129)

    assert validate_operation_id("  op-1  ") == "op-1"


def test_referer_context_is_thread_isolated_and_opt_in():
    client = YtdlpClient({})

    def headers(referer):
        with client._request_scope(referer):
            return client._base_opts().get("http_headers")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(headers, ["https://a.test/", "https://b.test/"]))

    assert first == {"Referer": "https://a.test/"}
    assert second == {"Referer": "https://b.test/"}
    assert "http_headers" not in client._base_opts()


def test_referer_validation_and_restore_after_exception():
    client = YtdlpClient({})

    for invalid in (
        "javascript:alert(1)",
        "file:///etc/passwd",
        "data:text/plain,x",
        "https://example.test/\r\nX-Injected: yes",
    ):
        with pytest.raises(ValueError):
            with client._request_scope(invalid):
                pass

    with pytest.raises(RuntimeError):
        with client._request_scope("https://valid.test/page"):
            raise RuntimeError("boom")

    assert "http_headers" not in client._base_opts()


def test_extract_applies_referer_to_ytdlp_options(monkeypatch):
    client = YtdlpClient({})
    seen = {}

    def fake_extract(_url):
        seen.update(client._base_opts())
        return VideoInfo(url="https://example.test/v", title="T")

    monkeypatch.setattr(client, "_extract_once", fake_extract)
    client.extract("https://example.test/v", referer="https://ref.test/page")
    assert seen["http_headers"] == {"Referer": "https://ref.test/page"}

    # No referer leaks into the next extraction on the same thread.
    seen.clear()
    client.extract("https://example.test/v")
    assert "http_headers" not in seen


def test_job_referer_is_persisted_in_selected_format(tmp_path):
    db = JobManager(tmp_path / "jobs.db")
    try:
        job = db.add(
            Job(
                url="https://example.test/v",
                title="t",
                save_path=tmp_path,
                selected_format={"format_id": "v", "referer": "https://ref.test/"},
            )
        )
        loaded = db.get(job.url, job.format_key)
        assert loaded is not None
        assert loaded.referer == "https://ref.test/"
    finally:
        db.close()


def test_download_uses_job_referer(monkeypatch, tmp_path):
    client = YtdlpClient({})
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _url):
            return None

    monkeypatch.setattr("core.download.ytdlp.yt_dlp.YoutubeDL", FakeYDL)
    monkeypatch.setattr(client, "_can_segment", lambda *_args: False)
    monkeypatch.setattr(
        client, "_move_output_out", lambda *_args: DownloadResult(True, "ok")
    )

    job = Job(
        url="https://example.test/v",
        title="t",
        save_path=tmp_path,
        selected_format={
            "format_id": "v",
            "output_ext": "mp4",
            "referer": "https://ref.test/page",
        },
    )
    result = client._download(job)

    assert result.ok
    assert captured["http_headers"]["Referer"] == "https://ref.test/page"


def test_shutdown_sequence(monkeypatch):
    from gui.app import main_window as main_window_module
    from gui.app.main_window import MainWindow

    order = []

    class FakeApp:
        def quit(self):
            order.append("app.quit")

    monkeypatch.setattr(
        main_window_module,
        "QApplication",
        type("FakeApplication", (), {"instance": staticmethod(lambda: FakeApp())}),
    )

    class FakeEngine:
        is_idle = False

        def begin_shutdown(self):
            order.append("engine.begin_shutdown")

        async def stop(self):
            order.append("engine.stop")

        def stop_network(self):
            order.append("engine.stop_network")

    class FakeBridge:
        async def stop_accepting(self):
            order.append("bridge.stop_accepting")

        async def stop(self):
            order.append("bridge.stop")

    class FakeService:
        async def cancel_all(self):
            order.append("service.cancel_all")

        async def shutdown(self):
            order.append("service.shutdown")

    fake = type("FakeWindow", (), {})()
    fake.engine = FakeEngine()
    fake.bridge = FakeBridge()
    fake.extension_service = FakeService()
    fake._shutting_down = False
    fake._closing = False
    fake._stop_bridge_accepting = lambda: MainWindow._stop_bridge_accepting(fake)
    fake._cancel_resolve_tasks = lambda: MainWindow._cancel_resolve_tasks(fake)
    fake._shutdown_bridge = lambda: MainWindow._shutdown_bridge(fake)

    asyncio.run(MainWindow._shutdown(fake))

    assert order == [
        "engine.begin_shutdown",
        "bridge.stop_accepting",
        "service.cancel_all",
        "engine.stop",
        "bridge.stop",
        "service.shutdown",
        "engine.stop_network",
        "app.quit",
    ]
    assert fake._closing is True


def test_final_cleanup_is_idempotent():
    from gui.app.main_window import MainWindow

    class FakeEngine:
        def __init__(self):
            self.calls = 0

        def stop_network(self):
            self.calls += 1

    fake = type("FakeWindow", (), {})()
    fake.engine = FakeEngine()
    fake._cleanup_done = False

    MainWindow.final_cleanup(fake)
    MainWindow.final_cleanup(fake)

    assert fake.engine.calls == 1


def test_left_panel_set_path_updates_qsettings_and_config(monkeypatch, tmp_path):
    _app()
    import gui.panels.ui_left as ui_left

    monkeypatch.setattr(ui_left, "save_config", lambda _config: True)
    old_path = CONFIG.get("download_path")
    try:
        settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        panel = ui_left.LeftPanel(settings)
        target = str(tmp_path / "downloads")
        panel.set_path(target)

        assert settings.value("save_path") == target
        assert CONFIG["download_path"] == target
    finally:
        if old_path is not None:
            CONFIG["download_path"] = old_path
