"""OpenAI Realtime API 即時轉錄（transcription-only session）。

依據官方文件（developers.openai.com/api/docs/guides/realtime-transcription，2026-12 查閱）並實測確認：
- 連線：wss://api.openai.com/v1/realtime?intent=transcription，Header：Authorization: Bearer <key>
- 設定：session.update，session.type = "transcription"，音訊 audio/pcm 24000 Hz（mono PCM16 little-endian）
- gpt-live-transcribe / gpt-transcribe 不支援 server VAD（turn_detection 必須是 null）：
  由這裡的 VAD 判斷一句話結束後送 input_audio_buffer.commit
- 事件：conversation.item.input_audio_transcription.delta（partial，依 item_id 累加）、.completed（final）、
  .failed；input_audio_buffer.committed 回報 commit 對應的 item_id
- 實測：gpt-live-transcribe 在 commit 前就會持續送 delta；中文輸出是簡體（由後端 OpenCC 轉繁體）；
  gpt-transcribe 要 commit 之後才一次送出 delta
- 計費依送進去的音訊秒數，所以只送有說話的片段（含前後緩衝），安靜時不送

不確定的部分：官方文件沒有寫 session 最長多久。連線意外中斷時會自動重連，並重送目前這一句的音訊；
已經 commit 但還沒拿到結果的句子無法救回，會用 notice 明確告訴使用者。
"""
from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import json
import logging
from dataclasses import dataclass, field
from typing import AsyncIterator, Optional

import websockets

from .base import ASRAdapter, ASRConfig, ASRError, ASREvent
from .vad import Segmenter, VADConfig

log = logging.getLogger("streamscribe.openai")
URL = "wss://api.openai.com/v1/realtime?intent=transcription"
SAMPLE_RATE = 24000
SEND_BYTES = SAMPLE_RATE * 2 // 10   # 每 100 ms 送一次 append
SETUP_TIMEOUT = 15.0
RECONNECT_DELAYS = (0.5, 1.5, 3.0)


@dataclass
class Turn:
    start: Optional[float]
    end: Optional[float] = None
    item_id: Optional[str] = None
    text: str = ""
    done: bool = False


@dataclass
class _Link:
    ws: object
    reader: Optional[asyncio.Task] = None
    closing: bool = False
    turns: list = field(default_factory=list)  # 在這條連線上 commit 的句子


def language_fields(model: str, language: str) -> dict:
    if language not in ("zh", "en"):
        return {}  # 自動偵測：不指定
    if model == "gpt-live-transcribe":  # 這個模型用 languages（陣列），不能同時送 language
        return {"languages": ["zh-tw" if language == "zh" else "en"]}
    return {"language": language}


def parse_usage(u: Optional[dict]) -> Optional[dict]:
    """OpenAI 回報的用量：gpt-live-transcribe 是 {"type": "duration", "seconds": 6}（按秒計費），
    用 token 計費的模型是 {"type": "tokens", "input_tokens": ..., "output_tokens": ...}。"""
    if not isinstance(u, dict):
        return None
    out: dict = {"requests": 1}
    if u.get("type") == "duration":
        out["seconds"] = u.get("seconds") or 0
    else:
        for k in ("input_tokens", "output_tokens"):
            if isinstance(u.get(k), (int, float)):
                out[k] = u[k]
        details = u.get("input_token_details") or {}
        if isinstance(details.get("audio_tokens"), (int, float)):
            out["audio_tokens"] = details["audio_tokens"]
    return out


class OpenAIRealtimeASR(ASRAdapter):
    name = "openai"
    sample_rate = SAMPLE_RATE

    def __init__(self, api_key: str, model: str = "gpt-live-transcribe", vad: Optional[VADConfig] = None,
                 url: str = URL, connect=None):
        if not api_key:
            raise ASRError("沒有設定 OPENAI_API_KEY")
        self.key = api_key
        self.model = model
        self.url = url
        self._connect_fn = connect or websockets.connect
        self.seg = Segmenter(SAMPLE_RATE, vad)
        self.q: asyncio.Queue = asyncio.Queue()
        self.link: Optional[_Link] = None
        self.lock = asyncio.Lock()          # 送出 / 重連互斥
        self.cfg = ASRConfig()
        self.turn: Optional[Turn] = None    # 正在說的這一句
        self.turn_audio = bytearray()       # 這一句已送出的音訊（重連時重送）
        self.pending = bytearray()          # 還沒送出的音訊
        self.unacked: collections.deque[Turn] = collections.deque()   # 已 commit、還沒收到 committed
        self.by_item: dict[str, Turn] = {}
        self.orphans: dict[str, str] = {}   # 還不知道屬於哪一句的 delta（等 committed 來對應）
        self.outstanding: set[int] = set()  # 已 commit、還沒有結果的句子（用 id(turn)）
        self.finishing = False
        self.closed = False
        self._finish_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------ 連線
    async def _open(self) -> _Link:
        try:
            ws = await asyncio.wait_for(self._connect_fn(
                self.url, additional_headers={"Authorization": f"Bearer {self.key}"}, max_size=None), SETUP_TIMEOUT)
        except websockets.InvalidStatus as e:
            code = e.response.status_code
            if code == 401:
                raise ASRError("OpenAI API 金鑰無效或已過期（401）") from None
            if code == 429:
                raise ASRError("OpenAI 用量超過限制或額度不足（429）") from None
            raise ASRError(f"無法連線到 OpenAI（HTTP {code}）") from None
        except (OSError, asyncio.TimeoutError) as e:
            raise ASRError(f"無法連線到 OpenAI：{e or '逾時'}") from None
        transcription = {"model": self.model, **language_fields(self.model, self.cfg.language)}
        await ws.send(json.dumps({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
            "transcription": transcription,
            "turn_detection": None,
        }}}}))
        try:
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), SETUP_TIMEOUT))
                if msg.get("type") == "session.updated":
                    break
                if msg.get("type") == "error":
                    raise ASRError(f"OpenAI 拒絕設定：{msg.get('error', {}).get('message', msg)}")
        except (asyncio.TimeoutError, websockets.ConnectionClosed) as e:
            await ws.close()
            raise ASRError(f"OpenAI 沒有回應設定（{type(e).__name__}）") from None
        except ASRError:
            await ws.close()
            raise
        link = _Link(ws)
        link.reader = asyncio.create_task(self._read(link))
        return link

    async def start_session(self, config: ASRConfig) -> None:
        self.cfg = config
        self.link = await self._open()

    async def _reconnect(self, reason: str) -> None:
        """連線中斷：重新連線，重送目前這一句已經送出的音訊。已 commit 但沒結果的句子救不回來。"""
        old = self.link
        if old is not None:
            old.closing = True
            lost = [t for t in old.turns if not t.done]
            for t in lost:
                self._lose(t, "OpenAI 連線中斷，這一段的文字遺失")
            with contextlib.suppress(Exception):
                await old.ws.close()
        last: Optional[Exception] = None
        for delay in RECONNECT_DELAYS:
            if self.closed:
                return
            try:
                self.link = await self._open()
                break
            except ASRError as e:
                last = e
                await asyncio.sleep(delay)
        else:
            raise ASRError(f"OpenAI 連線中斷且無法重新連線（{reason}；{last}）")
        log.warning("OpenAI 已重新連線（%s）", reason)
        self.q.put_nowait(ASREvent("notice", "reconnect", "與 OpenAI 的連線中斷，已自動重新連線"))
        t = self.turn
        if t is not None and t.item_id is not None:
            # 正在說的這一句會在新連線上重送、拿到新的 item_id：清掉舊連線的對應和畫面上的 partial
            self.by_item.pop(t.item_id, None)
            self.q.put_nowait(ASREvent("final", t.item_id, "", t.start, None))
            t.item_id, t.text = None, ""
        if self.turn_audio:
            await self._send_raw(bytes(self.turn_audio))

    def _lose(self, t: Turn, message: str) -> None:
        if t.done:
            return
        t.done = True
        self.outstanding.discard(id(t))
        with contextlib.suppress(ValueError):
            self.unacked.remove(t)
        self.q.put_nowait(ASREvent("notice", t.item_id or f"lost{id(t)}", message))
        if t.item_id:
            self.q.put_nowait(ASREvent("final", t.item_id, "", t.start, t.end))  # 清掉畫面上的 partial
        self._check_idle()

    # ------------------------------------------------------------ 送出
    async def _send_raw(self, pcm: bytes) -> None:
        for i in range(0, len(pcm), SEND_BYTES * 5):
            await self.link.ws.send(json.dumps({"type": "input_audio_buffer.append",
                                                "audio": base64.b64encode(pcm[i:i + SEND_BYTES * 5]).decode()}))

    async def _send(self, msg_audio: bytes = b"", commit: bool = False) -> None:
        for attempt in range(2):
            try:
                if msg_audio:
                    await self._send_raw(msg_audio)
                if commit:
                    await self.link.ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                return
            except websockets.ConnectionClosed:
                if attempt:
                    raise ASRError("OpenAI 連線一直中斷") from None
                # 重連時會重送 turn_audio；這次的 msg_audio 已經加進 turn_audio 了，不要再送一次
                await self._reconnect("送出音訊時連線中斷")
                msg_audio = b""

    async def send_audio(self, chunk: bytes) -> None:
        if self.finishing or self.closed:
            return
        async with self.lock:
            for ev in self.seg.process(chunk):
                await self._on_vad(ev)

    async def _on_vad(self, ev) -> None:
        if ev.kind == "start":
            self.turn = Turn(start=ev.start)
            self.turn_audio = bytearray()
            self.pending = bytearray(ev.audio)
        elif ev.kind == "audio" and self.turn is not None:
            self.pending.extend(ev.audio)
        elif ev.kind == "end" and self.turn is not None:
            self.turn.end = ev.end
            await self._flush_pending()
            t = self.turn
            self.turn = None
            self.unacked.append(t)
            self.outstanding.add(id(t))
            await self._send(commit=True)   # 中途重連的話，會在新連線上重送這一句再 commit
            self.link.turns.append(t)
            self.turn_audio = bytearray()
            return
        if len(self.pending) >= SEND_BYTES:
            await self._flush_pending()

    async def _flush_pending(self) -> None:
        if not self.pending:
            return
        data = bytes(self.pending)
        self.pending = bytearray()
        self.turn_audio.extend(data)
        await self._send(data)

    # ------------------------------------------------------------ 接收
    def _bind(self, item_id: str, t: Turn) -> Turn:
        t.item_id = item_id
        t.text = self.orphans.pop(item_id, "") + t.text
        self.by_item[item_id] = t
        return t

    def _turn_for(self, item_id: str) -> Optional[Turn]:
        """delta 屬於哪一句。還有已 commit 但沒收到 committed 的句子時無法確定，先回傳 None（暫存）。"""
        t = self.by_item.get(item_id)
        if t is not None:
            return t
        if self.unacked:
            return None
        if self.turn is not None and self.turn.item_id is None:
            return self._bind(item_id, self.turn)
        return self._bind(item_id, Turn(start=None))

    def _emit_partial(self, t: Turn) -> None:
        if t.text and not t.done:
            self.q.put_nowait(ASREvent("partial", t.item_id, t.text, t.start,
                                       t.end if t.end is not None else round(self.seg.t, 3)))

    async def _read(self, link: _Link) -> None:
        try:
            async for raw in link.ws:
                self._handle(json.loads(raw))
        except websockets.ConnectionClosed:
            pass
        except Exception as e:  # noqa: BLE001
            self.q.put_nowait(ASRError(f"讀取 OpenAI 回應失敗：{e}"))
            return
        if not link.closing and not self.closed and link is self.link:
            asyncio.create_task(self._reconnect_guarded(link))

    async def _reconnect_guarded(self, link: _Link) -> None:
        try:
            async with self.lock:
                # 送出時可能已經發現斷線並重連過了：只在中斷的仍是目前這條連線時才重連
                if self.link is link and not link.closing and not self.closed:
                    await self._reconnect("OpenAI 關閉了連線")
        except ASRError as e:
            self.q.put_nowait(e)

    def _handle(self, m: dict) -> None:
        typ = m.get("type", "")
        if typ == "conversation.item.input_audio_transcription.delta":
            item = m["item_id"]
            t = self._turn_for(item)
            if t is None:
                self.orphans[item] = self.orphans.get(item, "") + (m.get("delta") or "")
                return
            if t.done:
                return
            t.text += m.get("delta") or ""
            self._emit_partial(t)
        elif typ == "input_audio_buffer.committed":
            # committed 依 commit 的順序回來：對應到最早一個還沒對應的已 commit 句子
            item = m.get("item_id")
            t = self.by_item.get(item)
            if t is None:
                t = self._bind(item, self.unacked[0] if self.unacked else Turn(start=None))
            with contextlib.suppress(ValueError):
                self.unacked.remove(t)
            self._emit_partial(t)
            if not self.unacked:  # 剩下暫存的 delta 屬於正在說的這一句
                for orphan in list(self.orphans):
                    o = self._turn_for(orphan)
                    if o is not None:
                        self._emit_partial(o)
        elif typ == "conversation.item.input_audio_transcription.completed":
            t = self.by_item.get(m["item_id"]) or self._bind(m["item_id"], Turn(start=None))
            if t.done:
                return
            t.done = True
            langs = m.get("languages") or []
            lang = langs[0].get("code") if langs and isinstance(langs[0], dict) else None
            self.q.put_nowait(ASREvent("final", m["item_id"], m.get("transcript") or "", t.start, t.end, lang,
                                       usage=parse_usage(m.get("usage"))))
            self.outstanding.discard(id(t))
            self._check_idle()
        elif typ == "conversation.item.input_audio_transcription.failed":
            t = self.by_item.get(m["item_id"]) or self._bind(m["item_id"], Turn(start=None))
            err = (m.get("error") or {}).get("message", "未知原因")
            self._lose(t, f"這一段辨識失敗：{err}")
        elif typ == "error":
            err = m.get("error") or {}
            code = err.get("code") or ""
            if code == "input_audio_buffer_commit_empty":
                # 送 commit 時緩衝區是空的：那一句沒有文字
                if self.unacked:
                    t = self.unacked.popleft()
                    t.done = True
                    self.outstanding.discard(id(t))
                    self._check_idle()
                return
            log.warning("OpenAI error: %s", err)
            self.q.put_nowait(ASREvent("notice", f"err{len(self.by_item)}", f"OpenAI 回報錯誤：{err.get('message', code)}"))

    def _check_idle(self) -> None:
        if self.finishing and not self.outstanding and self.turn is None:
            self.q.put_nowait(None)

    async def receive_events(self) -> AsyncIterator[ASREvent]:
        while True:
            ev = await self.q.get()
            if ev is None:
                return
            if isinstance(ev, Exception):
                raise ev
            yield ev

    async def finish(self) -> None:
        if self.finishing:
            return
        async with self.lock:
            for ev in self.seg.flush():
                await self._on_vad(ev)
            self.finishing = True
            self._check_idle()

    async def close(self) -> None:
        self.closed = True
        if self.link is not None:
            self.link.closing = True
            with contextlib.suppress(Exception):
                await self.link.ws.close()
            if self.link.reader:
                self.link.reader.cancel()
        self.q.put_nowait(None)
