from types import SimpleNamespace

import pytest

from app.services.scoring import note_score, score_label, score_notes


def note(start, end, cents):
    return SimpleNamespace(start_time=start, end_time=end, deviation_cents=cents)


@pytest.mark.parametrize(
    ("cents", "expected"),
    [(0, 100), (10, 100), (-10, 100), (20, 75), (30, 50), (-40, 25), (50, 0), (80, 0)],
)
def test_note_score_curve(cents, expected):
    assert note_score(cents) == pytest.approx(expected)


def test_score_is_weighted_by_duration():
    result = score_notes([note(0, 3, 0), note(3, 4, 50)])  # 3 s perfectos + 1 s a un cuarto de tono
    assert result.score == pytest.approx(75.0)
    assert result.mean_abs_cents == pytest.approx(12.5)
    assert result.in_tune_ratio == pytest.approx(0.75)
    assert result.scored_notes == 2


def test_notes_without_pitch_or_duration_are_ignored():
    assert score_notes([note(0, 1, None), note(2, 2, 5)]) is None
    assert score_notes([]) is None


@pytest.mark.parametrize(
    ("score", "label"),
    [(95, "Excelente"), (80, "Muy bien"), (65, "Bien"), (45, "Regular"), (10, "Por mejorar"), (None, None)],
)
def test_labels(score, label):
    assert score_label(score) == label
