"""Mantenimiento automático: limpia datos caducados y archivos huérfanos.

Tareas (cada una independiente: si una falla, las demás se ejecutan igual):

1. **Códigos de correo** usados o caducados hace más de un día.
2. **Sesiones** (refresh tokens) caducadas, o revocadas hace más de 7 días.
3. **Cuentas sin verificar** con más de ``UNVERIFIED_ACCOUNT_DAYS`` días y sin proyectos.
4. **Trabajos atascados** en pending/processing más de ``STALE_JOB_MINUTES``: se marcan como
   fallidos (junto con su análisis o corrección) para que el usuario pueda reintentar.
5. **Objetos huérfanos** del bucket: archivos que ningún registro referencia (p. ej. al borrar un
   proyecto o una versión) y con más de ``ORPHAN_OBJECT_GRACE_HOURS`` horas, para no tocar
   subidas en curso.

Se ejecuta en un hilo de la API cada ``MAINTENANCE_INTERVAL_HOURS`` (por defecto solo en
producción) y bajo demanda con ``POST /api/v1/admin/maintenance/cleanup``. Un bloqueo consultivo
de PostgreSQL evita dos limpiezas simultáneas si hubiera varias instancias.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, exists, or_, select, text, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models import (
    Analysis,
    AudioFile,
    AuthCode,
    CorrectionRequest,
    ProcessedVersion,
    ProcessingJob,
    ProcessingStatus,
    Project,
    RefreshSession,
    User,
)

logger = logging.getLogger(__name__)
ADVISORY_LOCK_ID = 7_340_021  # número arbitrario y fijo para pg_try_advisory_lock
REVOKED_SESSION_RETENTION_DAYS = 7
_thread_started = False
_thread_lock = threading.Lock()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def purge_auth_codes(db: Session, now: datetime) -> int:
    limit = now - timedelta(days=1)
    result = db.execute(delete(AuthCode).where(or_(AuthCode.used_at < limit, AuthCode.expires_at < limit)))
    return result.rowcount or 0


def purge_sessions(db: Session, now: datetime) -> int:
    result = db.execute(
        delete(RefreshSession).where(
            or_(
                RefreshSession.expires_at < now,
                RefreshSession.revoked_at < now - timedelta(days=REVOKED_SESSION_RETENTION_DAYS),
            )
        )
    )
    return result.rowcount or 0


def purge_unverified_accounts(db: Session, now: datetime) -> int:
    has_projects = exists().where(Project.owner_id == User.id)
    users = list(
        db.scalars(
            select(User).where(
                User.email_verified_at.is_(None),
                User.created_at < now - timedelta(days=settings.unverified_account_days),
                ~has_projects,
            )
        )
    )
    for user in users:
        db.delete(user)  # cascada: perfil, códigos y sesiones
    return len(users)


def fail_stale_jobs(db: Session, now: datetime) -> int:
    limit = now - timedelta(minutes=settings.stale_job_minutes)
    active = (ProcessingStatus.PENDING, ProcessingStatus.PROCESSING)
    jobs = list(db.scalars(select(ProcessingJob).where(ProcessingJob.status.in_(active), ProcessingJob.updated_at < limit)))
    message = "El procesamiento se interrumpió. Vuelve a intentarlo."
    for job in jobs:
        job.status = ProcessingStatus.FAILED
        job.error_message = message
        if job.analysis_id is None:
            continue
        if job.job_type == "pitch_analysis":
            db.execute(
                update(Analysis)
                .where(Analysis.id == job.analysis_id, Analysis.status.in_(active))
                .values(status=ProcessingStatus.FAILED, error_message=message)
            )
        else:
            db.execute(
                update(CorrectionRequest)
                .where(
                    CorrectionRequest.analysis_id == job.analysis_id,
                    CorrectionRequest.status.in_(active),
                    CorrectionRequest.updated_at < limit,
                )
                .values(status=ProcessingStatus.FAILED)
            )
    return len(jobs)


def referenced_storage_keys(db: Session) -> set[str]:
    keys: set[str] = set()
    for original, normalized in db.execute(select(AudioFile.storage_key, AudioFile.normalized_storage_key)):
        keys.add(original)
        if normalized:
            keys.add(normalized)
    keys.update(db.scalars(select(ProcessedVersion.storage_key)))
    return keys


def purge_orphan_objects(db: Session, now: datetime) -> tuple[int, int]:
    """Borra objetos del bucket sin registro en la base de datos. Devuelve (objetos, bytes)."""
    from app.storage.minio_storage import list_objects, remove_file

    referenced = referenced_storage_keys(db)
    limit = now - timedelta(hours=settings.orphan_object_grace_hours)
    removed = freed = 0
    for name, modified, size in list(list_objects("projects/")):
        modified = _as_utc(modified)
        if name in referenced or modified is None or modified > limit:
            continue
        remove_file(name)
        removed += 1
        freed += size
    return removed, freed


def _try_lock(db: Session) -> bool:
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return True
    return bool(db.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": ADVISORY_LOCK_ID}).scalar())


def _unlock(db: Session) -> None:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": ADVISORY_LOCK_ID})


def run_cleanup(*, include_storage: bool = True, now: datetime | None = None) -> dict:
    """Ejecuta todas las tareas y devuelve un informe con lo realizado y los errores."""
    now = now or utc_now()
    started = time.perf_counter()
    report: dict = {"started_at": now.isoformat(), "errors": {}}
    db = SessionLocal()
    try:
        if not _try_lock(db):
            report["skipped"] = "Otra limpieza está en curso"
            return report
        tasks = [
            ("auth_codes_deleted", purge_auth_codes),
            ("sessions_deleted", purge_sessions),
            ("unverified_accounts_deleted", purge_unverified_accounts),
            ("stale_jobs_failed", fail_stale_jobs),
        ]
        for name, task in tasks:
            try:
                report[name] = task(db, now)
                db.commit()
            except Exception as exc:  # cada tarea es independiente
                db.rollback()
                logger.exception("Falló la tarea de mantenimiento %s", name)
                report["errors"][name] = str(exc)[:200]
        if include_storage:
            try:
                removed, freed = purge_orphan_objects(db, now)
                report["orphan_objects_deleted"] = removed
                report["orphan_bytes_freed"] = freed
            except Exception as exc:
                logger.exception("Falló la limpieza de objetos huérfanos")
                report["errors"]["orphan_objects_deleted"] = str(exc)[:200]
        _unlock(db)
        db.commit()
    finally:
        db.close()
    report["seconds"] = round(time.perf_counter() - started, 2)
    logger.info("Mantenimiento: %s", report)
    return report


def start_scheduler() -> None:
    """Hilo en segundo plano que limpia cada MAINTENANCE_INTERVAL_HOURS (5 min tras arrancar)."""
    global _thread_started
    if not settings.maintenance_active:
        return
    with _thread_lock:
        if _thread_started:
            return
        _thread_started = True

    def loop() -> None:
        time.sleep(300)
        while True:
            try:
                run_cleanup()
            except Exception:
                logger.exception("Error inesperado en el mantenimiento programado")
            time.sleep(max(600.0, settings.maintenance_interval_hours * 3600))

    threading.Thread(target=loop, name="maintenance", daemon=True).start()
