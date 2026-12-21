"""時間換算、mock adapter、文字後處理。"""
from __future__ import annotations

import asyncio

from app.asr import ASRConfig, MockASR
from app.textproc import postprocess
from app.timeline import Timeline
from conftest import chunks, silence, tone


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_timeline_includes_pause():
    clock = FakeClock()
    tl = Timeline(clock)
    tl.add_audio(2.0)          # 0–2 秒錄音
    clock.t += 2.0
    tl.pause()
    clock.t += 5.0             # 暫停 5 秒
    tl.resume()                # session 時間 7 秒時繼續
    tl.add_audio(3.0)
    assert tl.to_session(1.0) == 1.0
    assert tl.to_session(2.0) == 7.0   # 繼續後的第一個音
    assert tl.to_session(3.5) == 8.5
    assert tl.to_session(None) is None


def test_timeline_span_snaps_padding_across_pause():
    clock = FakeClock()
    tl = Timeline(clock)
    tl.add_audio(2.0)
    clock.t += 2.0
    tl.pause()
    clock.t += 5.0
    tl.resume()                # 音訊 2.0 = session 7.0
    assert tl.resumed_at == 7.0
    tl.add_audio(3.0)
    # provider 在句子前面多留 0.3 秒，開頭落在暫停前：對齊到繼續錄音那一刻
    assert tl.span(1.7, 3.0) == (7.0, 8.0)
    # 真的跨過暫停的一句話（暫停前說了 1.5 秒）：開頭保留在暫停前
    assert tl.span(0.5, 3.0) == (0.5, 8.0)
    assert tl.span(None, 3.0) == (None, 8.0)


def test_timeline_resume_without_pause_is_noop():
    tl = Timeline(FakeClock())
    tl.resume()
    tl.add_audio(1.0)
    assert tl.to_session(0.5) == 0.5


async def _run_mock(pcm: bytes, language="zh"):
    m = MockASR()
    await m.start_session(ASRConfig(language=language))
    events = []

    async def reader():
        async for ev in m.receive_events():
            events.append(ev)

    task = asyncio.create_task(reader())
    for c in chunks(pcm):
        await m.send_audio(c)
    await m.finish()
    await asyncio.wait_for(task, 2)
    return events


def test_mock_partial_then_final():
    events = asyncio.run(_run_mock(silence(0.5) + tone(2.0) + silence(1.0)))
    finals = [e for e in events if e.type == "final"]
    assert len(finals) == 1 and any(e.type == "partial" for e in events)
    f = finals[0]
    assert f.text.startswith("【模擬】") and f.language == "zh"
    assert abs(f.start - 0.5) < 0.11 and abs(f.end - 2.5) < 0.11


def test_mock_silence_produces_nothing():
    assert asyncio.run(_run_mock(silence(3.0))) == []


def test_mock_finish_flushes_open_utterance():
    events = asyncio.run(_run_mock(tone(1.0)))  # 還在說話就停止
    assert [e.type for e in events][-1] == "final"


def test_mock_auto_alternates_languages():
    pcm = tone(1.0) + silence(1.0) + tone(1.0) + silence(1.0)
    finals = [e for e in asyncio.run(_run_mock(pcm, "auto")) if e.type == "final"]
    assert [f.language for f in finals] == ["zh", "en"]


def test_opencc_traditional():
    text, lang = postprocess("这个软件的信息", "zh", True)
    assert text == "這個軟體的資訊" and lang == "zh-TW"
    assert postprocess("hello", "en", True) == ("hello", "en")
    assert postprocess("这个", "zh", False) == ("这个", "zh")
