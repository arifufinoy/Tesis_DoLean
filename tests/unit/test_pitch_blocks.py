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
