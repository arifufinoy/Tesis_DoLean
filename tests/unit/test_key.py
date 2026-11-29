from types import SimpleNamespace

import pytest

from app.dsp import key as keys


def melody(midis, duration=0.5):
    return [SimpleNamespace(detected_midi=m, start_time=i * duration, end_time=(i + 1) * duration) for i, m in enumerate(midis)]


C_MAJOR = [60, 62, 64, 65, 67, 69, 71, 72, 67, 64, 60, 60]
A_MINOR = [69, 71, 72, 74, 76, 77, 79, 81, 76, 72, 69, 69, 64, 69]


def test_detects_c_major_scale():
    estimate = keys.estimate_key(melody(C_MAJOR))
    assert (estimate.key.tonic_name, estimate.key.mode) == ("C", "major")
    assert estimate.key.label == "Do mayor"
    assert estimate.key.correlation > 0.7


def test_detects_a_minor_scale():
    estimate = keys.estimate_key(melody(A_MINOR))
    assert (estimate.key.tonic_name, estimate.key.mode) == ("A", "minor")


@pytest.mark.parametrize("shift", range(12))
def test_detection_is_transposition_invariant(shift):
    estimate = keys.estimate_key(melody([m + shift for m in C_MAJOR]))
    assert estimate.key.tonic == shift % 12 and estimate.key.mode == "major"


def test_slightly_detuned_notes_still_give_the_key():
    detuned = [m + d for m, d in zip(C_MAJOR, [0.3, -0.25, 0.2, -0.3, 0.1, 0.35, -0.2, 0.15, 0.3, -0.1, 0.2, 0.0])]
    assert keys.estimate_key(melody(detuned)).key.label == "Do mayor"


def test_too_few_notes_returns_none():
    assert keys.estimate_key(melody([60, 62])) is None
    assert keys.estimate_key([]) is None


def test_nearest_in_scale():
    c_major = keys.Key(0, "major", 1.0)
    assert keys.nearest_in_scale(60.8, c_major) == 60  # Do muy alto → Do (Do# no está en Do mayor)
    assert keys.nearest_in_scale(61.6, c_major) == 62  # → Re
    assert keys.nearest_in_scale(65.8, c_major) == 65  # Fa alto → Fa
    assert keys.nearest_in_scale(66.4, c_major) == 67  # Fa# más cerca de Sol → Sol
    assert keys.nearest_in_scale(61.2, None) == 61  # cromático


def test_parse_tonic_accepts_english_spanish_and_flats():
    assert keys.parse_tonic("C") == 0 and keys.parse_tonic("Do") == 0
    assert keys.parse_tonic("Bb") == 10 and keys.parse_tonic("sib") == 10 and keys.parse_tonic("La#") == 10
    with pytest.raises(ValueError):
        keys.parse_tonic("H")


def test_note_name():
    assert keys.note_name(60) == "C4" and keys.note_name(69) == "A4"
