"""Historial de progreso contra PostgreSQL real (RUN_DB_TESTS=1, lo ejecuta GitHub Actions)."""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1", reason="Requiere PostgreSQL (RUN_DB_TESTS=1)")


@pytest.fixture(scope="module")
def client():
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient

    command.upgrade(Config("alembic.ini"), "head")
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def make_user_with_history(scores_by_day):
    """Crea un usuario verificado con un proyecto y un audio por puntuación (días atrás)."""
    from app.core.security import hash_password
    from app.db.session import SessionLocal
    from app.models import Analysis, AudioFile, ProcessingStatus, Profile, Project, User

    email = f"qa_progress_{uuid.uuid4().hex[:8]}@dolean.dev"
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        user = User(email=email, password_hash=hash_password("Progreso-2026"), email_verified_at=now)
        user.profile = Profile()
        project = Project(owner=user, name="Canto diario")
        other = Project(owner=user, name="Otro")
        db.add_all([user, project, other])
        db.flush()
        audio_ids = []
        for index, (days_ago, score) in enumerate(scores_by_day):
            target = other if index == 0 else project
            audio = AudioFile(
                project_id=target.id,
                original_filename=f"toma-{index}.wav",
                content_type="audio/wav",
                storage_key=f"test/{uuid.uuid4()}",
                size_bytes=1,
            )
            db.add(audio)
            db.flush()
            created = now - timedelta(days=days_ago)
            db.add(
                Analysis(
                    audio_file_id=audio.id,
                    status=ProcessingStatus.COMPLETED,
                    tuning_score=score,
                    mean_abs_cents=40 - score / 3,
                    in_tune_ratio=score / 100,
                    scored_notes=10,
                    created_at=created,
                    updated_at=created,
                )
            )
            audio_ids.append(audio.id)
        # Un re-análisis más antiguo del último audio no debe contar.
        if audio_ids:
            db.add(
                Analysis(
                    audio_file_id=audio_ids[-1],
                    status=ProcessingStatus.COMPLETED,
                    tuning_score=5,
                    scored_notes=10,
                    created_at=now - timedelta(days=60),
                    updated_at=now - timedelta(days=60),
                )
            )
        db.commit()
        return email, project.id


def login(client, email):
    response = client.post("/api/v1/auth/login", json={"email": email, "password": "Progreso-2026"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_progress_summary_weekly_and_trend(client):
    email, project_id = make_user_with_history([(20, 40.0), (15, 50.0), (10, 55.0), (5, 70.0), (3, 78.0), (1, 85.0)])
    headers = login(client, email)

    body = client.get("/api/v1/users/me/progress", headers=headers).json()
    scores = [item["tuning_score"] for item in body["items"]]
    assert scores == [40.0, 50.0, 55.0, 70.0, 78.0, 85.0]  # orden cronológico, sin el re-análisis viejo
    summary = body["summary"]
    assert summary["recordings"] == 6
    assert summary["best_score"] == 85.0
    assert summary["latest_score"] == 85.0 and summary["first_score"] == 40.0
    assert summary["improvement"] == 45.0
    assert summary["trend"] == "mejorando"
    assert sum(week["recordings"] for week in body["weekly"]) == 6
    assert body["items"][-1]["score_label"] == "Muy bien"

    by_project = client.get(f"/api/v1/users/me/progress?project_id={project_id}", headers=headers).json()
    assert by_project["summary"]["recordings"] == 5

    recent = client.get("/api/v1/users/me/progress?days=7", headers=headers).json()
    assert [item["tuning_score"] for item in recent["items"]] == [70.0, 78.0, 85.0]


def test_progress_is_private_and_empty_for_new_users(client):
    make_user_with_history([(1, 90.0)])
    other_email, _ = make_user_with_history([])
    body = client.get("/api/v1/users/me/progress", headers=login(client, other_email)).json()
    assert body["summary"]["recordings"] == 0
    assert body["summary"]["trend"] == "sin_datos"
    assert body["items"] == [] and body["weekly"] == []


def test_progress_requires_authentication(client):
    assert client.get("/api/v1/users/me/progress").status_code == 401
