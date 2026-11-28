"""Historial de progreso de afinación del usuario autenticado."""

import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from statistics import mean

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models import Analysis, AudioFile, ProcessingStatus, Project, User
from app.schemas.progress import ProgressItem, ProgressResponse, ProgressSummary, ProgressWeek
from app.services.scoring import score_label

router = APIRouter(prefix="/users/me", tags=["progress"])

TREND_WINDOW = 3
TREND_TOLERANCE = 3.0


def trend(scores: list[float]) -> str:
    if len(scores) < 2:
        return "sin_datos"
    window = min(TREND_WINDOW, len(scores) // 2)
    recent = mean(scores[-window:])
    previous = mean(scores[-2 * window : -window])
    if recent - previous > TREND_TOLERANCE:
        return "mejorando"
    if previous - recent > TREND_TOLERANCE:
        return "empeorando"
    return "estable"


def weekly(items: list[ProgressItem]) -> list[ProgressWeek]:
    weeks: OrderedDict = OrderedDict()
    for item in items:
        day = item.analyzed_at.astimezone(timezone.utc).date()
        week_start = day - timedelta(days=day.weekday())
        weeks.setdefault(week_start, []).append(item.tuning_score)
    return [
        ProgressWeek(week_start=week, recordings=len(scores), average_score=round(mean(scores), 1), best_score=max(scores))
        for week, scores in weeks.items()
    ]


@router.get("/progress", response_model=ProgressResponse, summary="Historial de progreso de afinación")
def my_progress(
    project_id: uuid.UUID | None = Query(default=None, description="Limitar a un proyecto"),
    days: int | None = Query(default=None, ge=1, le=3650, description="Solo los últimos N días"),
    limit: int = Query(default=100, ge=1, le=500, description="Máximo de grabaciones (las más recientes)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProgressResponse:
    """Puntuación de cada audio del usuario a lo largo del tiempo.

    Se toma el análisis completado **más reciente de cada audio** (re-analizar no duplica
    puntos). Incluye un resumen (promedio, mejor, mejora y tendencia) y promedios semanales.
    """
    query = (
        select(Analysis, AudioFile, Project)
        .join(AudioFile, AudioFile.id == Analysis.audio_file_id)
        .join(Project, Project.id == AudioFile.project_id)
        .where(
            Project.owner_id == current_user.id,
            Analysis.status == ProcessingStatus.COMPLETED,
            Analysis.tuning_score.is_not(None),
        )
        .order_by(Analysis.created_at.desc())
    )
    if project_id is not None:
        query = query.where(Project.id == project_id)
    if days is not None:
        query = query.where(Analysis.created_at >= datetime.now(timezone.utc) - timedelta(days=days))

    latest_per_audio: dict[uuid.UUID, ProgressItem] = {}
    for analysis, audio, project in db.execute(query):
        if audio.id in latest_per_audio:
            continue
        latest_per_audio[audio.id] = ProgressItem(
            analysis_id=analysis.id,
            audio_file_id=audio.id,
            audio_filename=audio.original_filename,
            project_id=project.id,
            project_name=project.name,
            analyzed_at=analysis.created_at,
            duration_seconds=analysis.duration_seconds,
            tuning_score=analysis.tuning_score,
            score_label=score_label(analysis.tuning_score),
            mean_abs_cents=analysis.mean_abs_cents,
            in_tune_ratio=analysis.in_tune_ratio,
            scored_notes=analysis.scored_notes,
        )
        if len(latest_per_audio) >= limit:
            break

    items = sorted(latest_per_audio.values(), key=lambda item: item.analyzed_at)
    scores = [item.tuning_score for item in items]
    cents = [item.mean_abs_cents for item in items if item.mean_abs_cents is not None]
    summary = ProgressSummary(
        recordings=len(items),
        average_score=round(mean(scores), 1) if scores else None,
        best_score=max(scores) if scores else None,
        latest_score=scores[-1] if scores else None,
        first_score=scores[0] if scores else None,
        improvement=round(scores[-1] - scores[0], 1) if len(scores) >= 2 else None,
        average_mean_abs_cents=round(mean(cents), 1) if cents else None,
        trend=trend(scores),
    )
    return ProgressResponse(summary=summary, weekly=weekly(items), items=items)
