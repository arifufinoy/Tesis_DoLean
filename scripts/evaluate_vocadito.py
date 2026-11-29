"""Evaluación de DoLean con el dataset vocadito (40 fragmentos de canto solista anotados).

Uso (desde la raíz del proyecto, con el zip descomprimido en datasets/vocadito):

    python scripts/evaluate_vocadito.py --data datasets/vocadito --out docs/evaluacion

Mide, contra las anotaciones manuales del dataset:

1. **f0 cuadro a cuadro** (YIN de DoLean vs. f0 de referencia): Voicing Recall, Voicing False
   Alarm, Raw Pitch Accuracy (±50 cents), Raw Chroma Accuracy y error mediano en cents.
2. **Notas** (segmentación de DoLean vs. anotadores A1 y A2): precisión, exhaustividad y F1 con
   tolerancia de 50 cents en el tono y 50 ms en el inicio (criterio COnP de mir_eval), más el
   acuerdo entre los dos anotadores como techo de referencia.
3. **Desviación en cents de cada nota** (base de la puntuación): DoLean vs. la desviación medida
   sobre la f0 de referencia dentro de cada nota anotada.
4. **Puntuación de afinación** por pista: DoLean vs. la calculada con las anotaciones.
5. **Corrección PSOLA**: desviación media de las notas antes y después de corregir (cromática y
   a la escala detectada), medida con la f0 de referencia desplazada y re-analizando el audio.
6. **Tiempo de proceso** (CPU) por segundo de audio.

Solo usa numpy/scipy y los módulos de app/dsp y app/services/scoring.
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dsp import key as keys  # noqa: E402
from app.dsp.psola import PitchEdit, correct_pitch  # noqa: E402
from app.dsp.yin import ANALYSIS_SAMPLE_RATE, HOP_LENGTH, _read_wav, _resample, analyze_pitch_yin, yin_pitch  # noqa: E402
from app.services.scoring import score_notes  # noqa: E402

FMIN, FMAX = 65.4064, 2093.0
PITCH_TOLERANCE_CENTS = 50.0
ONSET_TOLERANCE_S = 0.05


@dataclass
class RefNote:
    start_time: float
    end_time: float
    pitch_hz: float
    detected_midi: float | None = None  # mediana de la f0 de referencia dentro de la nota
    deviation_cents: float | None = None


def hz_to_midi(hz):
    return 69.0 + 12.0 * np.log2(np.asarray(hz, dtype=float) / 440.0)


def deviation(midi: float) -> float:
    return (midi - round(midi)) * 100.0


def load_f0(path: Path) -> tuple[np.ndarray, np.ndarray]:
    data = np.loadtxt(path, delimiter=",")
    return data[:, 0], data[:, 1]


def load_notes(path: Path) -> list[RefNote]:
    data = np.atleast_2d(np.loadtxt(path, delimiter=","))
    return [RefNote(float(s), float(s + d), float(p)) for s, p, d in data if d > 0 and p > 0]


def attach_reference_pitch(notes: list[RefNote], times: np.ndarray, f0: np.ndarray) -> list[RefNote]:
    """Desviación real de cada nota: mediana de la f0 de referencia en su parte central."""
    for note in notes:
        span = note.end_time - note.start_time
        inside = (times >= note.start_time + 0.2 * span) & (times <= note.end_time - 0.2 * span) & (f0 > 0)
        if inside.sum() >= 3:
            note.detected_midi = float(np.median(hz_to_midi(f0[inside])))
            note.deviation_cents = deviation(note.detected_midi)
    return [n for n in notes if n.detected_midi is not None]


def frame_metrics(ref_times, ref_f0, est_f0, est_times) -> dict:
    """Métricas de melodía (mir_eval) con la estimación remuestreada a los tiempos de referencia."""
    index = np.clip(np.searchsorted(est_times, ref_times), 0, len(est_times) - 1)
    previous = np.clip(index - 1, 0, len(est_times) - 1)
    nearest = np.where(np.abs(est_times[previous] - ref_times) < np.abs(est_times[index] - ref_times), previous, index)
    est = est_f0[nearest]
    ref_voiced = ref_f0 > 0
    est_voiced = np.isfinite(est) & (est > 0)
    both = ref_voiced & est_voiced
    cents = np.full(ref_f0.shape, np.inf)
    cents[both] = 1200 * np.abs(np.log2(est[both] / ref_f0[both]))
    chroma = np.full(ref_f0.shape, np.inf)
    chroma[both] = np.abs(((cents[both] + 600) % 1200) - 600)
    n_ref = max(1, ref_voiced.sum())
    n_unvoiced = max(1, (~ref_voiced).sum())
    return {
        "voicing_recall": both.sum() / n_ref,
        "voicing_false_alarm": (est_voiced & ~ref_voiced).sum() / n_unvoiced,
        "raw_pitch_accuracy": (both & (cents <= PITCH_TOLERANCE_CENTS)).sum() / n_ref,
        "raw_chroma_accuracy": (both & (chroma <= PITCH_TOLERANCE_CENTS)).sum() / n_ref,
        "overall_accuracy": ((both & (cents <= PITCH_TOLERANCE_CENTS)).sum() + (~ref_voiced & ~est_voiced).sum()) / len(ref_f0),
        "median_cents_error": float(np.median(cents[both])) if both.any() else float("nan"),
    }


def match_notes(reference: list, estimated: list) -> list[tuple]:
    """Emparejamiento voraz por inicio (±50 ms) y tono (±50 cents), sin reutilizar notas."""
    pairs, used = [], set()
    for ref in sorted(reference, key=lambda n: n.start_time):
        ref_midi = float(hz_to_midi(ref.pitch_hz)) if isinstance(ref, RefNote) else ref.detected_midi
        best, best_gap = None, None
        for index, est in enumerate(estimated):
            if index in used or est.detected_midi is None:
                continue
            gap = abs(est.start_time - ref.start_time)
            if gap <= ONSET_TOLERANCE_S and abs(est.detected_midi - ref_midi) * 100 <= PITCH_TOLERANCE_CENTS:
                if best is None or gap < best_gap:
                    best, best_gap = index, gap
        if best is not None:
            used.add(best)
            pairs.append((ref, estimated[best]))
    return pairs


def prf(matches: int, n_ref: int, n_est: int) -> tuple[float, float, float]:
    precision = matches / n_est if n_est else 0.0
    recall = matches / n_ref if n_ref else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def overlap_pairs(reference: list[RefNote], estimated: list) -> list[tuple]:
    """Para comparar desviaciones: cada nota de referencia con la nota estimada que más se solapa
    (mismo semitono redondeado)."""
    pairs = []
    for ref in reference:
        best, best_overlap = None, 0.0
        for est in estimated:
            if est.detected_midi is None or round(est.detected_midi) != round(ref.detected_midi):
                continue
            overlap = min(ref.end_time, est.end_time) - max(ref.start_time, est.start_time)
            if overlap > best_overlap:
                best, best_overlap = est, overlap
        if best is not None and best_overlap >= 0.5 * (ref.end_time - ref.start_time):
            pairs.append((ref, best))
    return pairs


def shifted_reference(times, f0, edits: list[PitchEdit], duration: float, transition_ms: float) -> np.ndarray:
    """f0 de referencia tras aplicar la misma curva de semitonos que usa PSOLA."""
    from app.dsp.psola import CURVE_RATE, semitone_curve

    curve = semitone_curve(edits, duration, 1.0, transition_ms)
    steps = curve[np.clip((times * CURVE_RATE).astype(int), 0, len(curve) - 1)]
    return np.where(f0 > 0, f0 * 2 ** (steps / 12), 0.0)


def note_deviation_after(notes: list[RefNote], times, f0) -> list[float]:
    values = []
    for note in notes:
        span = note.end_time - note.start_time
        inside = (times >= note.start_time + 0.2 * span) & (times <= note.end_time - 0.2 * span) & (f0 > 0)
        if inside.sum() >= 3:
            values.append(abs(deviation(float(np.median(hz_to_midi(f0[inside]))))))
    return values


def edits_from(notes, key) -> list[PitchEdit]:
    edits = []
    for note in notes:
        if note.detected_midi is None:
            continue
        target = keys.nearest_in_scale(note.detected_midi, key)
        if abs(target - note.detected_midi) * 100 >= 5:
            edits.append(PitchEdit(note.start_time, note.end_time, target - note.detected_midi))
    return edits


def evaluate_track(audio: Path, f0_path: Path, notes_a1: Path, notes_a2: Path) -> dict:
    ref_times, ref_f0 = load_f0(f0_path)
    signal, sample_rate = _read_wav(audio)
    duration = len(signal) / sample_rate
    a1 = attach_reference_pitch(load_notes(notes_a1), ref_times, ref_f0)
    a2 = attach_reference_pitch(load_notes(notes_a2), ref_times, ref_f0)

    t0 = time.process_time()
    analysis_signal = _resample(signal, sample_rate, ANALYSIS_SAMPLE_RATE)
    est_f0, voiced, _ = yin_pitch(analysis_signal, ANALYSIS_SAMPLE_RATE, fmin=FMIN, fmax=FMAX)
    est_times = np.arange(len(est_f0)) * HOP_LENGTH / ANALYSIS_SAMPLE_RATE
    frames = frame_metrics(ref_times, ref_f0, np.where(voiced, est_f0, 0.0), est_times)
    t1 = time.process_time()
    result = analyze_pitch_yin(audio)
    analysis_cpu = time.process_time() - t1
    est_notes = list(result.notes)

    row = {"track": audio.stem, "duration_s": round(duration, 2), **{k: round(float(v), 4) for k, v in frames.items()}}
    row["yin_cpu_s"] = round(t1 - t0, 3)
    row["analysis_cpu_s"] = round(analysis_cpu, 3)
    for name, ref in (("a1", a1), ("a2", a2)):
        p, r, f = prf(len(match_notes(ref, est_notes)), len(ref), len(est_notes))
        row.update({f"note_p_{name}": round(p, 4), f"note_r_{name}": round(r, 4), f"note_f1_{name}": round(f, 4)})
    row["note_f1_amax"] = max(row["note_f1_a1"], row["note_f1_a2"])
    p, r, f = prf(len(match_notes(a2, a1)), len(a2), len(a1))
    row["note_f1_a1_vs_a2"] = round(f, 4)

    pairs = overlap_pairs(a1, est_notes)
    errors = [abs(est.deviation_cents - ref.deviation_cents) for ref, est in pairs]
    row["deviation_pairs"] = len(pairs)
    row["deviation_mae_cents"] = round(mean(errors), 2) if errors else None
    row["deviation_median_err_cents"] = round(median(errors), 2) if errors else None

    ref_score = score_notes(a1)
    est_score = score_notes(est_notes)
    row["score_reference"] = ref_score.score if ref_score else None
    row["score_dolean"] = est_score.score if est_score else None
    estimate = keys.estimate_key(est_notes)
    row["key"] = estimate.key.label if estimate else None

    row["dev_before_cents"] = round(mean(note_deviation_after(a1, ref_times, ref_f0)), 2)
    for label, key in (("chromatic", None), ("scale", estimate.key if estimate else None)):
        edits = edits_from(est_notes, key)
        t2 = time.process_time()
        corrected = correct_pitch(signal, sample_rate, edits)
        row[f"correction_cpu_s_{label}"] = round(time.process_time() - t2, 3)
        after_ref = note_deviation_after(a1, ref_times, shifted_reference(ref_times, ref_f0, edits, duration, 60.0))
        row[f"dev_after_ref_{label}_cents"] = round(mean(after_ref), 2) if after_ref else None
        if label == "chromatic":
            corrected_path = Path("/tmp") / f"{audio.stem}_corregido.wav"
            _write(corrected_path, corrected, sample_rate)
            reanalysis = analyze_pitch_yin(corrected_path)
            score_after = score_notes(reanalysis.notes)
            row["score_after_correction"] = score_after.score if score_after else None
            # Desviación medida por un estimador sobre el audio corregido (f0 YIN en las notas A1).
            c_signal = _resample(corrected, sample_rate, ANALYSIS_SAMPLE_RATE)
            c_f0, c_voiced, _ = yin_pitch(c_signal, ANALYSIS_SAMPLE_RATE, fmin=FMIN, fmax=FMAX)
            c_f0 = np.where(c_voiced & np.isfinite(c_f0), c_f0, 0.0)
            measured = note_deviation_after(a1, est_times[: len(c_f0)], c_f0)
            row["dev_after_measured_cents"] = round(mean(measured), 2) if measured else None
            orig = note_deviation_after(a1, est_times[: len(est_f0)], np.where(voiced & np.isfinite(est_f0), est_f0, 0.0))
            row["dev_before_measured_cents"] = round(mean(orig), 2) if orig else None
            corrected_path.unlink(missing_ok=True)
    row["edits_chromatic"] = len(edits_from(est_notes, None))
    return row


def _write(path: Path, signal, sample_rate: int) -> None:
    import wave

    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes((np.clip(signal, -1, 1) * 32767).astype("<i2").tobytes())


SUMMARY_COLUMNS = [
    "voicing_recall",
    "voicing_false_alarm",
    "raw_pitch_accuracy",
    "raw_chroma_accuracy",
    "overall_accuracy",
    "median_cents_error",
    "note_p_a1",
    "note_r_a1",
    "note_f1_a1",
    "note_f1_a2",
    "note_f1_amax",
    "note_f1_a1_vs_a2",
    "deviation_mae_cents",
    "deviation_median_err_cents",
    "score_reference",
    "score_dolean",
    "dev_before_cents",
    "dev_after_ref_chromatic_cents",
    "dev_after_ref_scale_cents",
    "dev_before_measured_cents",
    "dev_after_measured_cents",
    "score_after_correction",
]


def summarize(rows) -> list[tuple[str, float, float]]:
    """Media y desviación típica por pista (como en el artículo de vocadito)."""
    out = []
    for column in SUMMARY_COLUMNS:
        values = np.array([r[column] for r in rows if r.get(column) is not None], dtype=float)
        values = values[np.isfinite(values)]
        out.append((column, float(values.mean()), float(values.std())))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, default=Path("datasets/vocadito"))
    parser.add_argument("--out", type=Path, default=Path("docs/evaluacion"))
    args = parser.parse_args()
    audio_dir, ann = args.data / "Audio", args.data / "Annotations"
    tracks = sorted(audio_dir.glob("vocadito_*.wav"), key=lambda p: int(p.stem.split("_")[1]))
    rows = []
    for audio in tracks:
        stem = audio.stem
        row = evaluate_track(audio, ann / "F0" / f"{stem}_f0.csv", ann / "Notes" / f"{stem}_notesA1.csv", ann / "Notes" / f"{stem}_notesA2.csv")
        rows.append(row)
        print(f"{stem}: RPA {row['raw_pitch_accuracy']:.3f}  F1(A1) {row['note_f1_a1']:.3f}  dev MAE {row['deviation_mae_cents']}  "
              f"score {row['score_reference']}/{row['score_dolean']}  dev {row['dev_before_cents']}->{row['dev_after_ref_chromatic_cents']}", flush=True)
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / "vocadito_resultados.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    total_audio = sum(r["duration_s"] for r in rows)
    score_ref = np.array([r["score_reference"] for r in rows if r["score_reference"] is not None and r["score_dolean"] is not None])
    score_est = np.array([r["score_dolean"] for r in rows if r["score_reference"] is not None and r["score_dolean"] is not None])
    extra = [
        ("tracks", len(rows), 0.0),
        ("total_audio_s", total_audio, 0.0),
        ("score_mae", float(np.mean(np.abs(score_ref - score_est))), float(np.std(np.abs(score_ref - score_est)))),
        ("score_pearson", float(np.corrcoef(score_ref, score_est)[0, 1]), 0.0),
        ("analysis_cpu_per_audio_s", sum(r["analysis_cpu_s"] for r in rows) / total_audio, 0.0),
        ("correction_cpu_per_audio_s", sum(r["correction_cpu_s_chromatic"] for r in rows) / total_audio, 0.0),
    ]
    with (args.out / "vocadito_resumen.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["metrica", "media", "desviacion"])
        for name, value, std in summarize(rows) + extra:
            writer.writerow([name, round(value, 4), round(std, 4)])
            print(f"{name:32s} {value:9.4f} ± {std:.4f}")


if __name__ == "__main__":
    main()
