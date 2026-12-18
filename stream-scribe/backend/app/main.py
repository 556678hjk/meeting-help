"""StreamScribe 後端進入點：uvicorn app.main:app --port 8770"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Callable, Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .api import sessions, ws
from .asr import ASRAdapter, create_adapter
from .config import Settings, settings as default_settings
from .storage.store import TranscriptStore
from .translate import Translator, create_translator

log = logging.getLogger("streamscribe")


def create_app(settings: Optional[Settings] = None,
               adapter_factory: Optional[Callable[[str], ASRAdapter]] = None,
               translator_factory: Optional[Callable[[bool], Translator]] = None) -> FastAPI:
    settings = settings or default_settings
    store = TranscriptStore(settings.data_dir)
    translators: dict[bool, Translator] = {}  # 所有錄音共用（保持連線，翻譯比較快）

    def shared_translator(mock: bool) -> Translator:
        if mock not in translators:
            translators[mock] = create_translator(settings, mock)
        return translators[mock]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        fixed = store.recover_interrupted()
        if fixed:
            log.warning("上次異常結束的 session 已標記為 interrupted：%s", ", ".join(fixed))
        yield
        for t in translators.values():
            await t.close()

    app = FastAPI(title="StreamScribe", lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.active = set()
    app.state.adapter_factory = adapter_factory or (lambda name: create_adapter(name, settings))
    app.state.translator_factory = translator_factory or shared_translator
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])
    app.include_router(sessions.router)
    app.include_router(ws.router)
    # 前端 build 後由同一個伺服器提供（開發時用 Vite dev server）
    if settings.frontend_dist.is_dir():
        app.mount("/", StaticFiles(directory=settings.frontend_dist, html=True), name="frontend")
    return app


app = create_app()
