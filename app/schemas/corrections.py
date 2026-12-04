from datetime import datetime
from uuid import UUID

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.audio import ProcessingStatus


class CorrectionEdit(BaseModel):
    note_id: UUID
    target_midi: float = Field(ge=0, le=127)


class AutoCorrection(BaseModel):
    """Corrección automática: el backend elige el objetivo de cada nota."""

    scale: Literal["detected", "chromatic", "custom"] = Field(
        default="detected",
        description="detected: escala de la tonalidad detectada; chromatic: semitono más cercano; custom: tonic + mode",
    )
    tonic: str | None = Field(default=None, description="Con scale=custom: C, C#, Db, Do, Re…")
    mode: Literal["major", "minor"] | None = None
    min_shift_cents: float = Field(default=10, ge=0, le=100, description="No se tocan las notas que ya están a menos de estos cents")


class CorrectionRequestCreate(BaseModel):
    analysis_id: UUID
    edits: list[CorrectionEdit] | None = Field(default=None, min_length=1, max_length=64)
    auto: AutoCorrection | None = Field(default=None, description="Alternativa a edits: corrige todas las notas automáticamente")
    output_format: str = Field(default="wav", pattern="^wav$")
    strength: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Intensidad de la corrección: 1 lleva cada nota al objetivo, 0.5 corrige la mitad de la desviación.",
    )
    transition_ms: int = Field(
        default=60,
        ge=0,
        le=300,
        description="Duración de la transición suave al entrar, salir y pasar entre notas corregidas (ms).",
    )
    retune_speed_ms: int | None = Field(
        default=None,
        ge=0,
        le=1000,
        description=(
            "Velocidad de corrección: con qué rapidez la altura se lleva al objetivo dentro de cada nota. "
            "Vacío = desplazamiento constante por nota (conserva todo el vibrato y la deriva). "
            "0–30 ms aplana la nota (estilo Auto-Tune); 100–300 ms corrige la deriva lenta y conserva el vibrato."
        ),
    )
    humanize: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="0–1: corrige menos los desvíos pequeños y del todo los grandes (1 = casi no toca desvíos de ~10 cents).",
    )
    engine: Literal["psola", "praat", "world"] | None = Field(
        default=None,
        description=(
            "Motor de síntesis: psola (por defecto, rápido), praat (Praat/parselmouth) o world "
            "(vocoder WORLD). Vacío = el configurado en el servidor. GET /corrections/engines lista los disponibles."
        ),
    )

    @model_validator(mode="after")
    def edits_or_auto(self) -> "CorrectionRequestCreate":
        if (self.edits is None) == (self.auto is None):
            raise ValueError("Envía edits (manual) o auto (automática), pero no ambos")
        return self


class CorrectionStartResponse(BaseModel):
    correction_request_id: UUID
    job_id: UUID
    status: ProcessingStatus
    status_url: str
    # URL pública del worker (plan gratuito de Render). Render no despierta un servicio dormido
    # con peticiones que salen de otro servicio de Render, así que el cliente (navegador o app)
    # debe hacerle un GET mientras el trabajo siga pendiente. None si no aplica.
    worker_wake_url: str | None = None


class CorrectionEnginesResponse(BaseModel):
    default: str
    available: list[str]


class ProcessedVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_audio_file_id: UUID
    correction_request_id: UUID | None
    storage_key: str
    content_type: str
    size_bytes: int | None
    created_at: datetime
    quality: dict | None = Field(
        default=None,
        description="Verificación de la corrección: notes_measured, passes, mean_abs_error_cents (lo pedido vs lo obtenido), max_abs_error_cents y mean_abs_to_target_cents (distancia a la nota objetivo)",
    )
