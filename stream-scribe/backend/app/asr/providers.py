"""可用的辨識服務與選擇規則。

- 沒有 NVIDIA 顯示卡：只有 OpenAI 即時轉錄
- 有 NVIDIA 顯示卡：本機 Faster-Whisper 和 OpenAI 即時轉錄可以選
- 模擬模式（mock）：只在 ENABLE_MOCK=1，或沒有任何真實服務可用時出現（方便測試流程，畫面會明確標示）
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from functools import lru_cache
from typing import Optional

from .base import ASRAdapter, ASRError
from .local_whisper import LocalWhisperASR
from .mock import MockASR
from .openai_realtime import OpenAIRealtimeASR
from .vad import VADConfig

# 每分鐘費用（美元），來源：developers.openai.com/api/docs/pricing（2026-12 查閱）
OPENAI_PRICE_PER_MIN = {"gpt-live-transcribe": 0.017, "gpt-transcribe": 0.0045, "gpt-realtime-whisper": 0.017}

CLASSES = {"openai": OpenAIRealtimeASR, "local": LocalWhisperASR, "mock": MockASR}


@lru_cache(maxsize=1)
def nvidia_gpu() -> Optional[str]:
    """有 NVIDIA 顯示卡時回傳名稱（用 nvidia-smi 偵測，不需要安裝 CUDA 套件）。"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-L"], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if line.startswith("GPU"):
            return line.split(":", 1)[1].split("(UUID")[0].strip()
    return None


def local_installed() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None


def provider_list(settings) -> list[dict]:
    gpu = nvidia_gpu()
    items = []
    price = OPENAI_PRICE_PER_MIN.get(settings.openai_model)
    items.append({
        "id": "openai", "label": "OpenAI 即時轉錄", "detail": settings.openai_model, "mock": False,
        "sample_rate": OpenAIRealtimeASR.sample_rate, "cloud": True, "price_per_min": price,
        "available": bool(settings.openai_api_key),
        "reason": None if settings.openai_api_key else "沒有設定 OPENAI_API_KEY（在 stream-scribe/.env 設定）",
    })
    if gpu or settings.local_allow_cpu:
        ok = local_installed()
        items.append({
            "id": "local", "label": "本機 Faster-Whisper", "detail": f"{settings.local_model} · {gpu or 'CPU（測試用）'}",
            "mock": False, "sample_rate": LocalWhisperASR.sample_rate, "cloud": False, "price_per_min": 0,
            "available": ok, "reason": None if ok else "還沒有安裝 faster-whisper，請執行 install_local.bat",
        })
    if settings.enable_mock or not any(p["available"] for p in items):
        items.append({
            "id": "mock", "label": "模擬模式（不是真實辨識）", "detail": "只用來測試流程", "mock": True,
            "sample_rate": MockASR.sample_rate, "cloud": False, "price_per_min": 0, "available": True, "reason": None,
        })
    return items


def resolve_provider(settings, requested: Optional[str]) -> str:
    items = {p["id"]: p for p in provider_list(settings)}
    if requested:
        p = items.get(requested)
        if p is None:
            raise ASRError(f"這台電腦不能使用「{requested}」")
        if not p["available"]:
            raise ASRError(p["reason"] or f"「{p['label']}」目前不能使用")
        return requested
    if settings.default_provider in items and items[settings.default_provider]["available"]:
        return settings.default_provider
    for p in items.values():
        if p["available"]:
            return p["id"]
    raise ASRError("沒有可用的辨識服務")


def create_adapter(name: str, settings) -> ASRAdapter:
    vad = VADConfig(end_silence_ms=settings.vad_end_silence_ms)
    if name == "openai":
        return OpenAIRealtimeASR(settings.openai_api_key, settings.openai_model, vad)
    if name == "local":
        device = "cuda" if nvidia_gpu() else "cpu"
        return LocalWhisperASR(settings.local_model, device, partial_interval=settings.local_partial_interval, vad=vad)
    if name == "mock":
        return MockASR()
    raise ASRError(f"未知的辨識服務：{name}")
