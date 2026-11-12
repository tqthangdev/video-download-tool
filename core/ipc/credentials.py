"""Short-lived cookie credentials for extension resolve/download jobs.

Cookie values never enter config, the database, logs, or HTTP responses. The
only persisted representation is a random-named, owner-only Netscape cookie
file inside the app's runtime credentials directory.
"""

from __future__ import annotations

import math
import os
import stat
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from core.ipc.models import (
    ERROR_COOKIE_PARTITIONED,
    ERROR_INVALID_COOKIE,
    BridgeError,
)
from core.utils import get_user_data_dir

MAX_COOKIE_COUNT = 200
MAX_COOKIE_BYTES = 32 * 1024
MAX_COOKIE_NAME = 256
MAX_COOKIE_VALUE = 4096
MAX_COOKIE_PATH = 1024
JOB_CREDENTIAL_TTL_SECONDS = 7 * 24 * 60 * 60
ORPHAN_CREDENTIAL_TTL_SECONDS = 24 * 60 * 60
# Kept for callers/tests that still use the original name.
CREDENTIAL_TTL_SECONDS = ORPHAN_CREDENTIAL_TTL_SECONDS
COOKIE_SUFFIX = ".cookies"


def _host(value: str | None) -> str:
    try:
        return (urlsplit(str(value or "")).hostname or "").lower()
    except ValueError:
        return ""


def _has_control_characters(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def normalize_origin(value: str | None) -> str:
    """Return a strict scheme://host[:port] origin, or raise ValueError."""
    text = str(value or "").strip()
    if not text or len(text) > 2048 or _has_control_characters(text):
        raise ValueError("Invalid website origin")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid website origin") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid website origin")
    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 80 if parsed.scheme == "http" else 443
    if port is not None and port != default_port:
        host = f"{host}:{port}"
    return f"{parsed.scheme}://{host}"


def origin_for_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(str(value))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        return normalize_origin(
            f"{parsed.scheme}://{parsed.netloc}"
        )
    except (ValueError, TypeError):
        return None


def _safe_root(root: Path) -> Path:
    return Path(root).resolve()


def validate_credential_path(
    path: str | Path | None,
    root: Path,
    *,
    require_exists: bool = True,
) -> Path | None:
    """Validate a Netscape credential file without following symlinks."""
    if not path:
        return None
    raw = os.fspath(path)
    if "\x00" in raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    if candidate.suffix != COOKIE_SUFFIX:
        return None
    try:
        root_path = _safe_root(root)
        if _safe_root(candidate.parent) != root_path:
            return None
        if candidate.is_symlink():
            return None
        if require_exists:
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode):
                return None
            if os.name != "nt":
                mode = stat.S_IMODE(info.st_mode)
                if mode & 0o077 or not (mode & 0o400):
                    return None
        return candidate
    except (OSError, ValueError):
        return None


def _domain_matches(host: str, domain: str, host_only: bool) -> bool:
    if not host or not domain:
        return False
    if host == domain:
        return True
    return not host_only and host.endswith(f".{domain}")


def validate_cookie_payload(
    cookies,
    source_url: str,
    referer: str | None = None,
) -> list[dict]:
    """Validate and normalize Chrome cookie records for one source request."""
    if cookies is None:
        return []
    if not isinstance(cookies, list):
        raise BridgeError(ERROR_INVALID_COOKIE, "cookies must be an array", 400)
    if len(cookies) > MAX_COOKIE_COUNT:
        raise BridgeError(ERROR_INVALID_COOKIE, "Too many cookies", 413)

    allowed_hosts = {host for host in (_host(source_url), _host(referer)) if host}
    if not allowed_hosts:
        raise BridgeError(ERROR_INVALID_COOKIE, "A valid HTTP source is required", 400)

    normalized: list[dict] = []
    total_bytes = 0
    now = time.time()

    for raw in cookies:
        if not isinstance(raw, dict):
            raise BridgeError(ERROR_INVALID_COOKIE, "Invalid cookie record", 400)
        if raw.get("partitionKey"):
            raise BridgeError(
                ERROR_COOKIE_PARTITIONED,
                "Partitioned cookies are not supported",
                400,
            )

        domain = str(raw.get("domain") or "").strip().lower().lstrip(".")
        name = str(raw.get("name") or "")
        value = str(raw.get("value") or "")
        path = str(raw.get("path") or "/").strip() or "/"
        host_only = bool(raw.get("hostOnly", False))

        if not domain or not name:
            raise BridgeError(ERROR_INVALID_COOKIE, "Cookie domain/name is missing", 400)
        # The referer can be a different host (page vs. media URL); accept the
        # cookie only if it matches one of the validated source hosts.
        if not any(
            _domain_matches(host, domain, host_only) for host in allowed_hosts
        ):
            raise BridgeError(
                ERROR_INVALID_COOKIE,
                "Cookie domain does not match the source website",
                400,
            )
        if len(name) > MAX_COOKIE_NAME or len(value) > MAX_COOKIE_VALUE:
            raise BridgeError(ERROR_INVALID_COOKIE, "Cookie field is too large", 413)
        if len(path) > MAX_COOKIE_PATH or not path.startswith("/"):
            raise BridgeError(ERROR_INVALID_COOKIE, "Invalid cookie path", 400)
        if any(_has_control_characters(field) for field in (domain, name, value, path)):
            raise BridgeError(ERROR_INVALID_COOKIE, "Invalid cookie characters", 400)

        expiration = raw.get("expirationDate")
        if expiration is not None:
            try:
                expiration = float(expiration)
            except (TypeError, ValueError) as exc:
                raise BridgeError(ERROR_INVALID_COOKIE, "Invalid cookie expiry", 400) from exc
            if not math.isfinite(expiration):
                raise BridgeError(ERROR_INVALID_COOKIE, "Invalid cookie expiry", 400)
            if expiration <= now:
                continue

        item = {
            "domain": domain,
            "host_only": host_only,
            "http_only": bool(raw.get("httpOnly", False)),
            "secure": bool(raw.get("secure", False)),
            "path": path,
            "name": name,
            "value": value,
            "expiration": int(expiration) if expiration is not None else 0,
        }
        total_bytes += len(name.encode("utf-8")) + len(value.encode("utf-8")) + len(path)
        if total_bytes > MAX_COOKIE_BYTES:
            raise BridgeError(ERROR_INVALID_COOKIE, "Cookie payload is too large", 413)
        normalized.append(item)

    return normalized


class CredentialStore:
    """Owner-only Netscape cookie files with bounded lifetime."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else (
            get_user_data_dir() / "credentials"
        )
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.root, 0o700)
            except OSError:
                pass

    def create(self, cookies: list[dict]) -> Path | None:
        if not cookies:
            return None
        path = self.root / f"{uuid.uuid4().hex}{COOKIE_SUFFIX}"
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("# Netscape HTTP Cookie File\n")
                handle.write("# Generated by Video Download Tool; short-lived credential.\n")
                for cookie in cookies:
                    domain = cookie["domain"]
                    if not cookie["host_only"]:
                        domain = f".{domain}"
                    if cookie["http_only"]:
                        domain = f"#HttpOnly_{domain}"
                    handle.write(
                        "\t".join(
                            [
                                domain,
                                "FALSE" if cookie["host_only"] else "TRUE",
                                cookie["path"],
                                "TRUE" if cookie["secure"] else "FALSE",
                                str(cookie["expiration"]),
                                cookie["name"],
                                cookie["value"],
                            ]
                        )
                        + "\n"
                    )
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                os.chmod(path, 0o600)
            return path
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def validate_path(
        self,
        path: str | Path | None,
        *,
        require_exists: bool = True,
    ) -> Path | None:
        return validate_credential_path(
            path,
            self.root,
            require_exists=require_exists,
        )

    @staticmethod
    def path_key(path: str | Path) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(path)))

    def delete(self, path: str | Path | None) -> None:
        candidate = self.validate_path(path, require_exists=False)
        if candidate is None:
            return
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass

    def cleanup_orphans(
        self,
        max_age: float = ORPHAN_CREDENTIAL_TTL_SECONDS,
        *,
        referenced_paths=(),
    ) -> int:
        """Remove unreferenced credential files older than the orphan TTL."""
        referenced = {
            self.path_key(path)
            for path in referenced_paths
            if self.validate_path(path, require_exists=False) is not None
        }
        cutoff = time.time() - max(0.0, float(max_age))
        removed = 0
        try:
            candidates = list(self.root.glob(f"*{COOKIE_SUFFIX}"))
        except OSError:
            return 0
        for path in candidates:
            try:
                if path.is_symlink():
                    continue
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                if self.path_key(path) in referenced:
                    continue
                if info.st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed
