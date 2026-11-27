"""Despertar al worker cuando corre como servicio web gratuito de Render.

Los servicios gratuitos se suspenden tras 15 minutos sin tráfico HTTP entrante. El worker
de Celery no recibe HTTP por sí mismo, así que la API le envía una petición al encolar
trabajo y, mientras alguien consulta el estado de un trabajo, como máximo una vez por minuto.
"""

import logging
import threading
import time
import urllib.request

from app.core.config import settings

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_last_ping = 0.0


def wake_worker(min_interval_seconds: float = 60.0) -> None:
    """Hace un GET no bloqueante a WORKER_WAKE_URL (si está configurada)."""
    global _last_ping
    url = settings.worker_wake_url
    if not url:
        return
    with _lock:
        now = time.monotonic()
        if now - _last_ping < min_interval_seconds:
            return
        _last_ping = now

    def ping() -> None:
        try:
            with urllib.request.urlopen(url, timeout=90) as response:  # noqa: S310 (URL de configuración)
                response.read(64)
        except Exception as exc:  # El worker puede estar arrancando; no afecta a la API.
            logger.info("No se pudo despertar al worker todavía: %s", exc)

    threading.Thread(target=ping, name="wake-worker", daemon=True).start()
