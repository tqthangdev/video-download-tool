from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

import pytest
import requests
from urllib3.util import parse_url

from core.download.format_selector import AUDIO, VIDEO, VideoFormat, VideoInfo
from core.engine import STATE_IDLE
from core.ipc.bridge import BridgeServer
from core.ipc.extension_service import ExtensionService
from core.ipc.url_policy import validate_public_url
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


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://example.com/", "http://example.com/"),
        ("https://sub.example.com/path?token=x#frag", "https://sub.example.com/path?token=x#frag"),
        ("https://example.com./", "https://example.com/"),
        ("https://xn--bcher-kva.example/", "https://xn--bcher-kva.example/"),
        ("http://8.8.8.8/", "http://8.8.8.8/"),
        ("http://faß.de/", "http://xn--fa-hia.de/"),
        ("http://example。com/", "http://example.com/"),
        ("http://example．com/", "http://example.com/"),
        ("http://example｡com/", "http://example.com/"),
        ("http://例え.テスト/", "http://xn--r8jz45g.xn--zckzah/"),
        ("http://EXAMPLE.COM./", "http://example.com/"),
        ("http://[2001:4860:4860::8888]/", "http://[2001:4860:4860::8888]/"),
    ],
)
def test_url_policy_canonicalizes_hostname_and_matches_client(url, expected):
    canonical = validate_public_url(url)
    assert canonical == expected
    prepared = requests.Request("GET", canonical).prepare()
    assert parse_url(prepared.url).host == parse_url(expected).host


def test_url_policy_preserves_signed_path_and_query():
    canonical = validate_public_url(
        "https://example.com./media%20clip?token=a%2Fb&sig=keep#frag"
    )
    assert canonical == "https://example.com/media%20clip?token=a%2Fb&sig=keep#frag"


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/video.mp4",
        "data:video/mp4;base64,AAAA",
        "javascript:alert(1)",
        "ftp://example.com/video.mp4",
        "http://",
        "http:///video.mp4",
        "http://user:pass@example.com/video.mp4",
        "http://example.com:",
        "http://example.com:0/",
        "http://example.com:99999/",
        "http://example.com:bad/",
        "http://example.com\\@evil/",
        "http://127.0.0.1/video.mp4",
        "http://10.0.0.1/video.mp4",
        "http://100.64.0.1/video.mp4",
        "http://169.254.1.1/video.mp4",
        "http://192.168.1.1/video.mp4",
        "http://224.0.0.1/video.mp4",
        "http://[::1]/video.mp4",
        "http://[fc00::1]/video.mp4",
        "http://[fe80::1]/video.mp4",
        "http://[::ffff:127.0.0.1]/video.mp4",
        "http://[::ffff:8.8.8.8]/video.mp4",
        "http://2130706433/video.mp4",
        "http://0x7f000001/video.mp4",
        "http://0177.0.0.1/video.mp4",
        "http://127.1/video.mp4",
        "http://localhost/video.mp4",
        "http://foo.localhost/video.mp4",
        "http://xn--/video.mp4",
        "http://-bad.example/video.mp4",
        "http://bad-.example/video.mp4",
        "http://a..b/video.mp4",
        "http://example.com/\x01video.mp4",
        "https://example.com/" + ("a" * 5000),
    ],
)
def test_url_policy_rejects_unsafe_or_ambiguous_urls(url):
    with pytest.raises(ValueError):
        validate_public_url(url)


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

        status, headers, raw = call(
            bridge,
            "GET",
            "/api/v1/settings",
            origin="chrome-extension://wrong",
        )
        assert status == 403
        assert json_data(raw)["error"]["code"] == "origin_denied"
        assert "Access-Control-Allow-Origin" not in headers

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


def test_origin_and_extension_origin_must_agree(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    host = f"127.0.0.1:{bridge.port}"

    def request(origin: str | None, fallback: str | None):
        lines = [
            "GET /api/v1/health HTTP/1.1",
            f"Host: {host}",
        ]
        if origin is not None:
            lines.append(f"Origin: {origin}")
        if fallback is not None:
            lines.append(f"X-VDT-Extension-Origin: {fallback}")
        lines.append("Connection: close")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    try:
        assert raw_request(bridge, request(ORIGIN, None))[0] == 200
        assert raw_request(bridge, request(ORIGIN, ORIGIN))[0] == 200
        assert raw_request(bridge, request(ORIGIN, "https://attacker.example"))[0] == 403
        assert raw_request(bridge, request(ORIGIN, ""))[0] == 403
        assert raw_request(bridge, request("https://attacker.example", ORIGIN))[0] == 403
        assert raw_request(bridge, request(None, ORIGIN))[0] == 200
        assert raw_request(bridge, request(None, "https://attacker.example"))[0] == 403

        duplicate_fallback = (
            "GET /api/v1/health HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            f"X-VDT-Extension-Origin: {ORIGIN}\r\n"
            f"X-VDT-Extension-Origin: {ORIGIN}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        assert raw_request(bridge, duplicate_fallback)[0] == 403

        duplicate_origin = (
            "GET /api/v1/health HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            f"Origin: {ORIGIN}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        assert raw_request(bridge, duplicate_origin)[0] == 403
    finally:
        bridge.stop()


def test_host_header_is_exact_and_unique(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    expected = f"127.0.0.1:{bridge.port}"

    def request(host_lines: str, extra: str = "") -> bytes:
        return (
            "GET /api/v1/health HTTP/1.1\r\n"
            f"{host_lines}"
            f"Origin: {ORIGIN}\r\n"
            f"{extra}"
            "Connection: close\r\n\r\n"
        ).encode("ascii")

    try:
        status, _ = raw_request(
            bridge,
            request(f"Host: {expected}\r\n"),
        )
        assert status == 200

        for host_lines in (
            "",
            "Host: localhost:47821\r\n",
            "Host: attacker.example:47821\r\n",
            f"Host: 127.0.0.1:{bridge.port + 1}\r\n",
            f"Host: {expected}@evil.example\r\n",
            f"Host: {expected}\r\nHost: {expected}\r\n",
        ):
            status, body = raw_request(bridge, request(host_lines))
            assert status == 403, (host_lines, body)

        status, _ = raw_request(
            bridge,
            request(
                f"Host: {expected}\r\n",
                "X-Forwarded-Host: attacker.example\r\n",
            ),
        )
        assert status == 200
    finally:
        bridge.stop()


def test_bridge_rejects_non_loopback_bind():
    with pytest.raises(BridgeError):
        BridgeServer(
            FakeService(),
            token=TOKEN,
            allowed_origins={ORIGIN},
            host="0.0.0.0",
            port=0,
        )


def test_framing_errors_close_connection(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    host = f"127.0.0.1:{bridge.port}"
    health = (
        f"GET /api/v1/health HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Origin: {ORIGIN}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")

    def exchange(payload: bytes, timeout=2.0) -> bytes:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=2) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload)
            chunks = []
            try:
                while True:
                    chunk = sock.recv(8192)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except socket.timeout:
                pass
        return b"".join(chunks)

    try:
        duplicate_length = (
            f"POST /api/v1/resolve HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            f"X-VDT-Token: {TOKEN}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n"
            "Content-Length: 2\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii") + b"{}" + health
        response = exchange(duplicate_length)
        assert response.startswith(b"HTTP/1.1 400")
        assert b"Connection: close" in response
        assert b"501 Unsupported method" not in response
        assert response.count(b"HTTP/1.1") == 1

        te_payload = (
            f"POST /api/v1/resolve HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            f"X-VDT-Token: {TOKEN}\r\n"
            "Content-Type: application/json\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Content-Length: 2\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii") + b"{}" + health
        response = exchange(te_payload)
        assert response.startswith(b"HTTP/1.1 400")
        assert b"Connection: close" in response
        assert b"501 Unsupported method" not in response
        assert response.count(b"HTTP/1.1") == 1

        oversized = (
            f"POST /api/v1/resolve HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            f"X-VDT-Token: {TOKEN}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 70000\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
        response = exchange(oversized)
        assert response.startswith(b"HTTP/1.1 413")
        assert b"Connection: close" in response

        valid = (
            f"GET /api/v1/health HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            "Connection: keep-alive\r\n\r\n"
            f"GET /api/v1/health HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        response = exchange(valid)
        assert response.count(b"HTTP/1.1 200") == 2
    finally:
        bridge.stop()


def test_old_token_is_rejected_after_regeneration(loop_runner):
    old = make_bridge(loop_runner.loop)
    new = BridgeServer(
        FakeService(),
        token="new-token",
        allowed_origins={ORIGIN},
        loop=loop_runner.loop,
        port=0,
    )
    new.start()
    try:
        status, _, _ = call(new, "GET", "/api/v1/settings", token=TOKEN)
        assert status == 401
        status, _, _ = call(new, "GET", "/api/v1/settings", token="new-token")
        assert status == 200
    finally:
        old.stop()
        new.stop()


def test_token_is_required_and_cannot_be_duplicated(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    expected_host = f"127.0.0.1:{bridge.port}"
    try:
        request = (
            "GET /api/v1/settings HTTP/1.1\r\n"
            f"Host: {expected_host}\r\n"
            f"Origin: {ORIGIN}\r\n"
            f"X-VDT-Token: {TOKEN}\r\n"
            f"X-VDT-Token: {TOKEN}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        status, body = raw_request(bridge, request)
        assert status == 401
        assert json_data(body)["error"]["code"] == ERROR_UNAUTHORIZED
    finally:
        bridge.stop()


def test_non_ascii_token_is_a_normal_auth_failure(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    expected_host = f"127.0.0.1:{bridge.port}"
    prefix = (
        "GET /api/v1/settings HTTP/1.1\r\n"
        f"Host: {expected_host}\r\n"
        f"Origin: {ORIGIN}\r\n"
    ).encode("ascii")
    suffix = b"Connection: close\r\n\r\n"
    try:
        for token in ("é".encode("utf-8"), "😀".encode("utf-8"), b"\xff"):
            status, body = raw_request(
                bridge,
                prefix + b"X-VDT-Token: " + token + b"\r\n" + suffix,
            )
            assert status == 401
            assert json_data(body)["error"]["code"] == ERROR_UNAUTHORIZED
    finally:
        bridge.stop()


def test_resolve_rejects_ambiguous_fields_and_urls(loop_runner):
    bridge = make_bridge(loop_runner.loop)
    try:
        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "http://127.0.0.1/video.mp4"},
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == ERROR_INVALID_URL

        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            raw_body=b'{"url":"https://example.com/a","url":"https://example.com/b"}',
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == "invalid_request"

        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.com/video", "unexpected": True},
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == "invalid_request"

        status, _, raw = call(
            bridge,
            "PUT",
            "/api/v1/settings",
            body={"download_path": "/tmp", "unexpected": True},
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == "invalid_request"

        status, _, raw = call(
            bridge,
            "POST",
            "/api/v1/resolve",
            body={"url": "https://example.com/video"},
            extra_headers={"Content-Type": "application/jsonp"},
        )
        assert status == 400
        assert json_data(raw)["error"]["code"] == "invalid_request"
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
