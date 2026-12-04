"""Corrección de afinación natural con TD-PSOLA (numpy puro).

Por qué no `librosa.effects.pitch_shift`: ese método usa un vocoder de fase + remuestreo, que
desplaza también los formantes (voz de "ardilla" al subir, "gruñido" al bajar), emborrona los
transitorios (sonido metálico/robótico) y, al pegar cada nota sin transición, deja clics.

TD-PSOLA (Pitch-Synchronous Overlap-Add) trabaja en el tiempo, periodo a periodo:

1. Se estima la f0 (YIN) y se colocan **marcas de pitch** en el punto de mayor energía de cada
   ciclo glotal, encadenadas por similitud de forma de onda.
2. Cada marca define un "grano" de dos periodos con ventana de Hann. Los granos conservan la
   envolvente espectral, así que **el timbre (formantes) de la voz no cambia**.
3. Los granos se vuelven a sumar con un espaciado ``periodo / ratio``: más juntos sube el tono,
   más separados lo baja, sin alterar la duración.

Para que suene natural:

* La corrección es un **desplazamiento por nota** (target − mediana medida con la misma f0 de la
  síntesis) que además sigue la **deriva lenta** de la nota (``NATURAL_DRIFT_MS``): el vibrato y
  las microvariaciones del cantante se conservan; no se "aplana" la voz.
* La curva de semitonos se **suaviza** (ventana de Hann de ``transition_ms``), lo que produce un
  glide entre notas contiguas en lugar de un salto.
* ``strength`` (0–1) permite corregir solo una parte de la desviación.
* Fuera de las notas editadas el audio original queda **intacto**; en los bordes se mezcla con
  un fundido de coseno, sin clics.

Cambios grandes de nota (p. ej. de La a Do) sin sonido "robótico":

* **Precisión fraccional**: marcas y granos en posiciones por debajo de una muestra (interpolación
  parabólica y cúbica). Redondear a muestras enteras daba ~8 cents de temblor por ciclo a 440 Hz.
* **Granos interpolados**: al subir el tono no se repite el mismo ciclo dos veces seguidas (eso
  suena a zumbido metálico); cada grano mezcla los dos ciclos vecinos según su posición.
* **Soplo conservado**: la parte no periódica (aire, por encima de ``APERIODIC_CUTOFF_HZ``) se
  separa y se deja original; solo se mueven los armónicos. Si no, el soplo se vuelve periódico.
* **Normalización exacta** del solapamiento: sin modulación de amplitud dentro del periodo al
  bajar el tono (antes +13 dB de ruido entre armónicos al bajar 4 semitonos).
* **Sin "subida" al empezar la nota**: en cambios de 1 semitono o más no hay ataque sin corregir y
  la rampa de transición cae en la consonante o el silencio previo.
* **Verificación**: se vuelve a medir la altura del resultado y, si una nota quedó a más de 2 cents
  de lo pedido, se re-sintetiza una vez compensando el resto (``report`` devuelve el error final).

Robustez con voz real (letra, respiración, finales suaves):

* **Ganancia acotada**: el solapamiento de granos se normaliza con una envolvente suavizada y con
  piso, en lugar de dividir muestra a muestra (que amplificaba los huecos y producía chasquidos).
  Los picos se controlan con un limitador suave, sin bajar el volumen de toda la toma.
* **f0 continua**: la altura se sigue cada ~6 ms, se corrigen saltos de octava, se rellenan
  huecos sordos cortos y se descartan islas sonoras de pocas tramas. Así la corrección no se
  enciende y apaga dentro de una nota ("trabas").
* **Consonantes y ataques intactos**: solo se re-sintetiza la parte sonora; consonantes,
  respiraciones y silencios se copian del original con fundidos de ~8 ms. El ataque de cada nota
  (``attack_ms``, hasta que la altura se estabiliza; solo en correcciones pequeñas) se deja sin
  corregir y las notas más cortas que ``min_note_ms`` no se tocan.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.signal import butter, lfilter, oaconvolve, sosfiltfilt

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
APERIODIC_CUTOFF_HZ = 1500.0  # el soplo por encima de esto se conserva original (0 = no separar)
APERIODIC_GAIN = 0.65
APERIODIC_MIN_SHIFT = 0.5  # semitonos
WINDOW_STRETCH_MAX = 1.0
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
LARGE_SHIFT_SEMITONES = 1.0  # desde aquí la nota se corrige desde su primer instante
ATTACK_SETTLE_SEMITONES = 0.35
ATTACK_SETTLE_MS = 20.0
NATURAL_DRIFT_MS = 300.0  # "natural": corrige solo la deriva lenta (el vibrato queda)
RESIDUAL_TOLERANCE_SEMITONES = 0.02  # segunda pasada si una nota queda a más de 2 cents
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


def _attack_seconds(group, attack_ms: float, note_seconds: float, f0_midi: np.ndarray | None) -> float:
    """Tramo inicial de la nota que no se corrige (la "entrada" del cantante).

    * Termina en cuanto la altura se estabiliza (si se conoce la f0), como mucho ``attack_ms``.
    * En cambios grandes de nota (≥ 1 semitono) no hay ataque: si el comienzo se quedara en la
      nota original se oiría un "deslizamiento" artificial hacia la nota nueva.
    """
    attack = min(attack_ms / 1000, note_seconds / 4)
    size = abs(group.n_steps)
    if size >= LARGE_SHIFT_SEMITONES:
        return 0.0
    if size > LARGE_SHIFT_SEMITONES / 2:
        attack *= (LARGE_SHIFT_SEMITONES - size) / (LARGE_SHIFT_SEMITONES / 2)
    if attack <= 0 or f0_midi is None:
        return attack
    lo = int(round(group.start_time * CURVE_RATE))
    hi = min(len(f0_midi), int(round(group.end_time * CURVE_RATE)))
    values = f0_midi[lo:hi]
    if np.isfinite(values).sum() < 40:
        return attack
    reference = np.nanmedian(values)
    stable = np.isfinite(values) & (np.abs(values - reference) < ATTACK_SETTLE_SEMITONES)
    window = int(ATTACK_SETTLE_MS)
    limit = int(round(attack * CURVE_RATE))
    if len(stable) < window:
        return attack
    runs = np.convolve(stable.astype(np.int32), np.ones(window, dtype=np.int32), mode="valid")
    settled = np.flatnonzero(runs[: limit + 1] == window)
    return min(attack, settled[0] / CURVE_RATE) if len(settled) else attack


def _extend_over_unvoiced(f0_midi: np.ndarray, edge: int, limit: int, direction: int) -> int:
    """Mueve el borde de la nota (índice de la curva) hacia ``limit`` mientras no haya voz."""
    position = edge
    if direction < 0:
        while position > limit and position - 1 < len(f0_midi) and not np.isfinite(f0_midi[position - 1]):
            position -= 1
    else:
        while position < limit and position < len(f0_midi) and not np.isfinite(f0_midi[position]):
            position += 1
    return position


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
    width = int(round(transition_ms * CURVE_RATE / 1000))
    groups = merge_contiguous(edits)
    for index, group in enumerate(groups):
        note_seconds = group.end_time - group.start_time
        if note_seconds * 1000 < min_note_ms:
            continue
        attack = _attack_seconds(group, attack_ms, note_seconds, f0_midi)
        # Si la nota anterior también se corrige y está pegada, no hay ataque: se hace un glide.
        previous_end = int(round(group.start_time * CURVE_RATE)) - 1
        if 0 <= previous_end < length and abs(curve[previous_end]) > 1e-9:
            attack = 0.0
        start = max(0, int(round((group.start_time + attack) * CURVE_RATE)))
        end = min(length, int(round(group.end_time * CURVE_RATE)))
        if end <= start:
            continue
        if attack == 0.0 and f0_midi is not None and width >= 3:
            # La rampa de la transición cae en el silencio o la consonante previa (si la hay):
            # así la vocal empieza ya en la nota nueva, sin "subir" desde la nota cantada.
            floor = int(round(groups[index - 1].end_time * CURVE_RATE)) if index > 0 else 0
            start = _extend_over_unvoiced(f0_midi, start, max(floor, start - width // 2), -1)
            following = int(round(groups[index + 1].start_time * CURVE_RATE)) if index + 1 < len(groups) else length
            end = _extend_over_unvoiced(f0_midi, end, min(following, end + width // 2), 1)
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
        self.region_cache: dict = {}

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


def _best_lag(signal: np.ndarray, mark: int, period: float) -> float:
    """Distancia (fraccional) a la siguiente marca: el desfase (0,8–1,25 periodos) de mayor
    similitud de forma de onda con el ciclo actual, refinado por interpolación parabólica.

    Encadenar por similitud mantiene las marcas en el mismo punto de cada ciclo aunque el pico
    máximo salte entre formantes. La parte fraccional evita el error de redondeo a muestras
    enteras: a 44,1 kHz y 440 Hz, media muestra son ~8 cents de temblor por ciclo.
    """
    half = max(2, int(period) // 2)
    lo_lag, hi_lag = max(2, int(period * 0.8)), int(period * 1.25) + 1
    a0, a1 = mark - half, mark + half
    b1 = mark + hi_lag + half
    if a0 < 0 or b1 > len(signal):
        return float(period)
    reference = signal[a0:a1]
    candidates = signal[mark + lo_lag - half : b1]
    windows = np.lib.stride_tricks.sliding_window_view(candidates, len(reference))
    dots = windows @ reference
    energy = np.sqrt(np.einsum("ij,ij->i", windows, windows) * float(reference @ reference)) + 1e-12
    score = dots / energy
    best = int(np.argmax(score))
    delta = 0.0
    if 0 < best < len(score) - 1:
        y0, y1, y2 = float(score[best - 1]), float(score[best]), float(score[best + 1])
        curvature = y0 - 2.0 * y1 + y2
        if curvature < 0:
            delta = float(np.clip(0.5 * (y0 - y2) / curvature, -0.5, 0.5))
    return lo_lag + best + delta


def _cycle_anchor(signal: np.ndarray, lo: int, hi: int) -> int:
    """Punto de mayor energía del ciclo (pulso glotal), más estable que el pico de la onda."""
    segment = signal[lo:hi].astype(np.float64) ** 2
    width = max(3, (hi - lo) // 8) | 1
    smooth = np.convolve(segment, np.hanning(width + 2)[1:-1], mode="same")
    return lo + int(np.argmax(smooth))


def pitch_marks(signal: np.ndarray, sample_rate: int, start: int, end: int, f0_at) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Marcas de análisis en [start, end): posición (fraccional), periodo local y si es sonora.

    En zonas sonoras la primera marca cae en el punto de mayor energía del ciclo y las siguientes
    se encadenan por similitud de forma de onda (el periodo real medido, con precisión por debajo
    de una muestra); en zonas sordas se usan marcas equiespaciadas.
    """
    marks: list[float] = []
    voiced_flags: list[bool] = []
    unvoiced_period = float(int(UNVOICED_PERIOD_SECONDS * sample_rate))
    position = float(start)
    previous_voiced = False
    while position < end:
        center = int(round(position))
        f0 = f0_at(center)
        if f0 > 0:
            period = sample_rate / f0
            if not previous_voiced:
                lo, hi = max(0, center), min(len(signal), center + int(round(period)))
                if hi - lo > 2:
                    center = _cycle_anchor(signal, lo, hi)
                    position = float(center)
            marks.append(position)
            voiced_flags.append(True)
            position = center + _best_lag(signal, center, period)
            previous_voiced = True
        else:
            marks.append(position)
            voiced_flags.append(False)
            position += unvoiced_period
            previous_voiced = False
    mark_array = np.asarray(marks, dtype=np.float64)
    voiced = np.asarray(voiced_flags, dtype=bool)
    periods = np.full(len(mark_array), unvoiced_period)
    if len(mark_array) > 1:
        periods[:-1] = np.diff(mark_array)
        periods[-1] = periods[-2]
    # El periodo de una marca sonora seguida de una sorda no es un ciclo: se toma el anterior.
    for index in np.flatnonzero(voiced[:-1] & ~voiced[1:]):
        periods[index] = periods[index - 1] if index > 0 and voiced[index - 1] else sample_rate / max(f0_at(int(mark_array[index])), 1.0)
    periods = np.clip(periods, 2.0, None)
    return mark_array, periods, voiced


def _cubic_gather(padded: np.ndarray, positions: np.ndarray, offset: int) -> np.ndarray:
    """Señal evaluada en posiciones fraccionales (Catmull-Rom); ``padded`` lleva ``offset`` de relleno."""
    base = np.floor(positions)
    frac = (positions - base).astype(np.float32)
    index = base.astype(np.int32) + offset
    xm1, x0, x1, x2 = padded[index - 1], padded[index], padded[index + 1], padded[index + 2]
    return x0 + 0.5 * frac * (x1 - xm1 + frac * (2.0 * xm1 - 5.0 * x0 + 4.0 * x1 - x2 + frac * (3.0 * (x0 - x1) + x2 - xm1)))


def _synthesis_plan(marks, periods, voiced, start, end, curve, sample_rate):
    """Granos de salida: centro (fraccional), marcas de análisis vecinas, mezcla y periodo."""
    centers, left, mix, grain_periods = [], [], [], []
    count = len(marks)
    position = float(marks[0])
    k = 0
    curve_last = len(curve) - 1
    while position < end:
        while k + 1 < count and marks[k + 1] <= position:
            k += 1
        if k + 1 < count and voiced[k] and voiced[k + 1]:
            span = marks[k + 1] - marks[k]
            frac = min(1.0, max(0.0, (position - marks[k]) / span)) if span > 0 else 0.0
        else:
            # Sin vecina sonora no se interpola: la marca más cercana.
            if k + 1 < count and abs(marks[k + 1] - position) < abs(marks[k] - position):
                k += 1
            frac = 0.0
        right = min(k + 1, count - 1)
        period = (1.0 - frac) * periods[k] + frac * periods[right]
        if voiced[k]:
            steps = curve[min(curve_last, int(position / sample_rate * CURVE_RATE))]
            ratio = 2.0 ** (steps / 12.0)
        else:
            ratio = 1.0
        centers.append(position)
        left.append(k)
        mix.append(frac)
        grain_periods.append(period * max(1.0, min(WINDOW_STRETCH_MAX, 1.0 / ratio)))
        position += period / ratio
    return np.asarray(centers), np.asarray(left, dtype=np.int64), np.asarray(mix), np.asarray(grain_periods)


def _overlap_add(signal, start, end, marks, centers, grain_periods, sources, chunk=2048):
    """Suma granos con ventana de Hann centrados en ``centers`` (posiciones fraccionales).

    ``sources`` es una lista de (índices de marca, pesos): cada grano es la mezcla ponderada de
    esos ciclos de análisis, alineados en su marca. Se evalúa en posiciones fraccionales (sin
    redondear a muestras) y la suma se hace con ``bincount`` por bloques."""
    out_length = end - start
    output = np.zeros(out_length, dtype=np.float64)
    weight = np.zeros(out_length, dtype=np.float64)
    if len(centers) == 0:
        return output, weight
    max_half = int(np.ceil(grain_periods.max())) + 2
    pad = max_half + 4
    padded = np.pad(signal.astype(np.float32), pad)
    offsets = np.arange(-max_half, max_half + 1)
    for lo in range(0, len(centers), chunk):
        hi = min(len(centers), lo + chunk)
        c = centers[lo:hi, None]
        sample = np.floor(c) + offsets  # muestras de salida que toca cada grano
        u = sample - c  # distancia (fraccional) al centro del grano
        p = grain_periods[lo:hi, None]
        inside = np.abs(u) < p
        window = np.where(inside, 0.5 + 0.5 * np.cos(np.pi * u / p), 0.0)
        grain = np.zeros(u.shape, dtype=np.float32)
        for indices, weights in sources:
            w = np.asarray(weights[lo:hi, None], dtype=np.float32)
            if not np.any(w):
                continue
            position = np.clip(marks[indices[lo:hi], None] + u, -pad + 2, len(signal) + pad - 3)
            grain += w * _cubic_gather(padded, position, pad)
        target = sample.astype(np.int64) - start
        valid = inside & (target >= 0) & (target < out_length)
        idx = target[valid]
        output += np.bincount(idx, weights=(grain * window)[valid], minlength=out_length)
        weight += np.bincount(idx, weights=window[valid], minlength=out_length)
    return output, weight


def _normalize(output, weight, original):
    """Normalización exacta del solapamiento, con piso: sin modulación de amplitud dentro del
    periodo (zumbido al bajar el tono) y sin amplificar huecos grandes."""
    covered = weight > 1e-3
    output[covered] /= np.maximum(weight[covered], WEIGHT_FLOOR)
    output[~covered] = original[~covered]
    return output


def _aperiodic_part(signal, start, end, marks, periods, voiced):
    """Parte no periódica (aire, soplo) de las zonas sonoras: señal − promedio de ciclos vecinos.

    Al mover la altura, PSOLA repite o salta ciclos; si el soplo va dentro de los ciclos se
    vuelve periódico y suena a "zumbido robótico". Por eso se separa y se conserva original.
    Solo se toma por encima de APERIODIC_CUTOFF_HZ: abajo dominan los armónicos y cualquier resto
    sería un "eco" de la altura original."""
    count = len(marks)
    index = np.arange(count)
    # Estimación de la parte periódica: promedio de los 4 ciclos vecinos (sin el propio), alineados
    # en sus marcas. El soplo de cada ciclo es independiente y se promedia (queda 1/4 de su
    # potencia); los armónicos, que se repiten ciclo a ciclo, quedan intactos.
    neighbours = []
    for step in (-2, -1, 1, 2):
        other = np.clip(index + step, 0, count - 1)
        ok = voiced & voiced[other] & (other != index)
        if abs(step) == 2:
            middle = np.clip(index + step // 2, 0, count - 1)
            ok &= voiced[middle]
        neighbours.append((other, ok.astype(np.float64)))
    total = sum(ok for _, ok in neighbours)
    sources = [(other, np.where(total > 0, ok / np.maximum(total, 1), 0.0)) for other, ok in neighbours]
    sources.append((index, (total == 0).astype(np.float64)))
    output, weight = _overlap_add(signal, start, end, marks, marks, periods, sources)
    original = signal[start:end].astype(np.float64)
    periodic = _normalize(output, weight, original)
    residual = original - periodic
    sos = butter(4, APERIODIC_CUTOFF_HZ, "highpass", fs=_aperiodic_part.sample_rate, output="sos")
    # x − promedio(4 vecinos) trae 1,25 veces la potencia del soplo y PSOLA todavía mueve el
    # cuarto que quedó en la parte periódica: con ganancia 0,775 el total vuelve a ser 1.
    residual = APERIODIC_GAIN * sosfiltfilt(sos, residual)
    # Solo en zonas sonoras (las sordas ya se copian del original).
    mask = np.zeros(end - start, dtype=np.float64)
    voiced_marks = marks[voiced]
    if len(voiced_marks):
        lo = np.clip(np.floor(voiced_marks - periods[voiced]).astype(np.int64) - start, 0, end - start)
        hi = np.clip(np.ceil(voiced_marks + periods[voiced]).astype(np.int64) - start, 0, end - start)
        delta = np.zeros(end - start + 1)
        np.add.at(delta, lo, 1)
        np.add.at(delta, hi, -1)
        mask = (np.cumsum(delta)[:-1] > 0).astype(np.float64)
    return residual * mask


def _psola_region(signal: np.ndarray, sample_rate: int, start: int, end: int, curve: np.ndarray, f0_at) -> np.ndarray:
    """Re-sintetiza [start, end) con PSOLA según la curva de semitonos. Misma longitud.

    La parte periódica (los armónicos) se mueve con granos interpolados entre ciclos vecinos y
    precisión fraccional; la parte no periódica (soplo) se conserva tal cual."""
    # Las marcas y la parte no periódica no dependen de la curva: en la segunda pasada se reutilizan.
    cache = getattr(f0_at, "region_cache", None)
    key = (id(signal), start, end)
    if cache is not None and key in cache:
        marks, periods, voiced, aperiodic = cache[key]
    else:
        marks, periods, voiced = pitch_marks(signal, sample_rate, start, end, f0_at)
        if len(marks) == 0:
            return signal[start:end].astype(np.float32)
        _aperiodic_part.sample_rate = sample_rate
        # Con desplazamientos pequeños casi no se repiten ciclos: no hace falta separar el soplo.
        span = curve[int(start / sample_rate * CURVE_RATE) : int(end / sample_rate * CURVE_RATE) + 1]
        large = len(span) > 0 and float(np.max(np.abs(span))) >= APERIODIC_MIN_SHIFT
        aperiodic = _aperiodic_part(signal, start, end, marks, periods, voiced) if APERIODIC_CUTOFF_HZ and large else None
        if cache is not None:
            cache[key] = (marks, periods, voiced, aperiodic)
    source = signal
    if aperiodic is not None:
        source = signal.astype(np.float32).copy()
        source[start:end] -= aperiodic.astype(np.float32)
    centers, left, mix, grain_periods = _synthesis_plan(marks, periods, voiced, start, end, curve, sample_rate)
    right = np.minimum(left + 1, len(marks) - 1)
    output, weight = _overlap_add(source, start, end, marks, centers, grain_periods, [(left, 1.0 - mix), (right, mix)])
    output = _normalize(output, weight, source[start:end].astype(np.float64))
    if aperiodic is not None:
        output += aperiodic
    return output.astype(np.float32)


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


def _refine_edits(edits: list[PitchEdit], f0_midi: np.ndarray) -> list[PitchEdit]:
    """Recalcula el desplazamiento de cada nota con la misma f0 que usa la síntesis.

    El análisis (pYIN) y la corrección (YIN) pueden discrepar unos cents; además la mediana del
    análisis incluye el ataque, que no se corrige. Con la f0 de la corrección, sobre el tramo que
    realmente se mueve, la nota cae en el objetivo."""
    refined = []
    for edit in edits:
        if edit.target_midi is None:
            refined.append(edit)
            continue
        duration = edit.end_time - edit.start_time
        lo = int(round((edit.start_time + min(0.04, duration / 4)) * CURVE_RATE))
        hi = int(round((edit.end_time - min(0.02, duration / 8)) * CURVE_RATE))
        values = f0_midi[max(0, lo) : max(0, min(len(f0_midi), hi))]
        values = values[np.isfinite(values)]
        if len(values) >= 15:
            measured = edit.target_midi - float(np.median(values))
            if abs(measured - edit.n_steps) < 0.5:  # sin errores de octava ni de detección
                edit = PitchEdit(edit.start_time, edit.end_time, measured, edit.target_midi)
        refined.append(edit)
    return refined


def _note_cores(edits: list[PitchEdit], length: int) -> list[tuple[PitchEdit, int, int]]:
    cores = []
    for edit in edits:
        duration = edit.end_time - edit.start_time
        lo = int(round((edit.start_time + min(0.06, duration / 4)) * CURVE_RATE))
        hi = min(length, int(round((edit.end_time - min(0.03, duration / 6)) * CURVE_RATE)))
        if hi - lo >= 30:
            cores.append((edit, lo, hi))
    return cores


def _residuals(cores, f0_before: np.ndarray, f0_after: np.ndarray, curve: np.ndarray) -> list[tuple[PitchEdit, int, int, float, float | None]]:
    """Por nota: error de la síntesis (lo pedido − lo obtenido) y distancia al objetivo, en semitonos."""
    rows = []
    for edit, lo, hi in cores:
        before, after, shift = f0_before[lo:hi], f0_after[lo:hi], curve[lo:hi]
        ok = np.isfinite(before) & np.isfinite(after) & (np.abs(shift) > 1e-4)
        if ok.sum() < 20:
            continue
        wanted = float(np.median(before[ok] + shift[ok]))
        obtained = float(np.median(after[ok]))
        to_target = obtained - edit.target_midi if edit.target_midi is not None else None
        rows.append((edit, lo, hi, wanted - obtained, to_target))
    return rows


def _report(rows, passes: int) -> dict:
    if not rows:
        return {"notes_measured": 0, "passes": passes}
    precision = np.abs([row[3] for row in rows]) * 100
    target = [abs(row[4]) * 100 for row in rows if row[4] is not None]
    report = {
        "notes_measured": len(rows),
        "passes": passes,
        "mean_abs_error_cents": round(float(np.mean(precision)), 2),
        "max_abs_error_cents": round(float(np.max(precision)), 2),
    }
    if target:
        report["mean_abs_to_target_cents"] = round(float(np.mean(target)), 2)
    return report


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
    report: dict | None = None,
    verify: bool = True,
) -> np.ndarray:
    """Aplica las ediciones de tono y devuelve una señal de la misma longitud (float32).

    ``engine`` elige cómo se mueve la altura (``psola``, ``praat`` o ``world``, ver
    app.dsp.engines); la curva, las máscaras y los fundidos son los mismos para todos.

    ``retune_speed_ms=None`` ("natural") corrige la deriva lenta de cada nota (NATURAL_DRIFT_MS)
    y conserva el vibrato. Con ``verify`` se vuelve a medir la altura del resultado y, si alguna
    nota quedó a más de RESIDUAL_TOLERANCE_SEMITONES de lo pedido, se re-sintetiza una vez
    compensando ese resto. ``report`` (dict) recibe el error final por nota, en cents.
    """
    from app.dsp.engines import region_function

    synthesize = region_function(engine)
    # float32 de punta a punta: un audio de 3 min ocupa 32 MB por copia en lugar de 63 MB.
    signal = np.ascontiguousarray(signal, dtype=np.float32)
    if not edits or strength <= 0:
        if report is not None:
            report.update(_report([], 0))
        return signal.copy()
    duration = len(signal) / sample_rate
    f0_at = _f0_per_sample_function(signal, sample_rate)
    f0_midi = f0_at.midi_curve(duration)
    edits = _refine_edits(edits, f0_midi)
    has_targets = all(edit.target_midi is not None for edit in edits)
    curve = semitone_curve(
        edits,
        duration,
        strength,
        transition_ms,
        attack_ms=attack_ms,
        min_note_ms=min_note_ms,
        retune_speed_ms=retune_speed_ms if retune_speed_ms is not None else (NATURAL_DRIFT_MS if has_targets else None),
        humanize=humanize,
        f0_midi=f0_midi,
    )
    result = _render(signal, sample_rate, curve, f0_at, synthesize)
    passes = 1
    rows = []
    if verify:
        cores = _note_cores(edits, len(curve))
        rows = _residuals(cores, f0_midi, _f0_per_sample_function(result, sample_rate).midi_curve(duration), curve)
        pending = [row for row in rows if RESIDUAL_TOLERANCE_SEMITONES < abs(row[3]) < 0.5]
        if pending:
            # Segunda pasada desde el original (no sobre el resultado): la curva lleva el resto.
            extra = np.zeros_like(curve)
            for _, lo, hi, error, _ in pending:
                span = np.abs(curve[lo:hi]) > 1e-4
                extra[lo:hi][span] = error
            width = int(round(transition_ms * CURVE_RATE / 1000))
            if width >= 3:
                kernel = np.hanning(width + 2)[1:-1]
                extra = np.convolve(extra, kernel / kernel.sum(), mode="same")
            curve = curve + extra * (np.abs(curve) > 1e-4)
            touched = [(lo, hi) for _, lo, hi, _, _ in pending]
            result = _render(signal, sample_rate, curve, f0_at, synthesize, previous=result, only=touched)
            passes = 2
            if report is not None:
                rows = _residuals(cores, f0_midi, _f0_per_sample_function(result, sample_rate).midi_curve(duration), curve)
    if report is not None:
        report.update(_report(rows, passes))
    return result


def _render(signal: np.ndarray, sample_rate: int, curve: np.ndarray, f0_at, synthesize, *, previous=None, only=None) -> np.ndarray:
    """Re-sintetiza las zonas con corrección. Con ``previous`` y ``only`` (tramos en ms de la
    curva) solo se rehacen las zonas que tocan esos tramos; el resto se toma de ``previous``."""
    result = signal.copy() if previous is None else previous.copy()
    fade = int(MARGIN_SECONDS * sample_rate)
    for start, end in _regions(curve, sample_rate, len(signal)):
        if only is not None and not any(start < hi * sample_rate / CURVE_RATE and lo * sample_rate / CURVE_RATE < end for lo, hi in only):
            continue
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
