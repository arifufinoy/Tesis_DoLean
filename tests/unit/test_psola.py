"""Calidad de la corrección PSOLA con una voz sintética (pulso glotal + formantes de /a/)."""

import numpy as np
import pytest
from scipy import signal as sps

from app.dsp import psola, yin

SR = 44100


def voice(notes, vib_cents=25.0, vib_hz=5.5, breath=0.0):
    out, phase0 = [], 0.0
    for midi, dur in notes:
        n = int(dur * SR)
        t = np.arange(n) / SR
        f = 440 * 2 ** ((midi - 69) / 12) * 2 ** (vib_cents * np.sin(2 * np.pi * vib_hz * t) / 1200)
        phase = phase0 + np.cumsum(2 * np.pi * f / SR)
        phase0 = phase[-1]
        saw = 2 * ((phase / (2 * np.pi)) % 1) - 1
        env = np.minimum(1, np.minimum(t / 0.02, (dur - t) / 0.02))
        out.append(saw * env)
    x = np.concatenate(out)
    if breath:  # soplo: ruido de banda alta que pasa por el mismo tracto vocal
        noise = sps.lfilter(*sps.butter(2, [2500, 9000], "band", fs=SR), np.random.default_rng(3).standard_normal(len(x)))
        x = x + breath * np.std(x) * noise / np.std(noise)
    for fc, bw in [(730, 90), (1090, 110), (2440, 170)]:
        r, th = np.exp(-np.pi * bw / SR), 2 * np.pi * fc / SR
        x = sps.lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], x)
    return (0.5 * x / np.max(np.abs(x))).astype(np.float32)


def cents(sig, a, b):
    seg = yin._resample(sig[int(a * SR) : int(b * SR)], SR, 11025)
    f0, _, _ = yin.yin_pitch(seg, 11025, fmin=60, fmax=1100)
    f0 = f0[np.isfinite(f0)]
    return 1200 * np.log2(f0 / 440) + 6900


def formant_peak(sig):
    f, power = sps.welch(sig, SR, nperseg=4096)
    ceps = np.fft.irfft(np.log(power + 1e-12))
    ceps[40:-40] = 0
    envelope = np.fft.rfft(ceps).real[: len(f)]
    band = (f > 400) & (f < 1500)
    return f[band][np.argmax(envelope[band])]


@pytest.mark.parametrize("steps", [-3.0, -0.3, 0.7, 2.0, 5.0])
def test_shift_is_accurate_and_keeps_formants(steps):
    x = voice([(57, 1.0), (59, 1.0), (61, 1.0)])
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.0, steps)])
    measured = np.median(cents(y, 1.15, 1.85)) - np.median(cents(x, 1.15, 1.85))
    assert measured == pytest.approx(steps * 100, abs=6)
    # El timbre se conserva: el pico de la envolvente (F1/F2) casi no se mueve.
    assert formant_peak(y[int(1.2 * SR) : int(1.8 * SR)]) == pytest.approx(formant_peak(x[int(1.2 * SR) : int(1.8 * SR)]), rel=0.05)


def test_vibrato_and_untouched_audio_are_preserved():
    x = voice([(60, 1.0), (62.3, 1.0), (64, 1.0)], vib_cents=30)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.0, -0.3)])
    assert len(y) == len(x)
    assert np.array_equal(x[: int(0.9 * SR)], y[: int(0.9 * SR)])
    assert np.array_equal(x[int(2.1 * SR) :], y[int(2.1 * SR) :])
    assert np.std(cents(y, 1.15, 1.85)) == pytest.approx(np.std(cents(x, 1.15, 1.85)), rel=0.25)


def test_no_clicks_at_note_boundaries():
    x = voice([(60, 1.0), (62.3, 1.0), (64, 1.0)])
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.0, -0.3)])
    for boundary in (1.0, 2.0):
        window = slice(int((boundary - 0.06) * SR), int((boundary + 0.06) * SR))
        assert np.abs(np.diff(y, 2))[window].max() <= 1.5 * np.abs(np.diff(x, 2))[window].max()


def test_strength_scales_the_correction():
    x = voice([(57, 1.0), (59, 1.0), (61, 1.0)])
    half = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.0, 2.0)], strength=0.5)
    measured = np.median(cents(half, 1.15, 1.85)) - np.median(cents(x, 1.15, 1.85))
    assert measured == pytest.approx(100, abs=6)
    assert np.array_equal(psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.0, 2.0)], strength=0.0), x)


def test_adjacent_notes_glide_without_returning_to_original_pitch():
    curve = psola.semitone_curve([psola.PitchEdit(0.0, 1.0, 1.0), psola.PitchEdit(1.0, 2.0, 2.0)], 3.0, 1.0, 80)
    around = curve[960:1040]
    assert around.min() >= 0.99 and around.max() <= 2.01
    assert np.all(np.diff(around) >= -1e-9)  # sube de 1 a 2 semitonos de forma monótona


def test_correct_segments_writes_corrected_wav(tmp_path):
    import soundfile

    from app.services.correction import correct_segments

    x = voice([(57, 1.0), (59.4, 1.0), (61, 1.0)])
    source, output = tmp_path / "in.wav", tmp_path / "out.wav"
    soundfile.write(str(source), x, SR, subtype="PCM_16")
    edits = [{"start_time": 1.0, "end_time": 2.0, "n_steps": -0.4}]
    correct_segments(source, output, edits, strength=1.0, transition_ms=60, algorithm="psola")
    y, sample_rate = soundfile.read(str(output), dtype="float32")
    assert sample_rate == SR and len(y) == len(x)
    measured = np.median(cents(y, 1.15, 1.85))
    assert measured == pytest.approx(5900, abs=8)


# --- Naturalidad con voz real: trabas, cortes de palabras y ganancia -----------------------------


def frame_cents(sig, a, b, hop=64):
    seg = yin._resample(sig[int(a * SR) : int(b * SR)], SR, 11025)
    f0, voiced, _ = yin.yin_pitch(seg, 11025, fmin=60, fmax=1100, hop_length=hop)
    return np.where(voiced, 1200 * np.log2(np.where(voiced, f0, 1.0) / 440) + 6900, np.nan)


def test_resynthesis_is_transparent_frame_by_frame():
    # Con un desplazamiento casi nulo, la altura de cada trama debe quedar igual: sin jitter de marcas.
    x = voice([(55, 1.0), (57.2, 1.2), (59, 1.0)], vib_cents=35)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.2, 0.002)])
    error = np.abs(frame_cents(y, 1.1, 2.1) - frame_cents(x, 1.1, 2.1))
    error = error[np.isfinite(error)]
    assert np.percentile(error, 90) < 5
    assert np.mean(error > 25) < 0.01


def test_consonants_between_notes_are_kept_original():
    x = voice([(57, 0.8), (59, 0.8)])
    rng = np.random.default_rng(1)
    burst = slice(int(0.78 * SR), int(0.86 * SR))  # "s" entre dos notas corregidas
    x = x.copy()
    x[burst] = (0.15 * rng.standard_normal(burst.stop - burst.start)).astype(np.float32)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(0.0, 0.78, 0.5), psola.PitchEdit(0.86, 1.6, -0.5)])
    core = slice(burst.start + int(0.012 * SR), burst.stop - int(0.012 * SR))
    assert np.max(np.abs(y[core] - x[core])) < 1e-3


def test_large_downward_shift_has_no_gain_spikes():
    x = voice([(64, 1.5)], vib_cents=20)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(0.0, 1.5, -5.0)], attack_ms=0)
    n = int(0.01 * SR)
    frames = slice(int(0.1 * SR), int(1.4 * SR))
    rx = np.sqrt(np.mean(x[frames][: (len(x[frames]) // n) * n].reshape(-1, n) ** 2, axis=1))
    ry = np.sqrt(np.mean(y[frames][: (len(y[frames]) // n) * n].reshape(-1, n) ** 2, axis=1))
    assert np.max(ry / rx) < 1.6 and np.min(ry / rx) > 0.5


def test_f0_track_cleaning_fills_gaps_drops_islands_and_fixes_octaves():
    hop = 64 / 11025
    f0 = np.full(200, 220.0)
    voiced = np.ones(200, bool)
    voiced[50:53] = False  # hueco de ~17 ms dentro de una nota: no es consonante
    voiced[100:140] = False  # consonante real (~230 ms)
    voiced[120:122] = True  # isla de 2 tramas en medio de la consonante
    f0[80] = 440.0  # salto de octava aislado
    track = psola.clean_f0_track(f0, voiced, hop)
    assert np.all(track[50:53] > 0)
    assert np.all(track[100:140] == 0)
    assert track[80] == pytest.approx(220.0, rel=0.01)


def test_attack_and_short_notes_are_left_untouched():
    edits = [psola.PitchEdit(0.0, 0.5, 0.4), psola.PitchEdit(1.0, 1.06, 0.4)]
    curve = psola.semitone_curve(edits, 2.0, 1.0, 0, attack_ms=40, min_note_ms=100)
    assert np.all(curve[:40] == 0) and np.all(curve[40:500] == 0.4)
    assert np.all(curve[1000:1060] == 0)
    # Dos notas pegadas y corregidas: sin ataque en la segunda (glide continuo).
    glued = psola.semitone_curve([psola.PitchEdit(0.0, 0.5, 0.4), psola.PitchEdit(0.5, 1.0, 0.3)], 1.5, 1.0, 0, attack_ms=40)
    assert np.all(glued[500:1000] == 0.3)


def test_soft_limiter_only_touches_peaks():
    x = np.array([0.1, -0.5, 0.97, -1.3, 2.0])
    y = psola._soft_limit(x)
    assert np.array_equal(y[:2], x[:2])
    assert np.all(np.abs(y) < 1.0) and y[2] < 0.97 and y[3] < 0 and y[4] > y[2]


# --- Corrección musical: unir notas, velocidad de corrección y humanizar ---------------------------


def test_contiguous_notes_with_same_target_are_merged():
    edits = [psola.PitchEdit(0.0, 0.5, 0.2, 60.0), psola.PitchEdit(0.5, 1.5, 0.5, 60.0), psola.PitchEdit(1.5, 2.0, -0.3, 62.0)]
    groups = psola.merge_contiguous(edits)
    assert len(groups) == 2
    assert groups[0].end_time == 1.5 and groups[0].n_steps == pytest.approx((0.2 * 0.5 + 0.5 * 1.0) / 1.5)
    curve = psola.semitone_curve(edits, 2.5, 1.0, 0)
    assert np.all(curve[0:1500] == curve[0])  # un solo desplazamiento en la nota sostenida
    # Sin objetivo conocido (contrato anterior) no se une nada y la curva es la de siempre.
    legacy = [psola.PitchEdit(0.0, 0.5, 0.2), psola.PitchEdit(0.5, 1.5, 0.5)]
    assert len(psola.merge_contiguous(legacy)) == 2


def test_humanize_corrects_small_deviations_less():
    assert psola.humanize_weight(10.0, 0.0) == 1.0
    small, large = psola.humanize_weight(10.0, 1.0), psola.humanize_weight(60.0, 1.0)
    assert small < 0.15 and large > 0.85
    assert psola.humanize_weight(10.0, 0.5) > small


def test_retune_speed_follows_drift_and_fast_retune_flattens_vibrato():
    times = np.arange(2001) / 1000
    vibrato = 0.25 * np.sin(2 * np.pi * 5.5 * times)
    drift = np.linspace(0.0, -0.4, 2001)  # la nota se va calando
    f0_midi = 60.0 + vibrato + drift - 0.2
    edits = [psola.PitchEdit(0.0, 2.0, 0.2 + 0.2, 60.0)]  # desplazamiento medio (la deriva promedia -0.2)
    constant = psola.semitone_curve(edits, 2.0, 1.0, 0)
    slow = psola.semitone_curve(edits, 2.0, 1.0, 0, retune_speed_ms=200, f0_midi=f0_midi)
    fast = psola.semitone_curve(edits, 2.0, 1.0, 0, retune_speed_ms=5, f0_midi=f0_midi)
    core = slice(200, 1800)
    corrected = lambda curve: (f0_midi + curve[: len(f0_midi)])[core]
    # Lenta: corrige la deriva (la nota ya no se cala) pero conserva el vibrato.
    first, last = corrected(slow)[:300].mean(), corrected(slow)[-300:].mean()
    assert abs(last - first) < 0.1 < abs(corrected(constant)[-300:].mean() - corrected(constant)[:300].mean())
    assert np.std(corrected(slow) - corrected(slow).mean()) > 0.12
    # Rápida: aplana la nota sobre el objetivo (efecto Auto-Tune).
    assert np.std(corrected(fast)) < 0.06
    assert np.mean(np.abs(corrected(fast) - 60.0)) < 0.05


# --- Cambios grandes de nota sin sonido "robótico" -------------------------------------------------


def noise_between_harmonics_db(sig, f0):
    f, power = sps.welch(sig[int(0.5 * SR) : int(1.5 * SR)].astype(np.float64), SR, nperseg=8192)
    offset = np.abs(f - np.round(f / f0) * f0)
    band = (offset > 0.35 * f0) & (f > 2500) & (f < 8000)
    return 10 * np.log10(power[band].mean())


@pytest.mark.parametrize("steps", [3.0, -4.0])
def test_large_shift_keeps_breath_and_adds_no_buzz(steps):
    # La-Do (+3) o bajar 4 semitonos: el soplo no se vuelve periódico ni aparece zumbido entre
    # armónicos (antes: +13 dB al bajar 4 semitonos).
    x = voice([(69, 2.0)], vib_cents=0, breath=0.15)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(0.0, 2.0, steps, 69 + steps)], attack_ms=0)
    change = noise_between_harmonics_db(y, 440 * 2 ** (steps / 12)) - noise_between_harmonics_db(x, 440)
    assert -2.0 < change < 6.0


def test_large_shift_starts_on_the_new_note_after_a_consonant():
    # Nota precedida de un silencio/consonante: la vocal empieza ya en la nota nueva (sin "subir").
    x = voice([(57, 0.8), (57, 0.8)])
    x = x.copy()
    x[int(0.78 * SR) : int(0.86 * SR)] = 0.0
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(0.86, 1.6, 3.0, 60.0)])
    onset = frame_cents(y, 0.88, 0.96)
    onset = onset[np.isfinite(onset)]
    assert len(onset) > 3 and np.median(onset) == pytest.approx(6000, abs=20)


def test_report_measures_the_final_error_and_second_pass_stays_accurate():
    x = voice([(57, 1.0), (59.3, 1.2), (61, 1.0)], vib_cents=30)
    report = {}
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.2, 2.7, 62.0)], report=report)
    assert report["notes_measured"] == 1 and report["passes"] in (1, 2)
    assert report["mean_abs_error_cents"] < 4
    assert np.median(frame_cents(y, 1.2, 2.0)[np.isfinite(frame_cents(y, 1.2, 2.0))]) == pytest.approx(6200, abs=6)


def test_sub_sample_marks_do_not_add_jitter_on_large_shifts():
    x = voice([(69, 1.6)], vib_cents=0)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(0.0, 1.6, 3.0, 72.0)], attack_ms=0)
    track = frame_cents(y, 0.3, 1.3, hop=32)
    track = track[np.isfinite(track)]
    assert np.std(np.diff(track)) < 3.0  # temblor trama a trama, en cents
