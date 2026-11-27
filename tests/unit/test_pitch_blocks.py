"""Análisis pYIN por bloques: alineación exacta de frames y equivalencia con una sola pasada."""

from pathlib import Path

import numpy as np
import pytest

from app.dsp.pitch import _pyin_by_blocks, analyze_pitch


class _FakeLibrosa:
    """pYIN simulado: el f0 de cada frame es la muestra central que ve (señal = índice)."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def pyin(self, chunk, *, fmin, fmax, sr, frame_length, hop_length, fill_na):
        frames = 1 + len(chunk) // hop_length
        self.calls.append(len(chunk))
        centers = np.minimum(np.arange(frames) * hop_length, len(chunk) - 1)
        f0 = chunk[centers].astype(float)
        return f0, np.ones(frames, dtype=bool), np.full(frames, 0.9)


@pytest.mark.parametrize("seconds", [0.5, 3.0, 3.01, 23.7, 180.0])
def test_blocks_keep_global_frame_alignment(seconds: float) -> None:
    sample_rate, hop, frame = 44_100, 256, 2048
    signal = np.arange(int(seconds * sample_rate), dtype=np.float64)
    fake = _FakeLibrosa()
    f0, flag, prob = _pyin_by_blocks(
        fake, signal, sample_rate, fmin=65.0, fmax=2093.0, frame_length=frame,
        hop_length=hop, block_seconds=3.0, margin_seconds=0.5,
    )
    total = 1 + len(signal) // hop
    expected = np.minimum(np.arange(total) * hop, len(signal) - 1).astype(float)
    assert len(f0) == len(flag) == len(prob) == total
    np.testing.assert_array_equal(f0, expected)
    # Ningún bloque supera 3 s + 2 márgenes de 0,5 s: memoria acotada.
    assert max(fake.calls) <= int(4 * sample_rate) + hop


def test_blocks_match_single_pass_on_real_audio(tmp_path: Path) -> None:
    librosa = pytest.importorskip("librosa")
    soundfile = pytest.importorskip("soundfile")
    sample_rate = 22_050
    notes = [(440.0, 2.0), (523.25, 2.0), (659.26, 2.0)]
    signal = np.concatenate([
        0.4 * np.sin(2 * np.pi * f * np.arange(int(sample_rate * d)) / sample_rate) for f, d in notes
    ]).astype(np.float32)
    path = tmp_path / "melody.wav"
    soundfile.write(path, signal, sample_rate)
    kwargs = dict(min_confidence=0.5, min_segment_seconds=0.2,
                  fmin_hz=librosa.note_to_hz("C3"), fmax_hz=librosa.note_to_hz("C6"))

    single = analyze_pitch(path, block_seconds=60.0, **kwargs)
    blocks = analyze_pitch(path, block_seconds=2.5, margin_seconds=1.0, **kwargs)

    assert [n.note_name for n in blocks.notes] == [n.note_name for n in single.notes] == ["A4", "C5", "E5"]
    for a, b in zip(single.notes, blocks.notes):
        assert b.frequency_hz == pytest.approx(a.frequency_hz, abs=0.5)
        assert b.start_time == pytest.approx(a.start_time, abs=0.05)


def _naive_rms(signal, frame_length, hop_length):
    """Definición literal de librosa.feature.rms(center=True, pad_mode='constant')."""
    padded = np.pad(signal.astype(np.float64), frame_length // 2, mode="constant")
    count = 1 + (len(padded) - frame_length) // hop_length
    frames = np.stack([padded[i * hop_length : i * hop_length + frame_length] for i in range(count)])
    return np.sqrt(np.mean(frames**2, axis=1))


@pytest.mark.parametrize("length", [100, 2048, 44_100, 123_457])
def test_frame_rms_matches_librosa_definition(length: int) -> None:
    from app.dsp.pitch import _frame_rms

    rng = np.random.default_rng(length)
    signal = (rng.standard_normal(length) * 0.3).astype(np.float32)
    np.testing.assert_allclose(_frame_rms(signal, 2048, 256), _naive_rms(signal, 2048, 256), rtol=1e-6, atol=1e-9)


def test_nonsilent_intervals_find_tones_between_silences() -> None:
    from app.dsp.pitch import _nonsilent_intervals

    sr = 44_100
    tone = 0.5 * np.sin(2 * np.pi * 440 * np.arange(sr) / sr)
    signal = np.concatenate([np.zeros(sr), tone, np.zeros(sr), tone, np.zeros(sr // 2)]).astype(np.float32)
    intervals = _nonsilent_intervals(signal, 2048, 256, 35.0)
    assert len(intervals) == 2
    for (start, end), expected in zip(intervals, [(sr, 2 * sr), (3 * sr, 4 * sr)]):
        assert abs(start - expected[0]) <= 2048 and abs(end - expected[1]) <= 2048


def test_nonsilent_intervals_match_librosa_split() -> None:
    librosa = pytest.importorskip("librosa")
    from app.dsp.pitch import _nonsilent_intervals

    rng = np.random.default_rng(7)
    sr = 22_050
    parts = [np.zeros(sr // 2), 0.4 * np.sin(2 * np.pi * 330 * np.arange(sr) / sr), rng.standard_normal(sr // 3) * 1e-4,
             0.2 * np.sin(2 * np.pi * 523 * np.arange(sr) / sr), np.zeros(sr // 4)]
    signal = np.concatenate(parts).astype(np.float32)
    expected = librosa.effects.split(signal, top_db=35, frame_length=2048, hop_length=256)
    np.testing.assert_array_equal(_nonsilent_intervals(signal, 2048, 256, 35.0), expected)
