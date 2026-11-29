"""Operaciones de administración (requieren rol admin) y uso de almacenamiento del usuario."""

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_admin
from app.db.session import get_db
from app.models import User
from app.services.maintenance import run_cleanup
from app.services.storage_usage import user_storage_usage

router = APIRouter(tags=["maintenance"])


class CleanupReport(BaseModel):
    started_at: str
    seconds: float | None = None
    skipped: str | None = None
    auth_codes_deleted: int | None = None
    sessions_deleted: int | None = None
    unverified_accounts_deleted: int | None = None
    stale_jobs_failed: int | None = None
    orphan_objects_deleted: int | None = None
    orphan_bytes_freed: int | None = None
    errors: dict[str, str] = Field(default_factory=dict)


class StorageUsageResponse(BaseModel):
    used_bytes: int
    quota_bytes: int
    available_bytes: int
    percent: float
    audio_files: int
    versions: int


@router.post("/admin/maintenance/cleanup", response_model=CleanupReport, summary="Ejecutar la limpieza ahora (admin)")
def cleanup_now(
    include_storage: bool = Query(default=True, description="Incluir el borrado de objetos huérfanos del bucket"),
    _: User = Depends(require_admin),
) -> CleanupReport:
    return CleanupReport(**run_cleanup(include_storage=include_storage))


@router.get("/users/me/storage", response_model=StorageUsageResponse, summary="Espacio usado y cuota")
def my_storage(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> StorageUsageResponse:
    usage = user_storage_usage(db, current_user.id)
    return StorageUsageResponse(
        used_bytes=usage.used_bytes,
        quota_bytes=usage.quota_bytes,
        available_bytes=usage.available_bytes,
        percent=usage.percent,
        audio_files=usage.audio_files,
        versions=usage.versions,
    )
