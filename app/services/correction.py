from pathlib import Path

from app.core.config import settings


def correct_segments(
    source: Path,
    output: Path,
    edits: list[dict],
    *,
    strength: float = 1.0,
    transition_ms: float = 60.0,
    algorithm: str | None = None,
) -> None:
    """Aplica los desplazamientos de tono validados y conserva el audio no seleccionado.

    * ``psola`` (por defecto): corrección natural en el dominio del tiempo (app.dsp.psola),
      conserva timbre y vibrato, con transiciones suaves. Numpy puro: corre en la API.
    * ``librosa``: método anterior (vocoder de fase por nota), solo en el worker.
    """
    for edit in edits:
        if edit["end_time"] <= edit["start_time"]:
            raise ValueError("El segmento de corrección no tiene duración válida")
    if (algorithm or settings.correction_algorithm).lower() == "librosa":
        _correct_with_librosa(source, output, edits)
        return

    from app.dsp.psola import PitchEdit, correct_pitch
    from app.dsp.yin import _read_wav

    signal, sample_rate = _read_wav(source)
    corrected = correct_pitch(
        signal,
        sample_rate,
        [PitchEdit(float(e["start_time"]), float(e["end_time"]), float(e["n_steps"])) for e in edits],
        strength=strength,
        transition_ms=transition_ms,
    )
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
