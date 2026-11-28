"""Códigos de un solo uso enviados por correo (verificación de correo y recuperación).

* El código de 6 dígitos se guarda como HMAC-SHA256 ligado al usuario y al propósito: aunque
  alguien lea la tabla, no puede probar códigos sin el secreto del servidor.
* El token del enlace (48 bytes aleatorios) se guarda como SHA-256, igual que los refresh tokens.
* Emitir un código nuevo invalida los anteriores del mismo propósito.
* Cada código admite `AUTH_CODE_MAX_ATTEMPTS` intentos erróneos; después queda inutilizado.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import generate_opaque_token, hash_opaque_token
from app.models import AuthCode, AuthCodePurpose, User


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def generate_numeric_code(digits: int = 6) -> str:
    return f"{secrets.randbelow(10**digits):0{digits}d}"


def hash_code(user_id, purpose: AuthCodePurpose, code: str) -> str:
    message = f"{purpose.value}:{user_id}:{code}".encode("utf-8")
    return hmac.new(settings.jwt_secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def expiry_minutes(purpose: AuthCodePurpose) -> int:
    if purpose == AuthCodePurpose.EMAIL_VERIFICATION:
        return settings.email_verification_expire_minutes
    return settings.password_reset_expire_minutes


@dataclass(frozen=True)
class IssuedCode:
    code: str
    link_token: str


def latest_code(db: Session, user: User, purpose: AuthCodePurpose) -> AuthCode | None:
    return db.scalar(
        select(AuthCode)
        .where(AuthCode.user_id == user.id, AuthCode.purpose == purpose)
        .order_by(AuthCode.created_at.desc())
        .limit(1)
    )


def seconds_until_resend(db: Session, user: User, purpose: AuthCodePurpose) -> int:
    """Segundos que faltan para poder enviar otro código (0 si ya se puede)."""
    last = latest_code(db, user, purpose)
    if last is None:
        return 0
    created = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=timezone.utc)
    remaining = settings.auth_code_resend_cooldown_seconds - (utc_now() - created).total_seconds()
    return max(0, int(remaining + 0.999))


def issue_code(db: Session, user: User, purpose: AuthCodePurpose) -> IssuedCode:
    """Invalida los códigos vigentes del mismo propósito y crea uno nuevo (sin commit)."""
    now = utc_now()
    db.execute(
        update(AuthCode)
        .where(AuthCode.user_id == user.id, AuthCode.purpose == purpose, AuthCode.used_at.is_(None))
        .values(used_at=now)
    )
    code = generate_numeric_code()
    link_token = generate_opaque_token()
    db.add(
        AuthCode(
            user_id=user.id,
            purpose=purpose,
            code_hash=hash_code(user.id, purpose, code),
            link_token_hash=hash_opaque_token(link_token),
            expires_at=now + timedelta(minutes=expiry_minutes(purpose)),
            created_at=now,
        )
    )
    return IssuedCode(code=code, link_token=link_token)


def _active_code(db: Session, user: User, purpose: AuthCodePurpose) -> AuthCode | None:
    return db.scalar(
        select(AuthCode)
        .where(
            AuthCode.user_id == user.id,
            AuthCode.purpose == purpose,
            AuthCode.used_at.is_(None),
            AuthCode.expires_at > utc_now(),
        )
        .order_by(AuthCode.created_at.desc())
        .limit(1)
    )


def check_code(db: Session, user: User, purpose: AuthCodePurpose, code: str) -> AuthCode | None:
    """Devuelve el código vigente si `code` es correcto. Cuenta los intentos fallidos (sin commit).

    No marca el código como usado: eso lo decide quien llama (consume_code).
    """
    record = _active_code(db, user, purpose)
    if record is None:
        return None
    if hmac.compare_digest(record.code_hash, hash_code(user.id, purpose, code.strip())):
        return record
    record.attempts += 1
    if record.attempts >= settings.auth_code_max_attempts:
        record.used_at = utc_now()
    return None


def find_by_link_token(db: Session, purpose: AuthCodePurpose, token: str) -> AuthCode | None:
    return db.scalar(
        select(AuthCode).where(
            AuthCode.link_token_hash == hash_opaque_token(token.strip()),
            AuthCode.purpose == purpose,
            AuthCode.used_at.is_(None),
            AuthCode.expires_at > utc_now(),
        )
    )


def consume_code(record: AuthCode) -> None:
    record.used_at = utc_now()
