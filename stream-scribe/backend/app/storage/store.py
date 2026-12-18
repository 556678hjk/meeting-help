"""逐字稿 JSON 儲存：每場一個檔案，不用資料庫。

- 檔名：<YYYY-MM-DD>_<uuid>.json，session_id 必須是 UUID（防止 path traversal）
- 寫入：每個 session 一把鎖 + 暫存檔 + os.replace（atomic），寫到一半當機也不會壞檔
- segment 依 segment_id 去重
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from ..schemas.models import Segment, Session, SessionSummary

ACTIVE = ("recording", "paused")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def valid_id(session_id: str) -> bool:
    try:
        return str(uuid.UUID(session_id)) == session_id
    except (ValueError, AttributeError, TypeError):
        return False


class SessionNotFound(KeyError):
    pass


class TranscriptStore:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------ 內部
    def _lock(self, session_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(session_id, threading.Lock())

    def _path(self, session_id: str) -> Path:
        if not valid_id(session_id):
            raise SessionNotFound(session_id)
        matches = list(self.dir.glob(f"*_{session_id}.json"))
        if not matches:
            raise SessionNotFound(session_id)
        return matches[0]

    def _write(self, path: Path, session: Session) -> None:
        data = json.dumps(session.model_dump(), ensure_ascii=False, indent=2).encode("utf-8")
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()

    def _read(self, path: Path) -> Session:
        return Session.model_validate_json(path.read_text("utf-8"))

    def _update(self, session_id: str, fn: Callable[[Session], None]) -> Session:
        with self._lock(session_id):
            path = self._path(session_id)
            session = self._read(path)
            fn(session)
            session.updated_at = now_iso()
            self._write(path, session)
            return session

    # ------------------------------------------------------------ 公開
    def create(self, title: str, language: str, provider: str, translate: bool = False) -> Session:
        sid = str(uuid.uuid4())
        ts = now_iso()
        session = Session(session_id=sid, title=title.strip() or f"錄音 {datetime.now().strftime('%Y-%m-%d %H:%M')}",
                          created_at=ts, updated_at=ts, status="recording", language=language,
                          asr_provider=provider, translate=translate)
        path = self.dir / f"{datetime.now().strftime('%Y-%m-%d')}_{sid}.json"
        with self._lock(sid):
            self._write(path, session)
        return session

    def get(self, session_id: str) -> Session:
        with self._lock(session_id):
            return self._read(self._path(session_id))

    def list(self) -> list[SessionSummary]:
        out = []
        for path in self.dir.glob("*_*.json"):
            try:
                s = self._read(path)
            except Exception:  # noqa: BLE001 —— 壞掉的檔案不影響其他紀錄
                continue
            preview = " ".join(seg.text for seg in s.segments[:3])[:80]
            out.append(SessionSummary(**s.model_dump(exclude={"segments", "schema_version", "complete", "error"}),
                                      segment_count=len(s.segments), preview=preview))
        return sorted(out, key=lambda x: x.created_at, reverse=True)

    def upsert_final(self, session_id: str, segment: Segment) -> bool:
        """加入一段 final 結果；同一個 segment_id 已經存在就不重複加入。回傳是否有新增。"""
        added = False

        def fn(s: Session) -> None:
            nonlocal added
            if any(x.segment_id == segment.segment_id for x in s.segments):
                return
            s.segments.append(segment.model_copy(update={"is_final": True}))
            added = True

        self._update(session_id, fn)
        return added

    def set_translation(self, session_id: str, segment_id: str, text: str, language: str) -> bool:
        """把譯文存到對應的段落；找不到段落（例如是空白的 final 沒存）就回傳 False。"""
        found = False

        def fn(s: Session) -> None:
            nonlocal found
            for seg in s.segments:
                if seg.segment_id == segment_id:
                    seg.translation, seg.translation_language = text, language
                    found = True
                    return

        self._update(session_id, fn)
        return found

    def set_status(self, session_id: str, status: str, *, duration: Optional[float] = None,
                   complete: Optional[bool] = None, error: Optional[str] = None) -> Session:
        def fn(s: Session) -> None:
            s.status = status  # type: ignore[assignment]
            if duration is not None:
                s.duration_seconds = round(duration, 3)
            if complete is not None:
                s.complete = complete
            if error is not None:
                s.error = error

        return self._update(session_id, fn)

    def delete(self, session_id: str) -> None:
        with self._lock(session_id):
            self._path(session_id).unlink()

    def recover_interrupted(self) -> list[str]:
        """伺服器啟動時：上次還在錄音／暫停的 session 一定是異常結束，標成 interrupted（保留已確認文字）。"""
        fixed = []
        for summary in self.list():
            if summary.status in ACTIVE:
                self.set_status(summary.session_id, "interrupted",
                                error="伺服器在錄音期間停止，只保留已確認的文字")
                fixed.append(summary.session_id)
        return fixed
