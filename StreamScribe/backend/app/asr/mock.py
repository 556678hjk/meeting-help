"""模擬 ASR：不做任何語音辨識，只用音量判斷「有沒有在說話」，產生固定的示範句子。

用途是在沒有 API key 時，驗證麥克風、串流、partial/final、儲存整條流程。
產生的文字一律以「【模擬】」開頭，不能當成真實辨識結果。
"""
from __future__ import annotations

import array
import asyncio
import math
import sys
from typing import AsyncIterator

from .base import ASRAdapter, ASRConfig, ASREvent

SENTENCES = {
    "zh": ["我們今天要討論施工圖說的辨識方法。", "下週之前請大家把資料整理好。", "這個部分還需要再確認一次。"],
    "en": ["Let's review the BIM model first.", "Please send me the updated schedule.", "We need one more test run."],
}
FRAME_MS = 100          # 以 100 ms 為單位判斷音量
SPEECH_RMS = 400        # PCM16 RMS 超過這個值視為說話
END_SILENCE_FRAMES = 6  # 說話後連續 600 ms 安靜 → 這一句結束（模擬 provider endpointing）
PARTIAL_EVERY = 3       # 說話中每 300 ms 更新一次 partial
MAX_UTTERANCE_FRAMES = 150  # 一句最長 15 秒，超過就強制結束


def rms(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


class MockASR(ASRAdapter):
    name = "mock"
    is_mock = True

    def __init__(self) -> None:
        self._queue: asyncio.Queue[ASREvent | None] = asyncio.Queue()
        self._buf = bytearray()
        self._frame_bytes = 0
        self._t = 0.0          # 已處理的音訊時間（秒）
        self._count = 0        # 第幾句
        self._speech_frames = 0
        self._silence = 0
        self._start = None
        self._lang = "zh"
        self._config = ASRConfig()
        self._finished = False

    async def start_session(self, config: ASRConfig) -> None:
        self._config = config
        self._frame_bytes = config.sample_rate * FRAME_MS // 1000 * 2

    async def send_audio(self, chunk: bytes) -> None:
        if self._finished:
            return
        self._buf.extend(chunk)
        while len(self._buf) >= self._frame_bytes:
            frame = bytes(self._buf[: self._frame_bytes])
            del self._buf[: self._frame_bytes]
            self._process(frame)

    def _sentence(self) -> tuple[str, str]:
        lang = self._config.language
        if lang not in SENTENCES:  # auto：中英輪流，模擬混合語言
            lang = "zh" if self._count % 2 == 0 else "en"
        items = SENTENCES[lang]
        return items[self._count % len(items)], lang

    def _text(self, progress: float) -> str:
        sentence, _ = self._sentence()
        if self._lang == "en":
            words = sentence.split()
            n = max(1, min(len(words), math.ceil(len(words) * progress)))
            return "【模擬】" + " ".join(words[:n])
        n = max(1, min(len(sentence), math.ceil(len(sentence) * progress)))
        return "【模擬】" + sentence[:n]

    def _process(self, frame: bytes) -> None:
        loud = rms(frame) >= SPEECH_RMS
        frame_start = self._t
        self._t += FRAME_MS / 1000
        if self._start is None:
            if loud:
                self._start = frame_start
                self._speech_frames = 1
                self._silence = 0
                self._lang = self._sentence()[1]
            return
        self._speech_frames += 1
        self._silence = 0 if loud else self._silence + 1
        if self._silence >= END_SILENCE_FRAMES or self._speech_frames >= MAX_UTTERANCE_FRAMES:
            self._emit_final(end=self._t - self._silence * FRAME_MS / 1000)
        elif self._speech_frames % PARTIAL_EVERY == 0:
            progress = min(1.0, self._speech_frames / 20)
            self._queue.put_nowait(ASREvent("partial", f"u{self._count}", self._text(progress),
                                            round(self._start, 3), round(self._t, 3), self._lang))

    def _emit_final(self, end: float) -> None:
        if self._start is None:
            return
        self._queue.put_nowait(ASREvent("final", f"u{self._count}", self._text(1.0),
                                        round(self._start, 3), round(end, 3), self._lang))
        self._count += 1
        self._start = None
        self._speech_frames = self._silence = 0

    async def receive_events(self) -> AsyncIterator[ASREvent]:
        while True:
            ev = await self._queue.get()
            if ev is None:
                return
            yield ev

    async def finish(self) -> None:
        if self._finished:
            return
        if self._buf:  # flush：不足一個 frame 的剩餘音訊也要處理
            self._process(bytes(self._buf).ljust(self._frame_bytes, b"\0"))
            self._buf.clear()
        self._emit_final(end=self._t - self._silence * FRAME_MS / 1000)
        self._finished = True
        self._queue.put_nowait(None)

    async def close(self) -> None:
        self._finished = True
        self._queue.put_nowait(None)
