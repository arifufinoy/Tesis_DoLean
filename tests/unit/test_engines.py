"""Motores de síntesis alternativos (Praat y WORLD) con la misma voz sintética que PSOLA."""

import numpy as np
import pytest

from app.dsp import engines, psola
from tests.unit.test_psola import SR, cents, formant_peak, voice


def test_psola_is_always_available_and_unknown_engines_are_not():
    assert "psola" in engines.available_engines()
    assert engines.engine_available("psola")
    assert not engines.engine_available("autotune")


@pytest.mark.parametrize("engine,module", [("praat", "parselmouth"), ("world", "pyworld")])
@pytest.mark.parametrize("steps", [-3.0, 0.7, 4.0])
def test_engine_shifts_accurately_and_keeps_timbre(engine, module, steps):
    pytest.importorskip(module)
    x = voice([(57, 1.0), (59, 1.0), (61, 1.0)])
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(1.0, 2.0, steps)], engine=engine)
    assert len(y) == len(x)
    measured = np.median(cents(y, 1.15, 1.85)) - np.median(cents(x, 1.15, 1.85))
    assert measured == pytest.approx(steps * 100, abs=8)
    assert formant_peak(y[int(1.2 * SR) : int(1.8 * SR)]) == pytest.approx(formant_peak(x[int(1.2 * SR) : int(1.8 * SR)]), rel=0.06)
    # Fuera de la nota corregida el audio queda intacto con cualquier motor.
    assert np.array_equal(x[: int(0.9 * SR)], y[: int(0.9 * SR)])


@pytest.mark.parametrize("engine,module", [("praat", "parselmouth"), ("world", "pyworld")])
def test_long_regions_are_processed_in_blocks_without_seams(engine, module, monkeypatch):
    pytest.importorskip(module)
    monkeypatch.setattr(engines, "PRAAT_BLOCK_SECONDS", 1.0)
    monkeypatch.setattr(engines, "WORLD_BLOCK_SECONDS", 1.0)
    x = voice([(60, 3.5)], vib_cents=20)
    y = psola.correct_pitch(x, SR, [psola.PitchEdit(0.0, 3.5, 1.0)], engine=engine, attack_ms=0)
    track = cents(y, 0.2, 3.3)
    assert np.median(track) == pytest.approx(6100, abs=10)
    n = int(0.01 * SR)
    rms = np.sqrt(np.mean(y[int(0.2 * SR) : int(3.3 * SR)][: (int(3.1 * SR) // n) * n].reshape(-1, n) ** 2, axis=1))
    assert rms.min() > 0.5 * np.median(rms)  # sin huecos de volumen en las uniones de bloques


def test_default_engine_is_psola_and_unavailable_engines_fall_back(monkeypatch):
    pytest.importorskip("pydantic_settings")
    from app.core.config import settings

    assert type(settings).model_fields["correction_algorithm"].default == "psola"

    monkeypatch.setattr(settings, "correction_algorithm", "praat")
    monkeypatch.setattr(engines, "engine_available", lambda name: name == "psola")
    assert engines.default_engine() == "psola"
    monkeypatch.setattr(engines, "engine_available", lambda name: True)
    assert engines.default_engine() == "praat"


def test_failing_engine_falls_back_to_psola(tmp_path, monkeypatch):
    import wave

    from app.services import correction

    x = voice([(57, 0.6), (59.4, 0.6)])
    source, output = tmp_path / "in.wav", tmp_path / "out.wav"
    with wave.open(str(source), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes((x * 32767).astype("<i2").tobytes())

    def broken(*args, **kwargs):
        raise RuntimeError("Praat no pudo con este audio")

    monkeypatch.setattr(engines, "praat_region", broken)
    correction.correct_segments(source, output, [{"start_time": 0.6, "end_time": 1.2, "n_steps": -0.4}], algorithm="praat")
    assert output.exists() and output.stat().st_size > 44


def test_contiguous_notes_are_not_an_overlap():
    from app.services.correction import segments_overlap

    # Notas legato: el fin de una y el inicio de la siguiente difieren por redondeo (bug real).
    assert not segments_overlap((0.0232, 0.6269 + 3e-14), (0.6269, 1.2307))
    assert not segments_overlap((0.0, 1.0), (1.0, 2.0))
    assert segments_overlap((0.0, 1.0), (0.9, 2.0))
    assert segments_overlap((0.5, 0.6), (0.0, 2.0))
