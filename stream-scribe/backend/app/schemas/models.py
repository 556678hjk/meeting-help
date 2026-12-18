"""資料與通訊事件的 schema。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

SessionStatus = Literal["recording", "paused", "completed", "interrupted", "error"]
Language = Literal["auto", "zh", "en"]

SCHEMA_VERSION = 1


class Segment(BaseModel):
    segment_id: str
    start_time: Optional[float] = None  # 秒，從 session 開始算（包含暫停時間）；不可靠時為 null
    end_time: Optional[float] = None
    speaker_id: Optional[str] = None
    language: Optional[str] = None
    text: str
    is_final: bool = True
    # 即時翻譯（中 → 英、英 → 中）；沒開翻譯、翻譯失敗或還沒翻完時為 null
    translation: Optional[str] = None
    translation_language: Optional[str] = None


class Session(BaseModel):
    schema_version: int = SCHEMA_VERSION
    session_id: str
    title: str
    created_at: str
    updated_at: str
    status: SessionStatus
    language: Language = "auto"
    asr_provider: str
    translate: bool = False  # 這場錄音有沒有開中英即時翻譯
    duration_seconds: Optional[float] = None
    segments: list[Segment] = Field(default_factory=list)
    # 停止時最後結果是否在時限內收齊；false 表示資料可能不完整
    complete: Optional[bool] = None
    error: Optional[str] = None


class SessionSummary(BaseModel):
    session_id: str
    title: str
    created_at: str
    updated_at: str
    status: SessionStatus
    language: Language
    asr_provider: str
    duration_seconds: Optional[float] = None
    segment_count: int
    preview: str = ""


class CreateSession(BaseModel):
    title: str = Field(default="", max_length=200)
    language: Language = "auto"
    provider: Optional[Literal["openai", "local", "mock"]] = None  # 不指定就用預設
    translate: bool = False


# ---- WebSocket：用戶端 → 伺服器（JSON text frames；音訊用 binary frames）
class ClientStart(BaseModel):
    type: Literal["start"]
    sample_rate: int = 16000
    encoding: Literal["pcm16"] = "pcm16"
    channels: Literal[1] = 1


class ClientControl(BaseModel):
    type: Literal["pause", "resume", "stop"]
