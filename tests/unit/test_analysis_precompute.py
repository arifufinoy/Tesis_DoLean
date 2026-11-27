import threading
import time

from app.services import analysis_precompute as pre


def test_precompute_result_is_reused(monkeypatch, tmp_path):
    calls = []
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(pre.audio_cache, "get", lambda key: wav)
    monkeypatch.setattr(pre, "_analyze", lambda path, timings: calls.append(path) or "resultado")
    pre.clear()

    pre.precompute("k1")
    timings = {}
    assert pre.get_or_compute("k1", wav, timings) == "resultado"
    assert len(calls) == 1
    assert "precalculado" in timings


def test_analysis_waits_for_inflight_precompute(monkeypatch, tmp_path):
    calls = []
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"x")
    monkeypatch.setattr(pre.audio_cache, "get", lambda key: wav)

    def slow(path, timings):
        calls.append(path)
        time.sleep(0.3)
        return "lento"

    monkeypatch.setattr(pre, "_analyze", slow)
    pre.clear()
    worker = threading.Thread(target=pre.precompute, args=("k2",))
    worker.start()
    time.sleep(0.05)
    assert pre.get_or_compute("k2", wav) == "lento"
    worker.join()
    assert len(calls) == 1


def test_without_cached_audio_precompute_does_nothing(monkeypatch):
    monkeypatch.setattr(pre.audio_cache, "get", lambda key: None)
    monkeypatch.setattr(pre, "_analyze", lambda path, timings: (_ for _ in ()).throw(AssertionError))
    pre.clear()
    pre.precompute("k3")
    assert pre._cached("k3") is None
