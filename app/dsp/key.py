"""Detección de tonalidad y notas objetivo dentro de la escala.

Algoritmo de Krumhansl–Schmuckler: se construye un histograma de las 12 clases de altura
(Do, Do#, …, Si) sumando la **duración** de cada nota cantada y se correlaciona (Pearson) con
los perfiles de tonalidad de Krumhansl y Kessler (1982) rotados a las 12 tónicas, en modo
mayor y menor. La tonalidad con mayor correlación es la detectada; la confianza es esa
correlación (−1 a 1) y el margen frente a la segunda candidata indica lo clara que es.

Con la tonalidad, cada nota puede corregirse hacia la nota **de la escala** más cercana en lugar
del semitono cromático más cercano (p. ej., en Do mayor un Do# desafinado va a Do o Re).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import numpy as np

NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
SOLFEGE = ("Do", "Do#", "Re", "Re#", "Mi", "Fa", "Fa#", "Sol", "Sol#", "La", "La#", "Si")
MAJOR_PROFILE = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR_PROFILE = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
SCALE_STEPS = {"major": (0, 2, 4, 5, 7, 9, 11), "minor": (0, 2, 3, 5, 7, 8, 10)}  # menor natural
MIN_NOTES = 3
MIN_TOTAL_SECONDS = 1.0


@dataclass(frozen=True)
class Key:
    tonic: int  # 0 = C … 11 = B
    mode: str  # "major" | "minor"
    correlation: float

    @property
    def tonic_name(self) -> str:
        return NOTE_NAMES[self.tonic]

    @property
    def label(self) -> str:
        return f"{SOLFEGE[self.tonic]} {'mayor' if self.mode == 'major' else 'menor'}"

    @property
    def pitch_classes(self) -> tuple[int, ...]:
        return tuple((self.tonic + step) % 12 for step in SCALE_STEPS[self.mode])


@dataclass(frozen=True)
class KeyEstimate:
    key: Key
    alternatives: tuple[Key, ...]
    histogram: tuple[float, ...]

    @property
    def margin(self) -> float:
        return self.key.correlation - self.alternatives[0].correlation if self.alternatives else 1.0


def pitch_class_histogram(notes: Iterable) -> np.ndarray:
    histogram = np.zeros(12)
    for note in notes:
        midi = getattr(note, "detected_midi", None)
        duration = float(note.end_time) - float(note.start_time)
        if midi is None or duration <= 0:
            continue
        histogram[int(round(midi)) % 12] += duration
    return histogram


def estimate_key(notes: Iterable) -> KeyEstimate | None:
    notes = list(notes)
    histogram = pitch_class_histogram(notes)
    voiced = sum(1 for n in notes if getattr(n, "detected_midi", None) is not None)
    if voiced < MIN_NOTES or histogram.sum() < MIN_TOTAL_SECONDS or np.count_nonzero(histogram) < 2:
        return None
    candidates = []
    for mode, profile in (("major", MAJOR_PROFILE), ("minor", MINOR_PROFILE)):
        for tonic in range(12):
            correlation = float(np.corrcoef(histogram, np.roll(profile, tonic))[0, 1])
            candidates.append(Key(tonic=tonic, mode=mode, correlation=round(correlation, 4)))
    candidates.sort(key=lambda key: key.correlation, reverse=True)
    total = histogram.sum()
    return KeyEstimate(key=candidates[0], alternatives=tuple(candidates[1:4]), histogram=tuple(round(v / total, 4) for v in histogram))


def parse_tonic(name: str) -> int:
    """Acepta C, C#, Db, Do, Do#, Reb… (mayúsculas o minúsculas)."""
    cleaned = name.strip().replace("♯", "#").replace("♭", "b")
    lookup = {n.lower(): i for i, n in enumerate(NOTE_NAMES)} | {n.lower(): i for i, n in enumerate(SOLFEGE)}
    lookup |= {"db": 1, "eb": 3, "gb": 6, "ab": 8, "bb": 10, "reb": 1, "mib": 3, "solb": 6, "lab": 8, "sib": 10}
    lookup |= {"e#": 5, "fb": 4, "b#": 0, "cb": 11, "mi#": 5, "fab": 4, "si#": 0, "dob": 11}
    try:
        return lookup[cleaned.lower()]
    except KeyError as exc:
        raise ValueError(f"Tónica desconocida: {name}") from exc


def nearest_in_scale(midi: float, key: Key | None) -> int:
    """Nota MIDI entera más cercana a ``midi`` que pertenece a la escala (cromática si key es None)."""
    if key is None:
        return int(round(midi))
    allowed = set(key.pitch_classes)
    base = int(np.floor(midi))
    candidates = [m for m in range(base - 2, base + 4) if m % 12 in allowed]
    return min(candidates, key=lambda m: (abs(m - midi), m))


def note_name(midi: int) -> str:
    return f"{NOTE_NAMES[midi % 12]}{midi // 12 - 1}"
