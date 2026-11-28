"""Calidad de la corrección PSOLA con una voz sintética (pulso glotal + formantes de /a/)."""

import numpy as np
import pytest
from scipy import signal as sps

from app.dsp import psola, yin

SR = 44100


def voice(notes, vib_cents=25.0, vib_hz=5.5):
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
