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

Robustez con voz real (letra, respiración, finales suaves):

* **Ganancia acotada**: el solapamiento de granos se normaliza con una envolvente suavizada y con
  piso, en lugar de dividir muestra a muestra (que amplificaba los huecos y producía chasquidos).
  Los picos se controlan con un limitador suave, sin bajar el volumen de toda la toma.
* **f0 continua**: la altura se sigue cada ~6 ms, se corrigen saltos de octava, se rellenan
  huecos sordos cortos y se descartan islas sonoras de pocas tramas. Así la corrección no se
  enciende y apaga dentro de una nota ("trabas").
* **Consonantes y ataques intactos**: solo se re-sintetiza la parte sonora; consonantes,
  respiraciones y silencios se copian del original con fundidos de ~8 ms. El ataque de cada nota
  (``attack_ms``) se deja sin corregir y las notas más cortas que ``min_note_ms`` no se tocan.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.signal import lfilter, oaconvolve

from app.dsp.yin import ANALYSIS_SAMPLE_RATE, _resample, yin_pitch

UNVOICED_PERIOD_SECONDS = 0.005  # espaciado de marcas en zonas sordas (sin desplazamiento)
CURVE_RATE = 1000  # resolución de la curva de semitonos: 1 ms
MARGIN_SECONDS = 0.03  # fundido de entrada/salida con el original alrededor de cada zona
FMIN_HZ = 60.0
FMAX_HZ = 1100.0  # voz cantada; por encima PSOLA pierde precisión de marcas
F0_HOP = 64  # ~5,8 ms a 11 025 Hz: seguimiento fino de la altura para las marcas
MAX_GAP_SECONDS = 0.03  # huecos sordos más cortos se rellenan (fluctuaciones de YIN, no consonantes)
MIN_VOICED_SECONDS = 0.035  # islas sonoras más cortas se descartan
VOICING_FADE_SECONDS = 0.008  # fundido entre la voz procesada y las consonantes originales
WEIGHT_FLOOR = 0.5  # piso de la normalización del solapamiento (evita amplificar huecos)
LIMIT_THRESHOLD = 0.95  # limitador suave por encima de este nivel
DEFAULT_ATTACK_MS = 40.0
NOISE_FRAME_SECONDS = 0.004  # tramas cortas para afinar el borde vocal/consonante
NOISE_ZCR = 0.2  # cruces por cero por muestra: ruido (s, f, ch, aire), no vocal cantada


@dataclass(frozen=True)
class PitchEdit:
    start_time: float
    end_time: float
    n_steps: float
    target_midi: float | None = None  # necesario para unir notas y para la velocidad de corrección


MERGE_GAP_SECONDS = 0.04  # notas con el mismo objetivo separadas por menos de esto se unen
HUMANIZE_WIDTH_CENTS = 15.0
RETUNE_MAX_DEVIATION = 0.6  # semitonos alrededor del desplazamiento medio que sigue la corrección
RETUNE_EDGE_MS = 60.0  # al entrar y salir de la nota la corrección vuelve a ser constante  # con humanize=1, desvíos de ~15 c se corrigen muy poco


@dataclass
class _NoteGroup:
    start_time: float
    end_time: float
    n_steps: float
    target_midi: float | None


def merge_contiguous(edits: list[PitchEdit], gap_seconds: float = MERGE_GAP_SECONDS) -> list[_NoteGroup]:
    """Une notas seguidas con el mismo objetivo (p. ej. una nota larga que el análisis partió).

    El grupo usa un solo desplazamiento: el promedio ponderado por duración. Así no hay saltos
    de corrección dentro de una nota sostenida.
    """
    groups: list[_NoteGroup] = []
    weights: list[float] = []
    for edit in sorted(edits, key=lambda item: item.start_time):
        seconds = max(1e-6, edit.end_time - edit.start_time)
        last = groups[-1] if groups else None
        if (
            last is not None
            and edit.target_midi is not None
            and last.target_midi is not None
            and abs(edit.target_midi - last.target_midi) < 1e-6
            and edit.start_time - last.end_time <= gap_seconds
        ):
            total = weights[-1] + seconds
            last.n_steps = (last.n_steps * weights[-1] + edit.n_steps * seconds) / total
            last.end_time = max(last.end_time, edit.end_time)
            weights[-1] = total
        else:
            groups.append(_NoteGroup(edit.start_time, edit.end_time, edit.n_steps, edit.target_midi))
            weights.append(seconds)
    return groups


def humanize_weight(deviation_cents: np.ndarray | float, humanize: float) -> np.ndarray | float:
    """Fracción de la corrección que se aplica: ~1 en desvíos grandes, menos en los pequeños.

    humanize=0 corrige todo igual; humanize=1 casi no toca desvíos de unos 10 c y corrige
    del todo los de 50 c o más. La transición es suave (sin umbral).
    """
    if humanize <= 0:
        return np.ones_like(deviation_cents, dtype=float) if isinstance(deviation_cents, np.ndarray) else 1.0
    width = HUMANIZE_WIDTH_CENTS + 25.0 * humanize
    return 1.0 - humanize * np.exp(-((np.abs(deviation_cents) / width) ** 2))


def _zero_phase_lowpass(values: np.ndarray, time_constant_ms: float) -> np.ndarray:
    """Filtro de un polo hacia adelante y hacia atrás (sin retraso), constante en ms (curva a 1 ms)."""
    if time_constant_ms <= 1 or len(values) < 2:
        return values
    alpha = 1.0 - np.exp(-1.0 / time_constant_ms)
    b, a = [alpha], [1.0, alpha - 1.0]
    forward, _ = lfilter(b, a, values, zi=[values[0] * (1.0 - alpha)])
    backward, _ = lfilter(b, a, forward[::-1], zi=[forward[-1] * (1.0 - alpha)])
    return backward[::-1]


def semitone_curve(
    edits: list[PitchEdit],
    duration: float,
    strength: float,
    transition_ms: float,
    *,
    attack_ms: float = 0.0,
    min_note_ms: float = 0.0,
    retune_speed_ms: float | None = None,
    humanize: float = 0.0,
    f0_midi: np.ndarray | None = None,
) -> np.ndarray:
    """Curva de desplazamiento en semitonos muestreada cada 1 ms, con transiciones suaves.

    ``attack_ms`` deja sin corregir el comienzo de cada nota (como mucho un cuarto de su
    duración): ahí el cantante "entra" a la nota y la consonante se apoya en la vocal.
    Las notas más cortas que ``min_note_ms`` (sílabas de paso, adornos) no se corrigen.

    Corrección "musical" (opcional):

    * Las notas seguidas con el mismo objetivo se **unen** (un solo desplazamiento).
    * ``retune_speed_ms``: en lugar de un desplazamiento constante por nota, la altura se lleva
      hacia el objetivo con esa constante de tiempo. Valores bajos (0–30 ms) aplanan la nota
      (efecto Auto-Tune); 100–300 ms corrigen la deriva lenta y conservan el vibrato.
      Requiere ``f0_midi`` (altura real cada 1 ms, NaN donde no hay voz).
    * ``humanize`` (0–1): corrige menos los desvíos pequeños y del todo los grandes.
    """
    length = int(np.ceil(duration * CURVE_RATE)) + 1
    curve = np.zeros(length)
    use_retune = retune_speed_ms is not None and f0_midi is not None
    for group in merge_contiguous(edits):
        note_seconds = group.end_time - group.start_time
        if note_seconds * 1000 < min_note_ms:
            continue
        attack = min(attack_ms / 1000, note_seconds / 4)
        # Si la nota anterior también se corrige y está pegada, no hay ataque: se hace un glide.
        previous_end = int(round(group.start_time * CURVE_RATE)) - 1
        if 0 <= previous_end < length and abs(curve[previous_end]) > 1e-9:
            attack = 0.0
        start = max(0, int(round((group.start_time + attack) * CURVE_RATE)))
        end = min(length, int(round(group.end_time * CURVE_RATE)))
        if end <= start:
            continue
        shift = np.full(end - start, group.n_steps)
        if use_retune and group.target_midi is not None:
            actual = f0_midi[start:min(end, len(f0_midi))]
            needed = np.full(end - start, group.n_steps)
            needed[: len(actual)] = np.where(np.isfinite(actual), group.target_midi - actual, group.n_steps)
            # Solo se sigue la variación alrededor del desplazamiento medio: lo que se aleja más de
            # RETUNE_MAX_DEVIATION (glides hacia la nota vecina, errores de detección) no cuenta, y
            # en los bordes de la nota la variación se apaga para no "tirar" de las transiciones.
            variation = needed - group.n_steps
            variation = np.where(np.abs(variation) <= RETUNE_MAX_DEVIATION, variation, 0.0)
            edge = min(int(RETUNE_EDGE_MS), len(variation) // 3)
            if edge > 0:
                taper = np.ones(len(variation))
                ramp = np.linspace(0.0, 1.0, edge)
                taper[:edge] = ramp
                taper[-edge:] = np.minimum(taper[-edge:], ramp[::-1])
                variation = variation * taper
            shift = group.n_steps + _zero_phase_lowpass(variation, retune_speed_ms)
        if humanize > 0:
            shift = shift * humanize_weight(shift * 100.0, humanize)
        curve[start:end] = strength * shift
    width = int(round(transition_ms * CURVE_RATE / 1000))
    if width >= 3:
        kernel = np.hanning(width + 2)[1:-1]
        kernel /= kernel.sum()
        # Suavizado: rampas en los bordes de cada nota y glide directo entre notas contiguas.
        curve = np.convolve(curve, kernel, mode="same")
    return curve


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    edges = np.flatnonzero(np.diff(np.concatenate(([0], mask.astype(np.int8), [0]))))
    return list(zip(edges[0::2].tolist(), edges[1::2].tolist()))


def clean_f0_track(f0: np.ndarray, voiced: np.ndarray, frame_seconds: float) -> np.ndarray:
    """f0 por trama (0 = sordo) sin saltos de octava, sin huecos cortos ni islas sueltas."""
    track = np.where(voiced & np.isfinite(f0) & (f0 > 0), f0, 0.0).astype(np.float64)
    # 1) Islas sonoras muy cortas: suelen ser ruido o bordes de consonantes.
    min_voiced = max(1, int(round(MIN_VOICED_SECONDS / frame_seconds)))
    for lo, hi in _runs(track > 0):
        if hi - lo < min_voiced:
            track[lo:hi] = 0.0
    # 2) Errores de octava respecto de la mediana local de la región sonora.
    half = max(2, int(round(0.06 / frame_seconds)))
    for lo, hi in _runs(track > 0):
        segment = track[lo:hi]
        logs = np.log2(segment)
        if len(logs) > 2:
            padded = np.pad(logs, half, mode="edge")
            reference = np.median(np.lib.stride_tricks.sliding_window_view(padded, 2 * half + 1), axis=1)
            offset = logs - reference
            octave = np.round(offset)
            jump = (octave != 0) & (np.abs(offset - octave) < 0.12)
            logs = np.where(jump, logs - octave, logs)
        # 3) Mediana de 3 tramas: elimina valores aislados sin retrasar la curva.
        if len(logs) >= 3:
            padded = np.concatenate(([logs[0]], logs, [logs[-1]]))
            logs = np.median(np.lib.stride_tricks.sliding_window_view(padded, 3), axis=1)
        track[lo:hi] = 2.0**logs
    # 4) Huecos sordos cortos dentro de una frase: se interpola (en escala logarítmica).
    max_gap = int(round(MAX_GAP_SECONDS / frame_seconds))
    runs = _runs(track > 0)
    for (_, left_end), (right_start, _) in zip(runs, runs[1:]):
        gap = right_start - left_end
        if 0 < gap <= max_gap:
            a, b = np.log2(track[left_end - 1]), np.log2(track[right_start])
            if abs(a - b) < 0.6:  # menos de ~7 semitonos: es la misma frase
                track[left_end:right_start] = 2.0 ** np.linspace(a, b, gap + 2)[1:-1]
    return track


class F0Track:
    """f0 continua evaluable en cualquier muestra (interpolada) y máscara sonora por muestra."""

    def __init__(self, signal: np.ndarray, sample_rate: int):
        analysis = _resample(signal, sample_rate, ANALYSIS_SAMPLE_RATE) if sample_rate != ANALYSIS_SAMPLE_RATE else signal
        f0, voiced, _ = yin_pitch(analysis, ANALYSIS_SAMPLE_RATE, fmin=FMIN_HZ, fmax=FMAX_HZ, hop_length=F0_HOP)
        self.frame_seconds = F0_HOP / ANALYSIS_SAMPLE_RATE
        self.sample_rate = sample_rate
        self.track = clean_f0_track(f0, voiced, self.frame_seconds)
        self.samples_per_frame = self.frame_seconds * sample_rate

    def __call__(self, sample: float) -> float:
        position = sample / self.samples_per_frame
        index = int(position)
        if index < 0 or index >= len(self.track):
            return 0.0
        here = self.track[index]
        after = self.track[index + 1] if index + 1 < len(self.track) else 0.0
        if here > 0 and after > 0:
            fraction = position - index
            return float(here * (after / here) ** fraction)
        nearest = self.track[min(len(self.track) - 1, int(round(position)))]
        return float(nearest)

    def midi_curve(self, duration: float) -> np.ndarray:
        """Altura real en MIDI cada 1 ms (NaN donde no hay voz), para la velocidad de corrección."""
        times = np.arange(int(np.ceil(duration * CURVE_RATE)) + 1) / CURVE_RATE
        frame_times = np.arange(len(self.track)) * self.frame_seconds
        voiced = self.track > 0
        midi = np.full(len(self.track), np.nan)
        midi[voiced] = 69.0 + 12.0 * np.log2(self.track[voiced] / 440.0)
        result = np.interp(times, frame_times, np.where(voiced, midi, 0.0))
        nearest = np.clip(np.round(times / self.frame_seconds).astype(np.int64), 0, len(self.track) - 1)
        result[~voiced[nearest]] = np.nan
        return result

    def voiced_mask(self, start: int, end: int) -> np.ndarray:
        """Máscara sonora por muestra en [start, end), construida trama a trama (sin índices de 64 bits)."""
        spf = self.samples_per_frame
        first, last = int(round(start / spf)), int(round((end - 1) / spf))
        frames = np.arange(first, last + 1)
        edges = np.clip(np.ceil((np.append(frames, last + 1) - 0.5) * spf).astype(np.int64), start, end)
        edges[0], edges[-1] = start, end
        values = self.track[np.clip(frames, 0, len(self.track) - 1)] > 0
        return np.repeat(values, np.diff(edges))


def _f0_per_sample_function(signal: np.ndarray, sample_rate: int) -> F0Track:
    """Devuelve f0(t) (Hz, 0 = sordo) evaluable en posiciones de muestra."""
    return F0Track(signal, sample_rate)


def _best_lag(signal: np.ndarray, mark: int, period: int) -> int:
    """Distancia a la siguiente marca: el desfase (0,8–1,25 periodos) de mayor similitud de forma
    de onda con el ciclo actual. Mantiene las marcas en el mismo punto de cada ciclo aunque el
    pico máximo salte entre formantes (causa de jitter y sonido "robótico")."""
    half = max(2, period // 2)
    lo_lag, hi_lag = max(2, int(period * 0.8)), int(period * 1.25) + 1
    a0, a1 = mark - half, mark + half
    b1 = mark + hi_lag + half
    if a0 < 0 or b1 > len(signal):
        return period
    reference = signal[a0:a1]
    candidates = signal[mark + lo_lag - half : b1]
    windows = np.lib.stride_tricks.sliding_window_view(candidates, len(reference))
    dots = windows @ reference
    energy = np.sqrt(np.einsum("ij,ij->i", windows, windows) * float(reference @ reference)) + 1e-12
    return lo_lag + int(np.argmax(dots / energy))


def pitch_marks(signal: np.ndarray, sample_rate: int, start: int, end: int, f0_at) -> tuple[np.ndarray, np.ndarray]:
    """Marcas de análisis en [start, end) y el periodo local (en muestras) de cada una.

    En zonas sonoras la primera marca cae en el pico del ciclo y las siguientes se encadenan por
    similitud de forma de onda (el periodo real medido, no el estimado); en zonas sordas se usan
    marcas equiespaciadas.
    """
    marks: list[int] = []
    periods: list[int] = []
    unvoiced_period = int(UNVOICED_PERIOD_SECONDS * sample_rate)
    position = start
    previous_voiced = False
    while position < end:
        f0 = f0_at(position)
        if f0 > 0:
            period = int(round(sample_rate / f0))
            if not previous_voiced:
                lo, hi = max(0, position), min(len(signal), position + period)
                if hi - lo > 1:
                    position = lo + int(np.argmax(signal[lo:hi]))
            step = _best_lag(signal, position, period)
            marks.append(position)
            periods.append(step)
            position += step
            previous_voiced = True
        else:
            marks.append(position)
            periods.append(unvoiced_period)
            position += unvoiced_period
            previous_voiced = False
    return np.asarray(marks, dtype=np.int64), np.asarray(periods, dtype=np.int64)


def _psola_region(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at) -> np.ndarray:
    """Re-sintetiza [start, end) con PSOLA según la curva de semitonos. Misma longitud."""
    marks, periods = pitch_marks(signal, sample_rate, start, end, f0_at)
    out_length = end - start
    output = np.zeros(out_length, dtype=np.float32)
    weight = np.zeros(out_length, dtype=np.float32)
    if len(marks) == 0:
        return signal[start:end].astype(np.float32)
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
    # Normalización del solapamiento: envolvente suavizada (~5 ms) con piso. Dividir muestra a
    # muestra amplificaba los huecos entre granos al bajar el tono (chasquidos, "trabas").
    smooth = max(3, int(0.005 * sample_rate) | 1)
    kernel = np.hanning(smooth + 2)[1:-1]
    kernel /= kernel.sum()
    envelope = oaconvolve(weight, kernel.astype(np.float32), mode="same")
    covered = envelope > 1e-3
    output[covered] /= np.maximum(envelope[covered], WEIGHT_FLOOR)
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


def _soft_limit(signal: np.ndarray) -> np.ndarray:
    """Comprime solo las muestras por encima del umbral; el resto queda igual."""
    magnitude = np.abs(signal)
    over = magnitude > LIMIT_THRESHOLD
    if over.any():
        headroom = 0.999 - LIMIT_THRESHOLD
        signal = signal.copy()
        signal[over] = np.sign(signal[over]) * (LIMIT_THRESHOLD + headroom * np.tanh((magnitude[over] - LIMIT_THRESHOLD) / headroom))
    return signal


def _noise_mask(segment: np.ndarray, sample_rate: int) -> np.ndarray:
    """Muestras en tramas de ~4 ms con muchos cruces por cero (consonantes sordas y aire).

    YIN usa ventanas de ~46 ms, así que su decisión sonora/sorda llega tarde a los bordes de una
    "s" o una "ch"; esta máscara fina evita que el comienzo de la consonante se re-sintetice.
    """
    frame = max(16, int(NOISE_FRAME_SECONDS * sample_rate))
    count = len(segment) // frame
    mask = np.zeros(len(segment), dtype=bool)
    if count == 0:
        return mask
    frames = segment[: count * frame].reshape(count, frame)
    crossings = np.mean(np.signbit(frames[:, 1:]) != np.signbit(frames[:, :-1]), axis=1)
    loud = np.sqrt(np.mean(frames**2, axis=1)) > 1e-4
    mask[: count * frame] = np.repeat((crossings > NOISE_ZCR) & loud, frame)
    return mask


def _smooth_mask(mask: np.ndarray, sample_rate: int) -> np.ndarray:
    """Máscara 0/1 con bordes de coseno de VOICING_FADE_SECONDS."""
    width = max(3, int(VOICING_FADE_SECONDS * sample_rate) | 1)
    kernel = np.hanning(width + 2)[1:-1]
    kernel /= kernel.sum()
    smoothed = oaconvolve(mask.astype(np.float32), kernel.astype(np.float32), mode="same")
    return np.clip(smoothed, 0.0, 1.0, out=smoothed)


def correct_pitch(
    signal: np.ndarray,
    sample_rate: int,
    edits: list[PitchEdit],
    *,
    strength: float = 1.0,
    transition_ms: float = 60.0,
    attack_ms: float = DEFAULT_ATTACK_MS,
    min_note_ms: float = 0.0,
    engine: str = "psola",
    retune_speed_ms: float | None = None,
    humanize: float = 0.0,
) -> np.ndarray:
    """Aplica las ediciones de tono y devuelve una señal de la misma longitud (float32).

    ``engine`` elige cómo se mueve la altura (``psola``, ``praat`` o ``world``, ver
    app.dsp.engines); la curva, las máscaras y los fundidos son los mismos para todos.
    """
    from app.dsp.engines import region_function

    synthesize = region_function(engine)
    # float32 de punta a punta: un audio de 3 min ocupa 32 MB por copia en lugar de 63 MB.
    signal = np.ascontiguousarray(signal, dtype=np.float32)
    if not edits or strength <= 0:
        return signal.copy()
    duration = len(signal) / sample_rate
    f0_at = _f0_per_sample_function(signal, sample_rate)
    curve = semitone_curve(
        edits,
        duration,
        strength,
        transition_ms,
        attack_ms=attack_ms,
        min_note_ms=min_note_ms,
        retune_speed_ms=retune_speed_ms,
        humanize=humanize,
        f0_midi=f0_at.midi_curve(duration) if retune_speed_ms is not None else None,
    )
    result = signal.copy()
    fade = int(MARGIN_SECONDS * sample_rate)
    for start, end in _regions(curve, sample_rate, len(signal)):
        processed = synthesize(signal, sample_rate, start, end, curve, f0_at)
        mix = np.ones(end - start, dtype=np.float32)
        n = min(fade, (end - start) // 2)
        if n > 0:
            ramp = (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, n))).astype(np.float32)
            if start > 0:
                mix[:n] = ramp
            if end < len(signal):
                mix[-n:] = ramp[::-1]
        # Solo la parte sonora se re-sintetiza: consonantes, aire y silencios quedan originales.
        mix *= _smooth_mask(f0_at.voiced_mask(start, end) & ~_noise_mask(signal[start:end], sample_rate), sample_rate)
        original = signal[start:end]
        result[start:end] = original + (np.asarray(processed, dtype=np.float32) - original) * mix
        del processed, mix
    return _soft_limit(result).astype(np.float32, copy=False)
