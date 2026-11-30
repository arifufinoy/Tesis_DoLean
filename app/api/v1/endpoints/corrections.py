import uuid
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models import Analysis, AudioFile, CorrectionRequest, ProcessedVersion, ProcessingJob, ProcessingStatus, Project, User
from app.dsp.engines import available_engines, default_engine, engine_available
from app.schemas.corrections import CorrectionEnginesResponse, CorrectionRequestCreate, CorrectionStartResponse, ProcessedVersionResponse
from app.core.config import settings
from app.services.key_suggestions import resolve_key, suggest_targets
from app.services.worker_wake import wake_worker
from app.services.correction import segments_overlap
from app.tasks.correction import correct_audio_task, run_correction
from app.storage.minio_storage import stream_file

router = APIRouter(tags=["corrections"])


def owned_audio(audio_file_id: uuid.UUID, user_id: uuid.UUID, db: Session) -> AudioFile:
    audio = db.scalar(select(AudioFile).join(Project).where(AudioFile.id == audio_file_id, Project.owner_id == user_id))
    if audio is None:
        raise HTTPException(status_code=404, detail="Archivo de audio no encontrado")
    return audio


@router.get("/corrections/engines", response_model=CorrectionEnginesResponse, summary="Motores de corrección disponibles")
def list_engines(current_user: User = Depends(get_current_user)) -> CorrectionEnginesResponse:
    del current_user
    return CorrectionEnginesResponse(default=default_engine(), available=available_engines())


@router.post("/audio-files/{audio_file_id}/corrections", response_model=CorrectionStartResponse, status_code=status.HTTP_202_ACCEPTED, summary="Solicitar corrección de afinación")
def create_correction(audio_file_id: uuid.UUID, payload: CorrectionRequestCreate, background_tasks: BackgroundTasks, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> CorrectionStartResponse:
    audio = owned_audio(audio_file_id, current_user.id, db)
    algorithm = (payload.engine or default_engine()).lower()
    if algorithm != "librosa" and not engine_available(algorithm):
        raise HTTPException(
            status_code=422,
            detail=f"El motor de corrección '{algorithm}' no está instalado en el servidor",
            headers={"X-Error-Code": "engine_unavailable"},
        )
    analysis = db.scalar(select(Analysis).where(Analysis.id == payload.analysis_id, Analysis.audio_file_id == audio.id).options(selectinload(Analysis.notes)))
    if analysis is None:
        raise HTTPException(status_code=404, detail="Análisis no encontrado para el archivo indicado")
    if analysis.status != ProcessingStatus.COMPLETED:
        raise HTTPException(status_code=409, detail="El análisis debe estar completado")
    notes = {note.id: note for note in analysis.notes}
    applied_key = None
    if payload.auto is not None:
        # Corrección automática: objetivo de cada nota según la escala elegida.
        try:
            applied_key, _ = resolve_key(list(analysis.notes), payload.auto.scale, payload.auto.tonic, payload.auto.mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        requested = [
            (suggestion.note.id, float(suggestion.target_midi))
            for suggestion in suggest_targets(sorted(analysis.notes, key=lambda n: n.segment_index), applied_key)
            if abs(suggestion.shift_cents) >= payload.auto.min_shift_cents
        ]
        if not requested:
            raise HTTPException(
                status_code=422,
                detail="Todas las notas ya están afinadas respecto a la escala elegida",
                headers={"X-Error-Code": "nothing_to_correct"},
            )
    else:
        requested = [(edit.note_id, edit.target_midi) for edit in payload.edits]
    edits: list[dict] = []
    intervals: list[tuple[float, float]] = []
    for note_id, target_midi in requested:
        note = notes.get(note_id)
        if note is None or note.detected_midi is None:
            raise HTTPException(status_code=422, detail="Una nota no pertenece al análisis o no tiene tono detectable")
        interval = (note.start_time, note.end_time)
        if any(segments_overlap(interval, other) for other in intervals):
            raise HTTPException(status_code=422, detail="Los segmentos de corrección no pueden superponerse")
        intervals.append(interval)
        edits.append({"note_id": str(note.id), "start_time": note.start_time, "end_time": note.end_time, "n_steps": target_midi - note.detected_midi, "target_midi": target_midi})
    parameters = {
        "analysis_id": str(analysis.id),
        "edits": edits,
        "output_format": payload.output_format,
        "strength": payload.strength,
        "transition_ms": payload.transition_ms,
        "retune_speed_ms": payload.retune_speed_ms,
        "humanize": payload.humanize,
        "algorithm": algorithm,
        "mode": "auto" if payload.auto is not None else "manual",
        "scale": (f"{applied_key.tonic_name} {applied_key.mode}" if applied_key else "chromatic") if payload.auto is not None else None,
    }
    correction = CorrectionRequest(analysis_id=analysis.id, parameters=parameters, status=ProcessingStatus.PENDING)
    db.add(correction)
    db.flush()
    job = ProcessingJob(analysis_id=analysis.id, job_type="pitch_correction", status=ProcessingStatus.PENDING)
    db.add(job)
    db.commit()
    db.refresh(correction)
    db.refresh(job)
    on_worker = algorithm == "librosa"
    if on_worker:
        task = correct_audio_task.delay(str(correction.id), str(job.id))
        wake_worker(min_interval_seconds=0)
        job.celery_task_id = task.id
        db.commit()
    else:
        # PSOLA, Praat y WORLD tardan segundos: se ejecutan en la API tras responder.
        background_tasks.add_task(run_correction, str(correction.id), str(job.id))
    return CorrectionStartResponse(
        correction_request_id=correction.id,
        job_id=job.id,
        status=correction.status,
        status_url=f"/api/v1/jobs/{job.id}",
        worker_wake_url=settings.worker_wake_url if on_worker else None,
    )


@router.get("/audio-files/{audio_file_id}/versions", response_model=list[ProcessedVersionResponse], summary="Listar versiones corregidas")
def list_versions(audio_file_id: uuid.UUID, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[ProcessedVersion]:
    owned_audio(audio_file_id, current_user.id, db)
    return list(db.scalars(select(ProcessedVersion).where(ProcessedVersion.source_audio_file_id == audio_file_id).order_by(ProcessedVersion.created_at.desc()).offset(offset).limit(limit)))


@router.get("/versions/{version_id}", response_model=ProcessedVersionResponse, summary="Consultar una versión corregida")
def get_version(version_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> ProcessedVersion:
    version = db.scalar(select(ProcessedVersion).join(AudioFile).join(Project).where(ProcessedVersion.id == version_id, Project.owner_id == current_user.id))
    if version is None:
        raise HTTPException(status_code=404, detail="Versión no encontrada")
    return version


@router.get("/versions/{version_id}/download", summary="Descargar una versión corregida")
def download_version(version_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> StreamingResponse:
    version = get_version(version_id, current_user, db)
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(f'corrected-{version.id}.wav')}"}
    return StreamingResponse(stream_file(version.storage_key), media_type=version.content_type, headers=headers)
