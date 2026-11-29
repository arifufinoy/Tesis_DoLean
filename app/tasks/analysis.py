"""Celery task for persisted pitch analysis."""

import logging
import tempfile
import time
import uuid
from pathlib import Path

from app.core.config import settings
from app.db.session import SessionLocal
from app.services import audio_cache
from app.services.scoring import score_notes
from app.dsp.key import estimate_key
from app.dsp.pitch import analyze_pitch
from app.models import Analysis, NoteSegment, ProcessingJob, ProcessingStatus
from app.storage.minio_storage import StorageError, download_file
from app.tasks.celery_app import celery_app, peak_memory_mb


logger = logging.getLogger(__name__)


def _analyze_file(source: Path, timings: dict[str, float] | None = None):
    """Elige el analizador según DSP_ALGORITHM (yin por defecto, pyin opcional)."""
    if settings.dsp_algorithm.lower() == "pyin":
        return analyze_pitch(source)
    from app.dsp.yin import analyze_pitch_yin

    return analyze_pitch_yin(source, timings=timings)


@celery_app.task(bind=True, name="dolean.analysis.pitch")
def analyze_audio_task(self, analysis_id: str, job_id: str) -> None:
    del self
    run_analysis(analysis_id, job_id)


def run_analysis(analysis_id: str, job_id: str) -> None:
    """Ejecuta y persiste un análisis. Se usa desde Celery (pyin) o en la API (yin)."""
    started = time.perf_counter()
    db = SessionLocal()
    analysis_uuid = uuid.UUID(analysis_id)
    job_uuid = uuid.UUID(job_id)
    try:
        analysis = db.get(Analysis, analysis_uuid)
        job = db.get(ProcessingJob, job_uuid)
        if analysis is None or job is None or job.analysis_id != analysis.id:
            raise ValueError("El trabajo de análisis no existe")
        job.status = ProcessingStatus.PROCESSING
        analysis.status = ProcessingStatus.PROCESSING
        db.commit()

        if not analysis.audio_file or not analysis.audio_file.normalized_storage_key:
            raise ValueError("El archivo no tiene una representación normalizada")

        timings: dict[str, float] = {}
        with tempfile.TemporaryDirectory(prefix="dolean-analysis-") as directory:
            key = analysis.audio_file.normalized_storage_key
            phase = time.perf_counter()
            source = audio_cache.get(key)
            if source is None:
                source = Path(directory) / "normalized.wav"
                download_file(key, source)
                audio_cache.store(key, source)
                timings["descarga"] = time.perf_counter() - phase
            else:
                timings["caché"] = time.perf_counter() - phase
            if settings.dsp_algorithm.lower() == "pyin":
                result = _analyze_file(source, timings)
            else:
                from app.services import analysis_precompute

                result = analysis_precompute.get_or_compute(key, source, timings)
        logger.info(
            "Análisis %s (%s): %d notas en %.2f s, pico de memoria %.0f MB",
            analysis_id,
            settings.dsp_algorithm,
            len(result.notes),
            time.perf_counter() - started,
            peak_memory_mb(),
        )
        logger.info("Análisis %s fases: %s", analysis_id, ", ".join(f"{k} {v:.2f}s" for k, v in timings.items()))

        analysis.sample_rate = result.sample_rate
        analysis.duration_seconds = result.duration_seconds
        analysis.error_message = None
        analysis.status = ProcessingStatus.COMPLETED
        tuning = score_notes(result.notes)
        analysis.tuning_score = tuning.score if tuning else None
        analysis.mean_abs_cents = tuning.mean_abs_cents if tuning else None
        analysis.in_tune_ratio = tuning.in_tune_ratio if tuning else None
        analysis.scored_notes = tuning.scored_notes if tuning else 0
        key = estimate_key(result.notes)
        analysis.key_tonic = key.key.tonic_name if key else None
        analysis.key_mode = key.key.mode if key else None
        analysis.key_confidence = key.key.correlation if key else None
        for note in result.notes:
            db.add(
                NoteSegment(
                    analysis_id=analysis.id,
                    segment_index=note.segment_index,
                    start_time=note.start_time,
                    end_time=note.end_time,
                    detected_midi=note.detected_midi,
                    note_name=note.note_name,
                    frequency_hz=note.frequency_hz,
                    deviation_cents=note.deviation_cents,
                    confidence=note.confidence,
                )
            )
        job.status = ProcessingStatus.COMPLETED
        job.error_message = None
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Audio analysis failed", extra={"analysis_id": analysis_id, "job_id": job_id})
        analysis = db.get(Analysis, analysis_uuid)
        job = db.get(ProcessingJob, job_uuid)
        if analysis is not None:
            analysis.status = ProcessingStatus.FAILED
            analysis.error_message = "No fue posible completar el análisis de audio."
        if job is not None:
            job.status = ProcessingStatus.FAILED
            job.error_message = "No fue posible completar el análisis de audio."
        db.commit()
    finally:
        db.close()
