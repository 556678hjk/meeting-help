"""Standalone SQLite store for a generic meeting workflow (stdlib only).

Meetings hold immutable, deduplicated transcript import versions and a
separate, immutable minutes revision history guarded by optimistic
concurrency (expected_revision).

Run this file directly to execute a self-test against a temporary database
using synthetic records only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Any, Iterator

__all__ = [
    "Store",
    "StoreError",
    "ValidationError",
    "NotFoundError",
    "ConflictError",
    "StateError",
    "SOURCES",
]

SOURCES = ("live", "batch", "manual")

SCHEMA_VERSION = 1
MAX_TITLE_LEN = 500
MAX_SOURCE_ID_LEN = 256
MAX_SPEAKER_LEN = 200
MAX_SEGMENTS = 100_000
MAX_SEGMENT_TEXT_LEN = 100_000
MAX_MINUTES_LEN = 1_000_000

_SEGMENT_KEYS = {"text", "speaker", "start", "end", "segment_id", "start_time", "end_time", "speaker_id", "language", "is_final", "translation", "translation_language", "asr_text", "auto_corrections"}
_PAYLOAD_KEYS = {"segments", "filename", "duration", "language", "diarized", "speakers", "schema_version", "session_id", "title", "created_at", "updated_at", "status", "asr_provider", "translate", "record_audio", "audio_file", "usage", "notes", "duration_seconds", "complete", "error", "auto_correction"}

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meetings (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND {MAX_TITLE_LEN}),
    meeting_date     TEXT NOT NULL CHECK (length(meeting_date) = 10),
    created_at       TEXT NOT NULL,
    minutes_revision INTEGER NOT NULL DEFAULT 0 CHECK (minutes_revision >= 0)
);

CREATE TABLE IF NOT EXISTS deleted_meetings (
    meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE RESTRICT,
    deleted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quick_note_revisions (
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE RESTRICT,
    revision INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (meeting_id,revision)
);

CREATE TABLE IF NOT EXISTS transcript_versions (
    id            TEXT PRIMARY KEY,
    meeting_id    TEXT NOT NULL REFERENCES meetings(id) ON DELETE RESTRICT,
    version_no    INTEGER NOT NULL CHECK (version_no >= 1),
    source        TEXT NOT NULL CHECK (source IN ('live', 'batch', 'manual')),
    source_id     TEXT NOT NULL CHECK (length(source_id) <= {MAX_SOURCE_ID_LEN}),
    sha256        TEXT NOT NULL CHECK (length(sha256) = 64),
    payload       TEXT NOT NULL,
    segment_count INTEGER NOT NULL CHECK (segment_count >= 1),
    created_at    TEXT NOT NULL,
    UNIQUE (meeting_id, version_no),
    UNIQUE (meeting_id, sha256)
);

CREATE TABLE IF NOT EXISTS minutes_revisions (
    id         TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE RESTRICT,
    revision   INTEGER NOT NULL CHECK (revision >= 1),
    status     TEXT NOT NULL CHECK (status IN ('draft', 'approved')),
    text       TEXT NOT NULL,
    sha256     TEXT NOT NULL CHECK (length(sha256) = 64),
    created_at TEXT NOT NULL,
    UNIQUE (meeting_id, revision)
);

CREATE INDEX IF NOT EXISTS idx_transcripts_meeting
    ON transcript_versions (meeting_id, version_no);
CREATE INDEX IF NOT EXISTS idx_minutes_meeting
    ON minutes_revisions (meeting_id, revision);

CREATE TRIGGER IF NOT EXISTS transcript_versions_no_update
BEFORE UPDATE ON transcript_versions
BEGIN SELECT RAISE(ABORT, 'transcript versions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS transcript_versions_no_delete
BEFORE DELETE ON transcript_versions
BEGIN SELECT RAISE(ABORT, 'transcript versions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS minutes_revisions_no_update
BEFORE UPDATE ON minutes_revisions
BEGIN SELECT RAISE(ABORT, 'minutes revisions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS minutes_revisions_no_delete
BEFORE DELETE ON minutes_revisions
BEGIN SELECT RAISE(ABORT, 'minutes revisions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS meetings_revision_monotonic
BEFORE UPDATE OF minutes_revision ON meetings
WHEN NEW.minutes_revision <> OLD.minutes_revision + 1
BEGIN SELECT RAISE(ABORT, 'minutes_revision must increase by exactly 1'); END;
"""


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class StoreError(Exception):
    """Base class for store errors."""


class ValidationError(StoreError, ValueError):
    """Input failed validation."""


class NotFoundError(StoreError, LookupError):
    """Referenced record does not exist."""


class ConflictError(StoreError):
    """Optimistic concurrency check failed."""

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"revision conflict: expected {expected}, current is {actual}")
        self.expected = expected
        self.actual = actual


class StateError(StoreError):
    """Operation not allowed in the current workflow state."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def _check_uuid(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a UUID string")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValidationError(f"{name} is not a valid UUID") from None


def _check_title(title: Any) -> str:
    if not isinstance(title, str):
        raise ValidationError("title must be a string")
    title = title.strip()
    if not title:
        raise ValidationError("title must not be empty")
    if len(title) > MAX_TITLE_LEN:
        raise ValidationError(f"title exceeds {MAX_TITLE_LEN} characters")
    return title


def _check_date(value: Any) -> str:
    if isinstance(value, datetime):
        raise ValidationError("date must be a date, not a datetime")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError:
            raise ValidationError("date must be ISO format YYYY-MM-DD") from None
        return parsed.isoformat()
    raise ValidationError("date must be a datetime.date or ISO date string")


def _check_source(source: Any) -> str:
    if not isinstance(source, str) or source not in SOURCES:
        raise ValidationError(f"source must be one of {SOURCES}")
    return source


def _check_source_id(source: str, source_id: Any) -> str:
    if source_id is None:
        if source == "manual":
            return ""
        raise ValidationError("source_id is required for live/batch sources")
    if not isinstance(source_id, str):
        raise ValidationError("source_id must be a string")
    source_id = source_id.strip()
    if not source_id and source != "manual":
        raise ValidationError("source_id must not be empty for live/batch sources")
    if len(source_id) > MAX_SOURCE_ID_LEN:
        raise ValidationError(f"source_id exceeds {MAX_SOURCE_ID_LEN} characters")
    return source_id


def _check_time(value: Any, name: str, idx: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"segments[{idx}].{name} must be a number")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValidationError(f"segments[{idx}].{name} must be finite and >= 0")
    return value


def _normalize_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("payload must be a dict")
    unknown = set(payload) - _PAYLOAD_KEYS
    if unknown:
        raise ValidationError(f"payload has unknown keys: {sorted(map(str, unknown))}")
    segments = payload.get("segments")
    if not isinstance(segments, list) or not segments:
        raise ValidationError("payload['segments'] must be a non-empty list")
    if len(segments) > MAX_SEGMENTS:
        raise ValidationError(f"payload has more than {MAX_SEGMENTS} segments")

    normalized: list[dict[str, Any]] = []
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise ValidationError(f"segments[{i}] must be a dict")
        extra = set(seg) - _SEGMENT_KEYS
        if extra:
            raise ValidationError(f"segments[{i}] has unknown keys: {sorted(map(str, extra))}")
        text = seg.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValidationError(f"segments[{i}].text must be a non-empty string")
        if len(text) > MAX_SEGMENT_TEXT_LEN:
            raise ValidationError(f"segments[{i}].text exceeds {MAX_SEGMENT_TEXT_LEN} characters")
        out: dict[str, Any] = {"text": text}

        if seg.get("speaker") is not None:
            speaker = seg["speaker"]
            if not isinstance(speaker, str) or not speaker.strip():
                raise ValidationError(f"segments[{i}].speaker must be a non-empty string")
            if len(speaker) > MAX_SPEAKER_LEN:
                raise ValidationError(f"segments[{i}].speaker exceeds {MAX_SPEAKER_LEN} characters")
            out["speaker"] = speaker.strip()

        start_value=seg.get("start",seg.get("start_time"))
        start = _check_time(start_value, "start", i) if start_value is not None else None
        end_value=seg.get("end",seg.get("end_time"))
        end = _check_time(end_value, "end", i) if end_value is not None else None
        if start is not None and end is not None and end < start:
            raise ValidationError(f"segments[{i}].end must be >= start")
        if start is not None:
            out["start"] = start
        if end is not None:
            out["end"] = end
        normalized.append(out)
    # Preserve original payload and all recognized tool-specific metadata verbatim.
    try:
        encoded=_canonical_json(payload)
    except (ValueError,TypeError) as e:
        raise ValidationError("Invalid JSON payload") from e
    if len(encoded.encode("utf-8"))>15_000_000:
        raise ValidationError("Transcript exceeds 15 MB")
    return json.loads(encoded)


def _check_minutes_text(text: Any) -> str:
    if not isinstance(text, str):
        raise ValidationError("minutes text must be a string")
    if not text.strip():
        raise ValidationError("minutes text must not be empty")
    if len(text) > MAX_MINUTES_LEN:
        raise ValidationError(f"minutes text exceeds {MAX_MINUTES_LEN} characters")
    return text


def _check_revision(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("expected_revision must be an integer")
    if value < 0:
        raise ValidationError("expected_revision must be >= 0")
    return value


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
class Store:
    """SQLite-backed meeting store. Use as a context manager or call close()."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        path_str = os.fspath(path)
        if not isinstance(path_str, str) or not path_str:
            raise ValidationError("path must be a non-empty string or PathLike")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path_str, isolation_level=None, timeout=10.0,
                                     check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            if self._conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise StoreError("SQLite foreign key enforcement is unavailable")
            if path_str != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._init_schema()
        except BaseException:
            self._conn.close()
            raise

    # -- lifecycle --------------------------------------------------------- #
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _init_schema(self) -> None:
        with self._tx() as c:
            current = c.execute("PRAGMA user_version").fetchone()[0]
            if current > SCHEMA_VERSION:
                raise StoreError(f"database schema v{current} is newer than supported v{SCHEMA_VERSION}")
            # executescript would commit implicitly; run statements individually.
            for stmt in _split_sql(_SCHEMA):
                c.execute(stmt)
            if current < SCHEMA_VERSION:
                c.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")

    @staticmethod
    def _require_meeting(c: sqlite3.Connection, meeting_id: str) -> sqlite3.Row:
        row = c.execute(
            "SELECT id, title, meeting_date, created_at, minutes_revision "
            "FROM meetings WHERE id = ? AND NOT EXISTS (SELECT 1 FROM deleted_meetings d WHERE d.meeting_id = meetings.id)", (meeting_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"meeting {meeting_id} not found")
        return row

    # -- meetings ---------------------------------------------------------- #
    def create(self, title: str, date: date | str) -> dict[str, Any]:
        title_v = _check_title(title)
        date_v = _check_date(date)
        meeting_id = str(uuid.uuid4())
        created = _now()
        with self._tx() as c:
            c.execute(
                "INSERT INTO meetings (id, title, meeting_date, created_at) VALUES (?, ?, ?, ?)",
                (meeting_id, title_v, date_v, created),
            )
        return {"id": meeting_id, "title": title_v, "date": date_v,
                "created_at": created, "minutes_revision": 0}

    def list_meetings(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT m.id, m.title, m.meeting_date, m.created_at, m.minutes_revision, "
                "  (SELECT COUNT(*) FROM transcript_versions t WHERE t.meeting_id = m.id) AS tv_count, "
                "  (SELECT r.status FROM minutes_revisions r WHERE r.meeting_id = m.id "
                "     ORDER BY r.revision DESC LIMIT 1) AS minutes_status "
                "FROM meetings m WHERE NOT EXISTS (SELECT 1 FROM deleted_meetings d WHERE d.meeting_id=m.id) ORDER BY m.meeting_date DESC, m.created_at DESC"
            ).fetchall()
        return [
            {"id": r["id"], "title": r["title"], "date": r["meeting_date"],
             "created_at": r["created_at"], "minutes_revision": r["minutes_revision"],
             "minutes_status": r["minutes_status"], "transcript_versions": r["tv_count"]}
            for r in rows
        ]

    def trash(self, id: str) -> None:
        mid = _check_uuid(id, "id")
        with self._tx() as c:
            self._require_meeting(c, mid)
            c.execute("INSERT INTO deleted_meetings VALUES (?,?)", (mid,_now()))

    def trashed(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT m.id,m.title,m.meeting_date AS date,d.deleted_at FROM deleted_meetings d JOIN meetings m ON m.id=d.meeting_id ORDER BY d.deleted_at DESC").fetchall()
        return [dict(r) for r in rows]

    def restore(self, id: str) -> None:
        mid = _check_uuid(id, "id")
        with self._tx() as c:
            if not c.execute("DELETE FROM deleted_meetings WHERE meeting_id=?", (mid,)).rowcount:
                raise NotFoundError("Meeting not in trash")

    def purge(self, id: str) -> None:
        mid = _check_uuid(id, "id")
        with self._tx() as c:
            if not c.execute("SELECT 1 FROM deleted_meetings WHERE meeting_id=?", (mid,)).fetchone():
                raise NotFoundError("Meeting not in trash")
            c.execute("PRAGMA secure_delete=ON")
            c.execute("DROP TRIGGER transcript_versions_no_delete")
            c.execute("DROP TRIGGER minutes_revisions_no_delete")
            c.execute("DELETE FROM transcript_versions WHERE meeting_id=?", (mid,))
            c.execute("DELETE FROM quick_note_revisions WHERE meeting_id=?", (mid,))
            c.execute("DELETE FROM minutes_revisions WHERE meeting_id=?", (mid,))
            c.execute("DELETE FROM deleted_meetings WHERE meeting_id=?", (mid,))
            c.execute("DELETE FROM meetings WHERE id=?", (mid,))
            for stmt in _split_sql(_SCHEMA):
                if stmt.startswith("CREATE TRIGGER"):
                    c.execute(stmt)

    def quick_note(self, id: str) -> dict[str, Any] | None:
        mid=_check_uuid(id,"id")
        with self._lock:
            self._require_meeting(self._conn,mid)
            r=self._conn.execute("SELECT revision,text,created_at FROM quick_note_revisions WHERE meeting_id=? ORDER BY revision DESC LIMIT 1",(mid,)).fetchone()
            return dict(r) if r else None

    def save_quick_note(self,id:str,text:str,expected_revision:int) -> dict[str,Any]:
        mid=_check_uuid(id,"id")
        text_v=_check_minutes_text(text);expected=_check_revision(expected_revision)
        with self._tx() as c:
            self._require_meeting(c,mid)
            latest=c.execute("SELECT revision,text,created_at FROM quick_note_revisions WHERE meeting_id=? ORDER BY revision DESC LIMIT 1",(mid,)).fetchone()
            current=latest["revision"] if latest else 0
            if expected!=current:raise ConflictError(expected,current)
            if latest and latest["text"]==text_v:return dict(latest)
            created=_now();rev=current+1
            c.execute("INSERT INTO quick_note_revisions VALUES (?,?,?,?)",(mid,rev,text_v,created))
            return {"revision":rev,"text":text_v,"created_at":created}

    def get(self, id: str) -> dict[str, Any]:
        meeting_id = _check_uuid(id, "id")
        with self._lock:
            m = self._require_meeting(self._conn, meeting_id)
            tv = self._conn.execute(
                "SELECT COUNT(*), MAX(version_no) FROM transcript_versions WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            latest = self._conn.execute(
                "SELECT revision, status, text, created_at FROM minutes_revisions "
                "WHERE meeting_id = ? ORDER BY revision DESC LIMIT 1", (meeting_id,)
            ).fetchone()
        return {
            "id": m["id"], "title": m["title"], "date": m["meeting_date"],
            "created_at": m["created_at"], "minutes_revision": m["minutes_revision"],
            "transcript_versions": tv[0], "latest_transcript_version": tv[1],
            "minutes": None if latest is None else {
                "revision": latest["revision"], "status": latest["status"],
                "text": latest["text"], "created_at": latest["created_at"],
            },
        }

    # -- transcripts ------------------------------------------------------- #
    def import_transcript(self, id: str, source: str, source_id: str | None,
                          payload: dict[str, Any]) -> dict[str, Any]:
        """Import an immutable transcript version.

        Deduplicated per meeting by SHA-256 over (source, source_id, canonical
        payload). Re-importing identical content returns the existing version
        with created=False.
        """
        meeting_id = _check_uuid(id, "id")
        source_v = _check_source(source)
        source_id_v = _check_source_id(source_v, source_id)
        normalized = _normalize_payload(payload)
        payload_json = _canonical_json(normalized)
        digest = _sha256_text(_canonical_json(
            {"source": source_v, "source_id": source_id_v, "payload": normalized}))

        with self._tx() as c:
            self._require_meeting(c, meeting_id)
            existing = c.execute(
                "SELECT id, version_no, created_at FROM transcript_versions "
                "WHERE meeting_id = ? AND sha256 = ?", (meeting_id, digest)
            ).fetchone()
            if existing is not None:
                return {"version_id": existing["id"], "version": existing["version_no"],
                        "sha256": digest, "created": False,
                        "created_at": existing["created_at"]}
            next_no = c.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 FROM transcript_versions "
                "WHERE meeting_id = ?", (meeting_id,)
            ).fetchone()[0]
            version_id = str(uuid.uuid4())
            created = _now()
            c.execute(
                "INSERT INTO transcript_versions (id, meeting_id, version_no, source, "
                "source_id, sha256, payload, segment_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (version_id, meeting_id, next_no, source_v, source_id_v, digest,
                 payload_json, len(normalized["segments"]), created),
            )
        return {"version_id": version_id, "version": next_no, "sha256": digest,
                "created": True, "created_at": created}

    def transcript(self, id: str, version_id: str | None = None) -> dict[str, Any]:
        """Return a transcript version (latest if version_id is None)."""
        meeting_id = _check_uuid(id, "id")
        with self._lock:
            self._require_meeting(self._conn, meeting_id)
            if version_id is None:
                row = self._conn.execute(
                    "SELECT * FROM transcript_versions WHERE meeting_id = ? "
                    "ORDER BY version_no DESC LIMIT 1", (meeting_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"meeting {meeting_id} has no transcripts")
            else:
                vid = _check_uuid(version_id, "version_id")
                row = self._conn.execute(
                    "SELECT * FROM transcript_versions WHERE meeting_id = ? AND id = ?",
                    (meeting_id, vid),
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"transcript version {vid} not found for meeting")
        return {
            "version_id": row["id"], "meeting_id": row["meeting_id"],
            "version": row["version_no"], "source": row["source"],
            "source_id": row["source_id"], "sha256": row["sha256"],
            "segment_count": row["segment_count"], "created_at": row["created_at"],
            "payload": json.loads(row["payload"]),
        }

    def transcript_versions(self, id: str) -> list[dict[str, Any]]:
        meeting_id = _check_uuid(id, "id")
        with self._lock:
            self._require_meeting(self._conn, meeting_id)
            rows = self._conn.execute(
                "SELECT id, version_no, source, source_id, sha256, segment_count, created_at "
                "FROM transcript_versions WHERE meeting_id = ? ORDER BY version_no",
                (meeting_id,),
            ).fetchall()
        return [{"version_id": r["id"], "version": r["version_no"], "source": r["source"],
                 "source_id": r["source_id"], "sha256": r["sha256"],
                 "segment_count": r["segment_count"], "created_at": r["created_at"]}
                for r in rows]

    # -- minutes ----------------------------------------------------------- #
    def _bump_revision(self, c: sqlite3.Connection, meeting_id: str,
                       expected: int) -> int:
        current = self._require_meeting(c, meeting_id)["minutes_revision"]
        if current != expected:
            raise ConflictError(expected, current)
        cur = c.execute(
            "UPDATE meetings SET minutes_revision = ? WHERE id = ? AND minutes_revision = ?",
            (current + 1, meeting_id, current),
        )
        if cur.rowcount != 1:
            raise ConflictError(expected, current)
        return current + 1

    def _insert_revision(self, c: sqlite3.Connection, meeting_id: str, revision: int,
                         status: str, text: str) -> dict[str, Any]:
        rev_id = str(uuid.uuid4())
        created = _now()
        digest = _sha256_text(text)
        c.execute(
            "INSERT INTO minutes_revisions (id, meeting_id, revision, status, text, sha256, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rev_id, meeting_id, revision, status, text, digest, created),
        )
        return {"revision_id": rev_id, "meeting_id": meeting_id, "revision": revision,
                "status": status, "sha256": digest, "created_at": created}

    def save_minutes(self, id: str, text: str, expected_revision: int) -> dict[str, Any]:
        """Append a new draft revision if expected_revision matches the current one."""
        meeting_id = _check_uuid(id, "id")
        text_v = _check_minutes_text(text)
        expected = _check_revision(expected_revision)
        with self._tx() as c:
            new_rev = self._bump_revision(c, meeting_id, expected)
            return self._insert_revision(c, meeting_id, new_rev, "draft", text_v)

    def save_approved_minutes(self, id: str, text: str, expected_revision: int) -> dict[str, Any]:
        meeting_id = _check_uuid(id, "id")
        text_v = _check_minutes_text(text)
        expected = _check_revision(expected_revision)
        with self._tx() as c:
            current = self._require_meeting(c, meeting_id)["minutes_revision"]
            if current != expected:
                raise ConflictError(expected, current)
            latest = c.execute("SELECT status,text,id,sha256,created_at FROM minutes_revisions WHERE meeting_id=? AND revision=?", (meeting_id,current)).fetchone()
            if latest is not None and latest["status"]=="approved" and latest["text"]==text_v:
                return {"revision_id":latest["id"],"meeting_id":meeting_id,"revision":current,"status":"approved","sha256":latest["sha256"],"created_at":latest["created_at"]}
            new_rev = self._bump_revision(c, meeting_id, expected)
            return self._insert_revision(c, meeting_id, new_rev, "approved", text_v)

    def approve_minutes(self, id: str, expected_revision: int) -> dict[str, Any]:
        """Approve the current draft, recording an immutable 'approved' revision."""
        meeting_id = _check_uuid(id, "id")
        expected = _check_revision(expected_revision)
        with self._tx() as c:
            current = self._require_meeting(c, meeting_id)["minutes_revision"]
            if current != expected:
                raise ConflictError(expected, current)
            latest = c.execute(
                "SELECT status, text FROM minutes_revisions WHERE meeting_id = ? "
                "AND revision = ?", (meeting_id, current)
            ).fetchone()
            if latest is None:
                raise StateError("no minutes to approve")
            if latest["status"] == "approved":
                raise StateError("minutes are already approved")
            new_rev = self._bump_revision(c, meeting_id, expected)
            return self._insert_revision(c, meeting_id, new_rev, "approved", latest["text"])

    def minutes_history(self, id: str) -> list[dict[str, Any]]:
        meeting_id = _check_uuid(id, "id")
        with self._lock:
            self._require_meeting(self._conn, meeting_id)
            rows = self._conn.execute(
                "SELECT id, revision, status, text, sha256, created_at FROM minutes_revisions "
                "WHERE meeting_id = ? ORDER BY revision", (meeting_id,)
            ).fetchall()
        return [{"revision_id": r["id"], "revision": r["revision"], "status": r["status"],
                 "text": r["text"], "sha256": r["sha256"], "created_at": r["created_at"]}
                for r in rows]


def _split_sql(script: str) -> list[str]:
    """Split the schema into statements, keeping trigger bodies intact."""
    statements: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        if not line.strip() and not buf:
            continue
        buf.append(line)
        candidate = "\n".join(buf).strip()
        if candidate.endswith(";") and sqlite3.complete_statement(candidate):
            statements.append(candidate)
            buf = []
    if "\n".join(buf).strip():
        raise StoreError("incomplete SQL in schema")
    return statements


# --------------------------------------------------------------------------- #
# Self-test (synthetic data, temporary database)
# --------------------------------------------------------------------------- #
def _self_test() -> int:
    def check(cond: bool, msg: str) -> None:
        if not cond:
            raise AssertionError(msg)

    def expect(exc: type[BaseException], fn: Any, *a: Any, **kw: Any) -> BaseException:
        try:
            fn(*a, **kw)
        except exc as e:
            return e
        raise AssertionError(f"expected {exc.__name__} from {getattr(fn, '__name__', fn)}")

    synthetic = {"segments": [
        {"speaker": "Speaker A", "text": "Synthetic opening line.", "start": 0, "end": 1.5},
        {"speaker": "Speaker B", "text": "Synthetic reply.", "start": 1.5, "end": 3.0},
    ]}

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "selftest.sqlite3")
        with Store(db_path) as s:
            # Meetings
            m = s.create("  Synthetic Sync  ", "2026-01-15")
            check(m["title"] == "Synthetic Sync", "title trimmed")
            m2 = s.create("Synthetic Review", date(2026, 2, 1))
            listed = s.list_meetings()
            check([x["id"] for x in listed] == [m2["id"], m["id"]], "list ordered by date desc")
            check(s.get(m["id"])["minutes"] is None, "no minutes initially")

            # Input validation
            expect(ValidationError, s.create, "", "2026-01-01")
            expect(ValidationError, s.create, "x", "2026-13-01")
            expect(ValidationError, s.create, "x", datetime(2026, 1, 1))
            expect(ValidationError, s.get, "not-a-uuid")
            expect(NotFoundError, s.get, str(uuid.uuid4()))
            expect(ValidationError, s.import_transcript, m["id"], "email", "x", synthetic)
            expect(ValidationError, s.import_transcript, m["id"], "live", None, synthetic)
            expect(ValidationError, s.import_transcript, m["id"], "live", "s1", {"segments": []})
            expect(ValidationError, s.import_transcript, m["id"], "live", "s1",
                   {"segments": [{"text": "x", "start": 2, "end": 1}]})
            expect(ValidationError, s.import_transcript, m["id"], "live", "s1",
                   {"segments": [{"text": "x", "start": float("nan")}]})
            expect(ValidationError, s.import_transcript, m["id"], "live", "s1",
                   {"segments": [{"text": "x", "bogus": 1}]})
            expect(NotFoundError, s.import_transcript, str(uuid.uuid4()), "live", "s1", synthetic)

            # Transcript import + dedup
            t1 = s.import_transcript(m["id"], "live", "session-001", synthetic)
            check(t1["created"] and t1["version"] == 1, "first import is v1")
            t1b = s.import_transcript(m["id"], "live", "session-001",
                                      json.loads(json.dumps(synthetic)))
            check(not t1b["created"] and t1b["version_id"] == t1["version_id"], "dedup same content")
            t2 = s.import_transcript(m["id"], "batch", "session-001", synthetic)
            check(t2["created"] and t2["version"] == 2, "different source -> new version")
            t3 = s.import_transcript(m["id"], "manual", None,
                                     {"segments": [{"text": "Manually typed synthetic note."}]})
            check(t3["version"] == 3, "manual import without source_id")
            t_other = s.import_transcript(m2["id"], "live", "session-001", synthetic)
            check(t_other["created"] and t_other["version"] == 1, "dedup is per meeting")

            latest = s.transcript(m["id"])
            check(latest["version_id"] == t3["version_id"], "latest transcript")
            v1 = s.transcript(m["id"], t1["version_id"])
            check(v1["payload"]["segments"][0]["start"] == 0.0, "payload round-trip normalized")
            check(v1["segment_count"] == 2 and v1["source"] == "live", "transcript metadata")
            expect(NotFoundError, s.transcript, m2["id"], t1["version_id"])
            expect(NotFoundError, s.transcript, s.create("Empty", "2026-03-01")["id"])
            check(len(s.transcript_versions(m["id"])) == 3, "three versions listed")

            # Minutes with optimistic concurrency
            expect(StateError, s.approve_minutes, m["id"], 0)
            r1 = s.save_minutes(m["id"], "Draft synthetic minutes.", 0)
            check(r1["revision"] == 1 and r1["status"] == "draft", "first draft")
            e = expect(ConflictError, s.save_minutes, m["id"], "Stale edit.", 0)
            check(isinstance(e, ConflictError) and e.actual == 1, "conflict reports current")
            r2 = s.save_minutes(m["id"], "Revised synthetic minutes.", 1)
            check(r2["revision"] == 2, "second draft")
            expect(ConflictError, s.approve_minutes, m["id"], 1)
            a = s.approve_minutes(m["id"], 2)
            check(a["revision"] == 3 and a["status"] == "approved", "approved")
            expect(StateError, s.approve_minutes, m["id"], 3)
            expect(ValidationError, s.save_minutes, m["id"], "   ", 3)
            expect(ValidationError, s.save_minutes, m["id"], "x", True)
            expect(ValidationError, s.save_minutes, m["id"], "x", -1)

            hist = s.minutes_history(m["id"])
            check([h["status"] for h in hist] == ["draft", "draft", "approved"], "history order")
            check(hist[2]["text"] == "Revised synthetic minutes.", "approval snapshots text")
            got = s.get(m["id"])
            check(got["minutes_revision"] == 3 and got["minutes"]["status"] == "approved",
                  "get reflects approval")
            check(got["transcript_versions"] == 3, "minutes separate from transcripts")

            # Immutability and integrity enforced at the database level
            raw = s._conn
            expect(sqlite3.IntegrityError, raw.execute,
                   "UPDATE transcript_versions SET payload = '{}' WHERE id = ?", (t1["version_id"],))
            expect(sqlite3.IntegrityError, raw.execute,
                   "DELETE FROM minutes_revisions WHERE meeting_id = ?", (m["id"],))
            expect(sqlite3.IntegrityError, raw.execute,
                   "UPDATE meetings SET minutes_revision = 99 WHERE id = ?", (m["id"],))
            expect(sqlite3.IntegrityError, raw.execute,
                   "INSERT INTO minutes_revisions VALUES (?, ?, 1, 'draft', 'x', ?, ?)",
                   (str(uuid.uuid4()), str(uuid.uuid4()), "0" * 64, _now()))

        # Persistence across reopen
        with Store(db_path) as s2:
            check(len(s2.list_meetings()) == 3, "data persisted")
            check(s2.get(m["id"])["minutes_revision"] == 3, "revision persisted")

    print("self-test passed")
    return 0


if __name__ == "__main__":
    sys.exit(_self_test())
