from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ProgressItem(BaseModel):
    analysis_id: UUID
    audio_file_id: UUID
    audio_filename: str
    project_id: UUID
    project_name: str
    analyzed_at: datetime
    duration_seconds: float | None
    tuning_score: float
    score_label: str | None
    mean_abs_cents: float | None
    in_tune_ratio: float | None
    scored_notes: int | None


class ProgressWeek(BaseModel):
    week_start: date = Field(description="Lunes de la semana (UTC)")
    recordings: int
    average_score: float
    best_score: float


class ProgressSummary(BaseModel):
    recordings: int
    average_score: float | None
    best_score: float | None
    latest_score: float | None
    first_score: float | None
    improvement: float | None = Field(description="Última puntuación menos la primera del periodo")
    average_mean_abs_cents: float | None
    trend: Literal["mejorando", "estable", "empeorando", "sin_datos"] = Field(
        description="Promedio de las últimas 3 grabaciones frente a las 3 anteriores (±3 puntos = estable)"
    )


class ProgressResponse(BaseModel):
    summary: ProgressSummary
    weekly: list[ProgressWeek]
    items: list[ProgressItem] = Field(description="Una entrada por audio (su análisis más reciente), de la más antigua a la más reciente")
