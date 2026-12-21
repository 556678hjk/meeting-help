"""設定：全部從環境變數（或 backend/.env、專案根目錄 .env）讀取。API key 只放在後端。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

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


# 系統環境變數裡的金鑰（讀 .env 之前先記下來，才分得出來源）
_OS_OPENAI_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
_load_dotenv()
if not _OS_OPENAI_KEY:
    os.environ.pop("OPENAI_API_KEY", None)  # .env 裡的金鑰每次重新讀檔（網頁上改了馬上生效），不留在環境變數

# OpenAI 金鑰和 audio-transcriber 共用：存在 audio-transcriber/.env（兩邊的網頁都可以設定）
SHARED_ENV = ROOT.parent / "audio-transcriber" / ".env"
OWN_ENVS = (ROOT / ".env", ROOT / "backend" / ".env")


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
    # 金鑰檔：自己的 .env（有設定時優先）和共用的 audio-transcriber/.env。每次用到時重新讀，網頁上改了馬上生效
    own_env_files: tuple[Path, ...] = OWN_ENVS
    shared_env_file: Path = SHARED_ENV
    os_openai_key: str = _OS_OPENAI_KEY
    _key_override: Optional[str] = field(default=None, repr=False)
    # 會議整理用的文字模型（沒設定時用 audio-transcriber 設定的預設模型）
    summary_model_env: str = field(default_factory=lambda: os.environ.get("OPENAI_SUMMARY_MODEL", "").strip())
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


    # ---- OpenAI 金鑰
    def openai_key_lookup(self) -> tuple[str, str]:
        """（金鑰, 來源）。順序：stream-scribe/.env → 共用的 audio-transcriber/.env → 系統環境變數。"""
        if self._key_override is not None:
            return self._key_override, "測試" if self._key_override else ""
        for path in self.own_env_files:
            key = _read_env_file(path).get("OPENAI_API_KEY", "").strip()
            if key:
                return key, f"stream-scribe/{path.relative_to(ROOT).as_posix()}" if path.is_relative_to(ROOT) else str(path)
        key = _read_env_file(self.shared_env_file).get("OPENAI_API_KEY", "").strip()
        if key:
            return key, "audio-transcriber/.env（共用）"
        if self.os_openai_key:
            return self.os_openai_key, "系統環境變數"
        return "", ""

    @property
    def openai_api_key(self) -> str:
        return self.openai_key_lookup()[0]

    @openai_api_key.setter
    def openai_api_key(self, value: str) -> None:  # 測試用：固定一把金鑰，不讀檔
        self._key_override = value

    @property
    def openai_key_source(self) -> str:
        return self.openai_key_lookup()[1]

    @property
    def summary_model(self) -> str:
        return (self.summary_model_env or _read_env_file(self.shared_env_file).get("OPENAI_MODEL", "").strip()
                or "gpt-5.4-mini")


settings = Settings()
