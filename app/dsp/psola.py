"""Corrección de afinación natural con TD-PSOLA (numpy puro).

Por qué no `librosa.effects.pitch_shift`: ese método usa un vocoder de fase + remuestreo, que
desplaza también los formantes (voz de "ardilla" al subir, "gruñido" al bajar), emborrona los
transitorios (sonido metálico/robótico) y, al pegar cada nota sin transición, deja clics.

TD-PSOLA (Pitch-Synchronous Overlap-Add) trabaja en el tiempo, periodo a periodo:

1. Se estima la f0 (YIN) y se colocan **marcas de pitch** sobre los picos de cada ciclo glotal.
2. Cada marca define un "grano" de dos periodos con ventana de Hann. Los granos conservan la
   envolvente espectral, así que **el timbre (formantes) de la voz no cambia**.
3. Los granos se vuelven a sumar con un espaciado ``periodo / ratio``: más juntos sube el tono,
   más separados lo baja, sin alterar la duración.

Para que suene natural:

* La corrección es un **desplazamiento constante por nota** (target − mediana detectada): el
  vibrato y las microvariaciones del cantante se conservan; no se "aplana" la voz.
* La curva de semitonos se **suaviza** (ventana de Hann de ``transition_ms``), lo que produce un
  glide entre notas contiguas en lugar de un salto.
* ``strength`` (0–1) permite corregir solo una parte de la desviación.
* Fuera de las notas editadas el audio original queda **intacto**; en los bordes se mezcla con
  un fundido de coseno, sin clics.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from app.dsp.yin import ANALYSIS_SAMPLE_RATE, HOP_LENGTH, _resample, yin_pitch

UNVOICED_PERIOD_SECONDS = 0.005  # espaciado de marcas en zonas sordas (sin desplazamiento)
CURVE_RATE = 1000  # resolución de la curva de semitonos: 1 ms
MARGIN_SECONDS = 0.03  # fundido de entrada/salida con el original alrededor de cada zona
FMIN_HZ = 60.0
FMAX_HZ = 1100.0  # voz cantada; por encima PSOLA pierde precisión de marcas


@dataclass(frozen=True)
class PitchEdit:
    start_time: float
    end_time: float
    n_steps: float


def semitone_curve(edits: list[PitchEdit], duration: float, strength: float, transition_ms: float) -> np.ndarray:
    """Curva de desplazamiento en semitonos muestreada cada 1 ms, con transiciones suaves."""
    length = int(np.ceil(duration * CURVE_RATE)) + 1
    curve = np.zeros(length)
    for edit in edits:
        start = max(0, int(round(edit.start_time * CURVE_RATE)))
        end = min(length, int(round(edit.end_time * CURVE_RATE)))
        if end > start:
            curve[start:end] = strength * edit.n_steps
    width = int(round(transition_ms * CURVE_RATE / 1000))
    if width >= 3:
        kernel = np.hanning(width + 2)[1:-1]
        kernel /= kernel.sum()
        # Suavizado: rampas en los bordes de cada nota y glide directo entre notas contiguas.
        # Se recorta la rampa para que no se extienda fuera de la nota editada más de width/2.
        curve = np.convolve(curve, kernel, mode="same")
    return curve


def _f0_per_sample_function(signal: np.ndarray, sample_rate: int):
    """Devuelve f0(t) (Hz, 0 = sordo) evaluable en posiciones de muestra."""
    analysis = _resample(signal, sample_rate, ANALYSIS_SAMPLE_RATE) if sample_rate != ANALYSIS_SAMPLE_RATE else signal
    f0, voiced, _ = yin_pitch(analysis, ANALYSIS_SAMPLE_RATE, fmin=FMIN_HZ, fmax=FMAX_HZ)
    f0 = np.where(voiced & np.isfinite(f0), f0, 0.0)
    frame_seconds = HOP_LENGTH / ANALYSIS_SAMPLE_RATE

    def at(sample: float) -> float:
        index = int(round(sample / sample_rate / frame_seconds))
        if 0 <= index < len(f0):
            return float(f0[index])
        return 0.0

    return at


def pitch_marks(signal: np.ndarray, sample_rate: int, start: int, end: int, f0_at) -> tuple[np.ndarray, np.ndarray]:
    """Marcas de análisis en [start, end) y el periodo local (en muestras) de cada una.

    En zonas sonoras cada marca cae en el pico del ciclo (buscado alrededor de marca + periodo);
    en zonas sordas se usan marcas equiespaciadas.
    """
    marks: list[int] = []
    periods: list[int] = []
    unvoiced_period = int(UNVOICED_PERIOD_SECONDS * sample_rate)
    position = start
    while position < end:
        f0 = f0_at(position)
        if f0 > 0:
            period = int(round(sample_rate / f0))
            if marks and periods[-1] > 0:
                lo = position - period // 5
                hi = position + period // 5 + 1
            else:
                lo, hi = position, position + period
            lo, hi = max(0, lo), min(len(signal), hi)
            if hi - lo > 1:
                position = lo + int(np.argmax(signal[lo:hi]))
            marks.append(position)
            periods.append(period)
            position += period
        else:
            marks.append(position)
            periods.append(unvoiced_period)
            position += unvoiced_period
    return np.asarray(marks, dtype=np.int64), np.asarray(periods, dtype=np.int64)


def _psola_region(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at) -> np.ndarray:
    """Re-sintetiza [start, end) con PSOLA según la curva de semitonos. Misma longitud."""
    marks, periods = pitch_marks(signal, sample_rate, start, end, f0_at)
    out_length = end - start
    output = np.zeros(out_length, dtype=np.float64)
    weight = np.zeros(out_length, dtype=np.float64)
    if len(marks) == 0:
        return signal[start:end].astype(np.float64)
    window_cache: dict[int, np.ndarray] = {}
    position = float(marks[0])
    k = 0
    while position < end:
        # Marca de análisis más cercana a la posición de salida (la duración se mantiene).
        while k + 1 < len(marks) and abs(marks[k + 1] - position) <= abs(marks[k] - position):
            k += 1
        mark, period = int(marks[k]), int(periods[k])
        voiced = f0_at(mark) > 0
        steps = curve[min(len(curve) - 1, int(position / sample_rate * CURVE_RATE))]
        ratio = 2.0 ** (steps / 12.0) if voiced else 1.0
        window = window_cache.get(period)
        if window is None:
            window = np.hanning(2 * period + 1)
            window_cache[period] = window
        grain_start = mark - period
        grain = np.zeros(2 * period + 1)
        src_lo, src_hi = max(0, grain_start), min(len(signal), mark + period + 1)
        grain[src_lo - grain_start : src_hi - grain_start] = signal[src_lo:src_hi]
        grain *= window
        dst = int(round(position)) - period - start
        lo, hi = max(0, dst), min(out_length, dst + len(grain))
        if hi > lo:
            output[lo:hi] += grain[lo - dst : hi - dst]
            weight[lo:hi] += window[lo - dst : hi - dst]
        position += period / ratio
    covered = weight > 1e-3
    output[covered] /= weight[covered]
    output[~covered] = signal[start:end][~covered]
    return output


def _regions(curve: np.ndarray, sample_rate: int, total: int) -> list[tuple[int, int]]:
    """Zonas (en muestras) donde la curva no es cero, ampliadas con el margen y fusionadas."""
    active = np.abs(curve) > 1e-4
    if not active.any():
        return []
    margin = MARGIN_SECONDS
    edges = np.flatnonzero(np.diff(np.concatenate(([0], active.astype(np.int8), [0]))))
    spans = []
    for lo, hi in zip(edges[0::2], edges[1::2], strict=True):
        start = max(0, int((lo / CURVE_RATE - margin) * sample_rate))
        end = min(total, int((hi / CURVE_RATE + margin) * sample_rate))
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def correct_pitch(
    signal: np.ndarray,
    sample_rate: int,
    edits: list[PitchEdit],
    *,
    strength: float = 1.0,
    transition_ms: float = 60.0,
) -> np.ndarray:
    """Aplica las ediciones de tono y devuelve una señal de la misma longitud (float32)."""
    signal = np.asarray(signal, dtype=np.float64)
    if not edits or strength <= 0:
        return signal.astype(np.float32)
    duration = len(signal) / sample_rate
    curve = semitone_curve(edits, duration, strength, transition_ms)
    f0_at = _f0_per_sample_function(signal.astype(np.float32), sample_rate)
    result = signal.copy()
    fade = int(MARGIN_SECONDS * sample_rate)
    for start, end in _regions(curve, sample_rate, len(signal)):
        processed = _psola_region(signal, sample_rate, start, end, curve, f0_at)
        mix = np.ones(end - start)
        n = min(fade, (end - start) // 2)
        if n > 0:
            ramp = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, n))
            if start > 0:
                mix[:n] = ramp
            if end < len(signal):
                mix[-n:] = ramp[::-1]
        result[start:end] = signal[start:end] * (1 - mix) + processed * mix
    peak = np.max(np.abs(result)) if len(result) else 0.0
    if peak > 0.999:  # evita saturar al escribir PCM16
        result *= 0.999 / peak
    return result.astype(np.float32)
