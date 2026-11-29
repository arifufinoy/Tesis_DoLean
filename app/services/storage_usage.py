"""Espacio de almacenamiento ocupado por cada usuario y cuota máxima.

Se cuenta todo lo que el usuario provoca en el bucket:

* el archivo original (``audio_files.size_bytes``),
* el WAV normalizado (44,1 kHz, mono, 16 bits; se estima por la duración porque su tamaño no
  se guarda: 44 bytes de cabecera + 2 bytes por muestra),
* las versiones corregidas (``processed_versions.size_bytes``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import AudioFile, ProcessedVersion, Project

WAV_HEADER_BYTES = 44
BYTES_PER_SAMPLE = 2


def normalized_wav_bytes(duration_seconds: float | None) -> int:
    if not duration_seconds:
        return 0
    return WAV_HEADER_BYTES + int(duration_seconds * settings.audio_normalized_sample_rate) * BYTES_PER_SAMPLE


@dataclass(frozen=True)
class StorageUsage:
    used_bytes: int
    quota_bytes: int
    audio_files: int
    versions: int

    @property
    def available_bytes(self) -> int:
        return max(0, self.quota_bytes - self.used_bytes)

    @property
    def percent(self) -> float:
        return round(100 * self.used_bytes / self.quota_bytes, 1) if self.quota_bytes else 0.0


def user_storage_usage(db: Session, user_id: uuid.UUID) -> StorageUsage:
    owned_audio = select(AudioFile.id).join(Project, Project.id == AudioFile.project_id).where(Project.owner_id == user_id)
    originals, durations, audio_count = db.execute(
        select(
            func.coalesce(func.sum(AudioFile.size_bytes), 0),
            func.coalesce(func.sum(AudioFile.duration_seconds), 0.0),
            func.count(AudioFile.id),
        ).where(AudioFile.id.in_(owned_audio))
    ).one()
    versions_bytes, version_count = db.execute(
        select(func.coalesce(func.sum(ProcessedVersion.size_bytes), 0), func.count(ProcessedVersion.id)).where(
            ProcessedVersion.source_audio_file_id.in_(owned_audio)
        )
    ).one()
    normalized = (
        int(float(durations) * settings.audio_normalized_sample_rate) * BYTES_PER_SAMPLE + WAV_HEADER_BYTES * int(audio_count)
    )
    return StorageUsage(
        used_bytes=int(originals) + normalized + int(versions_bytes),
        quota_bytes=settings.user_storage_quota_bytes,
        audio_files=int(audio_count),
        versions=int(version_count),
    )


def exceeds_quota(db: Session, user_id: uuid.UUID, incoming_bytes: int) -> tuple[bool, StorageUsage]:
    usage = user_storage_usage(db, user_id)
    return usage.used_bytes + incoming_bytes > usage.quota_bytes, usage
