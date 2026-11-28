"""Detección de tono rápida con YIN (de Cheveigné y Kawahara, 2002) usando solo numpy/scipy.

Se usa en lugar de pYIN cuando DSP_ALGORITHM=yin (valor por defecto en producción): no
necesita librosa ni numba, corre en la propia API y analiza 3 minutos de audio en pocos
segundos incluso con la CPU del plan gratuito. Diferencias frente a pYIN:

* El tono se estima trama a trama (sin el suavizado Viterbi de pYIN); la estabilidad de las
  notas la aporta la agrupación de segmentos de DoLean (`_build_segments`).
* La frecuencia usa interpolación parabólica sobre la función de diferencia normalizada, así
  que los cents no quedan en la rejilla de 10 cents de pYIN.
* La "confianza" es 1 − aperiodicidad (valor mínimo de la CMNDF), en [0, 1].
"""

from __future__ import annotations

import math
import wave
from pathlib import Path

import numpy as np
from scipy import fft as sp_fft
from scipy import signal as sp_signal

from dataclasses import replace

from app.dsp.pitch import PitchAnalysisResult, PitchSegment, _activity_mask, _build_segments, frequency_to_pitch

ANALYSIS_SAMPLE_RATE = 11_025  # Nyquist 5,5 kHz: cubre hasta C7 (2093 Hz) con margen.
FRAME_LENGTH = 512  # 46 ms: ventana de 256 muestras y retardos hasta 255 (C2 = 169).
HOP_LENGTH = 256  # 23 ms entre tramas: suficiente para notas (segmento mínimo 80 ms).
TROUGH_THRESHOLD = 0.1  # Umbral absoluto clásico de YIN.
VOICED_THRESHOLD = 0.35  # Aperiodicidad máxima para considerar la trama sonora.
BLOCK_FRAMES = 4096  # Tramas por bloque: memoria acotada (~20 MB) para audios de 3 min.


def _read_wav(path: str | Path) -> tuple[np.ndarray, int]:
    """Lee el WAV normalizado (PCM mono) como float32 en [-1, 1]."""
    try:
        import soundfile

        data, sample_rate = soundfile.read(str(path), dtype="float32", always_2d=False)
        if data.ndim > 1:
            data = data.mean(axis=1).astype(np.float32, copy=False)
        return data, int(sample_rate)
    except ModuleNotFoundError:
        with wave.open(str(path), "rb") as handle:
            channels, width, sample_rate = handle.getnchannels(), handle.getsampwidth(), handle.getframerate()
            raw = handle.readframes(handle.getnframes())
        if width != 2:
            raise ValueError("Solo se admite WAV PCM de 16 bits sin soundfile instalado")
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        return data.reshape(-1, channels).mean(axis=1), sample_rate


def _resample(signal: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate == target_rate:
        return signal
    divisor = math.gcd(source_rate, target_rate)
    up, down = target_rate // divisor, source_rate // divisor
    # FIR corto (Kaiser) suficiente para análisis de tono; ~3x más rápido que el filtro por defecto.
    # Coeficientes en float32: upfirdn usa entonces la ruta float32 (la mitad de trabajo y memoria).
    taps = (sp_signal.firwin(8 * max(up, down) + 1, 0.9 / max(up, down), window=("kaiser", 6.0)) * up).astype(np.float32)
    return sp_signal.upfirdn(taps, signal.astype(np.float32, copy=False), up, down)[
        (len(taps) - 1) // 2 // down : (len(taps) - 1) // 2 // down + int(np.ceil(len(signal) * up / down))
    ].astype(np.float32)


def _cmndf(
    frames: np.ndarray,
    win_length: int,
    min_period: int,
    max_period: int,
    energy: np.ndarray | None = None,
) -> np.ndarray:
    """Función de diferencia media normalizada acumulada (CMNDF) por trama, vía FFT.

    `energy` (opcional) es la energía de las ventanas desplazadas ya calculada; si falta se
    obtiene con una suma acumulada por trama, como librosa.
    """
    frame_length = frames.shape[0]
    a = sp_fft.rfft(frames, frame_length, axis=0)
    b = sp_fft.rfft(frames[win_length::-1, :], frame_length, axis=0)
    acf = sp_fft.irfft(a * b, frame_length, axis=0)[win_length:]
    del a, b
    if energy is None:
        energy = np.cumsum(frames.astype(np.float64) ** 2, axis=0)
        energy = (energy[win_length:] - energy[:-win_length]).astype(np.float32)
    else:
        energy = np.array(energy, dtype=np.float32)
    energy[np.abs(energy) < 1e-6] = 0
    acf[np.abs(acf) < 1e-6] = 0
    difference = energy[0:1, :] + energy - 2 * acf
    numerator = difference[min_period : max_period + 1]
    cumulative = np.cumsum(difference[1 : max_period + 1], axis=0) / np.arange(1, max_period + 1)[:, None]
    denominator = cumulative[min_period - 1 : max_period]
    return numerator / (denominator + np.finfo(np.float32).tiny)


def _yin_block(cmndf: np.ndarray, min_period: int, sample_rate: int):
    """Elige el primer valle bajo el umbral (o el mínimo global) con interpolación parabólica."""
    n_lags, n_frames = cmndf.shape
    is_trough = np.zeros_like(cmndf, dtype=bool)
    is_trough[1:-1] = (cmndf[1:-1] < cmndf[:-2]) & (cmndf[1:-1] <= cmndf[2:])
    is_trough[0] = cmndf[0] < cmndf[1]
    below = is_trough & (cmndf < TROUGH_THRESHOLD)
    has_below = below.any(axis=0)
    first_below = np.argmax(below, axis=0)
    global_min = np.argmin(cmndf, axis=0)
    index = np.where(has_below, first_below, global_min)
    # Refinar el valle elegido hacia el mínimo local más profundo de su cuenca.
    columns = np.arange(n_frames)
    for _ in range(4):
        nxt = np.minimum(index + 1, n_lags - 1)
        better = cmndf[nxt, columns] < cmndf[index, columns]
        index = np.where(better, nxt, index)
    prev_i = np.maximum(index - 1, 0)
    next_i = np.minimum(index + 1, n_lags - 1)
    y0, y1, y2 = cmndf[prev_i, columns], cmndf[index, columns], cmndf[next_i, columns]
    curvature = y0 + y2 - 2 * y1
    slope = (y2 - y0) / 2
    with np.errstate(divide="ignore", invalid="ignore"):
        shift = np.where((np.abs(curvature) > 1e-12) & (np.abs(slope) < np.abs(curvature)), -slope / curvature, 0.0)
    shift = np.where((index > 0) & (index < n_lags - 1), shift, 0.0)
    period = min_period + index + shift
    aperiodicity = np.clip(y1 - slope * shift / 2, 0.0, 1.0)
    f0 = sample_rate / period
    return f0.astype(np.float64), aperiodicity.astype(np.float64)


def yin_pitch(
    signal: np.ndarray,
    sample_rate: int,
    *,
    fmin: float,
    fmax: float,
    frame_length: int = FRAME_LENGTH,
    hop_length: int = HOP_LENGTH,
    block_frames: int = BLOCK_FRAMES,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """f0 (NaN si sorda), voiced_flag y confianza por trama, con tramas centradas como librosa."""
    win_length = frame_length // 2
    # Margen de una muestra a cada lado para que el valle de fmin/fmax sea interior (interpolable).
    min_period = max(2, int(np.floor(sample_rate / fmax)) - 1)
    max_period = min(int(np.ceil(sample_rate / fmin)) + 1, frame_length - win_length - 1)
    padded = np.pad(signal.astype(np.float32), frame_length // 2, mode="constant")
    total_frames = 1 + (len(padded) - frame_length) // hop_length
    # Tramas como filas: copiar bloques de filas contiguas es mucho más rápido que reunir columnas.
    frame_rows = np.lib.stride_tricks.sliding_window_view(padded, frame_length)[::hop_length]
    # Energía de todas las ventanas desplazadas con UNA suma acumulada sobre la señal (en vez de
    # una por trama): fila r de la trama f = suma de padded[f·hop + r + 1 : f·hop + r + 1 + win]².
    squares = np.concatenate(([0.0], np.cumsum(np.square(padded, dtype=np.float64))))
    window_energy = squares[win_length + 1 :] - squares[1:-win_length]
    del squares
    energy_view = np.lib.stride_tricks.sliding_window_view(window_energy, frame_length - win_length)[::hop_length].T
    f0 = np.empty(total_frames)
    aperiodicity = np.empty(total_frames)
    for start in range(0, total_frames, block_frames):
        stop = min(total_frames, start + block_frames)
        block = np.ascontiguousarray(frame_rows[start:stop]).T
        cmndf = _cmndf(block, win_length, min_period, max_period, energy_view[:, start:stop])
        f0[start:stop], aperiodicity[start:stop] = _yin_block(cmndf, min_period, sample_rate)
    voiced = (aperiodicity < VOICED_THRESHOLD) & (f0 >= fmin * 0.97) & (f0 <= fmax * 1.03)
    f0 = np.where(voiced, f0, np.nan)
    return f0, voiced, 1.0 - aperiodicity


def _refine_frequency(
    signal: np.ndarray,
    sample_rate: int,
    start_time: float,
    end_time: float,
    approx_hz: float,
    fmin: float,
    fmax: float,
) -> float | None:
    """Refina la frecuencia de una nota con YIN sobre el audio original (44,1 kHz).

    La detección a 11 kHz es rápida pero imprecisa por encima de ~1 kHz (periodos de pocas
    muestras). Aquí se analizan varias ventanas (cada ~25 ms) en la parte central de la nota a la tasa
    original; se busca el primer valle de la CMNDF entre fmax y 1,1 × el periodo aproximado
    (corrige también errores de octava) y se devuelve la mediana de las estimaciones.
    """
    win = 2048
    max_lag = min(int(np.ceil(1.1 * sample_rate / approx_hz)) + 1, int(np.ceil(sample_rate / fmin)) + 1)
    min_lag = max(2, int(np.floor(sample_rate / fmax)) - 1)
    length = win + max_lag + 1
    first = int((start_time + 0.2 * (end_time - start_time)) * sample_rate)
    last = int((end_time - 0.2 * (end_time - start_time)) * sample_rate) - length
    if last < first:
        center = int((start_time + end_time) / 2 * sample_rate)
        first = last = max(0, min(center - length // 2, len(signal) - length))
    if first < 0 or first + length > len(signal):
        return None
    # Ventanas cada ~25 ms en la parte central de la nota (entre 3 y 16): con vibrato, la
    # mediana de muchas muestras del ciclo da el centro de la nota; con 3 ventanas el resultado
    # dependía de en qué fase del vibrato caían.
    count = int(np.clip((last - first) / (0.025 * sample_rate) + 1, 3, 16))
    starts = np.unique(np.linspace(first, last, count).astype(int))
    frames = np.stack([signal[s : s + length] for s in starts], axis=1).astype(np.float32)
    padded = np.zeros((length + win, frames.shape[1]), dtype=np.float32)
    padded[:length] = frames
    cmndf = _cmndf(padded[: win + max_lag + 1], win, min_lag, max_lag)
    estimates, aperiodicity = _yin_block(cmndf, min_lag, sample_rate)
    good = (aperiodicity < VOICED_THRESHOLD) & np.isfinite(estimates)
    if not np.any(good):
        return None
    return float(np.median(estimates[good]))


def _refine_segments(segments, signal, sample_rate, fmin, fmax):
    refined: list[PitchSegment] = []
    for segment in segments:
        frequency = _refine_frequency(
            signal, sample_rate, segment.start_time, segment.end_time, segment.frequency_hz, fmin, fmax
        )
        if frequency is None or not (fmin * 0.97 <= frequency <= fmax * 1.03):
            refined.append(segment)
            continue
        detected_midi, _, note_name, deviation_cents = frequency_to_pitch(frequency)
        refined.append(
            replace(
                segment,
                frequency_hz=frequency,
                detected_midi=detected_midi,
                note_name=note_name,
                deviation_cents=deviation_cents,
            )
        )
    return tuple(refined)


def analyze_pitch_yin(
    audio_path: str | Path,
    *,
    activity_top_db: float = 35.0,
    min_confidence: float = 0.55,
    min_segment_seconds: float = 0.08,
    max_gap_frames: int = 2,
    fmin_hz: float = 65.4064,
    fmax_hz: float = 2093.0,
    timings: dict[str, float] | None = None,
) -> PitchAnalysisResult:
    import time

    clock = time.perf_counter()

    def mark(name: str) -> None:
        nonlocal clock
        if timings is not None:
            now = time.perf_counter()
            timings[name] = now - clock
            clock = now

    signal, source_rate = _read_wav(audio_path)
    mark("lectura")
    if signal.size == 0 or source_rate <= 0:
        raise ValueError("El archivo no contiene una señal de audio válida")
    duration_seconds = float(signal.size / source_rate)
    analysis_rate = min(ANALYSIS_SAMPLE_RATE, source_rate)
    analysis_signal = _resample(signal, source_rate, analysis_rate)
    mark("remuestreo")
    fmax = min(fmax_hz, analysis_rate / 2 - 1)
    f0, voiced, confidence = yin_pitch(analysis_signal, analysis_rate, fmin=fmin_hz, fmax=fmax)
    mark("yin")
    frame_count = len(f0)
    frame_times = np.arange(frame_count) * HOP_LENGTH / analysis_rate
    active = _activity_mask(analysis_signal, frame_count, FRAME_LENGTH, HOP_LENGTH, activity_top_db)
    segments = _build_segments(
        f0,
        voiced,
        confidence,
        active,
        frame_times,
        HOP_LENGTH / analysis_rate,
        duration_seconds,
        min_confidence=min_confidence,
        min_segment_seconds=min_segment_seconds,
        max_gap_frames=max_gap_frames,
    )
    mark("segmentos")
    segments = _refine_segments(segments, signal, source_rate, fmin_hz, fmax_hz)
    mark("refinado")
    return PitchAnalysisResult(sample_rate=source_rate, duration_seconds=duration_seconds, notes=segments)
