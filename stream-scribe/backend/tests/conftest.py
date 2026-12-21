from __future__ import annotations

import array
import asyncio
import math
import sys
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.asr import ASRAdapter, ASRConfig, ASRError, ASREvent, create_adapter  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

SR = 16000


def tone(seconds: float, amp: int = 6000, freq: float = 220.0) -> bytes:
    n = int(SR * seconds)
    return array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / SR)) for i in range(n))).tobytes()


def silence(seconds: float, sr: int = SR) -> bytes:
    return b"\0\0" * int(sr * seconds)


def voice(seconds: float, sr: int = SR, f0: float = 140.0) -> bytes:
    """像人聲的合成訊號（基頻 + 諧波 + 抖動），WebRTC VAD 會判定為語音。不是真的語音，ASR 不會辨識出文字。"""
    n = int(sr * seconds)
    out = array.array("h")
    for i in range(n):
        t = i / sr
        f = f0 * (1 + 0.05 * math.sin(2 * math.pi * 3 * t))
        v = sum((1 / k) * (1.6 if 4 <= k <= 6 else 1) * math.sin(2 * math.pi * f * k * t) for k in range(1, 20))
        out.append(int(3000 * v * (0.6 + 0.4 * math.sin(2 * math.pi * 4 * t))))
    return out.tobytes()


def chunks(pcm: bytes, ms: int = 100):
    size = SR * ms // 1000 * 2
    for i in range(0, len(pcm), size):
        yield pcm[i:i + size]


class ScriptedASR(ASRAdapter):
    """測試用：收到音訊不做事；finish() 時送出預先寫好的事件。可以模擬重複 final、錯誤、卡住。"""
    name = "scripted"

    def __init__(self, on_finish: list[ASREvent] | None = None, on_audio: list[ASREvent] | None = None,
                 hang: bool = False, error_after_audio: Optional[str] = None):
        self.on_finish = on_finish or []
        self.on_audio = list(on_audio or [])
        self.hang = hang
        self.error_after_audio = error_after_audio
        self.q: asyncio.Queue = asyncio.Queue()
        self.audio_bytes = 0

    async def start_session(self, config: ASRConfig) -> None:
        self.config = config

    async def send_audio(self, chunk: bytes) -> None:
        self.audio_bytes += len(chunk)
        if self.error_after_audio:
            self.q.put_nowait(ASRError(self.error_after_audio))
        while self.on_audio:
            self.q.put_nowait(self.on_audio.pop(0))

    async def receive_events(self) -> AsyncIterator[ASREvent]:
        while True:
            ev = await self.q.get()
            if ev is None:
                return
            if isinstance(ev, Exception):
                raise ev
            yield ev

    async def finish(self) -> None:
        for ev in self.on_finish:
            self.q.put_nowait(ev)
        if not self.hang:
            self.q.put_nowait(None)

    async def close(self) -> None:
        self.q.put_nowait(None)


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings()
    s.data_dir = tmp_path / "transcripts"
    s.default_provider = "mock"
    s.enable_mock = True
    s.final_timeout = 1.0
    s.frontend_dist = tmp_path / "no-dist"
    # 金鑰檔指到暫存資料夾：測試不會讀到、也不會改到真的 .env
    (tmp_path / "audio-transcriber").mkdir()
    s.own_env_files = (tmp_path / "stream-scribe.env", tmp_path / "backend.env")
    s.shared_env_file = tmp_path / "audio-transcriber" / ".env"
    s.os_openai_key = ""
    return s


@pytest.fixture
def make_client(settings) -> Callable[..., TestClient]:
    clients = []

    def make(adapter: ASRAdapter | None = None, provider: str = "mock") -> TestClient:
        settings.default_provider = provider
        factory = (lambda _name: adapter) if adapter else (lambda name: create_adapter(name, settings))
        c = TestClient(create_app(settings, factory))
        c.__enter__()
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.__exit__(None, None, None)


def new_session(client: TestClient, language: str = "zh", title: str = "測試") -> str:
    r = client.post("/api/sessions", json={"title": title, "language": language})
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


def receive_until(ws, type_: str, limit: int = 500) -> tuple[dict, list[dict]]:
    seen = []
    for _ in range(limit):
        msg = ws.receive_json()
        seen.append(msg)
        if msg["type"] == type_:
            return msg, seen
    raise AssertionError(f"沒有收到 {type_}：{seen}")
