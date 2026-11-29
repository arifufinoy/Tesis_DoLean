"""Notas objetivo sugeridas para cada nota de un análisis (cromático o dentro de la escala)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from app.dsp.key import Key, KeyEstimate, estimate_key, nearest_in_scale, note_name, parse_tonic


@dataclass(frozen=True)
class Suggestion:
    note: object
    target_midi: int
    target_note: str
    shift_cents: float
    in_scale: bool


def resolve_key(notes: list, scale: str, tonic: str | None, mode: str | None) -> tuple[Key | None, KeyEstimate | None]:
    """Devuelve la tonalidad a usar (None = cromático) y la estimación automática."""
    estimate = estimate_key(notes)
    if scale == "chromatic":
        return None, estimate
    if scale == "custom":
        if not tonic or mode not in ("major", "minor"):
            raise ValueError("Con scale=custom indica tonic (p. ej. 'C' o 'Do') y mode ('major' o 'minor')")
        return Key(tonic=parse_tonic(tonic), mode=mode, correlation=1.0), estimate
    return (estimate.key if estimate else None), estimate


def suggest_targets(notes: Iterable, key: Key | None) -> list[Suggestion]:
    suggestions = []
    for note in notes:
        midi = getattr(note, "detected_midi", None)
        if midi is None:
            continue
        target = nearest_in_scale(float(midi), key)
        suggestions.append(
            Suggestion(
                note=note,
                target_midi=target,
                target_note=note_name(target),
                shift_cents=round((target - float(midi)) * 100, 1),
                in_scale=key is None or (int(round(midi)) % 12) in key.pitch_classes,
            )
        )
    return suggestions
