from __future__ import annotations

import asyncio
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from core.download.format_selector import AUDIO, VIDEO, VideoFormat, VideoInfo
from core.engine import (
    ADD_ENGINE_STOPPING,
    ADD_SESSION_CHANGED,
    ADD_SHUTTING_DOWN,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPING,
)
from core.ipc.credentials import CredentialStore
from core.ipc.extension_service import (
    ExtensionService,
    MAX_CONCURRENT_RESOLVES,
    MAX_PENDING_RESOLVES,
)
from core.ipc.models import (
    ERROR_CHOICE_NOT_FOUND,
    ERROR_ENGINE_STOPPING,
    ERROR_IDEMPOTENCY_CONFLICT,
    ERROR_INVALID_URL,
    ERROR_PATH_INVALID,
    ERROR_RESOLVE_EXPIRED,
    ERROR_RESOLVE_FAILED,
    ERROR_SESSION_CHANGED,
    ERROR_SHUTTING_DOWN,
    ERROR_TOO_MANY_RESOLVES,
    BridgeError,
    EnqueueResult,
    OperationStore,
    ResolveStore,
)


def make_info(*, video=True, audio=True) -> VideoInfo:
    formats = []
    if video:
        formats.append(
            VideoFormat(
                format_id="v",
                type=VIDEO,
                ext="mp4",
                height=720,
                filesize=100,
            )
        )
    if audio:
        formats.append(
            VideoFormat(
                format_id="a",
                type=AUDIO,
                ext="m4a",
                acodec="mp4a",
                filesize=10,
            )
        )
    return VideoInfo(
        url="https://example.test/video",
        title="Video title",
        thumbnail="https://example.test/t.jpg",
        duration=60,
        formats=formats,
    )


class FakeEngine:
    def __init__(self):
        self.session_id = "session"
        self.state = STATE_IDLE
        self.is_idle = True
        self.is_paused = False
        self.is_shutting_down = False
        self.config = {"default_video_quality": "720p", "default_audio_bitrate": "128k"}
        self.jobs = []
        self.add_calls = []
        self.result = "queued"

    def ffmpeg_available(self):
        return True

    async def add_job(self, job, *, auto_start=False, expected_session_id=None):
        self.add_calls.append((job, auto_start, expected_session_id))
        if expected_session_id and expected_session_id != self.session_id:
            return ADD_SESSION_CHANGED
        if self.is_shutting_down:
            return ADD_SHUTTING_DOWN
        if self.state == STATE_STOPPING:
            return ADD_ENGINE_STOPPING
        self.jobs.append(job)
        if auto_start and self.is_idle and self.result in ("queued", "resume"):
            self.is_idle = False
            self.state = STATE_RUNNING
        return self.result


class BlockingEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    async def add_job(self, job, *, auto_start=False, expected_session_id=None):
        self.add_calls.append((job, auto_start, expected_session_id))
        self.entered.set()
        await asyncio.to_thread(self.release.wait, 2)
        self.jobs.append(job)
        return self.result


class FakeClient:
    def __init__(self, info=None, error=None, block=False):
        self.info = info or make_info()
        self.error = error
        self.block = block
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.active = 0
        self._lock = threading.Lock()

    def extract(self, url, referer=None):
        self.calls.append((url, referer))
        self.entered.set()
        with self._lock:
            self.active += 1
        try:
            if self.block:
                self.release.wait(2)
            if self.error is not None:
                raise self.error
            return self.info
        finally:
            with self._lock:
                self.active -= 1


def make_service(tmp_path, *, client=None, engine=None, **kwargs):
    downloads = tmp_path / "downloads"
    downloads.mkdir(exist_ok=True)
    updated = []
    callbacks = []

    service = ExtensionService(
        engine=engine or FakeEngine(),
        client=client or FakeClient(),
        get_download_path=lambda: str(downloads),
        update_download_path=lambda path: updated.append(path) or True,
        get_app_version=lambda: "1.6.1",
        queue_callback=lambda job, status: callbacks.append((job, status)),
        config={"default_video_quality": "720p", "default_audio_bitrate": "128k"},
        ffmpeg_available=lambda: True,
        **kwargs,
    )
    return service, updated, callbacks


async def wait_for_status(service, resolve_id, statuses, timeout=3.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await service.get_resolve(resolve_id)
        if last["status"] in statuses:
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"status did not become {statuses}; last={last}")


async def resolve_completed(service, client):
    view = await service.start_resolve("https://example.test/video", "https://example.test/")
    assert view["status"] == "pending"
    completed = await wait_for_status(service, view["resolve_id"], {"completed"})
    return view, completed


def test_resolve_rejects_invalid_url(tmp_path):
    service, _, _ = make_service(tmp_path)

    async def scenario():
        for url in (
            "file:///tmp/video",
            "http://127.0.0.1/video",
            "http://10.0.0.1/video",
            "http://[::1]/video",
            "http://2130706433/video",
            "http://localhost/video",
        ):
            with pytest.raises(BridgeError) as error:
                await service.start_resolve(url)
            assert error.value.code == ERROR_INVALID_URL

        with pytest.raises(BridgeError) as error:
            await service.start_resolve(
                "https://example.test/video",
                "http://192.168.1.1/page",
            )
        assert error.value.code == ERROR_INVALID_URL

    asyncio.run(scenario())


def test_resolve_completes_and_maps_opaque_choices(tmp_path):
    client = FakeClient()
    service, _, _ = make_service(tmp_path, client=client)

    async def scenario():
        pending, completed = await resolve_completed(service, client)

        assert completed["resolve_id"] == pending["resolve_id"]
        assert completed["session_id"] == "session"
        assert completed["title"] == "Video title"
        assert client.calls[0][1] == "https://example.test/"
        assert completed["formats"]
        for fmt in completed["formats"]:
            assert fmt["choice_id"].startswith("c_")
            assert set(fmt) == {"choice_id", "type", "container", "label", "size"}
            assert fmt["choice_id"] not in ("v", "a")
            assert "format_id" not in fmt
            assert "source_url" not in fmt
            assert "needs_ffmpeg" not in fmt

        # The cached mapping must be the exact FormatChoice, not a reconstructed one.
        resolve_session = service._resolve_store.get(pending["resolve_id"])
        for fmt in completed["formats"]:
            assert resolve_session.choice(fmt["choice_id"]) is not None

    asyncio.run(scenario())


def test_resolve_extraction_failure_and_timeout(tmp_path):
    failed_client = FakeClient(error=RuntimeError("extractor failed"))
    service, _, _ = make_service(tmp_path, client=failed_client)

    async def failure():
        view = await service.start_resolve("https://example.test/video")
        result = await wait_for_status(service, view["resolve_id"], {"failed"})
        assert result["error"]["code"] == ERROR_RESOLVE_FAILED

    asyncio.run(failure())

    timed_client = FakeClient(block=True)
    timed_service, _, _ = make_service(
        tmp_path,
        client=timed_client,
        resolve_timeout=0.05,
    )

    async def timeout():
        view = await timed_service.start_resolve("https://example.test/video")
        await asyncio.to_thread(timed_client.entered.wait, 1)
        result = await wait_for_status(timed_service, view["resolve_id"], {"failed"})
        assert result["error"]["code"] == ERROR_RESOLVE_FAILED
        timed_client.release.set()

    asyncio.run(timeout())


def test_cancel_resolve_never_completes(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(tmp_path, client=client)

    async def scenario():
        view = await service.start_resolve("https://example.test/video")
        await asyncio.to_thread(client.entered.wait, 1)
        processing = await service.get_resolve(view["resolve_id"])
        assert processing["status"] == "processing"
        cancelled = await service.cancel_resolve(view["resolve_id"])
        assert cancelled["status"] == "cancelled"
        client.release.set()

        await asyncio.sleep(0.1)
        current = await service.get_resolve(view["resolve_id"])
        assert current["status"] == "cancelled"
        assert service._choice_index == {}

    asyncio.run(scenario())


def test_session_switch_during_resolve_fails_without_choices(tmp_path):
    client = FakeClient(block=True)
    engine = FakeEngine()
    service, _, _ = make_service(tmp_path, client=client, engine=engine)

    async def scenario():
        view = await service.start_resolve("https://example.test/video")
        await asyncio.to_thread(client.entered.wait, 1)
        engine.session_id = "other-session"
        client.release.set()

        result = await wait_for_status(service, view["resolve_id"], {"failed"})
        assert result["error"]["code"] == ERROR_SESSION_CHANGED
        assert service._choice_index == {}

    asyncio.run(scenario())


def test_resolve_concurrency_is_limited(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(tmp_path, client=client)

    async def scenario():
        views = [
            await service.start_resolve(f"https://example.test/{index}")
            for index in range(3)
        ]

        for _ in range(100):
            if client.active == MAX_CONCURRENT_RESOLVES:
                break
            await asyncio.sleep(0.01)
        assert client.active == MAX_CONCURRENT_RESOLVES
        assert len(client.calls) == MAX_CONCURRENT_RESOLVES

        client.release.set()
        for view in views:
            await wait_for_status(service, view["resolve_id"], {"completed"})

    asyncio.run(scenario())


def test_enqueue_uses_cached_choice_and_starts_when_idle(tmp_path):
    client = FakeClient()
    engine = FakeEngine()
    service, _, callbacks = make_service(tmp_path, client=client, engine=engine)

    async def scenario():
        _, completed = await resolve_completed(service, client)
        session_id = completed["session_id"]
        choice_id = completed["formats"][0]["choice_id"]

        result = await service.enqueue(
            session_id,
            choice_id,
            "op-1",
            auto_start=True,
        )

        assert isinstance(result, EnqueueResult)
        assert result.result == "queued"
        assert result.started is True
        assert result.job_id != "op-1"
        assert len(engine.jobs) == 1
        job = engine.jobs[0]
        assert job.selected_format["format_id"] in ("v", "v+bestaudio/v")
        assert job.selected_format["referer"] == "https://example.test/"
        assert job.save_path == tmp_path / "downloads"
        assert callbacks[-1][1] == "Starting..."

    asyncio.run(scenario())


def test_enqueue_running_and_paused_do_not_start(tmp_path):
    client = FakeClient()
    engine = FakeEngine()
    engine.is_idle = False
    engine.state = STATE_RUNNING
    service, _, callbacks = make_service(tmp_path, client=client, engine=engine)

    async def running():
        _, completed = await resolve_completed(service, client)
        result = await service.enqueue(
            completed["session_id"],
            completed["formats"][0]["choice_id"],
            "op-running",
        )
        assert result.started is False
        assert callbacks[-1][1] == "Waiting"

    asyncio.run(running())

    paused_client = FakeClient()
    paused_engine = FakeEngine()
    paused_engine.is_idle = False
    paused_engine.is_paused = True
    paused_engine.state = STATE_PAUSED
    paused_engine.result = "resume"
    paused_service, _, _ = make_service(
        tmp_path,
        client=paused_client,
        engine=paused_engine,
    )

    async def paused():
        _, completed = await resolve_completed(paused_service, paused_client)
        result = await paused_service.enqueue(
            completed["session_id"],
            completed["formats"][0]["choice_id"],
            "op-paused",
        )
        assert result.started is False
        assert result.result == "resume"
        assert paused_engine.is_paused is True

    asyncio.run(paused())


def test_enqueue_rejects_stopping_shutdown_and_session_mismatch(tmp_path):
    client = FakeClient()
    engine = FakeEngine()
    service, _, _ = make_service(tmp_path, client=client, engine=engine)

    async def scenario():
        _, completed = await resolve_completed(service, client)
        session_id = completed["session_id"]
        choice_id = completed["formats"][0]["choice_id"]

        engine.state = STATE_STOPPING
        with pytest.raises(BridgeError) as stopping:
            await service.enqueue(session_id, choice_id, "op-stop")
        assert stopping.value.code == ERROR_ENGINE_STOPPING
        engine.state = STATE_IDLE

        engine.session_id = "new-session"
        with pytest.raises(BridgeError) as changed:
            await service.enqueue(session_id, choice_id, "op-session")
        assert changed.value.code == ERROR_SESSION_CHANGED
        engine.session_id = session_id

        await service.shutdown()
        with pytest.raises(BridgeError) as shutdown:
            await service.enqueue(session_id, choice_id, "op-shutdown")
        assert shutdown.value.code == ERROR_SHUTTING_DOWN
        with pytest.raises(BridgeError) as resolve_after:
            await service.start_resolve("https://example.test/late")
        assert resolve_after.value.code == ERROR_SHUTTING_DOWN

    asyncio.run(scenario())


def test_enqueue_duplicate_and_idempotency(tmp_path):
    client = FakeClient()
    engine = FakeEngine()
    service, _, _ = make_service(tmp_path, client=client, engine=engine)

    async def scenario():
        _, completed = await resolve_completed(service, client)
        session_id = completed["session_id"]
        choice_id = completed["formats"][0]["choice_id"]

        first = await service.enqueue(session_id, choice_id, "op-idem")
        second = await service.enqueue(session_id, choice_id, "op-idem")
        assert first.job_id == second.job_id
        assert len(engine.add_calls) == 1

        other_choice = completed["formats"][-1]["choice_id"]
        with pytest.raises(BridgeError) as conflict:
            await service.enqueue(session_id, other_choice, "op-idem")
        assert conflict.value.code == ERROR_IDEMPOTENCY_CONFLICT

        engine.result = "already_queued"
        duplicate = await service.enqueue(session_id, choice_id, "op-duplicate")
        assert duplicate.result == "already_queued"
        assert duplicate.started is False

    asyncio.run(scenario())


def test_concurrent_same_operation_creates_one_job(tmp_path):
    client = FakeClient()
    engine = BlockingEngine()
    service, _, _ = make_service(tmp_path, client=client, engine=engine)

    async def scenario():
        _, completed = await resolve_completed(service, client)
        session_id = completed["session_id"]
        choice_id = completed["formats"][0]["choice_id"]

        first = asyncio.create_task(
            service.enqueue(session_id, choice_id, "op-concurrent")
        )
        await asyncio.to_thread(engine.entered.wait, 1)
        second = asyncio.create_task(
            service.enqueue(session_id, choice_id, "op-concurrent")
        )
        await asyncio.sleep(0.05)
        engine.release.set()

        a, b = await asyncio.gather(first, second)
        assert a.job_id == b.job_id
        assert len(engine.add_calls) == 1

    asyncio.run(scenario())


def test_invalid_and_expired_choice(tmp_path):
    client = FakeClient()
    service, _, _ = make_service(tmp_path, client=client)

    async def scenario():
        pending, completed = await resolve_completed(service, client)
        session_id = completed["session_id"]

        with pytest.raises(BridgeError) as invalid:
            await service.enqueue(session_id, "c_missing", "op-invalid")
        assert invalid.value.code == ERROR_CHOICE_NOT_FOUND

        session = service._resolve_store.get(pending["resolve_id"])
        session.expires_at = time.time() - 1
        expired_view = await service.get_resolve(pending["resolve_id"])
        assert expired_view["status"] == "expired"
        with pytest.raises(BridgeError) as expired:
            await service.enqueue(
                session_id,
                completed["formats"][0]["choice_id"],
                "op-expired",
            )
        assert expired.value.code == ERROR_RESOLVE_EXPIRED

    asyncio.run(scenario())


def test_video_only_audio_only_and_merge_choices(tmp_path):
    for info in (
        make_info(video=True, audio=False),
        make_info(video=False, audio=True),
        make_info(video=True, audio=True),
    ):
        client = FakeClient(info=info)
        service, _, _ = make_service(tmp_path, client=client)

        async def scenario():
            view = await service.start_resolve("https://example.test/video")
            completed = await wait_for_status(service, view["resolve_id"], {"completed"})
            assert completed["formats"]
            assert all(
                set(fmt) == {"choice_id", "type", "container", "label", "size"}
                for fmt in completed["formats"]
            )

        asyncio.run(scenario())


def test_settings_get_update_and_invalid_path(tmp_path):
    service, updated, _ = make_service(tmp_path)

    async def scenario():
        settings = await service.get_settings()
        assert settings["download_path"] == str(tmp_path / "downloads")
        assert settings["version"] == "1.6.1"

        target = str(tmp_path / "new-downloads")
        result = await service.update_settings(target)
        assert result["download_path"] == target
        assert updated == [target]

        with pytest.raises(BridgeError) as invalid:
            await service.update_settings("relative/path")
        assert invalid.value.code == ERROR_PATH_INVALID

    asyncio.run(scenario())


def test_cancelled_coroutine_keeps_slot_until_thread_finishes(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(tmp_path, client=client)

    async def scenario():
        first = await service.start_resolve("https://example.test/1")
        second = await service.start_resolve("https://example.test/2")
        await asyncio.to_thread(client.entered.wait, 1)
        while client.active < MAX_CONCURRENT_RESOLVES:
            await asyncio.sleep(0.01)

        await service.cancel_resolve(first["resolve_id"])
        await service.cancel_resolve(second["resolve_id"])

        third = await service.start_resolve("https://example.test/3")
        await asyncio.sleep(0.1)
        assert len(client.calls) == MAX_CONCURRENT_RESOLVES
        assert client.active == MAX_CONCURRENT_RESOLVES

        client.release.set()
        await wait_for_status(service, third["resolve_id"], {"completed"})
        assert (await service.get_resolve(first["resolve_id"]))["status"] == "cancelled"
        assert (await service.get_resolve(second["resolve_id"]))["status"] == "cancelled"

    asyncio.run(scenario())


def test_timeout_keeps_slot_until_thread_finishes(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(
        tmp_path,
        client=client,
        resolve_timeout=0.05,
        max_concurrent_resolves=1,
    )

    async def scenario():
        first = await service.start_resolve("https://example.test/1")
        await asyncio.to_thread(client.entered.wait, 1)
        await wait_for_status(service, first["resolve_id"], {"failed"})
        assert client.active == 1

        second = await service.start_resolve("https://example.test/2")
        await asyncio.sleep(0.1)
        assert len(client.calls) == 1
        # The second resolve may also time out while waiting; what matters is
        # that no third extraction thread started before the first finished.
        assert client.active == 1

        client.release.set()
        for _ in range(100):
            if client.active == 0:
                break
            await asyncio.sleep(0.01)

        third = await service.start_resolve("https://example.test/3")
        await wait_for_status(service, third["resolve_id"], {"completed"})
        assert len(client.calls) == 2

    asyncio.run(scenario())


def test_extractor_completion_and_exception_release_slot(tmp_path):
    client = FakeClient()
    service, _, _ = make_service(
        tmp_path,
        client=client,
        max_concurrent_resolves=1,
    )

    async def completion():
        first = await service.start_resolve("https://example.test/1")
        await wait_for_status(service, first["resolve_id"], {"completed"})
        second = await service.start_resolve("https://example.test/2")
        await wait_for_status(service, second["resolve_id"], {"completed"})
        assert len(client.calls) == 2

    asyncio.run(completion())

    error_client = FakeClient(error=RuntimeError("boom"))
    error_service, _, _ = make_service(
        tmp_path,
        client=error_client,
        max_concurrent_resolves=1,
    )

    async def exception_release():
        first = await error_service.start_resolve("https://example.test/1")
        await wait_for_status(error_service, first["resolve_id"], {"failed"})
        error_client.error = None
        second = await error_service.start_resolve("https://example.test/2")
        await wait_for_status(error_service, second["resolve_id"], {"completed"})
        assert len(error_client.calls) == 2

    asyncio.run(exception_release())


def test_pending_limit_rejects_before_creating_task(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(
        tmp_path,
        client=client,
        max_pending_resolves=MAX_PENDING_RESOLVES,
        max_concurrent_resolves=2,
    )

    async def scenario():
        views = []
        for index in range(MAX_PENDING_RESOLVES):
            views.append(
                await service.start_resolve(f"https://example.test/{index}")
            )
        assert len(service._resolve_store.sessions()) == MAX_PENDING_RESOLVES

        with pytest.raises(BridgeError) as limit:
            await service.start_resolve("https://example.test/extra")
        assert limit.value.code == ERROR_TOO_MANY_RESOLVES
        assert len(service._resolve_store.sessions()) == MAX_PENDING_RESOLVES
        assert len(service._tasks) == MAX_PENDING_RESOLVES

        await service.cancel_all()
        client.release.set()
        for view in views:
            await wait_for_status(service, view["resolve_id"], {"cancelled"})

    asyncio.run(scenario())


def test_deadline_includes_semaphore_wait(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(
        tmp_path,
        client=client,
        resolve_timeout=0.1,
        max_concurrent_resolves=1,
    )

    async def scenario():
        first = await service.start_resolve("https://example.test/1")
        await asyncio.to_thread(client.entered.wait, 1)
        second = await service.start_resolve("https://example.test/2")
        result = await wait_for_status(service, second["resolve_id"], {"failed"})
        assert result["error"]["code"] == ERROR_RESOLVE_FAILED
        assert len(client.calls) == 1
        # The first extraction also hits its own deadline; release the thread
        # so asyncio.run can join the shared executor.
        client.release.set()
        await asyncio.sleep(0.1)

    asyncio.run(scenario())


def test_cancel_many_and_shutdown_late_completion(tmp_path):
    client = FakeClient(block=True)
    service, _, callbacks = make_service(
        tmp_path,
        client=client,
        max_pending_resolves=5,
        max_concurrent_resolves=2,
    )

    async def cancel_many():
        views = [
            await service.start_resolve(f"https://example.test/{index}")
            for index in range(3)
        ]
        await asyncio.to_thread(client.entered.wait, 1)
        await service.cancel_all()
        client.release.set()
        for view in views:
            assert (await service.get_resolve(view["resolve_id"]))["status"] == "cancelled"
        assert service._choice_index == {}

    asyncio.run(cancel_many())

    late_client = FakeClient(block=True)
    late_service, _, late_callbacks = make_service(
        tmp_path,
        client=late_client,
        max_concurrent_resolves=1,
    )

    async def late_shutdown():
        view = await late_service.start_resolve("https://example.test/late")
        await asyncio.to_thread(late_client.entered.wait, 1)
        await late_service.shutdown()
        assert late_client.active == 1
        late_client.release.set()
        for _ in range(100):
            if late_client.active == 0:
                break
            await asyncio.sleep(0.01)
        assert late_client.active == 0
        assert (await late_service.get_resolve(view["resolve_id"]))["status"] == "cancelled"
        assert late_service._choice_index == {}
        assert late_callbacks == []

    asyncio.run(late_shutdown())


class CookieClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cookie_file = None

    def extract(self, url, referer=None, cookie_file=None):
        self.cookie_file = cookie_file
        return super().extract(url, referer)


def cookie_payload():
    return [
        {
            "domain": ".example.test",
            "hostOnly": False,
            "httpOnly": True,
            "name": "session",
            "path": "/",
            "secure": True,
            "value": "cookie-secret",
            "expirationDate": time.time() + 3600,
        }
    ]


def test_extension_resolve_credential_transfers_to_enqueued_job(tmp_path):
    client = CookieClient()
    store = CredentialStore(tmp_path / "credentials")
    service, _, _ = make_service(
        tmp_path,
        client=client,
        credential_store=store,
    )

    async def scenario():
        view = await service.start_resolve(
            "https://example.test/video",
            "https://example.test/",
            cookie_payload(),
        )
        completed = await wait_for_status(service, view["resolve_id"], {"completed"})
        assert client.cookie_file
        credential = Path(client.cookie_file)
        assert credential.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(credential.stat().st_mode) == 0o600

        choice_id = completed["formats"][0]["choice_id"]
        result = await service.enqueue("session", choice_id, "op-cookie")
        assert result.result == "queued"
        session = service._resolve_store.get(view["resolve_id"])
        assert session.cookie_file is None
        job = service._engine.jobs[-1]
        assert job.selected_format["cookie_file"] == str(credential)
        assert job.selected_format["cookie_expires_at"] > time.time()
        assert credential.is_file()
        store.delete(credential)

    asyncio.run(scenario())


def test_revoke_site_credentials_clears_only_matching_resolve(tmp_path):
    client = CookieClient()
    store = CredentialStore(tmp_path / "credentials")
    service, _, _ = make_service(
        tmp_path,
        client=client,
        credential_store=store,
    )

    def payload(domain):
        value = cookie_payload()[0]
        value["domain"] = domain
        return [value]

    async def scenario():
        first = await service.start_resolve(
            "https://example.test/video",
            "https://example.test/",
            payload(".example.test"),
        )
        first_done = await wait_for_status(service, first["resolve_id"], {"completed"})
        first_file = Path(client.cookie_file)
        second = await service.start_resolve(
            "https://other.example/video",
            "https://other.example/",
            payload(".other.example"),
        )
        await wait_for_status(service, second["resolve_id"], {"completed"})
        second_file = Path(client.cookie_file)
        assert first_file != second_file

        result = await service.revoke_site_credentials("https://example.test")
        assert result["revoked_resolves"] == 1
        assert not first_file.exists()
        assert second_file.exists()
        assert (await service.get_resolve(first["resolve_id"]))["status"] == "failed"
        with pytest.raises(BridgeError) as error:
            await service.enqueue(
                "session",
                first_done["formats"][0]["choice_id"],
                "op-revoked",
            )
        assert error.value.code == ERROR_RESOLVE_FAILED
        store.delete(second_file)

    asyncio.run(scenario())


def test_completed_resolve_credential_expires_when_not_enqueued(tmp_path):
    client = CookieClient()
    store = CredentialStore(tmp_path / "credentials")
    service, _, _ = make_service(
        tmp_path,
        client=client,
        credential_store=store,
        resolve_store=ResolveStore(ttl=0.1),
    )

    async def scenario():
        view = await service.start_resolve(
            "https://example.test/video",
            "https://example.test/",
            cookie_payload(),
        )
        await wait_for_status(service, view["resolve_id"], {"completed"})
        credential = Path(client.cookie_file)
        assert credential.exists()
        assert service._cookie_timers
        await asyncio.sleep(2.0)
        assert not credential.exists()

    asyncio.run(scenario())


def test_extension_resolve_failure_and_cancel_cleanup_credentials(tmp_path):
    failed_client = CookieClient(error=RuntimeError("failed"))
    store = CredentialStore(tmp_path / "credentials")
    service, _, _ = make_service(
        tmp_path,
        client=failed_client,
        credential_store=store,
    )

    async def failure():
        view = await service.start_resolve(
            "https://example.test/video",
            "https://example.test/",
            cookie_payload(),
        )
        await wait_for_status(service, view["resolve_id"], {"failed"})
        assert failed_client.cookie_file
        assert not Path(failed_client.cookie_file).exists()

    asyncio.run(failure())

    blocking = CookieClient(block=True)
    cancel_service, _, _ = make_service(
        tmp_path,
        client=blocking,
        credential_store=store,
    )

    async def cancellation():
        view = await cancel_service.start_resolve(
            "https://example.test/video",
            "https://example.test/",
            cookie_payload(),
        )
        await asyncio.to_thread(blocking.entered.wait, 1)
        assert blocking.cookie_file
        await cancel_service.cancel_resolve(view["resolve_id"])
        assert not Path(blocking.cookie_file).exists()
        blocking.release.set()

    asyncio.run(cancellation())


def test_shutdown_cancels_active_resolve_quickly(tmp_path):
    client = FakeClient(block=True)
    service, _, _ = make_service(tmp_path, client=client)

    async def scenario():
        view = await service.start_resolve("https://example.test/video")
        await asyncio.to_thread(client.entered.wait, 1)
        await service.shutdown()
        assert service.is_shutting_down is True
        assert (await service.get_resolve(view["resolve_id"]))["status"] == "cancelled"
        client.release.set()

    asyncio.run(scenario())
