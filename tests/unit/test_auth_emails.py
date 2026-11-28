import uuid

from app.models import AuthCodePurpose
from app.services import auth_codes
from app.services.email import password_changed_email, password_reset_email, verification_email


def parts(message):
    text = message.get_body(preferencelist=("plain",)).get_content()
    html = message.get_body(preferencelist=("html",)).get_content()
    return text, html


def test_verification_email_has_code_link_text_and_html():
    message = verification_email("ana@dolean.dev", "042917", "tok-123")
    text, html = parts(message)
    assert "042917" in message["Subject"]
    assert message["To"] == "ana@dolean.dev"
    for body in (text, html):
        assert "042917" in body
        assert "token=tok-123" in body
    assert "email=ana%40dolean.dev" in text


def test_password_reset_email_has_code_and_link():
    text, html = parts(password_reset_email("ana@dolean.dev", "553201", "tok-xyz"))
    for body in (text, html):
        assert "553201" in body
        assert "token=tok-xyz" in body


def test_password_changed_email_mentions_recovery():
    text, _ = parts(password_changed_email("ana@dolean.dev"))
    assert "Olvidaste tu contraseña" in text


def test_numeric_codes_have_six_digits():
    codes = {auth_codes.generate_numeric_code() for _ in range(200)}
    assert all(len(code) == 6 and code.isdigit() for code in codes)
    assert len(codes) > 150


def test_code_hash_depends_on_user_and_purpose():
    user = uuid.uuid4()
    base = auth_codes.hash_code(user, AuthCodePurpose.EMAIL_VERIFICATION, "123456")
    assert base == auth_codes.hash_code(user, AuthCodePurpose.EMAIL_VERIFICATION, "123456")
    assert base != auth_codes.hash_code(uuid.uuid4(), AuthCodePurpose.EMAIL_VERIFICATION, "123456")
    assert base != auth_codes.hash_code(user, AuthCodePurpose.PASSWORD_RESET, "123456")
    assert base != auth_codes.hash_code(user, AuthCodePurpose.EMAIL_VERIFICATION, "123457")


def test_brevo_payload_has_sender_text_and_html(monkeypatch):
    from app.core.config import settings
    from app.services.email import brevo_payload

    monkeypatch.setattr(settings, "smtp_from_email", "dolean.app@gmail.com")
    payload = brevo_payload(verification_email("ana@dolean.dev", "042917", "tok-123"))
    assert payload["sender"] == {"name": settings.smtp_from_name, "email": "dolean.app@gmail.com"}
    assert payload["to"] == [{"email": "ana@dolean.dev"}]
    assert "042917" in payload["subject"]
    assert "042917" in payload["textContent"] and "042917" in payload["htmlContent"]


def test_deliver_uses_brevo_when_api_key_is_set(monkeypatch):
    import httpx

    from app.core.config import settings
    from app.services import email

    calls = []

    class Response:
        status_code = 201
        text = '{"messageId":"x"}'

    def fake_post(url, json, headers, timeout):
        calls.append((url, json["to"], headers["api-key"]))
        return Response()

    monkeypatch.setattr(settings, "brevo_api_key", "clave-prueba")
    monkeypatch.setattr(httpx, "post", fake_post)
    email.deliver(email.password_changed_email("ana@dolean.dev"))
    assert calls == [(email.BREVO_API_URL, [{"email": "ana@dolean.dev"}], "clave-prueba")]

    Response.status_code = 401
    try:
        email.deliver(email.password_changed_email("ana@dolean.dev"))
    except OSError as exc:
        assert "401" in str(exc)
    else:
        raise AssertionError("Debe fallar si Brevo rechaza el envío")
