import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.security import InvalidTokenError, create_jwt, decode_jwt, hash_opaque_token, hash_password, verify_password
from app.db.session import get_db
from app.models import AuthCodePurpose, Profile, RefreshSession, User, UserRole
from app.schemas.auth import (
    CodeCheckResponse,
    EmailRequest,
    LoginRequest,
    MessageResponse,
    RefreshTokenRequest,
    RegisterRequest,
    RegisterResponse,
    ResetPasswordRequest,
    TokenResponse,
    UserSummary,
    VerifyCodeRequest,
    VerifyEmailRequest,
)
from app.services import auth_codes
from app.services.email import send_password_changed_email, send_password_reset_email, send_verification_email

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["authentication"])

# Código de error legible por máquina para los clientes (la cabecera se expone por CORS).
ERROR_CODE_HEADER = "X-Error-Code"
GENERIC_RESEND_MESSAGE = "Si la cuenta existe y no está verificada, enviamos un nuevo código a tu correo."
GENERIC_FORGOT_MESSAGE = "Si el correo existe, recibirás un código e instrucciones para restablecer tu contraseña."
INVALID_CODE_MESSAGE = "El código no es válido o ya expiró"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def normalize_email(email: str) -> str:
    return str(email).strip().lower()


def user_response(user: User) -> UserSummary:
    return UserSummary(
        id=user.id,
        email=user.email,
        role=user.role.value,
        is_active=user.is_active,
        email_verified=user.email_verified_at is not None,
        created_at=user.created_at,
    )


def error(status_code: int, detail: str, code: str, headers: dict[str, str] | None = None) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail, headers={ERROR_CODE_HEADER: code, **(headers or {})})


def issue_token_pair(db: Session, user: User) -> TokenResponse:
    session_id = uuid.uuid4()
    access_expiry = timedelta(minutes=settings.access_token_expire_minutes)
    refresh_expiry = timedelta(days=settings.refresh_token_expire_days)
    refresh_token = create_jwt(user.id, "refresh", refresh_expiry, jti=str(session_id))
    db.add(
        RefreshSession(
            id=session_id,
            user_id=user.id,
            token_hash=hash_opaque_token(refresh_token),
            expires_at=utc_now() + refresh_expiry,
        )
    )
    return TokenResponse(
        access_token=create_jwt(user.id, "access", access_expiry),
        refresh_token=refresh_token,
        expires_in=int(access_expiry.total_seconds()),
    )


def revoke_all_sessions(db: Session, user: User) -> int:
    now = utc_now()
    sessions = list(db.scalars(select(RefreshSession).where(RefreshSession.user_id == user.id, RefreshSession.revoked_at.is_(None))))
    for session in sessions:
        session.revoked_at = now
    return len(sessions)


def active_user_by_email(db: Session, email: str) -> User | None:
    return db.scalar(select(User).where(User.email == normalize_email(email), User.is_active.is_(True)))


def queue_verification_email(db: Session, user: User, background_tasks: BackgroundTasks) -> None:
    issued = auth_codes.issue_code(db, user, AuthCodePurpose.EMAIL_VERIFICATION)
    db.commit()
    background_tasks.add_task(send_verification_email, user.email, issued.code, issued.link_token)


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED, summary="Registrar un usuario")
def register(payload: RegisterRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> RegisterResponse:
    """Crea la cuenta y envía un código de 6 dígitos (y un enlace) para verificar el correo."""
    email = normalize_email(payload.email)
    if db.scalar(select(User).where(User.email == email)) is not None:
        raise error(status.HTTP_409_CONFLICT, "El correo ya está registrado", "email_taken")
    display_name = (payload.display_name or "").strip() or None
    user = User(email=email, password_hash=hash_password(payload.password), role=UserRole.USER)
    user.profile = Profile(display_name=display_name)
    db.add(user)
    try:
        db.commit()
        db.refresh(user)
    except IntegrityError as exc:
        db.rollback()
        raise error(status.HTTP_409_CONFLICT, "El correo ya está registrado", "email_taken") from exc
    queue_verification_email(db, user, background_tasks)
    required = settings.email_verification_required
    message = (
        "Cuenta creada. Te enviamos un código de verificación a tu correo."
        if required
        else "Cuenta creada. Te enviamos un código para verificar tu correo; ya puedes iniciar sesión."
    )
    return RegisterResponse(**user_response(user).model_dump(), verification_required=required, message=message)


@router.post("/verify-email", response_model=TokenResponse, summary="Verificar el correo e iniciar sesión")
def verify_email(payload: VerifyEmailRequest, db: Session = Depends(get_db)) -> TokenResponse:
    """Acepta el código de 6 dígitos (email + code) o el token del enlace. Devuelve una sesión."""
    record = None
    user = None
    if payload.token:
        record = auth_codes.find_by_link_token(db, AuthCodePurpose.EMAIL_VERIFICATION, payload.token)
        user = db.get(User, record.user_id) if record else None
    else:
        user = active_user_by_email(db, payload.email)
        if user is not None and user.email_verified_at is not None:
            raise error(status.HTTP_409_CONFLICT, "El correo ya está verificado. Inicia sesión.", "email_already_verified")
        if user is not None:
            record = auth_codes.check_code(db, user, AuthCodePurpose.EMAIL_VERIFICATION, payload.code)
    if record is None or user is None or not user.is_active:
        db.commit()  # guarda los intentos fallidos
        raise error(status.HTTP_400_BAD_REQUEST, INVALID_CODE_MESSAGE, "invalid_code")
    auth_codes.consume_code(record)
    if user.email_verified_at is None:
        user.email_verified_at = utc_now()
    user.failed_login_attempts = 0
    user.locked_until = None
    tokens = issue_token_pair(db, user)
    db.commit()
    return tokens


@router.post("/resend-verification", response_model=MessageResponse, status_code=status.HTTP_202_ACCEPTED, summary="Reenviar el código de verificación")
def resend_verification(payload: EmailRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> MessageResponse:
    """Respuesta siempre igual (no revela si la cuenta existe). Un reenvío como máximo por minuto."""
    user = active_user_by_email(db, payload.email)
    if user is not None and user.email_verified_at is None:
        if auth_codes.seconds_until_resend(db, user, AuthCodePurpose.EMAIL_VERIFICATION) == 0:
            queue_verification_email(db, user, background_tasks)
    return MessageResponse(message=GENERIC_RESEND_MESSAGE)


@router.post("/login", response_model=TokenResponse, summary="Iniciar sesión")
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    email = normalize_email(payload.email)
    user = db.scalar(select(User).where(User.email == email))
    now = utc_now()
    locked_until = as_utc(user.locked_until) if user is not None else None
    if locked_until is not None and locked_until > now:
        wait = int((locked_until - now).total_seconds()) + 1
        raise error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Demasiados intentos fallidos. Inténtalo de nuevo en {max(1, round(wait / 60))} min.",
            "account_locked",
            {"Retry-After": str(wait)},
        )
    if user is None or user.password_hash is None or not verify_password(payload.password, user.password_hash):
        if user is not None:
            user.failed_login_attempts += 1
            if user.failed_login_attempts >= settings.login_max_failed_attempts:
                user.failed_login_attempts = 0
                user.locked_until = now + timedelta(minutes=settings.login_lockout_minutes)
                db.commit()
                raise error(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"Demasiados intentos fallidos. Inténtalo de nuevo en {settings.login_lockout_minutes} min.",
                    "account_locked",
                    {"Retry-After": str(settings.login_lockout_minutes * 60)},
                )
            db.commit()
        raise error(status.HTTP_401_UNAUTHORIZED, "Credenciales inválidas", "invalid_credentials", {"WWW-Authenticate": "Bearer"})
    if not user.is_active:
        raise error(status.HTTP_403_FORBIDDEN, "La cuenta está desactivada", "account_disabled")
    if settings.email_verification_required and user.email_verified_at is None:
        raise error(
            status.HTTP_403_FORBIDDEN,
            "Debes verificar tu correo antes de iniciar sesión. Revisa tu bandeja de entrada o solicita un nuevo código.",
            "email_not_verified",
        )
    user.failed_login_attempts = 0
    user.locked_until = None
    tokens = issue_token_pair(db, user)
    db.commit()
    return tokens


@router.post("/refresh", response_model=TokenResponse, summary="Renovar la sesión")
def refresh(payload: RefreshTokenRequest, db: Session = Depends(get_db)) -> TokenResponse:
    try:
        claims = decode_jwt(payload.refresh_token, "refresh")
        user_id = uuid.UUID(claims["sub"])
    except (InvalidTokenError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token inválido") from exc
    token_hash = hash_opaque_token(payload.refresh_token)
    session = db.scalar(select(RefreshSession).where(RefreshSession.token_hash == token_hash, RefreshSession.revoked_at.is_(None)))
    now = utc_now()
    if session is None:
        logger.warning("Refresh rejected: active session not found")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token inválido o expirado")
    if session.expires_at <= now:
        logger.warning("Refresh rejected: session expired")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token inválido o expirado")
    if session.user_id != user_id:
        logger.warning("Refresh rejected: token subject does not match session owner")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token inválido o expirado")
    user = db.scalar(select(User).where(User.id == user_id, User.is_active.is_(True)))
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuario no disponible")
    session.revoked_at = now
    tokens = issue_token_pair(db, user)
    db.commit()
    return tokens


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Cerrar sesión")
def logout(payload: RefreshTokenRequest, db: Session = Depends(get_db)) -> Response:
    try:
        decode_jwt(payload.refresh_token, "refresh")
    except InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token inválido") from exc
    session = db.scalar(select(RefreshSession).where(RefreshSession.token_hash == hash_opaque_token(payload.refresh_token)))
    if session is None or session.revoked_at is not None or session.expires_at <= utc_now():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token inválido, expirado o ya revocado")
    session.revoked_at = utc_now()
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT, summary="Cerrar sesión en todos los dispositivos")
def logout_all(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """Revoca todos los refresh tokens del usuario. Los access tokens caducan solos (15 min)."""
    revoke_all_sessions(db, current_user)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/forgot-password", response_model=MessageResponse, status_code=status.HTTP_202_ACCEPTED, summary="Solicitar recuperación de contraseña")
def forgot_password(payload: EmailRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> MessageResponse:
    """Envía un código de 6 dígitos y un enlace. Respuesta genérica; un envío por minuto como máximo."""
    user = active_user_by_email(db, payload.email)
    if user is not None and auth_codes.seconds_until_resend(db, user, AuthCodePurpose.PASSWORD_RESET) == 0:
        issued = auth_codes.issue_code(db, user, AuthCodePurpose.PASSWORD_RESET)
        db.commit()
        background_tasks.add_task(send_password_reset_email, user.email, issued.code, issued.link_token)
    return MessageResponse(message=GENERIC_FORGOT_MESSAGE)


@router.post("/verify-reset-code", response_model=CodeCheckResponse, summary="Comprobar un código de recuperación")
def verify_reset_code(payload: VerifyCodeRequest, db: Session = Depends(get_db)) -> CodeCheckResponse:
    """Permite a la app validar el código antes de pedir la nueva contraseña. No lo consume."""
    user = active_user_by_email(db, payload.email)
    record = auth_codes.check_code(db, user, AuthCodePurpose.PASSWORD_RESET, payload.code) if user else None
    db.commit()
    if record is None:
        raise error(status.HTTP_400_BAD_REQUEST, INVALID_CODE_MESSAGE, "invalid_code")
    return CodeCheckResponse(valid=True, message="El código es válido.")


@router.post("/reset-password", response_model=MessageResponse, summary="Restablecer contraseña")
def reset_password(payload: ResetPasswordRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> MessageResponse:
    """Acepta el token del enlace o email + código. Cierra todas las sesiones y avisa por correo."""
    record = None
    user = None
    if payload.token:
        record = auth_codes.find_by_link_token(db, AuthCodePurpose.PASSWORD_RESET, payload.token)
        user = db.get(User, record.user_id) if record else None
    else:
        user = active_user_by_email(db, payload.email)
        record = auth_codes.check_code(db, user, AuthCodePurpose.PASSWORD_RESET, payload.code) if user else None
    if record is None or user is None or not user.is_active:
        db.commit()
        raise error(status.HTTP_400_BAD_REQUEST, INVALID_CODE_MESSAGE, "invalid_code")
    auth_codes.consume_code(record)
    user.password_hash = hash_password(payload.new_password)
    # Quien recibe el código en su correo demuestra que es el dueño: queda verificado y desbloqueado.
    if user.email_verified_at is None:
        user.email_verified_at = utc_now()
    user.failed_login_attempts = 0
    user.locked_until = None
    revoke_all_sessions(db, user)
    db.commit()
    background_tasks.add_task(send_password_changed_email, user.email)
    return MessageResponse(message="La contraseña fue restablecida correctamente.")
