"""API v1 contracts and in-memory stores for the extension bridge.

This module deliberately has no HTTP or Qt dependency. BridgeServer will own
transport/auth; ExtensionService will own the async lifecycle.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from core.download.format_selector import FormatChoice, VideoInfo

RESOLVE_PENDING = "pending"
RESOLVE_PROCESSING = "processing"
RESOLVE_COMPLETED = "completed"
RESOLVE_FAILED = "failed"
RESOLVE_EXPIRED = "expired"
RESOLVE_CANCELLED = "cancelled"

RESOLVE_TTL_SECONDS = 10 * 60
MAX_RESOLVE_SESSIONS = 50
OPERATION_TTL_SECONDS = 10 * 60

ERROR_INVALID_REQUEST = "invalid_request"
ERROR_INVALID_URL = "invalid_url"
ERROR_INVALID_ORIGIN = "invalid_origin"
ERROR_CREDENTIAL_REVOKED = "credential_revoked"
ERROR_INVALID_COOKIE = "invalid_cookie"
ERROR_COOKIE_PARTITIONED = "cookie_partitioned"
ERROR_COOKIE_STORAGE = "cookie_storage_failed"
ERROR_UNAUTHORIZED = "unauthorized"
ERROR_ORIGIN_DENIED = "origin_denied"
ERROR_PORT_IN_USE = "port_in_use"
ERROR_TIMEOUT = "timeout"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_RESOLVE_NOT_FOUND = "resolve_not_found"
ERROR_RESOLVE_EXPIRED = "resolve_expired"
ERROR_RESOLVE_FAILED = "resolve_failed"
ERROR_TOO_MANY_RESOLVES = "too_many_resolves"
ERROR_CHOICE_NOT_FOUND = "choice_not_found"
ERROR_ENGINE_PAUSED = "engine_paused"
ERROR_ENGINE_STOPPING = "engine_stopping"
ERROR_ENGINE_UNAVAILABLE = "engine_unavailable"
ERROR_SHUTTING_DOWN = "shutting_down"
ERROR_SESSION_CHANGED = "session_changed"
ERROR_IDEMPOTENCY_CONFLICT = "idempotency_conflict"
ERROR_PATH_INVALID = "path_invalid"
ERROR_DUPLICATE = "duplicate"
ERROR_INTERNAL = "internal_error"


class BridgeError(Exception):
    """Stable error returned to the extension; never includes a traceback."""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
        }


@dataclass(frozen=True)
class ChoiceView:
    """Public, opaque representation of one FormatChoice."""

    choice_id: str
    type: str
    container: str
    label: str
    size: Optional[int] = None

    @classmethod
    def from_choice(cls, choice_id: str, choice: FormatChoice) -> "ChoiceView":
        return cls(
            choice_id=choice_id,
            type=choice.type,
            container=choice.output_ext,
            label=choice.label,
            size=choice.filesize,
        )

    def to_dict(self) -> dict:
        return {
            "choice_id": self.choice_id,
            "type": self.type,
            "container": self.container,
            "label": self.label,
            "size": self.size,
        }


@dataclass
class ResolveSession:
    """One asynchronous resolve operation and its private choice mapping."""

    resolve_id: str
    session_id: str
    url: str
    referer: Optional[str] = None
    status: str = RESOLVE_PENDING
    created_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None
    info: Optional[VideoInfo] = None
    choices: list[FormatChoice] = field(default_factory=list)
    choice_map: dict[str, FormatChoice] = field(default_factory=dict)
    choice_views: dict[str, ChoiceView] = field(default_factory=dict)
    error: Optional[BridgeError] = None
    cookie_file: Optional[str] = None

    def complete(
        self,
        info: VideoInfo,
        choices: list[FormatChoice],
        *,
        ttl: float = RESOLVE_TTL_SECONDS,
    ) -> None:
        self.info = info
        self.choices = list(choices)
        self.choice_map.clear()
        self.choice_views.clear()
        for choice in self.choices:
            choice_id = f"c_{uuid.uuid4().hex}"
            self.choice_map[choice_id] = choice
            self.choice_views[choice_id] = ChoiceView.from_choice(choice_id, choice)
        self.status = RESOLVE_COMPLETED
        self.error = None
        self.expires_at = time.time() + ttl

    def fail(self, error: BridgeError) -> None:
        self.status = RESOLVE_FAILED
        self.error = error
        self.expires_at = time.time() + RESOLVE_TTL_SECONDS

    def cancel(self) -> None:
        self.status = RESOLVE_CANCELLED
        self.error = None
        self.expires_at = time.time() + RESOLVE_TTL_SECONDS

    def expire(self) -> None:
        self.status = RESOLVE_EXPIRED
        self.error = BridgeError(
            ERROR_RESOLVE_EXPIRED, "Resolve session has expired", 410
        )
        self.expires_at = None

    def is_expired(self, now: Optional[float] = None) -> bool:
        return self.expires_at is not None and (now or time.time()) >= self.expires_at

    def choice(self, choice_id: str) -> Optional[FormatChoice]:
        return self.choice_map.get(choice_id)

    def public_view(self) -> dict:
        data: dict[str, Any] = {"status": self.status}
        if self.status == RESOLVE_COMPLETED and self.info is not None:
            data.update(
                {
                    "session_id": self.session_id,
                    "title": self.info.title,
                    "thumbnail": self.info.thumbnail,
                    "is_live": self.info.is_live,
                    "formats": [view.to_dict() for view in self.choice_views.values()],
                }
            )
        elif self.error is not None:
            data["error"] = {
                "code": self.error.code,
                "message": self.error.message,
            }
        return data


class ResolveStore:
    """In-memory resolve sessions with TTL and a bounded size."""

    def __init__(
        self,
        *,
        ttl: float = RESOLVE_TTL_SECONDS,
        max_sessions: int = MAX_RESOLVE_SESSIONS,
    ):
        self.ttl = ttl
        self.max_sessions = max(1, int(max_sessions))
        self._sessions: dict[str, ResolveSession] = {}
        self._lock = threading.RLock()

    def create(
        self,
        session_id: str,
        url: str,
        referer: Optional[str] = None,
    ) -> ResolveSession:
        now = time.time()
        with self._lock:
            self._cleanup_locked(now)
            if len(self._sessions) >= self.max_sessions:
                oldest = min(
                    self._sessions.values(),
                    key=lambda entry: entry.created_at,
                )
                self._sessions.pop(oldest.resolve_id, None)
            session = ResolveSession(
                resolve_id=uuid.uuid4().hex,
                session_id=session_id,
                url=url,
                referer=referer,
                created_at=now,
            )
            self._sessions[session.resolve_id] = session
            return session

    def get(self, resolve_id: str) -> Optional[ResolveSession]:
        now = time.time()
        with self._lock:
            session = self._sessions.get(resolve_id)
            if session is None:
                return None
            if session.is_expired(now) and session.status in (
                RESOLVE_COMPLETED,
                RESOLVE_FAILED,
                RESOLVE_CANCELLED,
            ):
                session.expire()
            return session

    def remove(self, resolve_id: str) -> Optional[ResolveSession]:
        with self._lock:
            return self._sessions.pop(resolve_id, None)

    def sessions(self) -> list[ResolveSession]:
        with self._lock:
            return list(self._sessions.values())

    def cleanup(self) -> None:
        with self._lock:
            self._cleanup_locked(time.time())

    def _cleanup_locked(self, now: float) -> None:
        for resolve_id, session in list(self._sessions.items()):
            if session.expires_at is not None and now >= session.expires_at:
                self._sessions.pop(resolve_id, None)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


@dataclass(frozen=True)
class EnqueueResult:
    """Public result of an enqueue operation.

    `operation_id` is the client's Idempotency-Key. `job_id` is a UUID exposed
    by the API; the internal integer Job.id and job.key stay private.
    """

    operation_id: str
    job_id: str
    result: str
    started: bool
    job_key: str = ""

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "result": self.result,
            "started": self.started,
        }


class OperationStore:
    """Idempotency-Key -> EnqueueResult, memory only and TTL bounded."""

    def __init__(self, *, ttl: float = OPERATION_TTL_SECONDS):
        self.ttl = ttl
        self._entries: dict[str, tuple[float, EnqueueResult, Optional[str]]] = {}
        self._lock = threading.RLock()

    def get(
        self,
        operation_id: str,
        fingerprint: Optional[str] = None,
    ) -> Optional[EnqueueResult]:
        if not operation_id:
            return None
        now = time.time()
        with self._lock:
            entry = self._entries.get(operation_id)
            if entry is None:
                return None
            deadline, result, stored_fingerprint = entry
            if now >= deadline:
                self._entries.pop(operation_id, None)
                return None
            if (
                fingerprint is not None
                and stored_fingerprint is not None
                and fingerprint != stored_fingerprint
            ):
                raise BridgeError(
                    ERROR_IDEMPOTENCY_CONFLICT,
                    "Idempotency-Key was already used with a different request",
                    409,
                )
            return result

    def put(
        self,
        operation_id: str,
        result: EnqueueResult,
        fingerprint: Optional[str] = None,
    ) -> None:
        if not operation_id:
            return
        with self._lock:
            self._entries[operation_id] = (
                time.time() + self.ttl,
                result,
                fingerprint,
            )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def new_job_id() -> str:
    """A public API job id; unrelated to the internal integer Job.id."""
    return uuid.uuid4().hex


def validate_operation_id(value: str) -> str:
    """Bound the client-provided Idempotency-Key before storing it."""
    value = str(value or "").strip()
    if not value:
        raise BridgeError(ERROR_INVALID_REQUEST, "Idempotency-Key is required")
    if len(value) > 128:
        raise BridgeError(ERROR_INVALID_REQUEST, "Idempotency-Key is too long")
    return value
