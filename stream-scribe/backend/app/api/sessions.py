"""Session REST API：建立、清單、讀取、匯出、刪除、會議整理；OpenAI 金鑰設定。"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from ..asr import ASRError, provider_list, resolve_provider
from ..asr.providers import nvidia_gpu
from .. import keys
from ..exports import build_package, safe_name, to_txt
from ..notes import NotesError
from ..schemas.models import CreateSession, MeetingNotes, Session, SessionSummary
from ..storage.store import ACTIVE, SessionNotFound, TranscriptStore
from ..recording import recording_info
from ..translate import translation_info

router = APIRouter(prefix="/api")


def _store(request: Request) -> TranscriptStore:
    return request.app.state.store


def _get(request: Request, session_id: str) -> Session:
    try:
        return _store(request).get(session_id)
    except SessionNotFound:
        raise HTTPException(404, "找不到這份逐字稿") from None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def key_info(s) -> dict:
    key, source = s.openai_key_lookup()
    return {"configured": bool(key), "masked": keys.mask(key) if key else None, "source": source or None,
            "shared_file": str(s.shared_env_file)}


@router.get("/info")
def info(request: Request):
    s = request.app.state.settings
    try:
        default = resolve_provider(s, None)
    except ASRError:
        default = None
    return {"providers": provider_list(s), "default_provider": default, "gpu": nvidia_gpu(),
            "openai_key_source": s.openai_key_source or None, "translation": translation_info(s),
            "recording": recording_info(), "openai_key": key_info(s),
            "notes": {"available": bool(s.openai_api_key), "model": s.summary_model},
            "chunk_ms": s.chunk_ms, "final_timeout": s.final_timeout,
            "data_dir": str(_store(request).dir.resolve())}


@router.post("/open-folder", status_code=204)
def open_folder(request: Request):
    """用檔案總管打開逐字稿資料夾。只開這一個固定的資料夾，不接受瀏覽器傳來的路徑。"""
    path = _store(request).dir.resolve()
    path.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(path)  # noqa: S606 —— 固定路徑，不含使用者輸入
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as e:
        raise HTTPException(500, f"無法開啟資料夾：{e}") from None
    return Response(status_code=204)


@router.post("/sessions", response_model=Session, status_code=201)
def create_session(body: CreateSession, request: Request):
    try:
        provider = resolve_provider(request.app.state.settings, body.provider)
    except ASRError as e:
        raise HTTPException(400, str(e)) from None
    if body.translate and provider != "mock" and not translation_info(request.app.state.settings)["available"]:
        raise HTTPException(400, translation_info(request.app.state.settings)["reason"])
    if body.record_audio and not recording_info()["available"]:
        raise HTTPException(400, recording_info()["reason"])
    return _store(request).create(body.title, body.language, provider, translate=body.translate,
                                  record_audio=body.record_audio)


@router.get("/sessions", response_model=list[SessionSummary])
def list_sessions(request: Request):
    return _store(request).list()


@router.get("/sessions/{session_id}", response_model=Session)
def get_session(session_id: str, request: Request):
    return _get(request, session_id)


@router.get("/sessions/{session_id}/export")
def export_session(session_id: str, request: Request, format: Literal["json", "txt"] = "json"):  # noqa: A002
    s = _get(request, session_id)
    name = f"{s.created_at[:10]}_{s.session_id}"
    if format == "txt":
        return Response(to_txt(s), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}.txt"'})
    return Response(s.model_dump_json(indent=2), media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.json"'})


@router.get("/sessions/{session_id}/package")
def session_package(session_id: str, request: Request):
    """下載資料包（ZIP）：錄音.mp3、逐字稿.csv、即時會議記錄.md。"""
    s = _get(request, session_id)
    audio = _store(request).audio_path(session_id) if s.audio_file else None
    path = build_package(s, audio)
    return FileResponse(path, media_type="application/zip",
                        filename=f"{s.created_at[:10]}_{safe_name(s.title)}.zip",
                        background=BackgroundTask(path.unlink, missing_ok=True))


@router.get("/sessions/{session_id}/audio")
def session_audio(session_id: str, request: Request, download: bool = False):
    """錄音檔（支援拖拉播放位置）。路徑由 session_id 決定，不接受檔名。"""
    s = _get(request, session_id)
    path = _store(request).audio_path(session_id)
    if not s.audio_file or not path.is_file():
        raise HTTPException(404, "這場沒有保存錄音")
    name = f"{s.created_at[:10]}_{s.title}{path.suffix}" if download else None
    return FileResponse(path, media_type="audio/mpeg", filename=name,
                        content_disposition_type="attachment" if download else "inline")


# ------------------------------------------------------------ 會議整理
class NotesRequest(BaseModel):
    model: Optional[str] = Field(default=None, max_length=100)


@router.post("/sessions/{session_id}/notes", response_model=Session)
async def make_notes(session_id: str, body: NotesRequest, request: Request):
    """用 AI 產生會議整理（會蓋掉之前的整理）。逐字稿文字會傳到 OpenAI；模擬模式的逐字稿產生模擬整理。"""
    st = request.app.state
    s = _get(request, session_id)
    if s.status in ACTIVE and session_id in st.active:
        raise HTTPException(409, "這場還在錄音，停止後再整理")
    if not any(x.text.strip() for x in s.segments):
        raise HTTPException(400, "這份逐字稿沒有任何文字，無法整理")
    if session_id in st.notes_running:
        raise HTTPException(409, "已經在整理了")
    settings = st.settings
    mock = s.asr_provider == "mock"
    key = settings.openai_api_key
    if not mock and not key:
        raise HTTPException(400, "還沒有設定 OpenAI API 金鑰")
    model = (body.model or settings.summary_model).strip()
    st.notes_running.add(session_id)
    try:
        notes, usage = await (st.mock_summarize(s.segments) if mock else st.summarize(s.segments, key, model))
    except NotesError as e:
        raise HTTPException(502, str(e)) from None
    finally:
        st.notes_running.discard(session_id)
    return await asyncio.to_thread(_store(request).set_notes, session_id, MeetingNotes(**notes), usage)


@router.put("/sessions/{session_id}/notes", response_model=Session)
def save_notes(session_id: str, body: MeetingNotes, request: Request):
    """儲存修改過的會議整理（修改文字、勾選待辦事項）。"""
    s = _get(request, session_id)
    if s.notes is None:
        raise HTTPException(404, "還沒有會議整理")
    if session_id in request.app.state.notes_running:
        raise HTTPException(409, "正在重新整理，完成後再修改")
    # 產生時的資訊不讓瀏覽器改
    keep = s.notes.model_dump(include={"model", "created_at", "segment_count", "elapsed_seconds"})
    notes = body.model_copy(update={**keep, "edited_at": now_iso()})
    return _store(request).set_notes(session_id, notes)


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, request: Request):
    s = _get(request, session_id)
    if s.status in ACTIVE and session_id in request.app.state.active:
        raise HTTPException(409, "這場錄音還在進行中，請先停止")
    _store(request).delete(session_id)
    return Response(status_code=204)


# ------------------------------------------------------------ OpenAI 金鑰（和 audio-transcriber 共用）
class KeyBody(BaseModel):
    api_key: str = Field(max_length=500)


@router.get("/settings/openai")
def get_key(request: Request):
    return key_info(request.app.state.settings)


@router.put("/settings/openai")
async def set_key(body: KeyBody, request: Request):
    """檢查金鑰（格式、OpenAI 認不認得），通過才存。網路有問題時照樣存，回傳 verified=false。"""
    settings = request.app.state.settings
    key = body.api_key.strip()
    try:
        keys.check_format(key)
    except keys.KeySettingError as e:
        raise HTTPException(400, str(e)) from None
    verified = True
    try:
        await request.app.state.list_models(key)
    except keys.KeySettingError as e:
        raise HTTPException(400, str(e)) from None
    except Exception:  # noqa: BLE001 —— 連不上 OpenAI：不代表金鑰不對
        verified = False
    await asyncio.to_thread(keys.save_key, settings, key)
    return {**key_info(settings), "verified": verified}


@router.delete("/settings/openai")
async def clear_key(request: Request):
    settings = request.app.state.settings
    await asyncio.to_thread(keys.save_key, settings, None)
    return key_info(settings)


@router.get("/openai/models")
async def openai_models(request: Request):
    """這把金鑰可以用的對話模型（會議整理選模型用）。"""
    key = request.app.state.settings.openai_api_key
    if not key:
        raise HTTPException(400, "還沒有設定 OpenAI API 金鑰")
    try:
        return await request.app.state.list_models(key)
    except keys.KeySettingError as e:
        raise HTTPException(400, str(e)) from None
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"無法連線到 OpenAI：{e}") from None
