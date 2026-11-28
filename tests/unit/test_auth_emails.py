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
