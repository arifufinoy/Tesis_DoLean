"""Flujo completo de cuentas contra PostgreSQL real (registro, verificación, bloqueo, recuperación).

Se ejecuta solo con RUN_DB_TESTS=1 y DATABASE_URL apuntando a una base desechable
(lo hace el workflow de GitHub Actions). Los correos se capturan en memoria.
"""

import os
import uuid
from datetime import timedelta

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1", reason="Requiere PostgreSQL (RUN_DB_TESTS=1)")

PASSWORD = "Segura-2026!"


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
def outbox(monkeypatch):
    """Captura los correos que los endpoints encolan como tareas de fondo."""
    from app.api.v1.endpoints import auth, users

    sent: list[dict] = []
    monkeypatch.setattr(auth, "send_verification_email", lambda to, code, token: sent.append({"kind": "verify", "to": to, "code": code, "token": token}))
    monkeypatch.setattr(auth, "send_password_reset_email", lambda to, code, token: sent.append({"kind": "reset", "to": to, "code": code, "token": token}))
    monkeypatch.setattr(auth, "send_password_changed_email", lambda to: sent.append({"kind": "changed", "to": to}))
    monkeypatch.setattr(users, "send_password_changed_email", lambda to: sent.append({"kind": "changed", "to": to}))
    return sent


def new_email() -> str:
    return f"qa_{uuid.uuid4().hex[:10]}@dolean.dev"


def last(outbox, kind, to):
    return [mail for mail in outbox if mail["kind"] == kind and mail["to"] == to][-1]


def register(client, outbox, email=None):
    email = email or new_email()
    response = client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD, "display_name": "Ariel"})
    assert response.status_code == 201, response.text
    return email, response.json(), last(outbox, "verify", email)


def wrong_code(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def test_register_sends_code_and_blocks_login_until_verified(client, outbox):
    email, body, mail = register(client, outbox)
    assert body["email_verified"] is False
    assert body["verification_required"] is True
    assert len(mail["code"]) == 6 and mail["code"].isdigit()

    response = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "email_not_verified"
    assert response.headers["X-Error-Code"] == "email_not_verified"

    response = client.post("/api/v1/auth/verify-email", json={"email": email, "code": wrong_code(mail["code"])})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_code"

    response = client.post("/api/v1/auth/verify-email", json={"email": email, "code": mail["code"]})
    assert response.status_code == 200, response.text
    access = response.json()["access_token"]

    profile = client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {access}"}).json()
    assert profile["email_verified"] is True
    assert profile["display_name"] == "Ariel"

    assert client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    again = client.post("/api/v1/auth/verify-email", json={"email": email, "code": mail["code"]})
    assert again.status_code == 409


def test_duplicate_registration_is_rejected(client, outbox):
    email, _, _ = register(client, outbox)
    response = client.post("/api/v1/auth/register", json={"email": email.upper(), "password": PASSWORD})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_taken"


def test_verify_with_link_token(client, outbox):
    email, _, mail = register(client, outbox)
    response = client.post("/api/v1/auth/verify-email", json={"token": mail["token"]})
    assert response.status_code == 200
    # El token es de un solo uso.
    assert client.post("/api/v1/auth/verify-email", json={"token": mail["token"]}).status_code == 400


def test_code_is_invalidated_after_too_many_attempts(client, outbox):
    from app.core.config import settings

    email, _, mail = register(client, outbox)
    for _ in range(settings.auth_code_max_attempts):
        client.post("/api/v1/auth/verify-email", json={"email": email, "code": wrong_code(mail["code"])})
    response = client.post("/api/v1/auth/verify-email", json={"email": email, "code": mail["code"]})
    assert response.status_code == 400


def test_resend_respects_cooldown_and_replaces_previous_code(client, outbox):
    from app.db.session import SessionLocal
    from app.models import AuthCode, User

    email, _, first = register(client, outbox)
    response = client.post("/api/v1/auth/resend-verification", json={"email": email})
    assert response.status_code == 202
    assert len([m for m in outbox if m["to"] == email]) == 1  # dentro del minuto: no reenvía

    with SessionLocal() as db:  # simula que pasó el tiempo de espera
        user = db.query(User).filter_by(email=email).one()
        for record in db.query(AuthCode).filter_by(user_id=user.id):
            record.created_at = record.created_at - timedelta(minutes=5)
        db.commit()

    client.post("/api/v1/auth/resend-verification", json={"email": email})
    second = last(outbox, "verify", email)
    assert second["code"] != first["code"] or second["token"] != first["token"]
    assert client.post("/api/v1/auth/verify-email", json={"token": first["token"]}).status_code == 400
    assert client.post("/api/v1/auth/verify-email", json={"email": email, "code": second["code"]}).status_code == 200


def test_resend_and_forgot_do_not_reveal_unknown_accounts(client, outbox):
    unknown = new_email()
    for path in ("/api/v1/auth/resend-verification", "/api/v1/auth/forgot-password"):
        response = client.post(path, json={"email": unknown})
        assert response.status_code == 202
    assert not [m for m in outbox if m["to"] == unknown]


def verified_user(client, outbox):
    email, _, mail = register(client, outbox)
    tokens = client.post("/api/v1/auth/verify-email", json={"email": email, "code": mail["code"]}).json()
    return email, tokens


def test_login_lockout_after_repeated_failures(client, outbox):
    from app.core.config import settings

    email, _ = verified_user(client, outbox)
    for attempt in range(settings.login_max_failed_attempts):
        response = client.post("/api/v1/auth/login", json={"email": email, "password": "incorrecta-123"})
        expected = 429 if attempt == settings.login_max_failed_attempts - 1 else 401
        assert response.status_code == expected
    response = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "account_locked"
    assert int(response.headers["Retry-After"]) > 0


def test_password_reset_with_code_revokes_sessions_and_notifies(client, outbox):
    email, tokens = verified_user(client, outbox)
    assert client.post("/api/v1/auth/forgot-password", json={"email": email}).status_code == 202
    mail = last(outbox, "reset", email)

    bad = client.post("/api/v1/auth/verify-reset-code", json={"email": email, "code": wrong_code(mail["code"])})
    assert bad.status_code == 400
    ok = client.post("/api/v1/auth/verify-reset-code", json={"email": email, "code": mail["code"]})
    assert ok.status_code == 200 and ok.json()["valid"] is True

    response = client.post("/api/v1/auth/reset-password", json={"email": email, "code": mail["code"], "new_password": "Nueva-Clave-99"})
    assert response.status_code == 200, response.text
    assert last(outbox, "changed", email)

    assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": email, "password": "Nueva-Clave-99"}).status_code == 200
    # El código ya se usó.
    reuse = client.post("/api/v1/auth/reset-password", json={"email": email, "code": mail["code"], "new_password": "Otra-Clave-77"})
    assert reuse.status_code == 400


def test_password_reset_with_link_token(client, outbox):
    email, _ = verified_user(client, outbox)
    client.post("/api/v1/auth/forgot-password", json={"email": email})
    mail = last(outbox, "reset", email)
    response = client.post("/api/v1/auth/reset-password", json={"token": mail["token"], "new_password": "Clave-Enlace-55"})
    assert response.status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": email, "password": "Clave-Enlace-55"}).status_code == 200


def test_reset_password_requires_token_or_code(client):
    response = client.post("/api/v1/auth/reset-password", json={"new_password": "Clave-Sin-Nada-1"})
    assert response.status_code == 422


def test_logout_all_revokes_every_session(client, outbox):
    email, first = verified_user(client, outbox)
    second = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}).json()
    response = client.post("/api/v1/auth/logout-all", headers={"Authorization": f"Bearer {second['access_token']}"})
    assert response.status_code == 204
    for tokens in (first, second):
        assert client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401


def test_change_password_sends_notice(client, outbox):
    email, tokens = verified_user(client, outbox)
    response = client.put(
        "/api/v1/users/me/password",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        json={"current_password": PASSWORD, "new_password": "Cambiada-2026"},
    )
    assert response.status_code == 204
    assert last(outbox, "changed", email)
