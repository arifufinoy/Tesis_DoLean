"""Motores de síntesis para la corrección de afinación (punto 5: comparar calidad).

Todos reciben la misma curva de semitonos y devuelven la región re-sintetizada con la misma
longitud. Lo común (curva, máscara sonora, consonantes intactas, fundidos y limitador) está en
``app.dsp.psola.correct_pitch``; aquí solo cambia cómo se mueve la altura:

* ``praat`` (predeterminado desde noviembre de 2026, elegido escuchando las comparaciones): "Manipulation" de Praat (vía ``praat-parselmouth``): PSOLA con detección de
  pulsos glotales muy depurada, estándar en investigación de voz.
* ``psola``: TD-PSOLA propio (numpy). El más rápido y el respaldo si Praat no está instalado
  o falla con un audio.
* ``world``: vocoder WORLD (vía ``pyworld``): separa altura, envolvente espectral y
  aperiodicidad, y vuelve a sintetizar con la nueva altura. El más flexible para desplazamientos
  grandes; colorea un poco la voz ("vocoder") en tomas ruidosas.

Las librerías de ``praat`` y ``world`` son opcionales: si no están instaladas, el motor no
aparece en ``available_engines()`` y la API responde 422 ``engine_unavailable``.
"""

from __future__ import annotations

import importlib.util
import logging
from collections.abc import Callable

import numpy as np

logger = logging.getLogger(__name__)

ENGINE_MODULES = {"psola": None, "praat": "parselmouth", "world": "pyworld"}
CONTEXT_SECONDS = 0.05  # contexto extra para que el análisis no arranque en frío en el borde
PRAAT_TIME_STEP = 0.005
PRAAT_FMIN = 60.0
PRAAT_FMAX = 1100.0
PRAAT_BLOCK_SECONDS = 10.0
WORLD_FRAME_MS = 5.0
WORLD_BLOCK_SECONDS = 8.0  # WORLD guarda ~1 000 valores por trama: bloques para acotar memoria
BLOCK_OVERLAP_SECONDS = 0.1

RegionFunction = Callable[[np.ndarray, int, int, int, np.ndarray, object], np.ndarray]


def engine_available(name: str) -> bool:
    if name not in ENGINE_MODULES:
        return False
    module = ENGINE_MODULES[name]
    return module is None or importlib.util.find_spec(module) is not None


def available_engines() -> list[str]:
    return [name for name in ENGINE_MODULES if engine_available(name)]


def default_engine() -> str:
    """Motor configurado (CORRECTION_ALGORITHM, por defecto ``praat``); si su librería no está
    instalada se usa ``psola``, que no tiene dependencias extra."""
    from app.core.config import settings

    configured = settings.correction_algorithm.lower()
    if configured == "librosa" or engine_available(configured):
        return configured
    logger.warning("Motor de corrección '%s' no instalado: se usa psola", configured)
    return "psola"


def _curve_at(curve: np.ndarray, seconds: np.ndarray, curve_rate: int) -> np.ndarray:
    index = np.clip(np.round(seconds * curve_rate).astype(np.int64), 0, len(curve) - 1)
    return curve[index]


def _with_context(signal: np.ndarray, sample_rate: int, start: int, end: int) -> tuple[np.ndarray, int, int]:
    """Fragmento [start, end) con contexto; devuelve (fragmento, inicio absoluto, desfase)."""
    pad = int(CONTEXT_SECONDS * sample_rate)
    lo, hi = max(0, start - pad), min(len(signal), end + pad)
    return np.asarray(signal[lo:hi], dtype=np.float64), lo, start - lo


def _fit(output: np.ndarray, length: int) -> np.ndarray:
    if len(output) >= length:
        return output[:length]
    return np.concatenate((output, np.zeros(length - len(output))))


def praat_region(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at, *, curve_rate: int = 1000) -> np.ndarray:
    return _blockwise(_praat_block, signal, sample_rate, start, end, curve, f0_at, PRAAT_BLOCK_SECONDS)


def _praat_block(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at, *, curve_rate: int = 1000) -> np.ndarray:
    import parselmouth
    from parselmouth.praat import call

    chunk, origin, offset = _with_context(signal, sample_rate, start, end)
    sound = parselmouth.Sound(chunk, sampling_frequency=sample_rate)
    manipulation = call(sound, "To Manipulation", PRAAT_TIME_STEP, PRAAT_FMIN, PRAAT_FMAX)
    tier = call(manipulation, "Extract pitch tier")
    count = int(call(tier, "Get number of points"))
    if count == 0:
        return np.asarray(signal[start:end], dtype=np.float64)
    times = np.array([call(tier, "Get time from index", i) for i in range(1, count + 1)])
    values = np.array([call(tier, "Get value at index", i) for i in range(1, count + 1)])
    shifts = _curve_at(curve, (origin / sample_rate) + times, curve_rate)
    shifted = call("Create PitchTier", "shifted", sound.xmin, sound.xmax)
    for time, value in zip(times, values * 2.0 ** (shifts / 12.0), strict=True):
        call(shifted, "Add point", float(time), float(value))
    call([manipulation, shifted], "Replace pitch tier")
    result = call(manipulation, "Get resynthesis (overlap-add)")
    output = np.asarray(result.values[0], dtype=np.float64)
    return _fit(output[offset:], end - start)


def _blockwise(function, signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at, block_seconds: float) -> np.ndarray:
    """Procesa regiones largas por bloques solapados y los une con fundidos de coseno."""
    block = int(block_seconds * sample_rate)
    if end - start <= block:
        return function(signal, sample_rate, start, end, curve, f0_at)
    overlap = int(BLOCK_OVERLAP_SECONDS * sample_rate)
    output = np.zeros(end - start)
    position = start
    while position < end:
        stop = min(end, position + block)
        piece = function(signal, sample_rate, position, stop, curve, f0_at)
        lo = position - start
        if position > start:
            n = min(overlap, stop - position)
            ramp = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, n))
            output[lo : lo + n] = output[lo : lo + n] * (1 - ramp) + piece[:n] * ramp
            output[lo + n : stop - start] = piece[n:]
        else:
            output[lo : stop - start] = piece
        if stop >= end:
            break
        position = stop - overlap
    return output


def world_region(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at, *, curve_rate: int = 1000) -> np.ndarray:
    return _blockwise(_world_block, signal, sample_rate, start, end, curve, f0_at, WORLD_BLOCK_SECONDS)


def _world_block(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at, *, curve_rate: int = 1000) -> np.ndarray:
    import pyworld

    chunk, origin, offset = _with_context(signal, sample_rate, start, end)
    chunk = np.ascontiguousarray(chunk)
    frames = 1 + int(len(chunk) / sample_rate * 1000 / WORLD_FRAME_MS)
    times = np.arange(frames) * WORLD_FRAME_MS / 1000
    # Altura: la f0 continua y limpia de DoLean (sin saltos de octava ni huecos espurios).
    f0 = np.array([f0_at(origin + t * sample_rate) for t in times], dtype=np.float64)
    if not np.any(f0 > 0):
        return np.asarray(signal[start:end], dtype=np.float64)
    f0 = pyworld.stonemask(chunk, f0, times, sample_rate)
    envelope = pyworld.cheaptrick(chunk, f0, times, sample_rate)
    aperiodicity = pyworld.d4c(chunk, f0, times, sample_rate)
    shifts = _curve_at(curve, (origin / sample_rate) + times, curve_rate)
    target = np.where(f0 > 0, f0 * 2.0 ** (shifts / 12.0), 0.0)
    output = pyworld.synthesize(np.ascontiguousarray(target), envelope, aperiodicity, sample_rate, WORLD_FRAME_MS)
    # WORLD puede variar levemente el nivel: se iguala la energía de la parte sonora.
    reference = np.sqrt(np.mean(chunk**2)) + 1e-12
    produced = np.sqrt(np.mean(output[: len(chunk)] ** 2)) + 1e-12
    output = output * (reference / produced)
    return _fit(np.asarray(output, dtype=np.float64)[offset:], end - start)


def region_function(name: str) -> RegionFunction:
    if name == "praat":
        return praat_region
    if name == "world":
        return world_region
    from app.dsp.psola import _psola_region

    return _psola_region
