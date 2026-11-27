"""Análisis anticipado (en memoria) de los audios recién subidos.

Flujo habitual: el usuario sube un audio y después pulsa «Analizar audio». En cuanto termina la
carga, la API analiza el WAV normalizado en segundo plano (tarea de fondo de FastAPI) y guarda el
resultado aquí; cuando llega la petición de análisis, `get_or_compute` lo reutiliza (o espera a que
termine el cálculo en curso) en lugar de repetirlo. Así el tiempo que ve el usuario no depende de la
CPU del plan gratuito (0,1 vCPU).

* Un único análisis a la vez (`_cpu_lock`): evita dos picos de memoria simultáneos en 512 MB.
* Solo se guardan los últimos `MAX_RESULTS` resultados (unos pocos KB cada uno).
* Es una optimización: si el proceso se reinicia, el análisis se calcula de nuevo como siempre.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from app.services import audio_cache

logger = logging.getLogger(__name__)
MAX_RESULTS = 32
WAIT_SECONDS = 120.0

_lock = threading.Lock()
_cpu_lock = threading.Lock()
_results: OrderedDict[str, Any] = OrderedDict()
_inflight: dict[str, threading.Event] = {}


def _analyze(path: Path, timings: dict[str, float] | None):
    from app.dsp.yin import analyze_pitch_yin

    return analyze_pitch_yin(path, timings=timings)


def _remember(key: str, result: Any) -> None:
    with _lock:
        _results[key] = result
        _results.move_to_end(key)
        while len(_results) > MAX_RESULTS:
            _results.popitem(last=False)


def _cached(key: str) -> Any | None:
    with _lock:
        result = _results.get(key)
        if result is not None:
            _results.move_to_end(key)
        return result


def get_or_compute(key: str, path: Path, timings: dict[str, float] | None = None):
    """Devuelve el análisis de `key`: precalculado, esperando al cálculo en curso o calculándolo."""
    phase = time.perf_counter()
    result = _cached(key)
    if result is None:
        with _lock:
            event = _inflight.get(key)
        if event is not None:
            event.wait(WAIT_SECONDS)
            result = _cached(key)
    if result is not None:
        if timings is not None:
            timings["precalculado"] = time.perf_counter() - phase
        return result
    with _cpu_lock:
        result = _cached(key)  # Pudo terminar un análisis anticipado mientras se esperaba la CPU.
        if result is None:
            result = _analyze(path, timings)
    _remember(key, result)
    return result


def precompute(key: str) -> None:
    """Tarea de fondo tras la carga: analiza el WAV en caché local si aún no hay resultado."""
    path = audio_cache.get(key)
    if path is None or _cached(key) is not None:
        return
    event = threading.Event()
    with _lock:
        if key in _inflight:
            return
        _inflight[key] = event
    started = time.perf_counter()
    try:
        with _cpu_lock:
            result = _analyze(path, None)
        _remember(key, result)
        logger.info("Análisis anticipado de %s: %d notas en %.2f s", key, len(result.notes), time.perf_counter() - started)
    except Exception:  # El análisis normal volverá a intentarlo y reportará el error.
        logger.warning("Falló el análisis anticipado de %s", key, exc_info=True)
    finally:
        with _lock:
            _inflight.pop(key, None)
        event.set()


def clear() -> None:
    with _lock:
        _results.clear()
