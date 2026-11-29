import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models import Analysis, AudioFile, NoteSegment, ProcessingJob, ProcessingStatus, Project, User
from app.schemas.audio import (
    AnalysisKeyResponse,
    AnalysisNotesResponse,
    AnalysisResponse,
    AnalysisStartResponse,
    KeyInfo,
    NoteTargetSuggestion,
    PitchClassWeight,
    ProcessingJobResponse,
)
from app.services.key_suggestions import resolve_key, suggest_targets
from app.services.worker_wake import wake_worker
from app.core.config import settings
from app.tasks.analysis import analyze_audio_task, run_analysis


router = APIRouter(tags=["analyses"])


def owned_audio(audio_file_id: uuid.UUID, user_id: uuid.UUID, db: Session) -> AudioFile:
    audio_file = db.scalar(
        select(AudioFile)
        .join(Project, Project.id == AudioFile.project_id)
        .where(AudioFile.id == audio_file_id, Project.owner_id == user_id)
    )
    if audio_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Archivo de audio no encontrado")
    return audio_file


def owned_analysis(analysis_id: uuid.UUID, user_id: uuid.UUID, db: Session) -> Analysis:
    analysis = db.scalar(
        select(Analysis)
        .join(AudioFile, AudioFile.id == Analysis.audio_file_id)
        .join(Project, Project.id == AudioFile.project_id)
        .where(Analysis.id == analysis_id, Project.owner_id == user_id)
        .options(selectinload(Analysis.notes))
    )
    if analysis is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Análisis no encontrado")
    return analysis


STALE_ANALYSIS_AFTER = timedelta(minutes=45)


def _is_stale(analysis: Analysis) -> bool:
    updated = analysis.updated_at or analysis.created_at
    if updated is None:
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - updated > STALE_ANALYSIS_AFTER


@router.post(
    "/audio-files/{audio_file_id}/analyses",
    response_model=AnalysisStartResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Solicitar análisis de afinación",
)
def create_analysis(
    audio_file_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AnalysisStartResponse:
    audio_file = owned_audio(audio_file_id, current_user.id, db)
    active_analysis = db.scalar(
        select(Analysis)
        .where(
            Analysis.audio_file_id == audio_file.id,
            Analysis.status.in_([ProcessingStatus.PENDING, ProcessingStatus.PROCESSING]),
        )
        .order_by(Analysis.created_at.desc())
    )
    if active_analysis is not None and _is_stale(active_analysis):
        # El worker se reinició a mitad del trabajo: se marca como fallido para no bloquear al usuario.
        active_analysis.status = ProcessingStatus.FAILED
        active_analysis.error_message = "El análisis se interrumpió (reinicio del servidor). Vuelve a intentarlo."
        for stale_job in db.scalars(select(ProcessingJob).where(ProcessingJob.analysis_id == active_analysis.id)):
            if stale_job.status in (ProcessingStatus.PENDING, ProcessingStatus.PROCESSING):
                stale_job.status = ProcessingStatus.FAILED
                stale_job.error_message = active_analysis.error_message
        db.commit()
        active_analysis = None
    if active_analysis is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Ya existe un análisis en ejecución")

    analysis = Analysis(audio_file_id=audio_file.id, status=ProcessingStatus.PENDING)
    db.add(analysis)
    db.flush()
    job = ProcessingJob(analysis_id=analysis.id, job_type="pitch_analysis", status=ProcessingStatus.PENDING)
    db.add(job)
    db.commit()
    db.refresh(analysis)
    db.refresh(job)
    if settings.dsp_algorithm.lower() != "pyin":
        # YIN numpy: se ejecuta en la propia API tras responder (segundos, sin esperar al worker).
        background_tasks.add_task(run_analysis, str(analysis.id), str(job.id))
        return AnalysisStartResponse(
            analysis_id=analysis.id,
            job_id=job.id,
            status=analysis.status,
            analysis_url=f"/api/v1/analyses/{analysis.id}",
            status_url=f"/api/v1/jobs/{job.id}",
        )
    try:
        task = analyze_audio_task.delay(str(analysis.id), str(job.id))
        wake_worker(min_interval_seconds=0)
        job.celery_task_id = task.id
        db.commit()
    except Exception as exc:
        db.rollback()
        analysis = db.get(Analysis, analysis.id)
        job = db.get(ProcessingJob, job.id)
        if analysis is not None:
            analysis.status = ProcessingStatus.FAILED
            analysis.error_message = "No fue posible encolar el análisis."
        if job is not None:
            job.status = ProcessingStatus.FAILED
            job.error_message = "No fue posible encolar el análisis."
        db.commit()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="No se pudo iniciar el procesamiento") from exc

    return AnalysisStartResponse(
        analysis_id=analysis.id,
        job_id=job.id,
        status=analysis.status,
        analysis_url=f"/api/v1/analyses/{analysis.id}",
        status_url=f"/api/v1/jobs/{job.id}",
    )


@router.get("/analyses/{analysis_id}", response_model=AnalysisResponse, summary="Consultar un análisis")
def get_analysis(
    analysis_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Analysis:
    return owned_analysis(analysis_id, current_user.id, db)


@router.get("/analyses/{analysis_id}/notes", response_model=AnalysisNotesResponse, summary="Listar notas detectadas")
def list_analysis_notes(
    analysis_id: uuid.UUID,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AnalysisNotesResponse:
    owned_analysis(analysis_id, current_user.id, db)
    total = db.scalar(select(func.count()).select_from(NoteSegment).where(NoteSegment.analysis_id == analysis_id)) or 0
    notes = list(
        db.scalars(
            select(NoteSegment)
            .where(NoteSegment.analysis_id == analysis_id)
            .order_by(NoteSegment.segment_index)
            .offset(offset)
            .limit(limit)
        )
    )
    return AnalysisNotesResponse(items=notes, analysis_id=analysis_id, total=total, limit=limit, offset=offset)


@router.get("/jobs/{job_id}", response_model=ProcessingJobResponse, summary="Consultar estado de un trabajo")
def get_job(
    job_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProcessingJob:
    job = db.scalar(
        select(ProcessingJob)
        .join(Analysis, Analysis.id == ProcessingJob.analysis_id)
        .join(AudioFile, AudioFile.id == Analysis.audio_file_id)
        .join(Project, Project.id == AudioFile.project_id)
        .where(ProcessingJob.id == job_id, Project.owner_id == current_user.id)
    )
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trabajo no encontrado")
    runs_on_worker = (job.job_type == "pitch_correction" and settings.correction_algorithm.lower() == "librosa") or (
        job.job_type == "pitch_analysis" and settings.dsp_algorithm.lower() == "pyin"
    )
    if runs_on_worker and job.status in (ProcessingStatus.PENDING, ProcessingStatus.PROCESSING):
        # Mantiene despierto al worker gratuito mientras se consulta el trabajo. Los análisis YIN
        # corren en la API: despertar al worker solo gastaría horas gratuitas de instancia.
        wake_worker()
    return job


def key_info(key) -> KeyInfo:
    from app.dsp.key import NOTE_NAMES

    return KeyInfo(
        tonic=key.tonic_name,
        mode=key.mode,
        label=key.label,
        confidence=key.correlation,
        scale=[NOTE_NAMES[pc] for pc in key.pitch_classes],
    )


@router.get("/analyses/{analysis_id}/key", response_model=AnalysisKeyResponse, summary="Tonalidad y notas objetivo sugeridas")
def get_analysis_key(
    analysis_id: uuid.UUID,
    scale: str = Query(default="detected", pattern="^(detected|chromatic|custom)$", description="Escala para las sugerencias"),
    tonic: str | None = Query(default=None, description="Con scale=custom: C, C#, Db, Do, Re…"),
    mode: str | None = Query(default=None, pattern="^(major|minor)$", description="Con scale=custom"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AnalysisKeyResponse:
    """Detecta la tonalidad (Krumhansl–Schmuckler) y sugiere la nota objetivo de cada nota.

    Con ``scale=detected`` cada nota va a la nota de la escala detectada más cercana; con
    ``chromatic`` al semitono más cercano; con ``custom`` a la escala indicada en tonic/mode.
    """
    from app.dsp.key import NOTE_NAMES

    analysis = owned_analysis(analysis_id, current_user.id, db)
    if analysis.status != ProcessingStatus.COMPLETED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="El análisis aún no está completado")
    notes = sorted(analysis.notes, key=lambda note: note.segment_index)
    try:
        used, estimate = resolve_key(notes, scale, tonic, mode)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return AnalysisKeyResponse(
        analysis_id=analysis.id,
        detected=key_info(estimate.key) if estimate else None,
        used=key_info(used) if used else None,
        margin=round(estimate.margin, 4) if estimate else None,
        alternatives=[key_info(key) for key in estimate.alternatives] if estimate else [],
        histogram=[PitchClassWeight(pitch_class=NOTE_NAMES[i], weight=w) for i, w in enumerate(estimate.histogram)] if estimate else [],
        suggestions=[
            NoteTargetSuggestion(
                note_id=s.note.id,
                segment_index=s.note.segment_index,
                start_time=s.note.start_time,
                end_time=s.note.end_time,
                detected_midi=s.note.detected_midi,
                note_name=s.note.note_name,
                deviation_cents=s.note.deviation_cents,
                target_midi=s.target_midi,
                target_note=s.target_note,
                shift_cents=s.shift_cents,
                in_scale=s.in_scale,
            )
            for s in suggest_targets(notes, used)
        ],
    )
