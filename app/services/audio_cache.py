"""Caché local de los WAV normalizados en el disco del proceso de la API.

Flujo habitual: el usuario sube un audio y enseguida lo analiza. La API ya tiene el WAV
normalizado al terminar la carga, así que lo guarda aquí y el análisis evita descargarlo del
almacenamiento (16 MB por cada 3 min, otra región). El disco es efímero: si no está en caché se
descarga como siempre. Se limita el tamaño total borrando primero los archivos más antiguos.
"""

import hashlib
import logging
import os
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)
CACHE_DIR = Path(os.environ.get("AUDIO_CACHE_DIR", Path(tempfile.gettempdir()) / "dolean-audio-cache"))
MAX_BYTES = int(os.environ.get("AUDIO_CACHE_MAX_BYTES", str(500 * 1024 * 1024)))


def _path_for(key: str) -> Path:
    return CACHE_DIR / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".wav")


def get(key: str) -> Path | None:
    path = _path_for(key)
    if path.is_file():
        path.touch()
        return path
    return None


def store(key: str, source: Path) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = _path_for(key)
        temporary = target.with_suffix(".tmp")
        shutil.copyfile(source, temporary)
        temporary.replace(target)
        _prune()
    except OSError:
        logger.warning("No se pudo guardar el audio en la caché local", exc_info=True)


def _prune() -> None:
    files = sorted(CACHE_DIR.glob("*.wav"), key=lambda item: item.stat().st_mtime)
    total = sum(item.stat().st_size for item in files)
    while files and total > MAX_BYTES:
        oldest = files.pop(0)
        total -= oldest.stat().st_size
        oldest.unlink(missing_ok=True)
