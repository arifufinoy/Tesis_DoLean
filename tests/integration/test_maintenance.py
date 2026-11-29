"""Mantenimiento, cuota de almacenamiento y endpoints admin contra PostgreSQL (RUN_DB_TESTS=1)."""

import io
import os
import uuid
import wave
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1", reason="Requiere PostgreSQL (RUN_DB_TESTS=1)")

PASSWORD = "Mantenimiento-26"


@pytest.fixture(scope="module")
def client():
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient

    command.upgrade(Config("alembic.ini"), "head")
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def now():
    return datetime.now(timezone.utc)


def make_user(db, *, verified=True, admin=False, created_days_ago=0):
    from app.core.security import hash_password
    from app.models import Profile, User, UserRole

    created = now() - timedelta(days=created_days_ago)
    user = User(
        email=f"qa_maint_{uuid.uuid4().hex[:8]}@dolean.dev",
        password_hash=hash_password(PASSWORD),
        role=UserRole.ADMIN if admin else UserRole.USER,
        email_verified_at=created if verified else None,
        created_at=created,
        updated_at=created,
    )
    user.profile = Profile()
    db.add(user)
    db.flush()
    return user


def headers(client, email):
    response = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_cleanup_removes_expired_data_and_fails_stale_jobs():
    from app.db.session import SessionLocal
    from app.models import (
        Analysis,
        AudioFile,
        AuthCode,
        AuthCodePurpose,
        ProcessingJob,
        ProcessingStatus,
        Project,
        RefreshSession,
        User,
    )
    from app.services.maintenance import run_cleanup

    old = now() - timedelta(days=10)
    with SessionLocal() as db:
        keeper = make_user(db)
        stale_unverified = make_user(db, verified=False, created_days_ago=10)
        fresh_unverified = make_user(db, verified=False, created_days_ago=1)
        unverified_with_project = make_user(db, verified=False, created_days_ago=10)
        project = Project(owner_id=unverified_with_project.id, name="Conservar")
        db.add(project)
        code_kwargs = dict(purpose=AuthCodePurpose.EMAIL_VERIFICATION, code_hash="x" * 64)
        expired_code = AuthCode(user_id=keeper.id, link_token_hash=uuid.uuid4().hex * 2, expires_at=old, created_at=old, **code_kwargs)
        live_code = AuthCode(
            user_id=keeper.id, link_token_hash=uuid.uuid4().hex * 2, expires_at=now() + timedelta(minutes=30), created_at=now(), **code_kwargs
        )
        expired_session = RefreshSession(user_id=keeper.id, token_hash=uuid.uuid4().hex * 2, expires_at=old)
        live_session = RefreshSession(user_id=keeper.id, token_hash=uuid.uuid4().hex * 2, expires_at=now() + timedelta(days=5))
        audio = AudioFile(project=project, original_filename="a.wav", content_type="audio/wav", storage_key=f"t/{uuid.uuid4()}", size_bytes=1)
        analysis = Analysis(audio_file=audio, status=ProcessingStatus.PROCESSING)
        db.add_all([expired_code, live_code, expired_session, live_session, audio, analysis])
        db.flush()
        stale_job = ProcessingJob(
            analysis_id=analysis.id, job_type="pitch_analysis", status=ProcessingStatus.PROCESSING, created_at=old, updated_at=old
        )
        db.add(stale_job)
        db.commit()
        ids = dict(
            keeper=keeper.id,
            stale=stale_unverified.id,
            fresh=fresh_unverified.id,
            with_project=unverified_with_project.id,
            expired_code=expired_code.id,
            live_code=live_code.id,
            expired_session=expired_session.id,
            live_session=live_session.id,
            job=stale_job.id,
            analysis=analysis.id,
        )

    report = run_cleanup(include_storage=False)
    assert report["errors"] == {}
    assert report["auth_codes_deleted"] >= 1 and report["sessions_deleted"] >= 1
    assert report["unverified_accounts_deleted"] >= 1 and report["stale_jobs_failed"] >= 1

    with SessionLocal() as db:
        assert db.get(User, ids["stale"]) is None
        assert db.get(User, ids["fresh"]) is not None
        assert db.get(User, ids["with_project"]) is not None
        assert db.get(User, ids["keeper"]) is not None
        assert db.get(AuthCode, ids["expired_code"]) is None
        assert db.get(AuthCode, ids["live_code"]) is not None
        assert db.get(RefreshSession, ids["expired_session"]) is None
        assert db.get(RefreshSession, ids["live_session"]) is not None
        assert db.get(ProcessingJob, ids["job"]).status == ProcessingStatus.FAILED
        assert db.get(Analysis, ids["analysis"]).status == ProcessingStatus.FAILED


def test_orphan_objects_are_removed_after_grace_period(monkeypatch):
    from app.db.session import SessionLocal
    from app.models import AudioFile, Project
    from app.services import maintenance
    from app.storage import minio_storage

    with SessionLocal() as db:
        user = make_user(db)
        project = Project(owner_id=user.id, name="Huérfanos")
        audio = AudioFile(project=project, original_filename="b.wav", content_type="audio/wav", storage_key="projects/p/original/keep.wav", size_bytes=1)
        db.add_all([project, audio])
        db.commit()

    old, recent = now() - timedelta(days=3), now() - timedelta(minutes=5)
    objects = [
        ("projects/p/original/keep.wav", old, 10),
        ("projects/p/original/orphan.wav", old, 2048),
        ("projects/p/versions/uploading.wav", recent, 4096),
    ]
    removed = []
    monkeypatch.setattr(minio_storage, "list_objects", lambda prefix="": iter(objects))
    monkeypatch.setattr(minio_storage, "remove_file", removed.append)
    with SessionLocal() as db:
        count, freed = maintenance.purge_orphan_objects(db, now())
    assert removed == ["projects/p/original/orphan.wav"]
    assert (count, freed) == (1, 2048)


def test_storage_usage_and_quota(client, monkeypatch):
    from app.core.config import settings
    from app.db.session import SessionLocal
    from app.models import AudioFile, ProcessedVersion, Project

    with SessionLocal() as db:
        user = make_user(db)
        project = Project(owner_id=user.id, name="Cuota")
        audio = AudioFile(
            project=project, original_filename="c.wav", content_type="audio/wav", storage_key=f"t/{uuid.uuid4()}", size_bytes=1000, duration_seconds=1.0
        )
        version = ProcessedVersion(source_audio_file=audio, storage_key=f"t/{uuid.uuid4()}", content_type="audio/wav", size_bytes=500)
        db.add_all([project, audio, version])
        db.commit()
        email, project_id = user.email, project.id

    auth = headers(client, email)
    usage = client.get("/api/v1/users/me/storage", headers=auth).json()
    normalized = 44 + 44100 * 2
    assert usage["used_bytes"] == 1000 + normalized + 500
    assert usage["audio_files"] == 1 and usage["versions"] == 1

    monkeypatch.setattr(settings, "user_storage_quota_bytes", usage["used_bytes"] + 100)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(b"\x00\x10" * 44100)
    response = client.post(
        f"/api/v1/projects/{project_id}/audio-files",
        headers=auth,
        files={"upload": ("tono.wav", buffer.getvalue(), "audio/wav")},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "storage_quota_exceeded"


def test_admin_cleanup_requires_admin_role(client):
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        regular, admin = make_user(db), make_user(db, admin=True)
        db.commit()
        regular_email, admin_email = regular.email, admin.email

    assert client.post("/api/v1/admin/maintenance/cleanup?include_storage=false", headers=headers(client, regular_email)).status_code == 403
    response = client.post("/api/v1/admin/maintenance/cleanup?include_storage=false", headers=headers(client, admin_email))
    assert response.status_code == 200, response.text
    assert "auth_codes_deleted" in response.json()
