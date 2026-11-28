"""Detección de tono monofónico y agrupación de segmentos musicales.

Librosa aporta la lectura de audio, detección de actividad y el estimador pYIN.
La conversión a notas, cálculo de cents, filtrado y agrupación temporal son
lógica propia de DoLean para mantener explícito el contrato del análisis.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np


NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


logger = logging.getLogger(__name__)


def _progress(message: str) -> None:
    """Traza de progreso del análisis con la memoria actual (stdout, visible en los logs)."""
    print(f"[dsp] {message} · memoria {current_memory_mb():.0f} MB", flush=True)


def release_memory() -> None:
    """Libera objetos y devuelve al sistema la memoria liberada (glibc la retiene)."""
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):  # No es Linux/glibc: basta con el gc.
        pass


def current_memory_mb() -> float:
    """Memoria residente actual del proceso en MB (Linux); 0 si no está disponible."""
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            pages = int(statm.read().split()[1])
        import os

        return pages * os.sysconf("SC_PAGE_SIZE") / 1_048_576
    except (OSError, ValueError, IndexError):
        return 0.0


def _require_librosa():
    # Importación diferida: la API importa este módulo a través de la tarea Celery y no
    # debe cargar librosa/numba (cientos de MB); solo el worker ejecuta el análisis.
    try:
        import librosa
    except ModuleNotFoundError as exc:  # Permite probar las conversiones puras fuera del contenedor.
        raise RuntimeError("librosa es necesaria para ejecutar el análisis DSP") from exc
    return librosa


def _pyin_by_blocks(
    librosa_module,
    signal: np.ndarray,
    sample_rate: int,
    *,
    fmin: float,
    fmax: float,
    frame_length: int,
    hop_length: int,
    block_seconds: float,
    margin_seconds: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Ejecuta pYIN por bloques para acotar la memoria con audios largos.

    La memoria de pYIN crece con el número de frames (una matriz de ~1200 estados por
    frame). Cada bloque se analiza con un margen de audio real a ambos lados y solo se
    conservan sus frames centrales, alineados con la rejilla global de `hop_length`,
    de modo que los bordes artificiales de cada bloque quedan dentro del margen descartado.
    Si el audio cabe en un bloque, el resultado es idéntico a una sola llamada a pYIN.
    """

    def run(chunk: np.ndarray):
        return librosa_module.pyin(
            chunk,
            fmin=fmin,
            fmax=fmax,
            sr=sample_rate,
            frame_length=frame_length,
            hop_length=hop_length,
            fill_na=np.nan,
        )

    total_frames = 1 + len(signal) // hop_length
    block_frames = max(1, int(block_seconds * sample_rate) // hop_length)
    if total_frames <= block_frames:
        return run(signal)

    margin_frames = max(
        math.ceil(frame_length / hop_length),
        int(margin_seconds * sample_rate) // hop_length,
    )
    f0 = np.full(total_frames, np.nan)
    voiced_flag = np.zeros(total_frames, dtype=bool)
    voiced_probability = np.zeros(total_frames)
    for first in range(0, total_frames, block_frames):
        last = min(total_frames, first + block_frames)
        start_frame = max(0, first - margin_frames)
        end_frame = min(total_frames, last + margin_frames)
        start_sample = start_frame * hop_length
        end_sample = min(len(signal), start_sample + (end_frame - start_frame) * hop_length)
        block_f0, block_flag, block_probability = run(signal[start_sample:end_sample])
        offset = first - start_frame
        count = last - first
        f0[first:last] = block_f0[offset : offset + count]
        voiced_flag[first:last] = block_flag[offset : offset + count]
        voiced_probability[first:last] = block_probability[offset : offset + count]
        del block_f0, block_flag, block_probability
        release_memory()
        _progress(
            f"pYIN bloque {first // block_frames + 1}/{math.ceil(total_frames / block_frames)}"
        )
    return f0, voiced_flag, voiced_probability


@dataclass(frozen=True)
class PitchSegment:
    """Resultado estable de una región con una nota musical dominante."""

    segment_index: int
    start_time: float
    end_time: float
    detected_midi: float
    note_name: str
    frequency_hz: float
    deviation_cents: float
    confidence: float


@dataclass(frozen=True)
class PitchAnalysisResult:
    """Resultado completo del análisis de un archivo de audio."""

    sample_rate: int
    duration_seconds: float
    notes: tuple[PitchSegment, ...]


def midi_to_note_name(midi: int) -> str:
    """Convierte un MIDI entero a nombre científico de nota."""

    if midi < 0 or midi > 127:
        raise ValueError("El valor MIDI debe estar entre 0 y 127")
    octave = (midi // 12) - 1
    return f"{NOTE_NAMES[midi % 12]}{octave}"


def frequency_to_pitch(frequency_hz: float) -> tuple[float, int, str, float]:
    """Calcula MIDI, nota y desviación respecto al temperamento igual."""

    if not np.isfinite(frequency_hz) or frequency_hz <= 0:
        raise ValueError("La frecuencia debe ser positiva y finita")
    midi = float(69.0 + 12.0 * np.log2(frequency_hz / 440.0))
    nearest_midi = int(np.clip(np.rint(midi), 0, 127))
    reference_frequency = 440.0 * (2.0 ** ((nearest_midi - 69) / 12.0))
    deviation_cents = float(1200.0 * np.log2(frequency_hz / reference_frequency))
    return midi, nearest_midi, midi_to_note_name(nearest_midi), deviation_cents


def _frame_rms(signal: np.ndarray, frame_length: int, hop_length: int) -> np.ndarray:
    """RMS por frame equivalente a `librosa.feature.rms(center=True, pad_mode="constant")`.

    librosa materializa todos los frames (frames × frame_length muestras): con 3 minutos de
    audio son cientos de MB. Aquí se usa una suma acumulada de cuadrados, O(n) en memoria.
    """
    # Frame i cubre las muestras [i*hop - pad, i*hop - pad + frame_length) de la señal con
    # relleno de ceros a ambos lados: basta con recortar los índices al rango real.
    pad = frame_length // 2
    total = len(signal)
    frame_count = 1 + (total + 2 * pad - frame_length) // hop_length
    cumulative = np.square(signal, dtype=np.float64)
    np.cumsum(cumulative, out=cumulative)
    starts = np.arange(frame_count) * hop_length - pad
    ends = np.minimum(starts + frame_length, total)
    starts = np.maximum(starts, 0)
    upper = np.where(ends > 0, cumulative[np.maximum(ends, 1) - 1], 0.0)
    lower = np.where(starts > 0, cumulative[np.maximum(starts, 1) - 1], 0.0)
    del cumulative
    power = (upper - lower) / frame_length
    return np.sqrt(np.maximum(power, 0.0))


def _nonsilent_intervals(
    signal: np.ndarray, frame_length: int, hop_length: int, top_db: float
) -> np.ndarray:
    """Equivalente a `librosa.effects.split(y, top_db, ref=np.max)` con memoria acotada."""
    rms = _frame_rms(signal, frame_length, hop_length)
    amin = 1e-5
    reference = max(amin, float(rms.max())) if rms.size else amin
    db = 20.0 * np.log10(np.maximum(amin, rms)) - 20.0 * np.log10(reference)
    non_silent = db > -top_db
    edges = [np.flatnonzero(np.diff(non_silent.astype(int))) + 1]
    if non_silent.size and non_silent[0]:
        edges.insert(0, np.array([0]))
    if non_silent.size and non_silent[-1]:
        edges.append(np.array([len(non_silent)]))
    samples = np.minimum(np.concatenate(edges) * hop_length, signal.shape[-1])
    return samples.reshape((-1, 2))


def _activity_mask(
    signal: np.ndarray,
    frame_count: int,
    frame_length: int,
    hop_length: int,
    top_db: float,
) -> np.ndarray:
    intervals = _nonsilent_intervals(signal, frame_length, hop_length, top_db)
    frame_centers = np.arange(frame_count) * hop_length + frame_length / 2
    active = np.zeros(frame_count, dtype=bool)
    for start, end in intervals:
        active |= (frame_centers >= start) & (frame_centers < end)
    return active


SPLIT_SEMITONES = 0.7  # salto mínimo respecto a la nota actual para considerar una nota nueva
SPLIT_MIN_FRAMES = 3  # el salto debe durar ~70 ms (tramas de 23 ms) para no confundirlo con vibrato
SPLIT_REFERENCE_FRAMES = 12  # mediana de las últimas ~280 ms como referencia de la nota actual


def _build_segments(
    f0: np.ndarray,
    voiced_flag: np.ndarray,
    voiced_probability: np.ndarray,
    active: np.ndarray,
    frame_times: np.ndarray,
    hop_seconds: float,
    duration_seconds: float,
    *,
    min_confidence: float,
    min_segment_seconds: float,
    max_gap_frames: int,
) -> tuple[PitchSegment, ...]:
    valid = (
        active
        & voiced_flag.astype(bool)
        & np.isfinite(f0)
        & (f0 > 0)
        & np.isfinite(voiced_probability)
        & (voiced_probability >= min_confidence)
    )
    if not np.any(valid):
        return ()

    # Segmentación con histéresis: una nota nueva empieza solo cuando el tono se aleja de la
    # mediana reciente de la nota actual más de SPLIT_SEMITONES durante al menos
    # SPLIT_MIN_FRAMES tramas seguidas. Así el vibrato (que cruza el límite de redondeo del
    # semitono varias veces por segundo) no parte la nota ni sesga su afinación hacia un lado.
    midi = np.full(f0.shape, np.nan)
    midi[valid] = 69.0 + 12.0 * np.log2(f0[valid] / 440.0)
    groups: list[list[int]] = []
    current: list[int] = []
    pending: list[int] = []
    last_valid = -1

    def reference() -> float:
        return float(np.median(midi[current[-SPLIT_REFERENCE_FRAMES:]]))

    for frame_index in np.flatnonzero(valid):
        frame_index = int(frame_index)
        gap = frame_index - last_valid - 1
        last_valid = frame_index
        if not current or gap > max_gap_frames:
            if current:
                groups.append(current + pending)
            current, pending = [frame_index], []
            continue
        if abs(midi[frame_index] - reference()) <= SPLIT_SEMITONES:
            current.extend(pending)
            current.append(frame_index)
            pending = []
            continue
        if pending and abs(midi[frame_index] - float(np.median(midi[pending]))) > SPLIT_SEMITONES:
            current.extend(pending)  # salto errático: no es una nota nueva estable
            pending = []
        pending.append(frame_index)
        if len(pending) >= SPLIT_MIN_FRAMES:
            groups.append(current)
            current, pending = pending, []
    if current or pending:
        groups.append(current + pending)

    segments: list[PitchSegment] = []
    for indices in groups:
        start_time = float(frame_times[indices[0]])
        end_time = float(min(duration_seconds, frame_times[indices[-1]] + hop_seconds))
        if end_time - start_time < min_segment_seconds:
            continue
        frequencies = f0[indices]
        probabilities = voiced_probability[indices]
        median_frequency = float(np.median(frequencies))
        detected_midi, _, note_name, deviation_cents = frequency_to_pitch(median_frequency)
        segments.append(
            PitchSegment(
                segment_index=len(segments),
                start_time=max(0.0, start_time),
                end_time=end_time,
                detected_midi=detected_midi,
                note_name=note_name,
                frequency_hz=median_frequency,
                deviation_cents=deviation_cents,
                confidence=float(np.median(probabilities)),
            )
        )
    return tuple(segments)


def analyze_pitch(
    audio_path: str | Path,
    *,
    frame_length: int = 2048,
    hop_length: int = 256,
    activity_top_db: float = 35.0,
    min_confidence: float = 0.55,
    min_segment_seconds: float = 0.08,
    max_gap_frames: int = 2,
    fmin_hz: float = 65.4064,
    fmax_hz: float = 2093.0,
    block_seconds: float = 3.0,
    margin_seconds: float = 0.5,
) -> PitchAnalysisResult:
    """Analiza un audio monofónico usando pYIN y devuelve segmentos musicales.

    `confidence` es la mediana de la probabilidad de voz devuelta por pYIN en
    los frames del segmento. `deviation_cents` es la distancia logarítmica de
    la frecuencia mediana frente a la nota temperada más cercana.
    """

    if frame_length <= 0 or hop_length <= 0:
        raise ValueError("frame_length y hop_length deben ser positivos")
    if not 0 < min_confidence <= 1:
        raise ValueError("min_confidence debe estar entre 0 y 1")
    if min_segment_seconds <= 0 or max_gap_frames < 0:
        raise ValueError("Los umbrales temporales no son válidos")

    librosa_module = _require_librosa()
    signal, sample_rate = librosa_module.load(str(audio_path), sr=None, mono=True)
    if signal.size == 0 or sample_rate <= 0:
        raise ValueError("El archivo no contiene una señal de audio válida")
    duration_seconds = float(signal.size / sample_rate)
    _progress(f"inicio análisis: {duration_seconds:.1f} s a {sample_rate} Hz")
    f0, voiced_flag, voiced_probability = _pyin_by_blocks(
        librosa_module,
        signal,
        sample_rate,
        fmin=fmin_hz,
        fmax=min(fmax_hz, sample_rate / 2 - 1),
        frame_length=frame_length,
        hop_length=hop_length,
        block_seconds=block_seconds,
        margin_seconds=margin_seconds,
    )
    frame_count = len(f0)
    frame_times = librosa_module.frames_to_time(
        np.arange(frame_count), sr=sample_rate, hop_length=hop_length
    )
    _progress("pYIN completo")
    active = _activity_mask(
        signal,
        frame_count,
        frame_length,
        hop_length,
        activity_top_db,
    )
    _progress("detección de actividad completa")
    segments = _build_segments(
        f0,
        voiced_flag,
        voiced_probability,
        active,
        frame_times,
        hop_length / sample_rate,
        duration_seconds,
        min_confidence=min_confidence,
        min_segment_seconds=min_segment_seconds,
        max_gap_frames=max_gap_frames,
    )
    return PitchAnalysisResult(
        sample_rate=sample_rate,
        duration_seconds=duration_seconds,
        notes=segments,
    )
