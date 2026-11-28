from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.audio import ProcessingStatus


class CorrectionEdit(BaseModel):
    note_id: UUID
    target_midi: float = Field(ge=0, le=127)


class CorrectionRequestCreate(BaseModel):
    analysis_id: UUID
    edits: list[CorrectionEdit] = Field(min_length=1, max_length=64)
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


class CorrectionStartResponse(BaseModel):
    correction_request_id: UUID
    job_id: UUID
    status: ProcessingStatus
    status_url: str
    # URL pública del worker (plan gratuito de Render). Render no despierta un servicio dormido
    # con peticiones que salen de otro servicio de Render, así que el cliente (navegador o app)
    # debe hacerle un GET mientras el trabajo siga pendiente. None si no aplica.
    worker_wake_url: str | None = None


class ProcessedVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_audio_file_id: UUID
    correction_request_id: UUID | None
    storage_key: str
    content_type: str
    size_bytes: int | None
    created_at: datetime
