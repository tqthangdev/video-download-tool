from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

import pytest

from core.download.format_selector import AUDIO, VIDEO, VideoFormat, VideoInfo
from core.engine import STATE_IDLE
from core.ipc.bridge import BridgeServer
from core.ipc.extension_service import ExtensionService
from core.ipc.models import (
    ERROR_CHOICE_NOT_FOUND,
    ERROR_ENGINE_STOPPING,
    ERROR_IDEMPOTENCY_CONFLICT,
    ERROR_INVALID_URL,
    ERROR_PATH_INVALID,
    ERROR_RESOLVE_EXPIRED,
    ERROR_RESOLVE_FAILED,
    ERROR_RESOLVE_NOT_FOUND,
    ERROR_SESSION_CHANGED,
    ERROR_SHUTTING_DOWN,
    ERROR_TIMEOUT,
    ERROR_TOO_MANY_RESOLVES,
    ERROR_UNAUTHORIZED,
    BridgeError,
    EnqueueResult,
)

ORIGIN = "chrome-extension://abcdefghijklmnop"
TOKEN = "test-token"


class FakeService:
    def __init__(self):
        self.calls = []
        self.error = None
        self.sleep_seconds = 0.0
        self.open_called = False
        self.expected_loop = None
        self.loop_mismatch = False
        self.enqueue_result = EnqueueResult(
            operation_id="op",
            job_id="job-uuid",
            result="queued",
            started=True,
            job_key="url#v",
        )
        self.last_cookies = None

    async def _before(self, name):
        if self.expected_loop is not None:
            self.loop_mismatch = asyncio.get_running_loop() is not self.expected_loop
        if self.sleep_seconds:
            await asyncio.sleep(self.sleep_seconds)
        if self.error is not None:
            raise self.error
        self.calls.append(name)

    async def start_resolve(self, url, referer=None, cookies=None):
        await self._before("start_resolve")
        self.last_cookies = cookies
        return {"resolve_id": "resolve-1", "status": "pending", "poll_after_ms": 1000}

    async def get_resolve(self, resolve_id):
        await self._before("get_resolve")
        return {"resolve_id": resolve_id, "status": "processing"}

    async def cancel_resolve(self, resolve_id):
        await self._before("cancel_resolve")
        return {"resolve_id": resolve_id, "status": "cancelled"}

    async def enqueue(self, session_id, choice_id, operation_id, auto_start=True):
        await self._before("enqueue")
        self.enqueue_result = EnqueueResult(
            operation_id=operation_id,
            job_id="job-uuid",
            result="queued",
            started=bool(auto_start),
            job_key="url#v",
        )
        return self.enqueue_result

    async def get_settings(self):
        await self._before("get_settings")
        return {"download_path": "/downloads", "version": "1.6.1", "api_version": 1}

    async def update_settings(self, download_path):
        await self._before("update_settings")
        return {"download_path": download_path, "version": "1.6.1", "api_version": 1}

    async def revoke_site_credentials(self, origin):
        await self._before("revoke_site_credentials")
        self.last_origin = origin
        return {
            "revoked_resolves": 1,
            "revoked_jobs": 2,
            "running_jobs": 1,
        }

    async def shutdown(self):
        return None


def make_bridge(loop, service=None, **kwargs):
    bridge = BridgeServer(
        service or FakeService(),
        token=TOKEN,
        allowed_origins={ORIGIN},
        app_version="1.6.1",
        loop=loop,
        port=0,
        **kwargs,
    )
    bridge.start()
    return bridge


def call(
    bridge,
    method,
    path,
    *,
    body=None,
    raw_body=None,
    token=TOKEN,
    origin=ORIGIN,
    extra_headers=None,
):
    conn = HTTPConnection("127.0.0.1", bridge.port, timeout=5)
    headers = {}
    if origin is not None:
        headers["Origin"] = origin
    if token is not None:
        headers["X-VDT-Token"] = token
    if extra_headers:
        headers.update(extra_headers)
    if raw_body is not None:
        data = raw_body
        headers.setdefault("Content-Type", "application/json")
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    else:
        data = None
    try:
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, dict(response.getheaders()), raw
    finally:
        conn.close()


def json_data(raw):
    return json.loads(raw.decode("utf-8"))


def raw_request(bridge, request: bytes) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", bridge.port), timeout=3) as sock:
        sock.sendall(request)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1]) if head else 0
    return status, body


def test_start_stop_port_zero_and_port_conflict(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    assert bridge.port > 0
    assert bridge.running
    try:
        other = BridgeServer(
            FakeService(),
            token=TOKEN,
            allowed_origins={ORIGIN},
            loop=loop_runner.loop,
            port=bridge.port,
        )
        with pytest.raises(BridgeError) as conflict:
            other.start()
        assert conflict.value.code == "port_in_use"
        other.stop()
    finally:
        bridge.stop()
        bridge.stop()
    assert bridge.running is False


def test_start_fails_closed_without_token_or_origin(loop_runner):
    no_token = BridgeServer(
        FakeService(),
        token="",
        allowed_origins={ORIGIN},
        loop=loop_runner.loop,
        port=0,
    )
    with pytest.raises(BridgeError) as token_error:
        no_token.start()
    assert token_error.value.code == ERROR_UNAUTHORIZED

    no_origin = BridgeServer(
        FakeService(),
        token=TOKEN,
        allowed_origins=set(),
        loop=loop_runner.loop,
        port=0,
    )
    with pytest.raises(BridgeError) as origin_error:
        no_origin.start()
    assert origin_error.value.code == "origin_denied"

    with pytest.raises(BridgeError):
        BridgeServer(
            FakeService(),
            token=TOKEN,
            allowed_origins={"*"},
            loop=loop_runner.loop,
            port=0,
        )


def test_health_auth_origin_and_cors(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    try:
        status, headers, raw = call(bridge, "GET", "/api/v1/health", token=None)
        assert status == 200
        data = json_data(raw)
        assert data["ok"] is True
        assert data["data"]["app"] == "video-download-tool"
        assert data["data"]["version"] == "1.6.1"
        assert data["data"]["api_version"] == 1
        assert "token" not in json.dumps(data).lower()
        assert headers["Access-Control-Allow-Origin"] == ORIGIN
        assert headers["Cache-Control"] == "no-store"
        assert headers["X-Content-Type-Options"] == "nosniff"

        status, _, raw = call(
            bridge,
            "GET",
            "/api/v1/settings",
            token="wrong",
        )
        assert status == 401
        assert json_data(raw)["error"]["code"] == ERROR_UNAUTHORIZED

        status, _, raw = call(
            bridge,
            "GET",
            "/api/v1/settings",
            token=None,
        )
        assert status == 401
        assert json_data(raw)["error"]["code"] == ERROR_UNAUTHORIZED

        status, _, raw = call(
            bridge,
            "GET",
            "/api/v1/settings",
            origin="chrome-extension://wrong",
        )
        assert status == 403
        assert json_data(raw)["error"]["code"] == "origin_denied"

        status, _, raw = call(bridge, "GET", "/api/v1/health", origin=None)
        assert status == 403
    finally:
        bridge.stop()


def test_allow_no_origin_is_explicit_test_mode(loop_runner):
    bridge = make_bridge(loop_runner.loop, allow_no_origin=True)
    try:
        status, headers, raw = call(
            bridge,
            "GET",
            "/api/v1/health",
            token=None,
            origin=None,
        )
        assert status == 200
        assert json_data(raw)["ok"] is True
        assert "Access-Control-Allow-Origin" not in headers
    finally:
        bridge.stop()


def test_extension_origin_header_fallback(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    try:
        status, _, raw = call(
            bridge,
            "GET",
            "/api/v1/health",
            token=None,
            origin=None,
            extra_headers={"X-VDT-Extension-Origin": ORIGIN},
        )
        assert status == 200
        assert json_data(raw)["ok"] is True

        status, _, raw = call(
            bridge,
            "GET",
            "/api/v1/settings",
            origin=None,
            extra_headers={"X-VDT-Extension-Origin": ORIGIN},
        )
        assert status == 200
        assert json_data(raw)["data"]["download_path"] == "/downloads"

        status, _, raw = call(
            bridge,
            "GET",
            "/api/v1/health",
            token=None,
            origin=None,
            extra_headers={"X-VDT-Extension-Origin": "chrome-extension://wrong"},
        )
        assert status == 403
        assert json_data(raw)["error"]["code"] == "origin_denied"
    finally:
        bridge.stop()


def test_options_and_host_validation(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    try:
        status, headers, raw = call(
            bridge,
            "OPTIONS",
            "/api/v1/resolve",
            token=None,
        )
        assert status == 204
        assert headers["Access-Control-Allow-Origin"] == ORIGIN
        assert headers["Access-Control-Allow-Headers"] == (
            "Content-Type, X-VDT-Token, X-VDT-Extension-Origin, Idempotency-Key"
        )
        assert "GET, POST, PUT, DELETE, OPTIONS" in headers["Access-Control-Allow-Methods"]

        status, _, raw = call(
            bridge,
            "OPTIONS",
            "/api/v1/resolve",
            token=None,
            origin="chrome-extension://wrong",
        )
        assert status == 403

        conn = HTTPConnection("127.0.0.1", bridge.port, timeout=5)
        try:
            conn.putrequest("GET", "/api/v1/health", skip_host=True)
            conn.putheader("Host", "evil.example:47821")
            conn.putheader("Origin", ORIGIN)
            conn.endheaders()
            response = conn.getresponse()
            raw = response.read()
            assert response.status == 403
            assert json_data(raw)["error"]["code"] == "origin_denied"
        finally:
            conn.close()
    finally:
        bridge.stop()


def test_resolve_forwards_cookie_payload(loop_runner):
    service = FakeService()
    bridge = make_bridge(loop_runner.loop, service)
    try:
        cookies = [{"domain": "example.test", "name": "sid", "value": "x"}]
        status, _, _ = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.test/video", "cookies": cookies},
        )
        assert status == 202
        assert service.last_cookies == cookies
    finally:
        bridge.stop()


def test_resolve_poll_cancel_and_202(loop_runner):
    service = FakeService()
    bridge = make_bridge(loop_runner.loop, service)
    try:
        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.test/video", "referer": "https://example.test/"},
        )
        assert status == 202
        data = json_data(raw)["data"]
        assert data["resolve_id"] == "resolve-1"
        assert data["status"] == "pending"
        assert service.calls[-1] == "start_resolve"

        status, _, raw = call(bridge, "GET", "/api/v1/resolve/resolve-1")
        assert status == 200
        assert json_data(raw)["data"]["status"] == "processing"

        status, _, raw = call(bridge, "DELETE", "/api/v1/resolve/resolve-1")
        assert status == 200
        assert json_data(raw)["data"]["status"] == "cancelled"
    finally:
        bridge.stop()


def test_credentials_revoke_returns_counts_without_credentials(loop_runner):
    service = FakeService()
    bridge = make_bridge(loop_runner.loop, service)
    try:
        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/credentials/revoke",
            body={"origin": "https://example.test"},
        )
        assert status == 200
        data = json_data(raw)["data"]
        assert data == {
            "revoked_resolves": 1,
            "revoked_jobs": 2,
            "running_jobs": 1,
        }
        assert "cookie" not in raw.decode("utf-8").lower()
        assert "value" not in data
        assert service.last_origin == "https://example.test"

        status, _, _ = call(
            bridge,
            "POST",
            "/api/v1/credentials/revoke",
            body={
                "origin": "https://example.test",
                "cookies": [{"name": "sid", "value": "not-accepted"}],
            },
        )
        assert status == 400
    finally:
        bridge.stop()


def test_enqueue_uses_idempotency_header_and_rejects_path(loop_runner):
    service = FakeService()
    bridge = make_bridge(loop_runner.loop, service)
    try:
        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/enqueue",
            body={"session_id": "s", "choice_id": "c", "auto_start": True},
            extra_headers={"Idempotency-Key": "op-123"},
        )
        assert status == 200
        data = json_data(raw)["data"]
        assert data == {
            "job_id": "job-uuid",
            "result": "queued",
            "started": True,
        }
        assert service.calls[-1] == "enqueue"

        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/enqueue",
            body={"session_id": "s", "choice_id": "c"},
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == "invalid_request"

        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/enqueue",
            body={"session_id": "s", "choice_id": "c", "path": "/tmp/x"},
            extra_headers={"Idempotency-Key": "op-path"},
        )
        assert status == 400
        assert "path" in json_data(raw)["error"]["message"].lower()
    finally:
        bridge.stop()


def test_settings_and_open_callback(loop_runner):
    service = FakeService()
    bridge = make_bridge(
        loop_runner.loop,
        service,
        open_callback=lambda: setattr(service, "open_called", True),
    )
    try:
        status, _, raw = call(bridge, "GET", "/api/v1/settings")
        assert status == 200
        assert json_data(raw)["data"]["download_path"] == "/downloads"

        status, _, raw = call(
            bridge,
            "PUT",
            "/api/v1/settings",
            body={"download_path": "/new"},
        )
        assert status == 200
        assert json_data(raw)["data"]["download_path"] == "/new"

        status, _, raw = call(bridge, "POST", "/api/v1/open", body={})
        assert status == 200
        assert json_data(raw)["data"]["result"] == "opened"
        assert service.open_called is True
    finally:
        bridge.stop()


def test_invalid_json_body_size_transfer_encoding_and_routes(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    try:
        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            raw_body=b"{not-json",
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == "invalid_request"

        status, _ = raw_request(
            bridge,
            (
                "POST /api/v1/resolve HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{bridge.port}\r\n"
                f"Origin: {ORIGIN}\r\n"
                f"X-VDT-Token: {TOKEN}\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: 70000\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
        )
        assert status == 413

        status, _ = raw_request(
            bridge,
            (
                "POST /api/v1/resolve HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{bridge.port}\r\n"
                f"Origin: {ORIGIN}\r\n"
                f"X-VDT-Token: {TOKEN}\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Content-Length: 0\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
        )
        assert status == 400

        status, _ = raw_request(
            bridge,
            (
                "POST /api/v1/resolve HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{bridge.port}\r\n"
                f"Origin: {ORIGIN}\r\n"
                f"X-VDT-Token: {TOKEN}\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: not-a-number\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
        )
        assert status == 400

        status, _, raw = call(bridge, "GET", "/api/v1/unknown")
        assert status == 404
        assert json_data(raw)["error"]["code"] == "invalid_request"

        status, _, raw = call(bridge, "PATCH", "/api/v1/settings")
        assert status == 405
        assert json_data(raw)["error"]["code"] == "invalid_request"
    finally:
        bridge.stop()


@pytest.mark.parametrize(
    ("code", "status"),
    [
        (ERROR_INVALID_URL, 400),
        (ERROR_RESOLVE_NOT_FOUND, 404),
        (ERROR_RESOLVE_EXPIRED, 410),
        (ERROR_RESOLVE_FAILED, 502),
        (ERROR_CHOICE_NOT_FOUND, 400),
        (ERROR_SESSION_CHANGED, 409),
        (ERROR_IDEMPOTENCY_CONFLICT, 409),
        (ERROR_TOO_MANY_RESOLVES, 429),
        (ERROR_ENGINE_STOPPING, 409),
        (ERROR_SHUTTING_DOWN, 503),
        (ERROR_PATH_INVALID, 400),
    ],
)
def test_error_mapping(loop_runner, code, status):
    service = FakeService()
    service.error = BridgeError(code, "test error", status)
    bridge = make_bridge(loop_runner.loop, service)
    try:
        http_status, _, raw = call(bridge, "GET", "/api/v1/settings")
        assert http_status == status
        data = json_data(raw)
        assert data["ok"] is False
        assert data["error"]["code"] == code
        assert "traceback" not in json.dumps(data).lower()
    finally:
        bridge.stop()


def test_service_runs_on_application_loop(loop_runner):
    service = FakeService()
    service.expected_loop = loop_runner.loop
    bridge = make_bridge(loop_runner.loop, service)
    try:
        status, _, _ = call(bridge, "GET", "/api/v1/settings")
        assert status == 200
        assert service.loop_mismatch is False
    finally:
        bridge.stop()


def test_handler_timeout_does_not_cancel_service(loop_runner):
    service = FakeService()
    service.sleep_seconds = 0.2
    bridge = make_bridge(loop_runner.loop, service, action_timeout=0.05)
    try:
        status, _, raw = call(bridge, "GET", "/api/v1/settings")
        assert status == 504
        assert json_data(raw)["error"]["code"] == ERROR_TIMEOUT
        # The operation is allowed to finish; the bridge remains usable.
        time.sleep(0.3)
        status, _, _ = call(bridge, "GET", "/api/v1/health", token=None)
        assert status == 200
    finally:
        bridge.stop()


def test_concurrent_requests_are_served(loop_runner):
    service = FakeService()
    bridge = make_bridge(loop_runner.loop, service)
    results = []

    def worker():
        results.append(call(bridge, "GET", "/api/v1/health", token=None)[0])

    threads = [threading.Thread(target=worker) for _ in range(6)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert results == [200] * 6
    finally:
        bridge.stop()


def test_rate_limit(loop_runner):
    bridge = make_bridge(loop_runner.loop, rate_limit=1, rate_window=60)
    try:
        first = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.test/1"},
        )
        assert first[0] == 202
        second = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.test/2"},
        )
        assert second[0] == 429
        assert json_data(second[2])["error"]["code"] == "rate_limited"
    finally:
        bridge.stop()


def test_shutdown_waits_for_active_request(loop_runner):
    service = FakeService()
    service.sleep_seconds = 0.15
    bridge = make_bridge(loop_runner.loop, service, action_timeout=1.0)
    response = {}

    def worker():
        try:
            response["status"] = call(bridge, "GET", "/api/v1/settings")[0]
        except Exception as exc:  # noqa: BLE001
            response["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.03)
    try:
        bridge.stop()
    finally:
        thread.join(timeout=3)
    assert thread.is_alive() is False
    assert response.get("status") == 200
    assert bridge.running is False


def test_real_extension_service_integration(loop_runner, tmp_path):
    class Engine:
        def __init__(self):
            self.session_id = "session"
            self.state = STATE_IDLE
            self.is_idle = True
            self.is_paused = False
            self.is_shutting_down = False
            self.config = {}
            self.jobs = []

        def ffmpeg_available(self):
            return True

        async def add_job(self, job, *, auto_start=False, expected_session_id=None):
            self.jobs.append(job)
            if auto_start and self.is_idle:
                self.is_idle = False
                self.state = "running"
            return "queued"

    class Client:
        def extract(self, url, referer=None):
            return VideoInfo(
                url=url,
                title="Video",
                formats=[
                    VideoFormat(format_id="v", type=VIDEO, ext="mp4", height=720),
                    VideoFormat(format_id="a", type=AUDIO, ext="m4a", acodec="mp4a"),
                ],
            )

    engine = Engine()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    service = ExtensionService(
        engine=engine,
        client=Client(),
        get_download_path=lambda: str(downloads),
        update_download_path=lambda path: True,
        get_app_version=lambda: "1.6.1",
        config={},
        ffmpeg_available=lambda: True,
    )
    bridge = BridgeServer(
        service,
        token=TOKEN,
        allowed_origins={ORIGIN},
        app_version="1.6.1",
        loop=loop_runner.loop,
        port=0,
    )
    bridge.start()
    try:
        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.test/video"},
        )
        assert status == 202
        resolve_id = json_data(raw)["data"]["resolve_id"]

        completed = None
        for _ in range(100):
            status, _, raw = call(
                bridge,
                "GET",
                f"/api/v1/resolve/{resolve_id}",
            )
            data = json_data(raw)["data"]
            if data["status"] == "completed":
                completed = data
                break
            time.sleep(0.02)
        assert completed is not None
        choice_id = completed["formats"][0]["choice_id"]

        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/enqueue",
            body={
                "session_id": completed["session_id"],
                "choice_id": choice_id,
                "auto_start": True,
            },
            extra_headers={"Idempotency-Key": "real-op"},
        )
        assert status == 200
        assert json_data(raw)["data"]["started"] is True
        assert len(engine.jobs) == 1
    finally:
        bridge.stop()
        loop_runner.run(service.shutdown())
