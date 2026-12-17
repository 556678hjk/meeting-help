"""語音區段切分（VAD）：判斷一句話從哪裡開始、到哪裡結束。

OpenAI 的 gpt-live-transcribe / gpt-transcribe 和本機 Faster-Whisper 都沒有（或不使用）provider 端的斷句，
所以斷句只在這裡做一次（避免雙重 VAD 把語音切掉）。

使用 WebRTC VAD（webrtcvad），只吃 8/16/32/48 kHz；輸入是其他取樣率時（例如 OpenAI 的 24 kHz），
先平均降到 8 kHz 只給 VAD 判斷用，送給 ASR 的仍是原始音訊。
"""
from __future__ import annotations

import array
import collections
import sys
from dataclasses import dataclass
from typing import Optional

import webrtcvad

FRAME_MS = 20


@dataclass
class VADConfig:
    aggressiveness: int = 2         # 0–3，越大越容易判定為「不是語音」
    start_frames: int = 3           # 最近 start_window 個 frame 裡有幾個是語音 → 開始說話
    start_window: int = 5
    end_silence_ms: int = 600       # 說話後連續安靜這麼久 → 這一句結束
    preroll_ms: int = 300           # 開始說話前保留的音訊（避免第一個字被切掉）
    soft_max_ms: int = 12000        # 一句超過這個長度，遇到短暫停頓（soft_pause_ms）就先切
    soft_pause_ms: int = 200
    hard_max_ms: int = 20000        # 一句最長，超過就強制切


@dataclass
class VADEvent:
    """process() 回傳的事件。audio：這一刻要送給 ASR 的音訊（原始取樣率）。"""
    kind: str                        # "start"、"audio"、"end"
    audio: bytes = b""
    start: Optional[float] = None    # 秒，累積音訊時間
    end: Optional[float] = None


def _to_samples(pcm: bytes) -> array.array:
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


class Segmenter:
    """把連續音訊切成語句。每送進一包音訊（任意長度），回傳 0 到多個 VADEvent。"""

    def __init__(self, sample_rate: int, config: Optional[VADConfig] = None):
        self.sr = sample_rate
        self.cfg = config or VADConfig()
        self.vad = webrtcvad.Vad(self.cfg.aggressiveness)
        if sample_rate in (8000, 16000, 32000, 48000):
            self.vad_rate, self.decim = sample_rate, 1
        elif sample_rate % 8000 == 0:
            self.vad_rate, self.decim = 8000, sample_rate // 8000
        else:
            raise ValueError(f"VAD 不支援 {sample_rate} Hz")
        self.frame_bytes = sample_rate * FRAME_MS // 1000 * 2   # 原始取樣率的一個 frame
        self.buf = bytearray()
        self.t = 0.0                                  # 已處理的音訊時間
        self.recent: collections.deque[bool] = collections.deque(maxlen=self.cfg.start_window)
        self.preroll: collections.deque[bytes] = collections.deque(maxlen=max(1, self.cfg.preroll_ms // FRAME_MS))
        self.in_speech = False
        self.seg_start = 0.0
        self.silence_ms = 0
        self.speech_ms = 0

    def _is_speech(self, frame: bytes) -> bool:
        if self.decim == 1:
            data = frame
        else:
            s = _to_samples(frame)
            d = self.decim
            out = array.array("h", (sum(s[i:i + d]) // d for i in range(0, len(s) - d + 1, d)))
            if sys.byteorder == "big":
                out.byteswap()
            data = out.tobytes()
        return self.vad.is_speech(data, self.vad_rate)

    def process(self, pcm: bytes) -> list[VADEvent]:
        self.buf.extend(pcm)
        events: list[VADEvent] = []
        while len(self.buf) >= self.frame_bytes:
            frame = bytes(self.buf[: self.frame_bytes])
            del self.buf[: self.frame_bytes]
            events.extend(self._frame(frame))
        return events

    def _frame(self, frame: bytes) -> list[VADEvent]:
        speech = self._is_speech(frame)
        frame_start = self.t
        self.t += FRAME_MS / 1000
        if not self.in_speech:
            self.preroll.append(frame)
            self.recent.append(speech)
            if sum(self.recent) >= self.cfg.start_frames:
                self.in_speech = True
                pre = b"".join(self.preroll)
                self.preroll.clear()
                self.recent.clear()
                self.seg_start = max(0.0, self.t - len(pre) / 2 / self.sr)
                self.silence_ms = 0
                self.speech_ms = len(pre) // 2 * 1000 // self.sr
                return [VADEvent("start", pre, start=round(self.seg_start, 3))]
            return []
        self.speech_ms += FRAME_MS
        self.silence_ms = 0 if speech else self.silence_ms + FRAME_MS
        out = [VADEvent("audio", frame)]
        cut = (self.silence_ms >= self.cfg.end_silence_ms
               or (self.speech_ms >= self.cfg.soft_max_ms and self.silence_ms >= self.cfg.soft_pause_ms)
               or self.speech_ms >= self.cfg.hard_max_ms)
        if cut:
            out.append(self._end(frame_start + FRAME_MS / 1000 - self.silence_ms / 1000))
        return out

    def _end(self, end: float) -> VADEvent:
        self.in_speech = False
        self.silence_ms = self.speech_ms = 0
        return VADEvent("end", start=round(self.seg_start, 3), end=round(max(end, self.seg_start), 3))

    def flush(self) -> list[VADEvent]:
        """停止錄音：剩下不足一個 frame 的音訊也送出；還在說話就結束這一句。"""
        events: list[VADEvent] = []
        if self.buf and self.in_speech:
            rest = bytes(self.buf)
            self.t += len(rest) / 2 / self.sr
            events.append(VADEvent("audio", rest))
        self.buf.clear()
        if self.in_speech:
            events.append(self._end(self.t - self.silence_ms / 1000))
        return events
