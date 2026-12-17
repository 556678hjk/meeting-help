"""本機 Faster-Whisper（只在有 NVIDIA 顯示卡的電腦提供）。音訊不會離開這台電腦。

Whisper 不是串流模型，做法是：
- 用 VAD 把語音切成一句一句（一句最長約 12–20 秒）
- 說話中每隔 LOCAL_PARTIAL_INTERVAL 秒（預設 2 秒），把「這一句到目前為止」的音訊重新辨識一次 → partial
- 一句結束時，把整句辨識一次 → final

跟規格建議的「6 秒視窗、2 秒更新」相比，以句子為單位重新辨識，不需要處理視窗重疊的去重和時間對齊；
代價是一句越長，每次 partial 要算的音訊越多（一句最長 20 秒，在顯示卡上仍然很快）。參數需要實測調整。
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from pathlib import Path
from typing import AsyncIterator, Optional

from .base import ASRAdapter, ASRConfig, ASRError, ASREvent
from .vad import Segmenter, VADConfig

log = logging.getLogger("streamscribe.local")
SAMPLE_RATE = 16000

_models: dict[tuple, object] = {}
_model_lock = threading.Lock()   # 載入模型、使用模型都只能一次一個（同一張顯示卡）


def _add_cuda_dlls() -> None:
    """Windows：讓 CTranslate2 找得到 pip 安裝的 cuBLAS / cuDNN（nvidia-cublas-cu12、nvidia-cudnn-cu12）。"""
    if os.name != "nt":
        return
    import importlib.util
    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        try:
            spec = importlib.util.find_spec(pkg)
        except ModuleNotFoundError:
            continue
        for base in (spec.submodule_search_locations or []) if spec else []:
            bin_dir = Path(base) / "bin"
            if bin_dir.is_dir():
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


def load_model(name: str, device: str, compute_type: str):
    key = (name, device, compute_type)
    with _model_lock:
        if key not in _models:
            if device == "cuda":
                _add_cuda_dlls()
            from faster_whisper import WhisperModel
            log.warning("載入 Faster-Whisper 模型 %s（%s, %s）…", name, device, compute_type)
            _models[key] = WhisperModel(name, device=device, compute_type=compute_type)
        return _models[key]


def _to_float(pcm: bytes):
    import numpy as np
    return np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0


class LocalWhisperASR(ASRAdapter):
    name = "local"
    sample_rate = SAMPLE_RATE

    def __init__(self, model: str = "large-v3", device: str = "cuda", compute_type: Optional[str] = None,
                 partial_interval: float = 2.0, vad: Optional[VADConfig] = None):
        self.model_name = model
        self.device = device
        self.compute_type = compute_type or ("float16" if device == "cuda" else "int8")
        self.partial_interval = partial_interval
        self.seg = Segmenter(SAMPLE_RATE, vad)
        self.q: asyncio.Queue = asyncio.Queue()
        self.model = None
        self.cfg = ASRConfig()
        self.audio = bytearray()          # 目前這一句的音訊
        self.turn_start: Optional[float] = None
        self.count = 0
        self.last_partial_len = 0
        self.partial_task: Optional[asyncio.Task] = None
        self.final_tasks: list[asyncio.Task] = []
        self.finishing = False

    async def start_session(self, config: ASRConfig) -> None:
        self.cfg = config
        try:
            self.model = await asyncio.to_thread(load_model, self.model_name, self.device, self.compute_type)
        except ImportError:
            raise ASRError("沒有安裝 faster-whisper，請執行 install_local.bat") from None
        except Exception as e:  # noqa: BLE001
            raise ASRError(f"無法載入本機模型 {self.model_name}：{e}") from None

    def _transcribe(self, pcm: bytes, final: bool) -> tuple[str, Optional[str]]:
        lang = self.cfg.language if self.cfg.language in ("zh", "en") else None
        with _model_lock:
            segments, info = self.model.transcribe(
                _to_float(pcm), language=lang, beam_size=5 if final else 1,
                vad_filter=False,                  # 斷句已經由 Segmenter 做了，不要再做一次
                condition_on_previous_text=False, without_timestamps=True)
            text = "".join(s.text for s in segments).strip()
        return text, (lang or getattr(info, "language", None))

    async def send_audio(self, chunk: bytes) -> None:
        if self.finishing:
            return
        for ev in self.seg.process(chunk):
            self._on_vad(ev)

    def _on_vad(self, ev) -> None:
        if ev.kind == "start":
            self.audio = bytearray(ev.audio)
            self.turn_start = ev.start
            self.last_partial_len = 0
        elif ev.kind == "audio" and self.turn_start is not None:
            self.audio.extend(ev.audio)
            step = int(self.partial_interval * SAMPLE_RATE * 2)
            busy = self.partial_task is not None and not self.partial_task.done()
            if len(self.audio) - self.last_partial_len >= step and not busy:
                self.last_partial_len = len(self.audio)
                self.partial_task = asyncio.create_task(self._partial(f"u{self.count}", bytes(self.audio),
                                                                      self.turn_start, round(self.seg.t, 3)))
        elif ev.kind == "end" and self.turn_start is not None:
            key = f"u{self.count}"
            self.count += 1
            self.final_tasks.append(asyncio.create_task(self._final(key, bytes(self.audio), ev.start, ev.end)))
            self.audio = bytearray()
            self.turn_start = None

    async def _partial(self, key: str, pcm: bytes, start, end) -> None:
        try:
            text, lang = await asyncio.to_thread(self._transcribe, pcm, False)
            if text:
                self.q.put_nowait(ASREvent("partial", key, text, start, end, lang))
        except Exception as e:  # noqa: BLE001 —— partial 失敗不影響 final
            log.warning("partial 失敗：%s", e)

    async def _final(self, key: str, pcm: bytes, start, end) -> None:
        try:
            text, lang = await asyncio.to_thread(self._transcribe, pcm, True)
            self.q.put_nowait(ASREvent("final", key, text, start, end, lang))
        except Exception as e:  # noqa: BLE001
            self.q.put_nowait(ASREvent("notice", key, f"這一段辨識失敗：{e}"))
            self.q.put_nowait(ASREvent("final", key, "", start, end))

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
        for ev in self.seg.flush():
            self._on_vad(ev)
        self.finishing = True

        async def drain():
            await asyncio.gather(*self.final_tasks, return_exceptions=True)
            self.q.put_nowait(None)

        asyncio.create_task(drain())

    async def close(self) -> None:
        self.finishing = True
        if self.partial_task:
            self.partial_task.cancel()
        self.q.put_nowait(None)
