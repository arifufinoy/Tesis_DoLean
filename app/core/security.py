import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import settings

# Parámetros recomendados por OWASP para Argon2id (m=19 MiB, t=2, p=1). Usan ~3 veces
# menos memoria que los valores por defecto (64 MiB), clave en instancias de 512 MB.
# Los hashes existentes siguen verificándose porque cada hash guarda sus parámetros.
password_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)


class InvalidTokenError(ValueError):
    """Indica que un JWT no es válido o no corresponde al flujo solicitado."""


def hash_password(password: str) -> str:
    return password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(48)


def hash_opaque_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_jwt(subject: uuid.UUID, token_type: str, expires_delta: timedelta, jti: str | None = None) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "type": token_type,
        "iat": now,
        "exp": now + expires_delta,
        "jti": jti or str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_jwt(token: str, expected_type: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    except jwt.PyJWTError as exc:
        raise InvalidTokenError("Invalid token") from exc
    if payload.get("type") != expected_type or not payload.get("sub"):
        raise InvalidTokenError("Invalid token type")
    return payload

