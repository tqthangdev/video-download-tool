"""Authenticated loopback HTTP bridge for the extension service.

The HTTP handler never contains downloader logic. It validates transport
concerns, hands work to ExtensionService on the application loop, and returns
JSON. The server owns its listening thread; it never creates an event loop or
an executor.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hmac
import inspect
import json
import logging
import re
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from core.ipc.models import (
    ERROR_INVALID_URL,
    ERROR_ENGINE_UNAVAILABLE,
    ERROR_INTERNAL,
    ERROR_INVALID_REQUEST,
    ERROR_ORIGIN_DENIED,
    ERROR_PORT_IN_USE,
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT,
    ERROR_UNAUTHORIZED,
    BridgeError,
)
from core.ipc.url_policy import validate_public_url

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
DEFAULT_PORT = 47821
API_PREFIX = "/api/v1"
MAX_BODY_BYTES = 64 * 1024
DEFAULT_ACTION_TIMEOUT = 10.0
DEFAULT_MAX_CONCURRENT_REQUESTS = 8
DEFAULT_RATE_LIMIT = 120
DEFAULT_RATE_WINDOW = 60.0
REQUEST_SOCKET_TIMEOUT = 10.0
_RESOLVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CORS_HEADERS = (
    "Content-Type, X-VDT-Token, X-VDT-Extension-Origin, Idempotency-Key"
)
_CORS_METHODS = "GET, POST, PUT, DELETE, OPTIONS"


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class BridgeServer:
    """Threaded loopback HTTP server with authentication and strict CORS."""

    def __init__(
        self,
        service,
        *,
        token: str,
        allowed_origins: Iterable[str] = (),
        app_version: str = "",
        open_callback: Optional[Callable[[], object]] = None,
        host: str = HOST,
        port: int = DEFAULT_PORT,
        loop=None,
        allow_no_origin: bool = False,
        max_body_bytes: int = MAX_BODY_BYTES,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        action_timeout: float = DEFAULT_ACTION_TIMEOUT,
        rate_limit: int = DEFAULT_RATE_LIMIT,
        rate_window: float = DEFAULT_RATE_WINDOW,
    ):
        origins = []
        for origin in allowed_origins or ():
            value = str(origin or "").strip()
            if value:
                origins.append(value)
        if any("*" in origin for origin in origins):
            raise BridgeError(
                ERROR_ORIGIN_DENIED,
                "Wildcard origins are not allowed",
                403,
            )

        self._service = service
        self._token = str(token or "")
        self._allowed_origins = frozenset(origins)
        self._app_version = str(app_version or "")
        self._open_callback = open_callback
        host = str(host or "").strip()
        if host != HOST:
            raise BridgeError(
                ERROR_ORIGIN_DENIED,
                "Bridge must bind to 127.0.0.1",
                503,
            )
        self._host = host
        self._requested_port = int(port)
        self._loop = loop
        self._allow_no_origin = bool(allow_no_origin)
        self._max_body_bytes = max(1, int(max_body_bytes))
        self._max_concurrent_requests = max(1, int(max_concurrent_requests))
        self._action_timeout = max(0.001, float(action_timeout))
        self._rate_limit = max(0, int(rate_limit))
        self._rate_window = max(0.001, float(rate_window))

        self._lock = threading.RLock()
        self._server: Optional[_BoundedThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._bound_port = 0
        self._accepting = False
        self._running = False
        self._loop_thread_id: Optional[int] = None
        self._rate_lock = threading.Lock()
        self._rate_hits: deque[float] = deque()
        self._shutdown_leftovers: tuple[threading.Thread, ...] = ()
        self._shutdown_server_alive = False

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def running(self) -> bool:
        return self._running

    @property
    def allowed_origins(self) -> frozenset[str]:
        return self._allowed_origins

    @property
    def allow_no_origin(self) -> bool:
        return self._allow_no_origin

    @property
    def shutdown_leftovers(self) -> tuple[threading.Thread, ...]:
        """Threads that outlived the bounded shutdown join (diagnostics)."""
        return self._shutdown_leftovers

    @property
    def shutdown_server_alive(self) -> bool:
        return self._shutdown_server_alive

    def start(self) -> int:
        """Start listening; returns the bound port. Idempotent while running."""
        with self._lock:
            if self._running:
                return self._bound_port
            if not self._token:
                raise BridgeError(
                    ERROR_UNAUTHORIZED,
                    "Bridge token is not configured",
                    503,
                )
            if not self._allowed_origins and not self._allow_no_origin:
                raise BridgeError(
                    ERROR_ORIGIN_DENIED,
                    "No allowed extension origin is configured",
                    503,
                )
            if self._loop is None:
                self._loop = asyncio.get_event_loop()
            self._loop_thread_id = threading.get_ident()

            try:
                server = _BoundedThreadingHTTPServer(
                    (self._host, self._requested_port),
                    _BridgeRequestHandler,
                    bridge=self,
                    max_concurrent=self._max_concurrent_requests,
                )
            except OSError as exc:
                raise BridgeError(
                    ERROR_PORT_IN_USE,
                    f"Could not bind {self._host}:{self._requested_port}",
                    503,
                ) from exc

            self._server = server
            self._bound_port = int(server.server_address[1])
            self._accepting = True
            self._running = True
            thread = threading.Thread(
                target=server.serve_forever,
                name="vdt-http-bridge",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        logger.info("[bridge] listening on %s:%s", self._host, self._bound_port)
        return self._bound_port

    def stop_accepting(self) -> None:
        """Stop accepting new requests while existing handlers may finish."""
        with self._lock:
            if not self._accepting:
                return
            self._accepting = False
            server = self._server
        if server is not None:
            server.shutdown()

    def stop(self) -> None:
        """Stop accepting, close the socket, and join threads with a bound."""
        self.stop_accepting()
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._running = False
            self._accepting = False

        join_timeout = max(0.5, min(2.0, float(self._action_timeout)))
        leftovers = ()
        if server is not None:
            server.server_close()
            leftovers = server.join_handlers(join_timeout)
        server_alive = False
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)
            server_alive = thread.is_alive()
            if server_alive:
                logger.warning(
                    "[bridge] server thread is still alive after %.1fs", join_timeout
                )
        self._shutdown_leftovers = leftovers
        self._shutdown_server_alive = server_alive
        if leftovers or server_alive:
            logger.warning(
                "[bridge] stopped with %d handler thread(s) still alive: %s",
                len(leftovers),
                ", ".join(item.name for item in leftovers) or "server thread",
            )
        else:
            logger.info("[bridge] stopped cleanly")
        self._bound_port = 0

    def _rate_allow(self) -> bool:
        if self._rate_limit <= 0:
            return True
        now = time.monotonic()
        with self._rate_lock:
            while self._rate_hits and now - self._rate_hits[0] > self._rate_window:
                self._rate_hits.popleft()
            if len(self._rate_hits) >= self._rate_limit:
                return False
            self._rate_hits.append(now)
            return True

    def _call_service(self, coro):
        """Run one service coroutine on qasync and never cancel it on timeout."""
        if self._loop is None or not self._loop.is_running():
            coro.close()
            raise BridgeError(
                ERROR_ENGINE_UNAVAILABLE,
                "Application loop is not running",
                503,
            )
        if self._loop_thread_id == threading.get_ident():
            coro.close()
            raise BridgeError(
                ERROR_INTERNAL,
                "Cannot block on the application loop",
                500,
            )
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except Exception as exc:  # noqa: BLE001
            coro.close()
            raise BridgeError(ERROR_INTERNAL, "Could not schedule operation", 500) from exc

        try:
            return future.result(timeout=self._action_timeout)
        except concurrent.futures.TimeoutError:
            # Let the operation continue. For enqueue this is essential: the
            # service stores the Idempotency-Key result, so a client retry with
            # the same key is safe and never creates a second job.
            future.add_done_callback(self._consume_future)
            raise BridgeError(ERROR_TIMEOUT, "Bridge operation timed out", 504)
        except concurrent.futures.CancelledError as exc:
            raise BridgeError(ERROR_INTERNAL, "Bridge operation was cancelled", 500) from exc

    @staticmethod
    def _consume_future(future) -> None:
        try:
            future.exception()
        except BaseException:
            pass

    async def _open_app(self):
        if self._open_callback is None:
            raise BridgeError(
                ERROR_ENGINE_UNAVAILABLE,
                "Open callback is not configured",
                503,
            )
        result = self._open_callback()
        if inspect.isawaitable(result):
            await result
        return result

    def _health_data(self) -> dict:
        return {
            "app": "video-download-tool",
            "version": self._app_version,
            "api_version": 1,
            "status": "ready",
        }


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard concurrent-handler limit."""

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, handler_class, *, bridge, max_concurrent):
        self.bridge = bridge
        self._slots = threading.BoundedSemaphore(max_concurrent)
        self._handler_lock = threading.Lock()
        self._handler_threads: set[threading.Thread] = set()
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address):
        if not self.bridge._accepting:
            self.close_request(request)
            return
        self._slots.acquire()
        thread = threading.Thread(
            target=self._run_handler,
            args=(request, client_address),
            name="vdt-http-handler",
            daemon=True,
        )
        with self._handler_lock:
            self._handler_threads.add(thread)
        try:
            thread.start()
        except Exception:
            with self._handler_lock:
                self._handler_threads.discard(thread)
            self._slots.release()
            raise

    def _run_handler(self, request, client_address):
        try:
            self.process_request_thread(request, client_address)
        finally:
            self._slots.release()
            with self._handler_lock:
                self._handler_threads.discard(threading.current_thread())

    def join_handlers(self, timeout: float):
        """Join tracked handler threads; return the ones still alive."""
        with self._handler_lock:
            threads = list(self._handler_threads)
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        with self._handler_lock:
            return tuple(
                thread for thread in self._handler_threads if thread.is_alive()
            )


class _BridgeRequestHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_SOCKET_TIMEOUT
    protocol_version = "HTTP/1.1"
    server_version = "VDT"
    sys_version = ""

    @property
    def bridge(self) -> BridgeServer:
        return self.server.bridge

    # Never let the default logger write request lines (which can contain
    # signed URLs) or headers.
    def log_message(self, _format, *_args):
        return

    def log_error(self, _format, *_args):
        return

    def do_OPTIONS(self):
        self._handle("OPTIONS")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._method_not_allowed("PATCH")

    def do_HEAD(self):
        self._method_not_allowed("HEAD")

    def do_TRACE(self):
        self._method_not_allowed("TRACE")

    def do_CONNECT(self):
        self._method_not_allowed("CONNECT")

    def _method_not_allowed(self, _method):
        self._responded = False
        self._cors_origin = None
        try:
            self._validate_host_and_origin()
        except BridgeError as exc:
            self._send_error(exc)
            return
        self._send_error(BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405))

    def _handle(self, method: str):
        self._responded = False
        self._cors_origin: Optional[str] = None
        try:
            self._validate_host_and_origin()
            if method == "OPTIONS":
                self._respond_options()
                return

            path = urlsplit(self.path).path
            if path == f"{API_PREFIX}/health":
                if method != "GET":
                    raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)
                self._send_json(HTTPStatus.OK, self.bridge._health_data())
                return

            self._require_token()
            if method in ("POST", "PUT", "DELETE") and not self.bridge._rate_allow():
                raise BridgeError(ERROR_RATE_LIMITED, "Too many requests", 429)

            if path == f"{API_PREFIX}/resolve":
                if method != "POST":
                    raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)
                body = self._read_json()
                url = body.get("url")
                referer = body.get("referer")
                cookies = body.get("cookies")
                if not isinstance(url, str):
                    raise BridgeError(ERROR_INVALID_REQUEST, "url is required", 400)
                if referer is not None and not isinstance(referer, str):
                    raise BridgeError(ERROR_INVALID_REQUEST, "referer must be a string", 400)
                if set(body) - {"url", "referer", "cookies"}:
                    raise BridgeError(
                        ERROR_INVALID_REQUEST,
                        "Unexpected resolve field",
                        400,
                    )
                if cookies is not None and not isinstance(cookies, list):
                    raise BridgeError(ERROR_INVALID_REQUEST, "cookies must be an array", 400)
                try:
                    url = validate_public_url(url)
                    if referer is not None and referer.strip():
                        referer = validate_public_url(referer)
                    elif referer is not None:
                        referer = None
                except ValueError as exc:
                    raise BridgeError(
                        ERROR_INVALID_URL,
                        "Invalid or unsafe URL",
                        400,
                    ) from exc
                if cookies is None:
                    result = self.bridge._call_service(
                        self.bridge._service.start_resolve(url, referer)
                    )
                else:
                    result = self.bridge._call_service(
                        self.bridge._service.start_resolve(url, referer, cookies)
                    )
                self._send_json(HTTPStatus.ACCEPTED, result)
                return

            match = re.fullmatch(rf"{re.escape(API_PREFIX)}/resolve/([^/]+)", path)
            if match:
                resolve_id = match.group(1)
                if not _RESOLVE_ID_RE.fullmatch(resolve_id):
                    raise BridgeError(ERROR_INVALID_REQUEST, "Invalid resolve id", 400)
                if method == "GET":
                    result = self.bridge._call_service(
                        self.bridge._service.get_resolve(resolve_id)
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                if method == "DELETE":
                    result = self.bridge._call_service(
                        self.bridge._service.cancel_resolve(resolve_id)
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)

            if path == f"{API_PREFIX}/enqueue":
                if method != "POST":
                    raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)
                operation_id = self.headers.get("Idempotency-Key", "").strip()
                if not operation_id:
                    raise BridgeError(
                        ERROR_INVALID_REQUEST,
                        "Idempotency-Key is required",
                        400,
                    )
                body = self._read_json()
                if "path" in body:
                    raise BridgeError(
                        ERROR_INVALID_REQUEST,
                        "enqueue does not accept a download path",
                        400,
                    )
                if set(body) - {"session_id", "choice_id", "auto_start"}:
                    raise BridgeError(
                        ERROR_INVALID_REQUEST,
                        "Unexpected enqueue field",
                        400,
                    )
                session_id = body.get("session_id")
                choice_id = body.get("choice_id")
                auto_start = body.get("auto_start", True)
                if not isinstance(session_id, str) or not session_id:
                    raise BridgeError(ERROR_INVALID_REQUEST, "session_id is required", 400)
                if not isinstance(choice_id, str) or not choice_id:
                    raise BridgeError(ERROR_INVALID_REQUEST, "choice_id is required", 400)
                if not isinstance(auto_start, bool):
                    raise BridgeError(ERROR_INVALID_REQUEST, "auto_start must be boolean", 400)
                result = self.bridge._call_service(
                    self.bridge._service.enqueue(
                        session_id,
                        choice_id,
                        operation_id,
                        auto_start,
                    )
                )
                self._send_json(HTTPStatus.OK, result.to_dict())
                return

            if path == f"{API_PREFIX}/settings":
                if method == "GET":
                    result = self.bridge._call_service(self.bridge._service.get_settings())
                    self._send_json(HTTPStatus.OK, result)
                    return
                if method == "PUT":
                    body = self._read_json()
                    if set(body) - {"download_path"}:
                        raise BridgeError(
                            ERROR_INVALID_REQUEST,
                            "Unexpected settings field",
                            400,
                        )
                    download_path = body.get("download_path")
                    if not isinstance(download_path, str):
                        raise BridgeError(
                            ERROR_INVALID_REQUEST,
                            "download_path is required",
                            400,
                        )
                    result = self.bridge._call_service(
                        self.bridge._service.update_settings(download_path)
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)

            if path == f"{API_PREFIX}/credentials/revoke":
                if method != "POST":
                    raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)
                body = self._read_json()
                if set(body) - {"origin"}:
                    raise BridgeError(
                        ERROR_INVALID_REQUEST,
                        "revoke accepts only an origin",
                        400,
                    )
                origin = body.get("origin")
                if not isinstance(origin, str) or not origin.strip():
                    raise BridgeError(ERROR_INVALID_REQUEST, "origin is required", 400)
                result = self.bridge._call_service(
                    self.bridge._service.revoke_site_credentials(origin)
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == f"{API_PREFIX}/open":
                if method != "POST":
                    raise BridgeError(ERROR_INVALID_REQUEST, "Method not allowed", 405)
                self.bridge._call_service(self.bridge._open_app())
                self._send_json(HTTPStatus.OK, {"result": "opened"})
                return

            raise BridgeError(ERROR_INVALID_REQUEST, "Not found", 404)
        except BridgeError as exc:
            self._send_error(exc)
        except Exception:
            logger.exception("[bridge] unhandled request error")
            self._send_error(BridgeError(ERROR_INTERNAL, "Internal server error", 500))

    def _single_header(self, name: str) -> Optional[str]:
        values = self.headers.get_all(name)
        if values is None:
            return None
        if len(values) != 1:
            return None
        value = values[0]
        if value != value.strip():
            return None
        return value

    def _validate_host_and_origin(self):
        expected_host = (
            f"{self.server.server_address[0]}:{self.server.server_address[1]}"
        )
        hosts = self.headers.get_all("Host")
        if hosts is None or len(hosts) != 1:
            raise BridgeError(ERROR_ORIGIN_DENIED, "Invalid Host header", 403)
        raw_host = hosts[0]
        if raw_host != raw_host.strip() or raw_host.lower() != expected_host.lower():
            raise BridgeError(ERROR_ORIGIN_DENIED, "Invalid Host header", 403)

        origins = self.headers.get_all("Origin")
        if origins is not None and len(origins) != 1:
            raise BridgeError(ERROR_ORIGIN_DENIED, "Invalid Origin header", 403)
        asserted_values = self.headers.get_all("X-VDT-Extension-Origin")
        if asserted_values is not None and len(asserted_values) != 1:
            raise BridgeError(
                ERROR_ORIGIN_DENIED,
                "Invalid extension-origin header",
                403,
            )
        asserted = asserted_values[0].strip() if asserted_values else None
        if asserted_values and asserted != asserted_values[0]:
            raise BridgeError(
                ERROR_ORIGIN_DENIED,
                "Invalid extension-origin header",
                403,
            )

        if origins is not None and origins[0].strip():
            origin = origins[0].strip()
            if origin not in self.bridge.allowed_origins:
                raise BridgeError(ERROR_ORIGIN_DENIED, "Origin is not allowed", 403)
            if asserted is not None and asserted != origin:
                raise BridgeError(
                    ERROR_ORIGIN_DENIED,
                    "Extension origin does not match Origin",
                    403,
                )
            self._cors_origin = origin
            return

        # Chrome extension service workers may omit Origin for host-permission
        # loopback fetches. The background asserts its exact extension origin;
        # content scripts cannot set this header without a preflight.
        if asserted:
            if asserted not in self.bridge.allowed_origins:
                raise BridgeError(
                    ERROR_ORIGIN_DENIED,
                    "Extension origin is not allowed",
                    403,
                )
            self._cors_origin = asserted
            return
        if not self.bridge.allow_no_origin:
            raise BridgeError(ERROR_ORIGIN_DENIED, "Origin is required", 403)

    def _require_token(self):
        provided = self._single_header("X-VDT-Token")
        if not provided:
            raise BridgeError(ERROR_UNAUTHORIZED, "Invalid bridge token", 401)
        try:
            expected = self.bridge._token.encode("ascii")
            supplied = provided.encode("ascii")
        except UnicodeEncodeError as exc:
            raise BridgeError(
                ERROR_UNAUTHORIZED,
                "Invalid bridge token",
                401,
            ) from exc
        if not hmac.compare_digest(expected, supplied):
            raise BridgeError(ERROR_UNAUTHORIZED, "Invalid bridge token", 401)

    def _framing_error(self, message: str, status: int = 400):
        self.close_connection = True
        raise BridgeError(ERROR_INVALID_REQUEST, message, status)

    def _read_json(self, *, allow_empty: bool = False) -> dict:
        if self.headers.get("Transfer-Encoding"):
            self._framing_error("Transfer-Encoding is not supported")

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._framing_error("Content-Type must be application/json")

        raw_length = self._single_header("Content-Length")
        if raw_length is None:
            self._framing_error("Content-Length is required")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._framing_error("Invalid Content-Length")
        if length < 0:
            self._framing_error("Invalid Content-Length")
        if length > self.bridge._max_body_bytes:
            self._framing_error("Request body is too large", 413)
        if length == 0:
            if allow_empty:
                return {}
            self._framing_error("Request body is required")

        data = self.rfile.read(length)
        if len(data) != length:
            self._framing_error("Incomplete request body")
        if not data:
            if allow_empty:
                return {}
            raise BridgeError(ERROR_INVALID_REQUEST, "Request body is required", 400)
        try:
            value = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_keys,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise BridgeError(ERROR_INVALID_REQUEST, "Invalid JSON body", 400) from exc
        if not isinstance(value, dict):
            raise BridgeError(ERROR_INVALID_REQUEST, "JSON body must be an object", 400)
        return value

    def _respond_options(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_common_headers()
        self.send_header("Access-Control-Allow-Methods", _CORS_METHODS)
        self.send_header("Access-Control-Allow-Headers", _CORS_HEADERS)
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()
        self._responded = True

    def _send_common_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Vary", "Origin")
        if self.close_connection:
            self.send_header("Connection", "close")
        if self._cors_origin is not None:
            self.send_header("Access-Control-Allow-Origin", self._cors_origin)

    def _send_json(self, status, data):
        if self._responded:
            return
        body = json.dumps(
            {"ok": status < 400, "data": data if status < 400 else None}
            if status < 400
            else {"ok": False, "error": data},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_common_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._responded = True

    def _send_error(self, error: BridgeError):
        if self._responded:
            return
        body = json.dumps(
            {
                "ok": False,
                "error": {"code": error.code, "message": error.message},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.send_response(int(error.http_status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_common_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._responded = True
