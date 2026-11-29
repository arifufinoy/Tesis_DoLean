"""Tonalidad y corrección automática a la escala contra PostgreSQL (RUN_DB_TESTS=1)."""

import os
import uuid
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1", reason="Requiere PostgreSQL (RUN_DB_TESTS=1)")

PASSWORD = "Tonalidad-2026"
# Melodía en Re mayor; la 4.ª nota (Fa#4 cantado muy bajo, 65.2) redondea a Fa, que no está en la escala.
MELODY = [62.1, 64.2, 66.1, 65.2, 69.0, 71.2, 73.0, 74.1, 69.2, 66.0, 62.0, 62.1]


@pytest.fixture(scope="module")
def client():
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient

    command.upgrade(Config("alembic.ini"), "head")
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def analysis(client):
    from app.core.security import hash_password
    from app.dsp.pitch import frequency_to_pitch
    from app.models import Analysis, AudioFile, NoteSegment, ProcessingStatus, Profile, Project, User
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        user = User(
            email=f"qa_key_{uuid.uuid4().hex[:8]}@dolean.dev",
            password_hash=hash_password(PASSWORD),
            email_verified_at=datetime.now(timezone.utc),
        )
        user.profile = Profile()
        project = Project(owner=user, name="Tonalidad")
        audio = AudioFile(
            project=project, original_filename="re.wav", content_type="audio/wav", storage_key=f"t/{uuid.uuid4()}", size_bytes=1
        )
        result = Analysis(audio_file=audio, status=ProcessingStatus.COMPLETED)
        db.add_all([user, project, audio, result])
        db.flush()
        for index, midi in enumerate(MELODY):
            frequency = 440 * 2 ** ((midi - 69) / 12)
            _, _, name, cents = frequency_to_pitch(frequency)
            db.add(
                NoteSegment(
                    analysis_id=result.id,
                    segment_index=index,
                    start_time=index * 0.5,
                    end_time=index * 0.5 + 0.45,
                    detected_midi=midi,
                    note_name=name,
                    frequency_hz=frequency,
                    deviation_cents=cents,
                    confidence=0.9,
                )
            )
        db.commit()
        token = client.post("/api/v1/auth/login", json={"email": user.email, "password": PASSWORD}).json()["access_token"]
        return {"id": result.id, "audio_id": audio.id, "headers": {"Authorization": f"Bearer {token}"}}


def test_key_endpoint_detects_d_major_and_suggests_scale_targets(client, analysis):
    body = client.get(f"/api/v1/analyses/{analysis['id']}/key", headers=analysis["headers"]).json()
    assert body["detected"]["label"] == "Re mayor"
    assert body["detected"]["scale"] == ["D", "E", "F#", "G", "A", "B", "C#"]
    assert len(body["histogram"]) == 12 and len(body["suggestions"]) == len(MELODY)
    fourth = body["suggestions"][3]
    assert fourth["target_note"] == "F#4"  # en Re mayor no hay Fa: va a Fa#
    assert fourth["in_scale"] is False

    chromatic = client.get(f"/api/v1/analyses/{analysis['id']}/key?scale=chromatic", headers=analysis["headers"]).json()
    assert chromatic["used"] is None
    assert chromatic["suggestions"][3]["target_note"] == "F4"  # cromático: al semitono más cercano

    custom = client.get(f"/api/v1/analyses/{analysis['id']}/key?scale=custom&tonic=Do&mode=major", headers=analysis["headers"]).json()
    assert custom["used"]["label"] == "Do mayor"
    assert custom["suggestions"][2]["target_note"] in ("F4", "G4")  # Fa# no existe en Do mayor

    bad = client.get(f"/api/v1/analyses/{analysis['id']}/key?scale=custom&tonic=H&mode=major", headers=analysis["headers"])
    assert bad.status_code == 422


def test_auto_correction_builds_edits_from_the_detected_scale(client, analysis, monkeypatch):
    from app.api.v1.endpoints import corrections
    from app.db.session import SessionLocal
    from app.models import CorrectionRequest

    monkeypatch.setattr(corrections, "run_correction", lambda *args: None)  # sin almacenamiento en CI
    response = client.post(
        f"/api/v1/audio-files/{analysis['audio_id']}/corrections",
        headers=analysis["headers"],
        json={"analysis_id": str(analysis["id"]), "auto": {"scale": "detected", "min_shift_cents": 5}},
    )
    assert response.status_code == 202, response.text
    with SessionLocal() as db:
        parameters = db.get(CorrectionRequest, uuid.UUID(response.json()["correction_request_id"])).parameters
    assert parameters["mode"] == "auto" and parameters["scale"] == "D major"
    targets = {round(edit["target_midi"]) for edit in parameters["edits"]}
    assert targets <= {62, 64, 66, 67, 69, 71, 73, 74}  # solo notas de Re mayor
    assert all(abs(edit["n_steps"]) * 100 >= 5 for edit in parameters["edits"])  # las ya afinadas no se tocan


def test_correction_requires_exactly_edits_or_auto(client, analysis):
    url = f"/api/v1/audio-files/{analysis['audio_id']}/corrections"
    neither = client.post(url, headers=analysis["headers"], json={"analysis_id": str(analysis["id"])})
    assert neither.status_code == 422
    nothing = client.post(
        url,
        headers=analysis["headers"],
        json={"analysis_id": str(analysis["id"]), "auto": {"scale": "chromatic", "min_shift_cents": 100}},
    )
    assert nothing.status_code == 422
    assert nothing.json()["error"]["code"] == "nothing_to_correct"
