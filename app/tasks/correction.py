import logging
import tempfile
import time
import uuid
from pathlib import Path

from app.core.config import settings
from app.db.session import SessionLocal
from app.models import CorrectionRequest, ProcessedVersion, ProcessingJob, ProcessingStatus
from app.services import audio_cache
from app.services.correction import AUTO_MIN_NOTE_MS, correct_segments
from app.storage.minio_storage import download_file, put_file
from app.tasks.celery_app import celery_app, peak_memory_mb

logger = logging.getLogger(__name__)


@celery_app.task(bind=True, name="dolean.correction.pitch")
def correct_audio_task(self, correction_id: str, job_id: str) -> None:
    del self
    run_correction(correction_id, job_id)


def run_correction(correction_id: str, job_id: str) -> None:
    """Ejecuta y persiste una corrección. Se usa en la API (psola) o desde Celery (librosa)."""
    started = time.perf_counter()
    db = SessionLocal()
    correction_uuid = uuid.UUID(correction_id)
    job_uuid = uuid.UUID(job_id)
    try:
        correction = db.get(CorrectionRequest, correction_uuid)
        job = db.get(ProcessingJob, job_uuid)
        if correction is None or job is None:
            raise ValueError("La solicitud de corrección no existe")
        job.status = ProcessingStatus.PROCESSING
        correction.status = ProcessingStatus.PROCESSING
        db.commit()
        source_audio = correction.analysis.audio_file
        if source_audio is None or not source_audio.normalized_storage_key:
            raise ValueError("El archivo no tiene una representación normalizada")
        parameters = correction.parameters
        with tempfile.TemporaryDirectory(prefix="dolean-correction-") as directory:
            key = source_audio.normalized_storage_key
            source = audio_cache.get(key)
            if source is None:
                source = Path(directory) / "source.wav"
                download_file(key, source)
                audio_cache.store(key, source)
            output = Path(directory) / "corrected.wav"
            quality: dict = {}
            correct_segments(
                source,
                output,
                parameters["edits"],
                strength=float(parameters.get("strength", 1.0)),
                transition_ms=float(parameters.get("transition_ms", 60)),
                algorithm=parameters.get("algorithm"),
                min_note_ms=AUTO_MIN_NOTE_MS if parameters.get("mode") == "auto" else 0.0,
                retune_speed_ms=parameters.get("retune_speed_ms"),
                humanize=float(parameters.get("humanize") or 0.0),
                report=quality,
            )
            # Verificación de la corrección (error final por nota); se reasigna el dict para que
            # SQLAlchemy detecte el cambio en la columna JSON.
            correction.parameters = {**parameters, "quality": quality}
            storage_key = f"projects/{source_audio.project_id}/versions/{uuid.uuid4()}.wav"
            put_file(output, storage_key, "audio/wav")
            version = ProcessedVersion(
                source_audio_file_id=source_audio.id,
                correction_request_id=correction.id,
                storage_key=storage_key,
                content_type="audio/wav",
                size_bytes=output.stat().st_size,
            )
            db.add(version)
        correction.status = ProcessingStatus.COMPLETED
        job.status = ProcessingStatus.COMPLETED
        job.error_message = None
        db.commit()
        logger.info(
            "Corrección %s (%s): %d notas en %.2f s, error final %s c, pico de memoria %.0f MB",
            correction_id,
            parameters.get("algorithm", settings.correction_algorithm),
            len(parameters["edits"]),
            time.perf_counter() - started,
            correction.parameters.get("quality", {}).get("mean_abs_error_cents", "—"),
            peak_memory_mb(),
        )
    except Exception:
        db.rollback()
        logger.exception("Audio correction failed", extra={"correction_id": correction_id, "job_id": job_id})
        correction = db.get(CorrectionRequest, correction_uuid)
        job = db.get(ProcessingJob, job_uuid)
        if correction is not None:
            correction.status = ProcessingStatus.FAILED
        if job is not None:
            job.status = ProcessingStatus.FAILED
            job.error_message = "No fue posible completar la corrección de audio."
        db.commit()
    finally:
        db.close()
