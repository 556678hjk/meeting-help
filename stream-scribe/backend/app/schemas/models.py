"""資料與通訊事件的 schema。"""
from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import BaseModel, Field

SessionStatus = Literal["recording", "paused", "completed", "interrupted", "error"]
Language = Literal["auto", "zh", "en"]

SCHEMA_VERSION = 1

# 用量：{"transcribe": {"seconds": 12, "requests": 2}, "translate": {"input_tokens": 300, "output_tokens": 40, "requests": 2}}
# 只記服務實際回報的數字（OpenAI 即時轉錄回報計費秒數；用 token 計費的模型回報 token；翻譯回報 token）
Usage = dict[str, dict[str, Union[int, float]]]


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


class Todo(BaseModel):
    text: str = Field(max_length=2000)
    owner: str = Field(default="", max_length=200)
    done: bool = False


class MeetingNotes(BaseModel):
    """會議整理（AI 產生，使用者可以修改、勾選待辦事項）。"""
    purpose: str = Field(default="", max_length=5000)
    key_points: list[str] = Field(default_factory=list, max_length=500)
    conclusions: list[str] = Field(default_factory=list, max_length=500)
    todos: list[Todo] = Field(default_factory=list, max_length=500)
    model: str = ""
    created_at: str = ""
    segment_count: int = 0           # 整理時逐字稿有幾段（之後逐字稿變多，可以提示重新整理）
    elapsed_seconds: Optional[float] = None
    edited_at: Optional[str] = None  # 使用者最後修改的時間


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
    record_audio: bool = False  # 有沒有保存錄音
    audio_file: Optional[str] = None  # 錄音檔名（和這個 JSON 在同一個資料夾）
    usage: Usage = Field(default_factory=dict)
    notes: Optional[MeetingNotes] = None  # 會議整理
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
    has_audio: bool = False
    translate: bool = False
    has_notes: bool = False
    usage: Usage = Field(default_factory=dict)


class CreateSession(BaseModel):
    title: str = Field(default="", max_length=200)
    language: Language = "auto"
    provider: Optional[Literal["openai", "local", "mock"]] = None  # 不指定就用預設
    translate: bool = False
    record_audio: bool = False  # 網頁預設勾選；API 要明確指定


# ---- WebSocket：用戶端 → 伺服器（JSON text frames；音訊用 binary frames）
class ClientStart(BaseModel):
    type: Literal["start"]
    sample_rate: int = 16000
    encoding: Literal["pcm16"] = "pcm16"
    channels: Literal[1] = 1


class ClientControl(BaseModel):
    type: Literal["pause", "resume", "stop"]
