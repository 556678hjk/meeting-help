"""OpenAI 即時轉錄 adapter：用假的 OpenAI WebSocket 伺服器測試（不連網、不花錢）。

假伺服器的行為依照官方文件與實測：session.update → session.updated；append 期間送 delta；
commit → input_audio_buffer.committed → ...completed。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os

import pytest
import websockets

from app.asr import ASRConfig, ASRError
from app.asr.openai_realtime import OpenAIRealtimeASR, Turn, language_fields
from conftest import silence, voice

SR = 24000


class FakeWS:
    def __init__(self, server: "FakeServer", n: int):
        self.server = server
        self.n = n                    # 第幾條連線
        self.q: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.appended = 0             # 這條連線收到的音訊 bytes
        self.turn_bytes = 0
        self.item = None

    def push(self, **m):
        self.q.put_nowait(json.dumps(m))

    def _die(self):
        self.closed = True
        self.q.put_nowait(None)

    async def send(self, raw: str):
        if self.closed:
            raise websockets.ConnectionClosed(None, None)
        m = json.loads(raw)
        s = self.server
        if m["type"] == "session.update":
            s.session_updates.append(m)
            if s.reject_setup:
                self.push(type="error", error={"message": "bad model", "code": "invalid_value"})
            else:
                self.push(type="session.updated", session={})
        elif m["type"] == "input_audio_buffer.append":
            data = base64.b64decode(m["audio"])
            self.appended += len(data)
            self.turn_bytes += len(data)
            s.total_appended += len(data)
            if self.item is None:
                s.items += 1
                self.item = f"item_{s.items}"
            if s.drop_after_bytes and self.n == 1 and self.appended >= s.drop_after_bytes:
                self._die()
                return
            if s.live_deltas:
                self.push(type="conversation.item.input_audio_transcription.delta", item_id=self.item, delta="字")
        elif m["type"] == "input_audio_buffer.commit":
            item, self.item = self.item, None
            s.commits.append((self.n, self.turn_bytes))
            self.turn_bytes = 0
            if item is None:
                self.push(type="error", error={"code": "input_audio_buffer_commit_empty", "message": "empty"})
                return
            self.push(type="input_audio_buffer.committed", item_id=item, previous_item_id=None)
            if s.drop_after_commit and self.n == 1:
                self._die()
                return
            s.pending.append((self, item))
            if not s.hold_completions:
                self.complete(item)

    def complete(self, item):
        self.push(type="conversation.item.input_audio_transcription.completed", item_id=item, content_index=0,
                  transcript=f"轉錄{item[-1]}", usage={"type": "duration", "seconds": 1})

    async def recv(self):
        m = await self.q.get()
        if m is None:
            raise websockets.ConnectionClosed(None, None)
        return m

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except websockets.ConnectionClosed:
            raise StopAsyncIteration from None

    async def close(self):
        self._die()


class FakeServer:
    def __init__(self, **opts):
        self.reject_setup = False
        self.live_deltas = True
        self.drop_after_bytes = 0
        self.drop_after_commit = False
        self.hold_completions = False
        self.__dict__.update(opts)
        self.conns: list[FakeWS] = []
        self.session_updates: list[dict] = []
        self.commits: list[tuple[int, int]] = []
        self.pending: list = []
        self.items = 0
        self.total_appended = 0

    async def connect(self, url, additional_headers=None, max_size=None):
        assert "intent=transcription" in url and additional_headers["Authorization"] == "Bearer sk-test"
        ws = FakeWS(self, len(self.conns) + 1)
        self.conns.append(ws)
        return ws


async def run_adapter(server: FakeServer, pcm: bytes, language="zh", model="gpt-live-transcribe", after=None):
    a = OpenAIRealtimeASR("sk-test", model, connect=server.connect)
    await a.start_session(ASRConfig(language=language, sample_rate=SR))
    events = []

    async def reader():
        async for ev in a.receive_events():
            events.append(ev)

    task = asyncio.create_task(reader())
    step = SR // 10 * 2
    for i in range(0, len(pcm), step):
        await a.send_audio(pcm[i:i + step])
        await asyncio.sleep(0)
    if after:
        await after(a)
    await a.finish()
    await asyncio.wait_for(task, 5)
    await a.close()
    return events


def test_session_update_shape():
    server = FakeServer()
    asyncio.run(run_adapter(server, silence(0.5, SR)))
    sess = server.session_updates[0]["session"]
    assert sess["type"] == "transcription"
    assert sess["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert sess["audio"]["input"]["turn_detection"] is None
    assert sess["audio"]["input"]["transcription"] == {"model": "gpt-live-transcribe", "languages": ["zh-tw"]}


def test_language_fields():
    assert language_fields("gpt-live-transcribe", "auto") == {}
    assert language_fields("gpt-live-transcribe", "en") == {"languages": ["en"]}
    assert language_fields("gpt-transcribe", "zh") == {"language": "zh"}


def test_two_utterances_partials_and_finals():
    server = FakeServer()
    pcm = silence(0.5, SR) + voice(1.5, SR) + silence(1.5, SR) + voice(1.0, SR) + silence(1.5, SR)
    events = asyncio.run(run_adapter(server, pcm))
    finals = [e for e in events if e.type == "final"]
    assert [f.text for f in finals] == ["轉錄1", "轉錄2"]
    assert all(e.key in ("item_1", "item_2") for e in events)
    assert any(e.type == "partial" and e.key == "item_1" for e in events)
    assert 0.1 <= finals[0].start <= 0.5 and 1.9 <= finals[0].end <= 2.3 and finals[1].start > finals[0].end
    # 只送出說話的部分，安靜時不送
    assert len(server.commits) == 2 and server.total_appended < len(pcm) * 0.75


def test_silence_sends_nothing():
    server = FakeServer()
    events = asyncio.run(run_adapter(server, silence(3, SR)))
    assert events == [] and server.total_appended == 0 and server.commits == []


def test_stop_mid_utterance_commits_and_waits_for_result():
    server = FakeServer()
    events = asyncio.run(run_adapter(server, voice(1.2, SR)))
    assert [e.text for e in events if e.type == "final"] == ["轉錄1"]


def test_finish_waits_for_slow_completion():
    server = FakeServer(hold_completions=True)

    async def after(a):
        async def later():
            await asyncio.sleep(0.3)
            for ws, item in server.pending:
                ws.complete(item)
        asyncio.create_task(later())

    events = asyncio.run(run_adapter(server, voice(1.0, SR), after=after))
    assert [e.text for e in events if e.type == "final"] == ["轉錄1"]


def test_reconnect_mid_utterance_resends_audio():
    server = FakeServer(drop_after_bytes=SR * 2 // 2)  # 第一條連線收到 0.5 秒音訊後中斷
    events = asyncio.run(run_adapter(server, voice(1.5, SR) + silence(1.0, SR)))
    assert len(server.conns) == 2
    assert any(e.type == "notice" and "重新連線" in e.text for e in events)
    finals = [(e.key, e.text) for e in events if e.type == "final"]
    # 舊連線上的 partial 用空的 final 清掉（不會存檔），新連線上重送後得到完整結果
    assert finals == [("item_1", ""), ("item_2", "轉錄2")]
    # 新連線收到的是整句（重送了中斷前已經送出的部分）
    conn, size = server.commits[-1]
    assert conn == 2 and size >= SR * 2 * 1.4


def test_connection_lost_after_commit_reports_lost_text():
    server = FakeServer(drop_after_commit=True)
    events = asyncio.run(run_adapter(server, voice(1.0, SR) + silence(1.0, SR) + voice(1.0, SR) + silence(1.0, SR)))
    notices = [e.text for e in events if e.type == "notice"]
    assert any("遺失" in n for n in notices), notices
    finals = [e for e in events if e.type == "final"]
    # 第一句遺失（空的 final 清掉畫面上的 partial），第二句在新連線正常完成
    assert finals[0].text == "" and finals[-1].text.startswith("轉錄")


def test_setup_rejected_raises():
    server = FakeServer(reject_setup=True)
    with pytest.raises(ASRError, match="拒絕設定"):
        asyncio.run(run_adapter(server, silence(0.1, SR)))


def test_missing_key():
    with pytest.raises(ASRError):
        OpenAIRealtimeASR("")


# ------------------------------------------------------------ 事件對應（item_id ↔ 句子）
def adapter_with_turns():
    a = OpenAIRealtimeASR("sk-test")
    t1, t2 = Turn(start=1.0, end=2.0), Turn(start=3.0, end=4.0)
    a.unacked.extend([t1, t2])
    a.outstanding.update({id(t1), id(t2)})
    return a, t1, t2


def drain(a):
    out = []
    while not a.q.empty():
        out.append(a.q.get_nowait())
    return out


def test_completions_out_of_order_map_by_item_id():
    a, t1, t2 = adapter_with_turns()
    a._handle({"type": "input_audio_buffer.committed", "item_id": "A"})
    a._handle({"type": "input_audio_buffer.committed", "item_id": "B"})
    a._handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "B", "transcript": "二"})
    a._handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "A", "transcript": "一"})
    finals = {e.key: (e.text, e.start) for e in drain(a) if e.type == "final"}
    assert finals == {"A": ("一", 1.0), "B": ("二", 3.0)}


def test_deltas_before_committed_wait_for_mapping():
    a, t1, t2 = adapter_with_turns()
    # B 的 delta 先到（還不知道屬於哪一句）→ 暫存，不能誤判成第一句
    a._handle({"type": "conversation.item.input_audio_transcription.delta", "item_id": "B", "delta": "後"})
    assert drain(a) == []
    a._handle({"type": "input_audio_buffer.committed", "item_id": "A"})
    a._handle({"type": "input_audio_buffer.committed", "item_id": "B"})
    partials = [e for e in drain(a) if e.type == "partial"]
    assert [(p.key, p.text, p.start) for p in partials] == [("B", "後", 3.0)]


def test_duplicate_completed_ignored_and_failed_reported():
    a, t1, t2 = adapter_with_turns()
    a._handle({"type": "input_audio_buffer.committed", "item_id": "A"})
    a._handle({"type": "input_audio_buffer.committed", "item_id": "B"})
    a._handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "A", "transcript": "一"})
    a._handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "A", "transcript": "一"})
    a._handle({"type": "conversation.item.input_audio_transcription.failed", "item_id": "B",
               "error": {"message": "audio unclear"}})
    evs = drain(a)
    assert [e.text for e in evs if e.type == "final"] == ["一", ""]
    assert any(e.type == "notice" and "audio unclear" in e.text for e in evs)
    assert not a.outstanding


# ------------------------------------------------------------ 真的連到 OpenAI（要花錢，預設不跑）
@pytest.mark.skipif(not os.environ.get("RUN_OPENAI_TESTS"), reason="設定 RUN_OPENAI_TESTS=1 才會真的連線 OpenAI")
def test_real_openai_connects():
    from app.config import Settings
    key = Settings().openai_api_key
    if not key:
        pytest.skip("沒有 OPENAI_API_KEY")

    async def go():
        a = OpenAIRealtimeASR(key)
        await a.start_session(ASRConfig(language="zh", sample_rate=SR))
        await a.close()

    asyncio.run(go())
