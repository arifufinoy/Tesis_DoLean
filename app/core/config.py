from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "DoLean Backend"
    app_version: str = "0.1.0"
    environment: str = "development"
    log_level: str = "INFO"
    api_v1_prefix: str = "/api/v1"
    database_url: str = "postgresql+psycopg://dolean:change-me-local@db:5432/dolean"
    redis_url: str = "redis://redis:6379/0"
    minio_endpoint: str = "minio:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "change-me-minio"
    minio_secure: bool = False
    minio_bucket: str = "audio-files"
    minio_region: str | None = None
    minio_auto_create_bucket: bool = True
    worker_wake_url: str | None = None
    # "yin": YIN numpy en la propia API (segundos). "pyin": pYIN con librosa en el worker Celery.
    dsp_algorithm: str = "yin"
    # "psola" (por defecto): PSOLA propio con marcas por similitud, f0 continua y consonantes
    #   intactas. Es el que suena más fluido con voz real (decisión tras escuchar Praat en uso).
    # "praat": Praat/parselmouth, disponible a pedido.
    # "world": vocoder WORLD. Los tres corren en la API (extra "engines" para praat y world).
    # "librosa": método anterior (vocoder de fase) en el worker Celery.
    correction_algorithm: str = "psola"
    cors_origins: str = Field(default="http://localhost:3000,http://localhost:5173")
    jwt_secret_key: str = "change-me-local-jwt-secret-at-least-32-characters"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30
    password_reset_expire_minutes: int = 30
    smtp_host: str | None = "mailpit"
    smtp_port: int = 1025
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = False
    smtp_use_ssl: bool = False
    smtp_from_email: str = "no-reply@dolean.local"
    smtp_from_name: str = "DoLean"
    # Si está definida, los correos se envían por la API HTTPS de Brevo en lugar de SMTP.
    brevo_api_key: str | None = None
    password_reset_url: str = "http://localhost:3000/reset-password"
    # Verificación de correo. Con EMAIL_VERIFICATION_REQUIRED=false las cuentas nuevas pueden
    # iniciar sesión sin verificar (útil mientras los clientes implementan la pantalla).
    email_verification_required: bool = True
    email_verification_expire_minutes: int = 30
    email_verification_url: str = "http://localhost:3000/verify-email"
    # Códigos de un solo uso: intentos fallidos permitidos y espera mínima entre reenvíos.
    auth_code_max_attempts: int = 5
    auth_code_resend_cooldown_seconds: int = 60
    # Bloqueo temporal de la cuenta tras varios inicios de sesión fallidos seguidos.
    login_max_failed_attempts: int = 5
    login_lockout_minutes: int = 15
    # Espacio máximo por usuario (originales + WAV normalizados + versiones corregidas).
    user_storage_quota_bytes: int = 300 * 1024 * 1024
    # Mantenimiento automático (limpieza). Por defecto solo corre en producción.
    maintenance_enabled: bool | None = None
    maintenance_interval_hours: float = 6.0
    unverified_account_days: int = 7
    orphan_object_grace_hours: int = 24
    stale_job_minutes: int = 60

    @property
    def maintenance_active(self) -> bool:
        if self.maintenance_enabled is not None:
            return self.maintenance_enabled
        return self.environment.lower() == "production"
    audio_max_size_bytes: int = 50 * 1024 * 1024
    audio_max_duration_seconds: int = 180
    audio_normalized_sample_rate: int = 44100
    dsp_frame_length: int = 2048
    dsp_hop_length: int = 256
    dsp_activity_top_db: float = 35.0
    dsp_min_confidence: float = 0.55
    dsp_min_segment_seconds: float = 0.08
    dsp_max_gap_frames: int = 2
    dsp_fmin_hz: float = 65.4064
    dsp_fmax_hz: float = 2093.0
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore")

    @field_validator("database_url")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        """Los proveedores (Render, Heroku) entregan postgres:// o postgresql://; SQLAlchemy necesita el driver psycopg."""
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix):]
        return value

    @field_validator("minio_endpoint")
    @classmethod
    def strip_endpoint_scheme(cls, value: str) -> str:
        return value.removeprefix("https://").removeprefix("http://").rstrip("/")

    @model_validator(mode="after")
    def check_production_settings(self) -> "Settings":
        if self.environment.lower() != "production":
            return self
        problems = []
        if "change-me" in self.jwt_secret_key or len(self.jwt_secret_key) < 32:
            problems.append("JWT_SECRET_KEY debe ser un secreto propio de al menos 32 caracteres")
        if "change-me" in self.minio_secret_key:
            problems.append("MINIO_SECRET_KEY no puede ser el valor por defecto")
        if any(host in self.database_url for host in ("localhost", "127.0.0.1", "@db:")):
            problems.append("DATABASE_URL apunta a un host local")
        if any(host in self.redis_url for host in ("localhost", "127.0.0.1", "//redis:")):
            problems.append("REDIS_URL apunta a un host local")
        if any(host in self.minio_endpoint for host in ("localhost", "127.0.0.1", "minio:")):
            problems.append("MINIO_ENDPOINT apunta a un host local")
        if problems:
            raise ValueError("Configuración de producción inválida: " + "; ".join(problems))
        return self

    @property
    def smtp_enabled(self) -> bool:
        return bool(self.smtp_host and self.smtp_host.strip())

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

