from __future__ import annotations

import os
import stat
import time
from http.cookiejar import MozillaCookieJar
from pathlib import Path

import pytest

from core.download.ytdlp import YtdlpClient
from core.ipc.credentials import CredentialStore, validate_cookie_payload
from core.storage.job_manager import Job
from core.ipc.models import (
    ERROR_COOKIE_PARTITIONED,
    ERROR_INVALID_COOKIE,
    BridgeError,
)


def cookie(**overrides):
    value = {
        "domain": ".example.test",
        "hostOnly": False,
        "httpOnly": True,
        "name": "session",
        "path": "/",
        "secure": True,
        "value": "secret-value",
        "expirationDate": time.time() + 3600,
    }
    value.update(overrides)
    return value


def test_cookie_validation_normalizes_and_filters_expired():
    normalized = validate_cookie_payload(
        [
            cookie(),
            cookie(name="expired", expirationDate=time.time() - 1),
        ],
        "https://www.example.test/video",
        "https://www.example.test/page",
    )
    assert len(normalized) == 1
    assert normalized[0]["domain"] == "example.test"
    assert normalized[0]["host_only"] is False
    assert normalized[0]["secure"] is True


def test_cookie_domain_mismatch_and_partitioned_are_rejected():
    with pytest.raises(BridgeError) as mismatch:
        validate_cookie_payload(
            [cookie(domain=".other.test")],
            "https://example.test/video",
        )
    assert mismatch.value.code == ERROR_INVALID_COOKIE

    with pytest.raises(BridgeError) as partitioned:
        validate_cookie_payload(
            [cookie(partitionKey={"topLevelSite": "https://example.test"})],
            "https://example.test/video",
        )
    assert partitioned.value.code == ERROR_COOKIE_PARTITIONED


def test_cookie_validation_rejects_unsafe_fields():
    with pytest.raises(BridgeError):
        validate_cookie_payload(
            [cookie(name="bad\tname")],
            "https://example.test/video",
        )


def test_credential_store_private_file_and_cleanup(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    normalized = validate_cookie_payload(
        [cookie()],
        "https://www.example.test/video",
    )
    path = store.create(normalized)
    assert path is not None
    assert path.is_file()
    assert path.parent == store.root
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    text = path.read_text(encoding="utf-8")
    assert "Netscape HTTP Cookie File" in text
    assert "secret-value" in text
    jar = MozillaCookieJar(str(path))
    jar.load(ignore_discard=True, ignore_expires=True)
    loaded = [cookie for cookie in jar if cookie.name == "session"]
    assert len(loaded) == 1
    assert loaded[0].value == "secret-value"

    store.delete(path)
    assert not path.exists()

    second = store.create(normalized)
    assert second is not None
    assert store.cleanup_orphans(max_age=-1) == 1
    assert not second.exists()


def test_ytdlp_extraction_options_use_per_request_cookie_file(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    cookie_file = store.create(
        validate_cookie_payload([cookie()], "https://www.example.test/video")
    )
    assert cookie_file is not None
    client = YtdlpClient({}, credential_store=store)
    with client._request_scope("https://www.example.test/page", str(cookie_file)):
        opts = client._base_opts()
    assert opts["cookiefile"] == str(cookie_file)
    assert opts["http_headers"]["Referer"] == "https://www.example.test/page"


def test_engine_job_credential_cleanup(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    cookie_file = store.create(
        validate_cookie_payload([cookie()], "https://www.example.test/video")
    )
    assert cookie_file is not None
    job = Job(
        url="https://www.example.test/video",
        title="Video",
        save_path=tmp_path / "downloads",
        selected_format={"cookie_file": str(cookie_file)},
    )
    fake_engine = type("FakeEngine", (), {"credentials": store})()
    # The cleanup helper only depends on the credential store.
    from core.engine import Engine

    Engine._cleanup_job_cookie(fake_engine, job)
    assert not cookie_file.exists()


def test_credential_store_refuses_paths_outside_root(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    outside = tmp_path / "outside.cookies"
    outside.write_text("do not touch", encoding="utf-8")
    store.delete(outside)
    assert outside.exists()


def test_credential_cleanup_preserves_references_and_skips_symlinks(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    normalized = validate_cookie_payload(
        [cookie()],
        "https://www.example.test/video",
    )
    referenced = store.create(normalized)
    orphan = store.create(normalized)
    assert referenced is not None and orphan is not None
    old = time.time() - (3 * 24 * 60 * 60)
    os.utime(referenced, (old, old))
    os.utime(orphan, (old, old))

    assert (
        store.cleanup_orphans(
            max_age=1,
            referenced_paths=[referenced],
        )
        == 1
    )
    assert referenced.exists()
    assert not orphan.exists()

    outside = tmp_path / "outside.cookies"
    outside.write_text("do not touch", encoding="utf-8")
    if hasattr(os, "symlink"):
        link = store.root / "linked.cookies"
        try:
            link.symlink_to(outside)
        except OSError:
            pass
        else:
            store.cleanup_orphans(max_age=-1)
            assert outside.exists()
            assert store.validate_path(link) is None
            store.delete(link)
            assert link.exists()


def test_credential_path_traversal_is_rejected(tmp_path):
    store = CredentialStore(tmp_path / "root")
    outside = tmp_path / "outside.cookies"
    outside.write_text("do not touch", encoding="utf-8")
    traversal = store.root / ".." / "outside.cookies"
    assert store.validate_path(traversal) is None
    store.delete(traversal)
    assert outside.exists()


def test_ytdlp_rejects_invalid_cookie_paths_before_use(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    client = YtdlpClient({}, credential_store=store)
    valid = store.create(
        validate_cookie_payload([cookie()], "https://example.test/video")
    )
    assert valid is not None
    assert client._validate_cookie_file(str(valid)) == valid
    assert client._validate_cookie_file(str(store.root / "missing.cookies")) is None

    outside = tmp_path / "outside.cookies"
    outside.write_text("do not touch", encoding="utf-8")
    assert client._validate_cookie_file(str(outside)) is None
    assert client._validate_cookie_file(str(store.root / ".." / "outside.cookies")) is None

    if hasattr(os, "symlink"):
        link = store.root / "linked.cookies"
        try:
            link.symlink_to(outside)
        except OSError:
            pass
        else:
            assert client._validate_cookie_file(str(link)) is None

    with pytest.raises(Exception):
        with client._request_scope(None, str(store.root / ".." / "outside.cookies")):
            pass


def test_download_never_falls_back_to_anonymous_for_bad_cookie_path(tmp_path):
    store = CredentialStore(tmp_path / "credentials")
    client = YtdlpClient({}, credential_store=store)
    job = Job(
        url="https://example.test/video",
        title="Video",
        save_path=tmp_path / "downloads",
        selected_format={
            "format_id": "v",
            "cookie_file": str(store.root / "missing.cookies"),
        },
    )
    result = client._download(job)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "credential_expired"


def test_cookie_validation_rejects_all_c0_and_del_characters():
    for field, value in (
        ("name", "bad\x01name"),
        ("value", "bad\x1fvalue"),
        ("path", "/bad\x7fpath"),
    ):
        with pytest.raises(BridgeError):
            validate_cookie_payload(
                [cookie(**{field: value})],
                "https://example.test/video",
            )

    normalized = validate_cookie_payload(
        [cookie(value="safe value with # and spaces")],
        "https://example.test/video",
    )
    assert normalized[0]["value"] == "safe value with # and spaces"
