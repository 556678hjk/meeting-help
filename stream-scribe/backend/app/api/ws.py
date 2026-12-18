"""WebSocket /ws/transcribe/{id}：接收音訊（binary frames）與控制指令（JSON），回傳辨識事件（JSON）。

用戶端 → 伺服器
    {"type": "start", "sample_rate": 16000, "encoding": "pcm16", "channels": 1}   第一個訊息
    <binary PCM16 mono little-endian>                                             音訊
    {"type": "pause"} / {"type": "resume"} / {"type": "stop"}

伺服器 → 用戶端
    ready      {session_id, provider, mock, sample_rate, chunk_ms}
    partial    {session_id, segment_id, text, start_time, end_time, language}   只在記憶體，不存檔
    final      {同上}                                                           已寫入 JSON
    translation {session_id, segment_id, text, language}                        有開翻譯時，final 之後送出，已寫入 JSON
    status     {session_id, status}
    error      {session_id, code, message}
    completed  {session_id, complete, duration_seconds, segment_count}

翻譯失敗不會中斷錄音：送出 error（code=translate_warning），那一句沒有譯文。

斷線（沒有收到 stop）時：session 標成 interrupted，已確認的 final 文字保留。不會自動重連。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from typing import Any, Optional

from fastapi import APIRouter, WebSocket
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect, WebSocketState

from ..asr import ASRAdapter, ASRConfig, ASRError, ASREvent
from ..schemas.models import ClientControl, ClientStart, Segment
from ..storage.store import SessionNotFound, TranscriptStore
from ..textproc import postprocess
from ..timeline import Timeline
from ..translate import Translator, target_for

router = APIRouter()
log = logging.getLogger("streamscribe.ws")
START_TIMEOUT = 15.0


class Conn:
    """一條 WebSocket 連線的狀態。"""

    def __init__(self, ws: WebSocket, session_id: str, store: TranscriptStore, adapter: ASRAdapter,
                 settings: Any, language: str):
        self.ws = ws
        self.sid = session_id
        self.store = store
        self.adapter = adapter
        self.settings = settings
        self.language = language
        self.timeline = Timeline()
        self.send_lock = asyncio.Lock()
        self.seg_ids: dict[str, str] = {}   # provider key → segment_id
        self.finalized: set[str] = set()    # 已確認的 provider key（重複的 final 直接忽略）
        self.final_count = 0
        self.sample_rate = adapter.sample_rate
        self.translator: Optional[Translator] = None
        self.recent: deque[str] = deque(maxlen=max(settings.translate_context, 1))  # 翻譯用的上下文
        self.pending: set[asyncio.Task] = set()  # 還在翻譯中的句子

    async def send(self, type_: str, **data: Any) -> None:
        if self.ws.application_state != WebSocketState.CONNECTED:
            return
        async with self.send_lock:
            with contextlib.suppress(Exception):  # 用戶端已經斷線就算了，狀態會另外處理
                await self.ws.send_json({"type": type_, "session_id": self.sid, **data})

    def segment_id(self, key: str) -> str:
        if key not in self.seg_ids:
            self.seg_ids[key] = f"S{len(self.seg_ids) + 1:03d}"
        return self.seg_ids[key]

    async def on_event(self, ev: ASREvent) -> None:
        if ev.type == "notice":  # 不中斷錄音的警告
            await self.send("error", code="asr_warning", message=ev.text)
            return
        if ev.key in self.finalized:  # final 之後同一句的任何事件（重複 final、遲到的 partial）都忽略
            return
        text, lang = postprocess(ev.text, ev.language, self.settings.opencc)
        payload = {"segment_id": self.segment_id(ev.key), "text": text,
                   "start_time": self.timeline.to_session(ev.start), "end_time": self.timeline.to_session(ev.end),
                   "language": lang}
        if ev.type == "partial":
            await self.send("partial", **payload)
            return
        self.finalized.add(ev.key)
        if text.strip():
            # 存檔要在通知用戶端之前：用戶端看到 final 時，JSON 一定已經有這段
            await asyncio.to_thread(self.store.upsert_final, self.sid, Segment(**payload, is_final=True))
            self.final_count += 1
        await self.send("final", **payload)
        if text.strip():
            self.start_translation(payload["segment_id"], text, lang)

    def start_translation(self, segment_id: str, text: str, lang: Optional[str]) -> None:
        """在背景翻譯這一句，不擋住後面的辨識結果。"""
        if self.translator is None:
            return
        context = list(self.recent) if self.settings.translate_context > 0 else []
        self.recent.append(text)
        target = target_for(lang, text)
        if target is None:  # 只有數字或符號：不用翻
            return
        task = asyncio.create_task(self._translate(segment_id, text, target, context))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _translate(self, segment_id: str, text: str, target: str, context: list[str]) -> None:
        try:
            out = await self.translator.translate(text, target, context)  # type: ignore[union-attr]
        except Exception as e:  # noqa: BLE001 —— 翻譯失敗不影響錄音
            await self.send("error", code="translate_warning", message=f"有一句沒有翻譯成功（{e}）",
                            segment_id=segment_id)
            return
        await asyncio.to_thread(self.store.set_translation, self.sid, segment_id, out, target)
        await self.send("translation", segment_id=segment_id, text=out, language=target)

    async def pump(self) -> None:
        async for ev in self.adapter.receive_events():
            await self.on_event(ev)


async def _receive_start(ws: WebSocket) -> Optional[ClientStart]:
    msg = await asyncio.wait_for(ws.receive(), START_TIMEOUT)
    if msg.get("type") == "websocket.disconnect" or msg.get("text") is None:
        return None
    return ClientStart.model_validate_json(msg["text"])


@router.websocket("/ws/transcribe/{session_id}")
async def transcribe(ws: WebSocket, session_id: str):  # noqa: C901 —— 一條連線的完整生命週期放在一起比較好讀
    state = ws.app.state
    store: TranscriptStore = state.store
    await ws.accept()

    async def fail(code: str, message: str) -> None:
        with contextlib.suppress(Exception):
            await ws.send_json({"type": "error", "session_id": session_id, "code": code, "message": message})
            await ws.close(code=1008 if code != "asr_error" else 1011)

    try:
        session = store.get(session_id)
    except SessionNotFound:
        await fail("not_found", "找不到這個 session")
        return
    if session.status != "recording" or session_id in state.active:
        await fail("invalid_state", "這個 session 已經結束或正在使用中，請建立新的錄音")
        return
    state.active.add(session_id)

    try:
        adapter: ASRAdapter = state.adapter_factory(session.asr_provider)
    except ASRError as e:
        state.active.discard(session_id)
        store.set_status(session_id, "error", error=str(e))
        await fail("asr_error", str(e))
        return
    conn = Conn(ws, session_id, store, adapter, state.settings, session.language)
    translate_error: Optional[str] = None
    if session.translate:
        try:
            conn.translator = state.translator_factory(session.asr_provider == "mock")
        except Exception as e:  # noqa: BLE001 —— 不能翻譯就只做逐字稿，開始後告訴使用者
            translate_error = f"無法開始翻譯，這場錄音只有逐字稿（{e}）"
    pump_task: Optional[asyncio.Task] = None
    outcome = "interrupted"
    outcome_error = "連線中斷，只保留已確認的文字"
    try:
        try:
            start = await _receive_start(ws)
        except (asyncio.TimeoutError, ValidationError, json.JSONDecodeError):
            start = None
        if start is None:
            outcome_error = "沒有收到正確的 start 指令"
            await conn.send("error", code="bad_start", message="第一個訊息必須是 start 指令")
            return
        if start.sample_rate != adapter.sample_rate:
            outcome_error = f"音訊取樣率不符（需要 {adapter.sample_rate} Hz）"
            await conn.send("error", code="bad_format", message=outcome_error)
            return
        try:
            await adapter.start_session(ASRConfig(language=session.language, sample_rate=start.sample_rate))
        except ASRError as e:
            outcome, outcome_error = "error", str(e)
            await conn.send("error", code="asr_error", message=str(e))
            return

        conn.timeline = Timeline()  # 時間從 start 開始算
        pump_task = asyncio.create_task(conn.pump())
        await conn.send("ready", provider=adapter.name, mock=adapter.is_mock, sample_rate=adapter.sample_rate,
                        chunk_ms=state.settings.chunk_ms)
        await conn.send("status", status="recording")
        if translate_error:
            await conn.send("error", code="translate_warning", message=translate_error)

        stopped = False
        while not stopped:
            recv = asyncio.ensure_future(ws.receive())
            done, _ = await asyncio.wait({recv, pump_task}, return_when=asyncio.FIRST_COMPLETED)
            if pump_task in done and recv not in done:
                recv.cancel()
                with contextlib.suppress(BaseException):
                    await recv
                exc = pump_task.exception()
                outcome, outcome_error = "error", str(exc) if exc else "ASR 服務意外結束"
                await conn.send("error", code="asr_error", message=outcome_error)
                return
            msg = recv.result()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes") is not None:
                data: bytes = msg["bytes"]
                if conn.timeline.paused:
                    continue  # 暫停時的音訊不送進 ASR（正常前端暫停時本來就不會送）
                if len(data) % 2 or len(data) > state.settings.max_frame_bytes:
                    await conn.send("error", code="bad_audio", message="音訊格式錯誤（需要 PCM16）")
                    continue
                conn.timeline.add_audio(len(data) / 2 / conn.sample_rate)
                await adapter.send_audio(data)
                continue
            try:
                ctl = ClientControl.model_validate_json(msg.get("text") or "")
            except ValidationError:
                await conn.send("error", code="bad_message", message="無法辨認的指令")
                continue
            if ctl.type == "pause" and not conn.timeline.paused:
                conn.timeline.pause()
                await asyncio.to_thread(store.set_status, session_id, "paused")
                await conn.send("status", status="paused")
            elif ctl.type == "resume" and conn.timeline.paused:
                conn.timeline.resume()
                await asyncio.to_thread(store.set_status, session_id, "recording")
                await conn.send("status", status="recording")
            elif ctl.type == "stop":
                stopped = True

        # ---- 停止：flush 剩下的音訊，等最後的結果（有時限）
        duration = conn.timeline.elapsed()
        complete = True
        try:
            await adapter.finish()
            await asyncio.wait_for(asyncio.shield(pump_task), state.settings.final_timeout)
        except asyncio.TimeoutError:
            complete = False
        except Exception as e:  # noqa: BLE001
            log.warning("finish failed: %s", e)
            complete = False
        # 最後幾句的翻譯：一樣有時限，逾時的句子就沒有譯文
        if conn.pending:
            _, late = await asyncio.wait(set(conn.pending), timeout=state.settings.final_timeout)
            if late:
                await conn.send("error", code="translate_warning",
                                message=f"停止時還有 {len(late)} 句沒翻譯完，這幾句不會有譯文")
        outcome = "completed"
        await asyncio.to_thread(store.set_status, session_id, "completed", duration=duration, complete=complete)
        await conn.send("completed", complete=complete, duration_seconds=round(duration, 3),
                        segment_count=conn.final_count)
        with contextlib.suppress(Exception):
            await ws.close()
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        log.exception("websocket error")
        outcome, outcome_error = "error", f"伺服器錯誤：{e}"
        await conn.send("error", code="server_error", message=outcome_error)
    finally:
        # 先同步寫入狀態：後面的 await 可能被取消（伺服器關閉、連線被中斷），狀態一定要先存好
        if outcome != "completed":
            with contextlib.suppress(Exception):
                store.set_status(session_id, outcome, duration=conn.timeline.elapsed(), error=outcome_error)
        state.active.discard(session_id)
        for task in list(conn.pending):
            task.cancel()
        if pump_task and not pump_task.done():
            pump_task.cancel()
            with contextlib.suppress(BaseException):
                await pump_task
        with contextlib.suppress(Exception):
            await adapter.close()
