"""El vibrato no debe partir las notas ni sesgar su desviación en cents."""

import wave

import numpy as np
import pytest
from scipy import signal as sps

from app.dsp import yin

SR = 44100


def voice(notes, vib_cents, vib_hz=5.5):
    """Voz sintética: pulso glotal (diente de sierra) con vibrato y formantes de /a/."""
    out, phase0 = [], 0.0
    for midi, dur in notes:
        t = np.arange(int(dur * SR)) / SR
        f = 440 * 2 ** ((midi - 69) / 12) * 2 ** (vib_cents * np.sin(2 * np.pi * vib_hz * t) / 1200)
        phase = phase0 + np.cumsum(2 * np.pi * f / SR)
        phase0 = phase[-1]
        env = np.minimum(1, np.minimum(t / 0.03, (dur - t) / 0.03))
        out.append((2 * ((phase / (2 * np.pi)) % 1) - 1) * env)
    x = np.concatenate(out)
    for fc, bw in [(730, 90), (1090, 110), (2440, 170)]:
        r, th = np.exp(-np.pi * bw / SR), 2 * np.pi * fc / SR
        x = sps.lfilter([1 - r], [1, -2 * r * np.cos(th), r * r], x)
    return 0.5 * x / np.max(np.abs(x))

NOTES = [(60.30, 1.5), (62.25, 1.5), (64.35, 1.5), (65.20, 1.5), (67.30, 1.5), (69.28, 1.5)]


@pytest.mark.parametrize("vibrato_cents", [0, 25, 40])
def test_each_sung_note_is_one_segment_with_its_real_deviation(tmp_path, vibrato_cents):
    path = tmp_path / "vibrato.wav"
    signal = voice(NOTES, vib_cents=vibrato_cents)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes((np.clip(signal, -1, 1) * 32767).astype("<i2").tobytes())

    result = yin.analyze_pitch_yin(path)

    assert [note.note_name for note in result.notes] == ["C4", "D4", "E4", "F4", "G4", "A4"]
    for note, (midi, _) in zip(result.notes, NOTES, strict=True):
        assert note.deviation_cents == pytest.approx((midi - round(midi)) * 100, abs=6)
