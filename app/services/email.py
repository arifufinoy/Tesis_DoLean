"""Envío de correos transaccionales (verificación, recuperación y avisos de seguridad).

Cada correo lleva versión de texto plano y HTML. El envío usa SMTP (Gmail con contraseña de
aplicación en producción, Mailpit en local) y se ejecuta como tarea de fondo de FastAPI para no
retrasar la respuesta. Las funciones `send_*` nunca propagan errores de SMTP: solo los registran,
porque el usuario siempre puede pedir un reenvío.
"""

import html
import logging
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from urllib.parse import quote

from app.core.config import settings

logger = logging.getLogger(__name__)

BRAND_COLOR = "#7c5cff"


def _link(base_url: str, token: str, email: str | None = None) -> str:
    separator = "&" if "?" in base_url else "?"
    url = f"{base_url}{separator}token={quote(token)}"
    if email:
        url += f"&email={quote(email)}"
    return url


def _html_layout(title: str, paragraphs: list[str], code: str | None = None, button: tuple[str, str] | None = None, footer: str = "") -> str:
    parts = [f'<p style="margin:0 0 16px;font-size:15px;line-height:1.5;color:#1f2937">{html.escape(text)}</p>' for text in paragraphs]
    if code:
        parts.append(
            '<p style="margin:24px 0;text-align:center">'
            f'<span style="display:inline-block;padding:14px 22px;border-radius:10px;background:#f3f0ff;'
            f'font:700 30px/1 monospace;letter-spacing:8px;color:{BRAND_COLOR}">{html.escape(code)}</span></p>'
        )
    if button:
        label, url = button
        parts.append(
            '<p style="margin:24px 0;text-align:center">'
            f'<a href="{html.escape(url, quote=True)}" style="display:inline-block;padding:12px 22px;border-radius:10px;'
            f'background:{BRAND_COLOR};color:#ffffff;text-decoration:none;font-weight:600">{html.escape(label)}</a></p>'
        )
    if footer:
        parts.append(f'<p style="margin:24px 0 0;font-size:13px;line-height:1.5;color:#6b7280">{html.escape(footer)}</p>')
    body = "".join(parts)
    return (
        '<!DOCTYPE html><html lang="es"><body style="margin:0;padding:24px;background:#f5f5f7;font-family:Arial,Helvetica,sans-serif">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">'
        '<table role="presentation" width="100%" style="max-width:520px;background:#ffffff;border-radius:14px;padding:28px" cellspacing="0" cellpadding="0"><tr><td>'
        f'<p style="margin:0 0 20px;font-size:20px;font-weight:700;color:{BRAND_COLOR}">DoLean</p>'
        f'<h1 style="margin:0 0 16px;font-size:20px;color:#111827">{html.escape(title)}</h1>'
        f"{body}</td></tr></table></td></tr></table></body></html>"
    )


def build_message(recipient: str, subject: str, text: str, html_body: str) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((settings.smtp_from_name, settings.smtp_from_email))
    message["To"] = recipient
    message["Message-ID"] = make_msgid(domain=settings.smtp_from_email.split("@")[-1] or "dolean.local")
    message.set_content(text)
    message.add_alternative(html_body, subtype="html")
    return message


BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"


def _deliver_smtp(message: EmailMessage) -> None:
    if not settings.smtp_enabled:
        raise OSError("SMTP no está configurado")
    smtp_class = smtplib.SMTP_SSL if settings.smtp_use_ssl else smtplib.SMTP
    with smtp_class(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls and not settings.smtp_use_ssl:
            smtp.starttls()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password or "")
        smtp.send_message(message)


def brevo_payload(message: EmailMessage) -> dict:
    """Traduce el EmailMessage (texto + HTML) al formato de la API transaccional de Brevo."""
    return {
        "sender": {"name": settings.smtp_from_name, "email": settings.smtp_from_email},
        "to": [{"email": message["To"]}],
        "subject": str(message["Subject"]),
        "textContent": message.get_body(preferencelist=("plain",)).get_content(),
        "htmlContent": message.get_body(preferencelist=("html",)).get_content(),
    }


def _deliver_brevo(message: EmailMessage) -> None:
    import httpx

    try:
        response = httpx.post(
            BREVO_API_URL,
            json=brevo_payload(message),
            headers={"api-key": settings.brevo_api_key or "", "accept": "application/json"},
            timeout=15,
        )
    except httpx.HTTPError as exc:
        raise OSError(f"Brevo no respondió: {exc}") from exc
    if response.status_code >= 400:
        raise OSError(f"Brevo rechazó el correo ({response.status_code}): {response.text[:300]}")


def deliver(message: EmailMessage) -> None:
    """Envía el mensaje. Usa la API HTTPS de Brevo si hay BREVO_API_KEY (Render gratuito bloquea
    los puertos SMTP salientes) y SMTP en otro caso (Mailpit en local). Lanza OSError si falla."""
    if settings.brevo_api_key:
        _deliver_brevo(message)
    else:
        _deliver_smtp(message)


def _safe_deliver(message: EmailMessage, kind: str) -> bool:
    try:
        deliver(message)
    except (OSError, smtplib.SMTPException):
        logger.exception("No se pudo enviar el correo de %s", kind)
        return False
    logger.info("Correo de %s enviado", kind)
    return True


def verification_email(recipient: str, code: str, token: str) -> EmailMessage:
    minutes = settings.email_verification_expire_minutes
    url = _link(settings.email_verification_url, token, recipient)
    text = (
        "Te damos la bienvenida a DoLean.\n\n"
        f"Tu código de verificación es: {code}\n\n"
        f"También puedes verificar tu correo con este enlace:\n{url}\n\n"
        f"El código y el enlace caducan en {minutes} minutos.\n"
        "Si no creaste una cuenta en DoLean, ignora este mensaje."
    )
    html_body = _html_layout(
        "Verifica tu correo",
        ["Te damos la bienvenida a DoLean. Escribe este código en la aplicación para activar tu cuenta:"],
        code=code,
        button=("Verificar mi correo", url),
        footer=f"El código y el enlace caducan en {minutes} minutos. Si no creaste una cuenta en DoLean, ignora este mensaje.",
    )
    return build_message(recipient, f"{code} es tu código de verificación de DoLean", text, html_body)


def password_reset_email(recipient: str, code: str, token: str) -> EmailMessage:
    minutes = settings.password_reset_expire_minutes
    url = _link(settings.password_reset_url, token)
    text = (
        "Recibimos una solicitud para restablecer tu contraseña de DoLean.\n\n"
        f"Tu código de recuperación es: {code}\n\n"
        f"También puedes usar este enlace:\n{url}\n\n"
        f"El código y el enlace caducan en {minutes} minutos.\n"
        "Si no solicitaste este cambio, ignora este mensaje: tu contraseña no cambiará."
    )
    html_body = _html_layout(
        "Restablece tu contraseña",
        ["Recibimos una solicitud para restablecer tu contraseña. Usa este código en la aplicación:"],
        code=code,
        button=("Restablecer contraseña", url),
        footer=f"El código y el enlace caducan en {minutes} minutos. Si no solicitaste este cambio, ignora este mensaje: tu contraseña no cambiará.",
    )
    return build_message(recipient, "Restablecimiento de contraseña — DoLean", text, html_body)


def password_changed_email(recipient: str) -> EmailMessage:
    text = (
        "La contraseña de tu cuenta de DoLean acaba de cambiar y se cerraron todas las sesiones abiertas.\n\n"
        "Si fuiste tú, no tienes que hacer nada.\n"
        "Si no fuiste tú, usa \"¿Olvidaste tu contraseña?\" en la aplicación para recuperar el acceso."
    )
    html_body = _html_layout(
        "Tu contraseña cambió",
        [
            "La contraseña de tu cuenta de DoLean acaba de cambiar y se cerraron todas las sesiones abiertas.",
            "Si fuiste tú, no tienes que hacer nada.",
            "Si no fuiste tú, usa «¿Olvidaste tu contraseña?» en la aplicación para recuperar el acceso.",
        ],
    )
    return build_message(recipient, "Tu contraseña de DoLean cambió", text, html_body)


def send_verification_email(recipient: str, code: str, token: str) -> bool:
    return _safe_deliver(verification_email(recipient, code, token), "verificación")


def send_password_reset_email(recipient: str, code: str, token: str) -> bool:
    return _safe_deliver(password_reset_email(recipient, code, token), "recuperación")


def send_password_changed_email(recipient: str) -> bool:
    return _safe_deliver(password_changed_email(recipient), "aviso de cambio de contraseña")
