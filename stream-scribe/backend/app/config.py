"""設定：全部從環境變數（或 backend/.env、專案根目錄 .env）讀取。API key 只放在後端。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # stream-scribe/


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text("utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _load_dotenv() -> None:
    """簡單的 .env 讀取（不覆寫已經存在的環境變數），避免多一個套件。"""
    for path in (ROOT / ".env", ROOT / "backend" / ".env"):
        for key, value in _read_env_file(path).items():
            os.environ.setdefault(key, value)


_load_dotenv()

# 同一個 repo 的 audio-transcriber 已經存了 OpenAI 金鑰：StreamScribe 沒有設定時借用它
SIBLING_ENV = ROOT.parent / "audio-transcriber" / ".env"


def _openai_key() -> tuple[str, str]:
    if os.environ.get("OPENAI_API_KEY"):
        return os.environ["OPENAI_API_KEY"].strip(), "stream-scribe/.env"
    key = _read_env_file(SIBLING_ENV).get("OPENAI_API_KEY", "")
    return (key, "audio-transcriber/.env") if key else ("", "")


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR") or ROOT / "data" / "transcripts"))
    # 預設的辨識服務（openai / local / mock）；使用者可以在畫面上依規則改選
    default_provider: str = field(default_factory=lambda: os.environ.get("ASR_PROVIDER", "openai").strip().lower())
    # 模擬模式：只在 ENABLE_MOCK=1 或沒有任何真實服務可用時出現
    enable_mock: bool = field(default_factory=lambda: os.environ.get("ENABLE_MOCK", "0") in ("1", "true", "yes"))
    openai_api_key: str = field(default_factory=lambda: _openai_key()[0])
    openai_key_source: str = field(default_factory=lambda: _openai_key()[1])
    openai_model: str = field(default_factory=lambda: os.environ.get("OPENAI_TRANSCRIBE_MODEL", "gpt-live-transcribe").strip())
    # 中英即時翻譯用的文字模型
    translate_model: str = field(default_factory=lambda: os.environ.get("OPENAI_TRANSLATE_MODEL", "gpt-5.4-mini").strip())
    # 翻譯時附上前面幾句當作上下文（只供理解，不翻譯）
    translate_context: int = field(default_factory=lambda: int(_float("TRANSLATE_CONTEXT", 2)))
    local_model: str = field(default_factory=lambda: os.environ.get("LOCAL_WHISPER_MODEL", "large-v3").strip())
    local_partial_interval: float = field(default_factory=lambda: _float("LOCAL_PARTIAL_INTERVAL", 2.0))
    # 只供開發測試：沒有 NVIDIA 顯示卡也允許本機模型（用 CPU，速度跟不上即時）
    local_allow_cpu: bool = field(default_factory=lambda: os.environ.get("LOCAL_WHISPER_ALLOW_CPU", "0") in ("1", "true", "yes"))
    vad_end_silence_ms: int = field(default_factory=lambda: int(_float("VAD_END_SILENCE_MS", 600)))
    sample_rate: int = 16000
    chunk_ms: int = field(default_factory=lambda: int(_float("CHUNK_MS", 100)))
    final_timeout: float = field(default_factory=lambda: _float("FINAL_TIMEOUT_SECONDS", 10.0))
    opencc: bool = field(default_factory=lambda: os.environ.get("OPENCC_TRADITIONAL", "1") not in ("0", "false", "no"))
    cors_origins: list[str] = field(default_factory=lambda: [
        o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",") if o.strip()])
    frontend_dist: Path = ROOT / "frontend" / "dist"
    # 單一 binary frame 上限（100 ms 的 16 kHz PCM16 是 3200 bytes；留足餘裕）
    max_frame_bytes: int = 64 * 1024


settings = Settings()
