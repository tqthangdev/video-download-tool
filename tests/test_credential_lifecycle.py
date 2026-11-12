from __future__ import annotations

import asyncio
import os
import time

import core.engine as engine_module
import core.storage.sessions as sessions_module
from core.engine import Engine
from core.ipc.credentials import (
    JOB_CREDENTIAL_TTL_SECONDS,
    CredentialStore,
    validate_cookie_payload,
)
from core.storage.job_manager import (
    STATUS_INVALID,
    STATUS_PAUSED,
    STATUS_WAITING,
    Job,
    JobManager,
)
from core.storage.sessions import SessionStore, session_db_path


def cookie(domain=".example.test"):
    return {
        "domain": domain,
        "hostOnly": False,
        "httpOnly": True,
        "name": "session",
        "path": "/",
        "secure": True,
        "value": "test-only",
        "expirationDate": time.time() + 3600,
    }


def make_engine(
    tmp_path,
    monkeypatch,
    *,
    status=STATUS_WAITING,
    expires_at=None,
    sweep_interval=None,
):
    monkeypatch.setattr(sessions_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(engine_module, "DATA_DIR", tmp_path)
    registry = SessionStore(tmp_path / "sessions.json")
    info = registry.create("test")
    credential_store = CredentialStore(tmp_path / "credentials")
    credential = credential_store.create(
        validate_cookie_payload([cookie()], "https://example.test/video")
    )
    assert credential is not None

    db = JobManager(session_db_path(info.id))
    job = Job(
        url="https://example.test/video",
        title="Video",
        save_path=tmp_path / "downloads",
        status=status,
        selected_format={
            "format_id": "v",
            "cookie_file": str(credential),
            "cookie_expires_at": expires_at
            if expires_at is not None
            else time.time() + JOB_CREDENTIAL_TTL_SECONDS,
        },
    )
    db.add(job)
    db.close()

    monkeypatch.setattr(engine_module, "SessionStore", lambda: registry)
    monkeypatch.setattr(
        engine_module,
        "CredentialStore",
        lambda: credential_store,
    )
    engine = Engine(
        config={},
        credential_sweep_interval=sweep_interval,
    )
    return engine, credential_store, credential, job


def close_engine(engine):
    engine.db.close()


def test_old_referenced_queued_and_paused_credentials_survive_startup(
    tmp_path, monkeypatch
):
    for status in (STATUS_WAITING, STATUS_PAUSED):
        case = tmp_path / status
        case.mkdir()
        engine, store, credential, _job = make_engine(case, monkeypatch, status=status)
        try:
            old = time.time() - (3 * 24 * 60 * 60)
            os.utime(credential, (old, old))
            orphan = store.create(
                validate_cookie_payload(
                    [cookie(domain=".other.example")],
                    "https://other.example/video",
                )
            )
            assert orphan is not None
            os.utime(orphan, (old, old))

            # A restart triggers the reference-aware startup sweep.
            engine._sweep_credentials_sync()
            assert credential.exists()
            assert not orphan.exists()
            assert engine.db.all_jobs()[0].status == status
        finally:
            close_engine(engine)


def test_expired_queued_credential_becomes_invalid_without_anonymous_fallback(
    tmp_path, monkeypatch
):
    engine, _store, credential, _job = make_engine(
        tmp_path,
        monkeypatch,
        expires_at=time.time() - 10,
    )
    try:
        job = engine.db.all_jobs()[0]
        assert job.status == STATUS_INVALID
        assert "cookie_file" not in (job.selected_format or {})
        assert credential.exists() is False
        assert job.error == "credential_expired"
    finally:
        close_engine(engine)


def test_expired_paused_credential_becomes_invalid(tmp_path, monkeypatch):
    engine, _store, credential, _job = make_engine(
        tmp_path,
        monkeypatch,
        status=STATUS_PAUSED,
        expires_at=time.time() - 10,
    )
    try:
        job = engine.db.all_jobs()[0]
        assert job.status == STATUS_INVALID
        assert not credential.exists()
        assert job.error == "credential_expired"
    finally:
        close_engine(engine)


def test_running_credential_is_not_deleted_until_job_finishes(tmp_path, monkeypatch):
    engine, _store, credential, job = make_engine(tmp_path, monkeypatch)
    try:
        db_job = engine.db.all_jobs()[0]
        fmt = dict(db_job.selected_format)
        fmt["cookie_expires_at"] = time.time() - 10
        engine.db.update_format(db_job.id, fmt)
        db_job.selected_format = fmt
        engine.active_jobs[db_job.key] = db_job

        asyncio.run(engine.sweep_credentials())
        assert credential.exists()
        assert engine.db.all_jobs()[0].status == STATUS_WAITING
    finally:
        close_engine(engine)


def test_startup_preserves_reference_for_restart(tmp_path, monkeypatch):
    engine, _store, credential, _job = make_engine(tmp_path, monkeypatch)
    try:
        engine._load_current_jobs()
        assert engine.queue.qsize() == 1
        queued = engine.queue.get_nowait()
        assert queued.cookie_file == str(credential)
    finally:
        close_engine(engine)


def test_active_resolve_reference_prevents_orphan_cleanup(tmp_path, monkeypatch):
    engine, store, _credential, _job = make_engine(tmp_path, monkeypatch)
    try:
        resolved = store.create(
            validate_cookie_payload(
                [cookie(domain=".other.example")],
                "https://other.example/video",
            )
        )
        assert resolved is not None
        old = time.time() - (3 * 24 * 60 * 60)
        os.utime(resolved, (old, old))
        engine.set_credential_references_provider(lambda: [str(resolved)])
        engine._sweep_credentials_sync()
        assert resolved.exists()
    finally:
        close_engine(engine)


def test_periodic_sweep_expires_queued_credential(tmp_path, monkeypatch):
    engine, _store, credential, _job = make_engine(
        tmp_path,
        monkeypatch,
        sweep_interval=1.0,
    )
    try:
        db_job = engine.db.all_jobs()[0]
        fmt = dict(db_job.selected_format)
        fmt["cookie_expires_at"] = time.time() - 10
        engine.db.update_format(db_job.id, fmt)

        async def scenario():
            engine.start_credential_maintenance()
            try:
                await asyncio.sleep(1.2)
                assert engine.db.all_jobs()[0].status == STATUS_INVALID
                assert not credential.exists()
            finally:
                engine.stop_credential_maintenance()

        asyncio.run(scenario())
    finally:
        close_engine(engine)


def test_revoke_running_job_keeps_file_then_invalidates_when_not_active(
    tmp_path, monkeypatch
):
    engine, _store, credential, _job = make_engine(tmp_path, monkeypatch)
    try:
        db_job = engine.db.all_jobs()[0]
        engine.active_jobs[db_job.key] = db_job

        result = asyncio.run(
            engine.revoke_credentials_for_origin("https://example.test")
        )
        assert result == {"revoked_jobs": 0, "running_jobs": 1}
        assert credential.exists()
        db_job = engine.db.all_jobs()[0]
        assert db_job.selected_format["cookie_revoke_pending"] is True

        # Simulate process restart: the in-memory set is gone, the persisted
        # marker still invalidates the credential.
        engine.active_jobs.clear()
        engine._revoked_job_keys.clear()
        engine._sweep_credentials_sync()
        assert not credential.exists()
        assert engine.db.all_jobs()[0].status == STATUS_INVALID
    finally:
        close_engine(engine)


def test_revoke_jobs_is_scoped_to_exact_origin(tmp_path, monkeypatch):
    engine, store, credential, _job = make_engine(tmp_path, monkeypatch)
    other = store.create(
        validate_cookie_payload(
            [cookie(domain=".other.example")],
            "https://other.example/video",
        )
    )
    assert other is not None
    try:
        result = asyncio.run(
            engine.revoke_credentials_for_origin("https://example.test")
        )
        assert result == {"revoked_jobs": 1, "running_jobs": 0}
        assert not credential.exists()
        assert other.exists()
    finally:
        close_engine(engine)
