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
_waking = False
WAKE_MAX_SECONDS = 180.0
WAKE_RETRY_SECONDS = 5.0
WAKE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
}


def wake_worker(min_interval_seconds: float = 60.0) -> None:
    """Hace un GET no bloqueante a WORKER_WAKE_URL (si está configurada)."""
    global _last_ping, _waking
    url = settings.worker_wake_url
    if not url:
        return
    with _lock:
        now = time.monotonic()
        if _waking or now - _last_ping < min_interval_seconds:
            return
        _last_ping = now
        _waking = True

    def ping() -> None:
        global _waking
        try:
            _ping_until_awake()
        finally:
            with _lock:
                _waking = False

    def _ping_until_awake() -> None:
        # Render responde 502/503 mientras el servicio dormido arranca. Se reintenta hasta que
        # conteste 200 (máx. ~3 min) con cabeceras de navegador: una única petición de
        # "Python-urllib" no siempre llega a despertar el servicio gratuito.
        request = urllib.request.Request(url, headers=WAKE_HEADERS)
        deadline = time.monotonic() + WAKE_MAX_SECONDS
        attempt = 0
        while True:
            attempt += 1
            try:
                with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 (URL de configuración)
                    response.read(64)
                if attempt > 1:
                    logger.info("Worker despierto tras %d intentos", attempt)
                return
            except Exception as exc:  # El worker puede estar arrancando; no afecta a la API.
                if time.monotonic() >= deadline:
                    logger.warning("No se pudo despertar al worker: %s", exc)
                    return
                logger.info("Despertando al worker (intento %d): %s", attempt, exc)
                time.sleep(WAKE_RETRY_SECONDS)

    threading.Thread(target=ping, name="wake-worker", daemon=True).start()
