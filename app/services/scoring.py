"""Puntuación de afinación de un análisis (0–100).

Cada nota recibe una puntuación según su desviación respecto al semitono más cercano:

* hasta ``PERFECT_CENTS`` (10 cents, imperceptible para la mayoría) → 100
* a partir de ahí baja linealmente hasta 0 en ``ZERO_CENTS`` (50 cents, un cuarto de tono)

La puntuación del audio es el promedio de las notas **ponderado por su duración** (una nota
larga desafinada pesa más que un adorno breve). También se calculan la desviación media
absoluta en cents y el porcentaje de tiempo afinado (|desviación| ≤ ``IN_TUNE_CENTS``).

La migración 0006 aplica la misma fórmula en SQL para puntuar los análisis ya existentes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

PERFECT_CENTS = 10.0
ZERO_CENTS = 50.0
IN_TUNE_CENTS = 20.0


@dataclass(frozen=True)
class TuningScore:
    score: float
    mean_abs_cents: float
    in_tune_ratio: float
    scored_notes: int


def note_score(deviation_cents: float) -> float:
    excess = max(0.0, abs(deviation_cents) - PERFECT_CENTS)
    return 100.0 * max(0.0, min(1.0, 1.0 - excess / (ZERO_CENTS - PERFECT_CENTS)))


def score_notes(notes: Iterable) -> TuningScore | None:
    """``notes``: objetos con start_time, end_time y deviation_cents. None si no hay notas puntuables."""
    total = weighted_score = weighted_cents = in_tune = 0.0
    count = 0
    for note in notes:
        deviation = getattr(note, "deviation_cents", None)
        duration = float(note.end_time) - float(note.start_time)
        if deviation is None or duration <= 0:
            continue
        count += 1
        total += duration
        weighted_score += duration * note_score(deviation)
        weighted_cents += duration * abs(deviation)
        if abs(deviation) <= IN_TUNE_CENTS:
            in_tune += duration
    if count == 0 or total <= 0:
        return None
    return TuningScore(
        score=round(weighted_score / total, 1),
        mean_abs_cents=round(weighted_cents / total, 1),
        in_tune_ratio=round(in_tune / total, 3),
        scored_notes=count,
    )


def score_label(score: float | None) -> str | None:
    if score is None:
        return None
    if score >= 90:
        return "Excelente"
    if score >= 75:
        return "Muy bien"
    if score >= 60:
        return "Bien"
    if score >= 40:
        return "Regular"
    return "Por mejorar"
