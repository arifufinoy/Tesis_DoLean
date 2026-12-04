from pathlib import Path

import logging

AUTO_MIN_NOTE_MS = 100.0
OVERLAP_TOLERANCE_SECONDS = 0.001  # notas legato contiguas: el redondeo deja diferencias de ~1e-14 s


def segments_overlap(first: tuple[float, float], second: tuple[float, float]) -> bool:
    """True si dos notas se solapan de verdad (más de 1 ms); las contiguas no cuentan."""
    return first[0] < second[1] - OVERLAP_TOLERANCE_SECONDS and second[0] < first[1] - OVERLAP_TOLERANCE_SECONDS

logger = logging.getLogger(__name__)


def correct_segments(
    source: Path,
    output: Path,
    edits: list[dict],
    *,
    strength: float = 1.0,
    transition_ms: float = 60.0,
    algorithm: str | None = None,
    min_note_ms: float = 0.0,
    retune_speed_ms: float | None = None,
    humanize: float = 0.0,
    report: dict | None = None,
) -> None:
    """Aplica los desplazamientos de tono validados y conserva el audio no seleccionado.

    * ``praat`` / ``world``: motores de síntesis de app.dsp.engines. Si fallan con
      un audio, la corrección se repite con ``psola``.
    * ``psola``: corrección natural en el dominio del tiempo (app.dsp.psola), conserva timbre
      y vibrato. Numpy puro. Respaldo cuando Praat no está instalado.
    * Todos dejan intactos consonantes, respiraciones y el ataque de cada nota, y corren en la API.
    * ``librosa``: método anterior (vocoder de fase por nota), solo en el worker.

    ``retune_speed_ms`` y ``humanize``: corrección "musical" (ver app.dsp.psola.semitone_curve).
    Las notas seguidas con el mismo objetivo se unen siempre.

    ``report`` (dict) recibe la verificación de la corrección: error final por nota en cents.

    ``min_note_ms``: las notas más cortas no se corrigen (sílabas de paso); la corrección
    automática usa ``AUTO_MIN_NOTE_MS``, la manual respeta todas las notas que eligió el usuario.
    """
    for edit in edits:
        if edit["end_time"] <= edit["start_time"]:
            raise ValueError("El segmento de corrección no tiene duración válida")
    from app.dsp.engines import default_engine

    engine = (algorithm or default_engine()).lower()
    if engine == "librosa":
        _correct_with_librosa(source, output, edits)
        return

    from app.dsp.psola import PitchEdit, correct_pitch
    from app.dsp.yin import _read_wav

    signal, sample_rate = _read_wav(source)
    pitch_edits = [
        PitchEdit(
            float(e["start_time"]),
            float(e["end_time"]),
            float(e["n_steps"]),
            float(e["target_midi"]) if e.get("target_midi") is not None else None,
        )
        for e in edits
    ]
    options = {
        "strength": strength,
        "transition_ms": transition_ms,
        "min_note_ms": min_note_ms,
        "retune_speed_ms": retune_speed_ms,
        "humanize": humanize,
        "report": report,
    }
    try:
        corrected = correct_pitch(signal, sample_rate, pitch_edits, engine=engine, **options)
    except Exception:
        if engine == "psola":
            raise
        # Un motor externo (Praat/WORLD) no debe dejar al usuario sin corrección: respaldo PSOLA.
        logger.exception("El motor %s falló; se repite la corrección con psola", engine)
        corrected = correct_pitch(signal, sample_rate, pitch_edits, engine="psola", **options)
    _write_wav(output, corrected, sample_rate)


def _write_wav(path: Path, signal, sample_rate: int) -> None:
    import numpy as np

    try:
        import soundfile

        soundfile.write(str(path), signal, sample_rate, subtype="PCM_16")
    except ModuleNotFoundError:
        import wave

        pcm = (np.clip(signal, -1.0, 1.0) * 32767).astype("<i2")
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(sample_rate)
            handle.writeframes(pcm.tobytes())


def _correct_with_librosa(source: Path, output: Path, edits: list[dict]) -> None:
    # Importación diferida: librosa/numba ocupan ~400 MB; solo el worker los carga.
    import librosa
    import soundfile as sf

    signal, sample_rate = librosa.load(str(source), sr=None, mono=True)
    for edit in sorted(edits, key=lambda item: item["start_time"]):
        start = max(0, int(edit["start_time"] * sample_rate))
        end = min(len(signal), int(edit["end_time"] * sample_rate))
        if end <= start:
            raise ValueError("El segmento de corrección no tiene duración válida")
        segment = signal[start:end]
        shifted = librosa.effects.pitch_shift(segment, sr=sample_rate, n_steps=edit["n_steps"])
        size = min(len(segment), len(shifted))
        signal[start : start + size] = shifted[:size]
    sf.write(str(output), signal, sample_rate, subtype="PCM_16")
