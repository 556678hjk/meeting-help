"""Session REST API：建立、清單、讀取、匯出、刪除。"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ..asr import ASRError, provider_list, resolve_provider
from ..asr.providers import nvidia_gpu
from ..schemas.models import CreateSession, Session, SessionSummary
from ..storage.store import ACTIVE, SessionNotFound, TranscriptStore
from ..translate import translation_info

router = APIRouter(prefix="/api")


def _store(request: Request) -> TranscriptStore:
    return request.app.state.store


def _get(request: Request, session_id: str) -> Session:
    try:
        return _store(request).get(session_id)
    except SessionNotFound:
        raise HTTPException(404, "找不到這份逐字稿") from None


def fmt_ts(t: float | None) -> str:
    if t is None:
        return "--:--:--"
    t = int(t)
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


def to_txt(s: Session) -> str:
    lines = [s.title, f"建立時間：{s.created_at}　ASR：{s.asr_provider}", ""]
    if s.asr_provider == "mock":
        lines.insert(1, "※ 模擬模式產生的文字，不是真實語音辨識結果")
    for seg in s.segments:
        if not seg.text:
            continue
        lines.append(f"[{fmt_ts(seg.start_time)}] {seg.text}")
        if seg.translation:
            lines.append(f"{' ' * 11}→ {seg.translation}")
    return "\n".join(lines) + "\n"


@router.get("/info")
def info(request: Request):
    s = request.app.state.settings
    try:
        default = resolve_provider(s, None)
    except ASRError:
        default = None
    return {"providers": provider_list(s), "default_provider": default, "gpu": nvidia_gpu(),
            "openai_key_source": s.openai_key_source or None, "translation": translation_info(s),
            "chunk_ms": s.chunk_ms, "final_timeout": s.final_timeout}


@router.post("/sessions", response_model=Session, status_code=201)
def create_session(body: CreateSession, request: Request):
    try:
        provider = resolve_provider(request.app.state.settings, body.provider)
    except ASRError as e:
        raise HTTPException(400, str(e)) from None
    if body.translate and provider != "mock" and not translation_info(request.app.state.settings)["available"]:
        raise HTTPException(400, translation_info(request.app.state.settings)["reason"])
    return _store(request).create(body.title, body.language, provider, translate=body.translate)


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


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, request: Request):
    s = _get(request, session_id)
    if s.status in ACTIVE and session_id in request.app.state.active:
        raise HTTPException(409, "這場錄音還在進行中，請先停止")
    _store(request).delete(session_id)
    return Response(status_code=204)
