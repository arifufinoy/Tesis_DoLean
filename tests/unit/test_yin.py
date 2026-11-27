"""YIN rápido (numpy): precisión en todo el rango vocal, silencio/ruido y rendimiento."""

import time
import wave
from pathlib import Path

import numpy as np
import pytest

from app.dsp.yin import analyze_pitch_yin

SR = 44_100


def _save(path: Path, signal: np.ndarray) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes((np.clip(signal, -1, 1) * 32767).astype("<i2").tobytes())
    return path


def _tone(midi: int, cents: float, seconds: float = 1.5) -> np.ndarray:
    frequency = 440 * 2 ** ((midi + cents / 100 - 69) / 12)
    t = np.arange(int(seconds * SR)) / SR
    y = np.sin(2 * np.pi * frequency * t) + 0.5 * np.sin(4 * np.pi * frequency * t) + 0.25 * np.sin(6 * np.pi * frequency * t)
    return 0.3 * y / np.max(np.abs(y))


@pytest.mark.parametrize(
    ("midi", "cents", "name"),
    [(36, 20, "C2"), (40, -15, "E2"), (60, 25, "C4"), (69, 0, "A4"), (84, -25, "C6"), (91, -20, "G6"), (96, -12, "C7")],
)
def test_yin_detects_note_and_cents(tmp_path: Path, midi: int, cents: float, name: str) -> None:
    result = analyze_pitch_yin(_save(tmp_path / "tone.wav", _tone(midi, cents)))
    assert len(result.notes) == 1
    note = result.notes[0]
    assert note.note_name == name
    assert note.deviation_cents == pytest.approx(cents, abs=3.0)
    assert 0.55 <= note.confidence <= 1.0


def test_yin_ignores_silence_and_noise(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    noise = np.concatenate([np.zeros(SR), rng.standard_normal(2 * SR) * 0.25])
    assert analyze_pitch_yin(_save(tmp_path / "noise.wav", noise)).notes == ()


def test_yin_melody_and_speed(tmp_path: Path) -> None:
    scale = [60, 62, 64, 65, 67, 69, 71, 72, 74, 76]
    detuning = [25, -30, 18, -22, 30, -15, 20, -28, 12, -20]
    parts = []
    for _ in range(6):  # 60 notas, 3 minutos
        for midi, cents in zip(scale, detuning):
            parts += [_tone(midi, cents, 2.6), np.zeros(int(0.4 * SR))]
    path = _save(tmp_path / "melody.wav", np.concatenate(parts))
    started = time.process_time()
    result = analyze_pitch_yin(path)
    elapsed = time.process_time() - started
    assert len(result.notes) == 60
    for note, cents in zip(result.notes, detuning * 6):
        assert note.deviation_cents == pytest.approx(cents, abs=3.0)
    assert result.duration_seconds == pytest.approx(180.0, abs=0.01)
    assert elapsed < 5.0  # holgado; en un núcleo de desarrollo tarda ~0,4 s
