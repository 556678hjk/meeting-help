"""VAD 斷句、服務選擇規則。"""
from __future__ import annotations

import pytest

from app.asr import ASRError, provider_list, resolve_provider
from app.asr import providers as prov
from app.asr.vad import Segmenter, VADConfig
from conftest import silence, voice


def run(seg: Segmenter, pcm: bytes, sr: int):
    evs = []
    step = sr // 10 * 2
    for i in range(0, len(pcm), step):
        evs += seg.process(pcm[i:i + step])
    return evs + seg.flush()


@pytest.mark.parametrize("sr", [16000, 24000])
def test_vad_two_utterances(sr):
    evs = run(Segmenter(sr), silence(0.5, sr) + voice(2, sr) + silence(1, sr) + voice(1, sr) + silence(1, sr), sr)
    marks = [(e.kind, e.start, e.end) for e in evs if e.kind != "audio"]
    assert [m[0] for m in marks] == ["start", "end", "start", "end"]
    (_, s1, _), (_, _, e1), (_, s2, _), (_, _, e2) = marks
    assert 0.1 <= s1 <= 0.5 and 2.4 <= e1 <= 2.8 and 3.1 <= s2 <= 3.5 and 4.4 <= e2 <= 4.8
    # 送給 ASR 的音訊只有說話的部分（含前後緩衝），安靜時不送
    sent = sum(len(e.audio) for e in evs) / 2 / sr
    assert 3.0 <= sent <= 5.0 < len(silence(0.5, sr) + voice(2, sr) + silence(1, sr) + voice(1, sr) + silence(1, sr)) / 2 / sr


def test_vad_silence_only():
    assert [e for e in run(Segmenter(16000), silence(3), 16000)] == []


def test_vad_flush_closes_open_utterance():
    evs = run(Segmenter(16000), voice(1.5), 16000)
    assert [e.kind for e in evs if e.kind != "audio"] == ["start", "end"]


def test_vad_hard_max_splits_long_speech():
    cfg = VADConfig(soft_max_ms=2000, hard_max_ms=3000)
    evs = run(Segmenter(16000, cfg), voice(7), 16000)
    assert sum(e.kind == "end" for e in evs) >= 2


def test_vad_rejects_unsupported_rate():
    with pytest.raises(ValueError):
        Segmenter(22050)


# ------------------------------------------------------------ 服務選擇規則
@pytest.fixture
def no_gpu(monkeypatch):
    monkeypatch.setattr(prov, "nvidia_gpu", lambda: None)


@pytest.fixture
def gpu(monkeypatch):
    monkeypatch.setattr(prov, "nvidia_gpu", lambda: "NVIDIA GeForce RTX 2060 SUPER")
    monkeypatch.setattr(prov, "local_installed", lambda: True)


def ids(settings):
    return [p["id"] for p in provider_list(settings)]


def test_no_gpu_only_openai(settings, no_gpu):
    settings.enable_mock = False
    settings.openai_api_key = "sk-test"
    assert ids(settings) == ["openai"]
    assert resolve_provider(settings, None) == "openai"
    with pytest.raises(ASRError):
        resolve_provider(settings, "local")


def test_gpu_can_choose(settings, gpu):
    settings.enable_mock = False
    settings.openai_api_key = "sk-test"
    settings.default_provider = "openai"
    assert ids(settings) == ["openai", "local"]
    assert resolve_provider(settings, "local") == "local"
    assert resolve_provider(settings, None) == "openai"


def test_gpu_without_faster_whisper(settings, monkeypatch):
    monkeypatch.setattr(prov, "nvidia_gpu", lambda: "RTX")
    monkeypatch.setattr(prov, "local_installed", lambda: False)
    settings.enable_mock = False
    settings.openai_api_key = "sk-test"
    local = next(p for p in provider_list(settings) if p["id"] == "local")
    assert local["available"] is False and "install_local" in local["reason"]
    with pytest.raises(ASRError):
        resolve_provider(settings, "local")


def test_no_key_falls_back_to_labelled_mock(settings, no_gpu):
    settings.enable_mock = False
    settings.openai_api_key = ""
    items = provider_list(settings)
    assert [p["id"] for p in items] == ["openai", "mock"]
    assert items[0]["available"] is False and items[1]["mock"] is True
    assert resolve_provider(settings, None) == "mock"


def test_api_rejects_unavailable_provider(make_client, settings, no_gpu):
    c = make_client()
    settings.openai_api_key = ""
    r = c.post("/api/sessions", json={"provider": "openai"})
    assert r.status_code == 400 and "OPENAI_API_KEY" in r.json()["detail"]
    assert c.post("/api/sessions", json={"provider": "local"}).status_code == 400
