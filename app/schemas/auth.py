from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

CODE_PATTERN = r"^\d{6}$"


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str | None = Field(default=None, max_length=120, description="Nombre visible opcional del perfil")


class EmailRequest(BaseModel):
    email: EmailStr


class VerifyEmailRequest(BaseModel):
    """Verificación con el código de 6 dígitos (email + code) o con el token del enlace (token)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    email: EmailStr | None = None
    code: str | None = Field(default=None, pattern=CODE_PATTERN)
    token: str | None = Field(default=None, min_length=32, max_length=512)

    @model_validator(mode="after")
    def code_or_token(self) -> "VerifyEmailRequest":
        if not self.token and not (self.email and self.code):
            raise ValueError("Envía email y code, o el token del enlace")
        return self


class VerifyCodeRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: EmailStr
    code: str = Field(pattern=CODE_PATTERN)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RefreshTokenRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    refresh_token: str = Field(min_length=32, max_length=512)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    """Restablecimiento con el token del enlace (token) o con email + código de 6 dígitos."""

    model_config = ConfigDict(str_strip_whitespace=True)

    token: str | None = Field(default=None, min_length=32, max_length=512)
    email: EmailStr | None = None
    code: str | None = Field(default=None, pattern=CODE_PATTERN)
    new_password: str = Field(min_length=8, max_length=128)

    @model_validator(mode="after")
    def code_or_token(self) -> "ResetPasswordRequest":
        if not self.token and not (self.email and self.code):
            raise ValueError("Envía el token del enlace, o email y code")
        return self


class UserSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    role: str
    is_active: bool
    email_verified: bool
    created_at: datetime


class RegisterResponse(UserSummary):
    verification_required: bool = Field(description="True si el usuario debe verificar su correo antes de iniciar sesión")
    message: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Duración del access token en segundos")


class MessageResponse(BaseModel):
    message: str


class CodeCheckResponse(BaseModel):
    valid: bool
    message: str


class ProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    email: EmailStr
    role: str
    is_active: bool
    email_verified: bool
    display_name: str | None
    bio: str | None
    created_at: datetime
    updated_at: datetime


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    display_name: str | None = Field(default=None, max_length=120)
    bio: str | None = Field(default=None, max_length=5000)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

