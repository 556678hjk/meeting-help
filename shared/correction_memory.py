"""Shared human transcript-correction memory for meeting-hub and audio-transcriber.

Stdlib only (sqlite3 + difflib). One local SQLite database is shared by both
apps; nothing here ever talks to the network, and rules are never sent to any
API or language model.

How it works
------------
* Learning happens only when an app hands over a *successfully saved* human
  transcript edit: ``learn(source_app, doc_key, scope, items)`` where each item
  is ``(seg_key, machine_segment, final_text)``.  ``machine_segment`` is the
  segment the machine produced (including any automatic corrections it
  received), so automatic corrections never teach themselves.
* Observations are *state*, keyed by (app, document, segment): saving the same
  edit twice changes nothing, and editing a segment again replaces the previous
  observation for that segment instead of adding a new one.
* Rule kinds, from most to least specific:
    - ``utterance``: the normalized whole segment matched exactly (one edit).
    - ``context``:   a small changed span plus up to 3 characters of context on
                     each side (one edit).
    - ``phrase``:    a short fragment without context; only derived when at
                     least two independent documents made the same correction
                     and nobody corrected the same fragment differently.
* Unsafe edits are never learned: numbers, punctuation/whitespace-only changes,
  large rewrites, long spans, 1-character fragments without context.
* Rules are applied in a single, non-recursive pass over the original text;
  the replaced text is never re-scanned.  Conflicting rules are not applied.
* Applied corrections are recorded on the segment (``asr_text`` keeps the
  original recognition, ``auto_corrections`` lists the minimal spans), so the
  UIs can show the original and undo.  Undoing (or overriding) an automatic
  correction is detected at the next save and recorded as a rejection, never
  as a new reverse rule; a different human fix is learned against the original.

The database path defaults to ``<repo>/data/correction-memory.sqlite3`` (ignored
by git) and can be overridden with the ``MEETING_CORRECTIONS_DB`` environment
variable (used by the tests).
"""
from __future__ import annotations

import copy
import difflib
import json
import logging
import os
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

__all__ = [
    "ENGINE", "ENV_VAR", "CorrectionMemoryError", "Memory", "memory", "db_path",
    "detect_scope", "normalize", "extract_signatures", "apply_text", "replay_payload",
    "prune_auto_corrections", "count_auto_corrections",
]

ENGINE = "correction-memory/1"
ENV_VAR = "MEETING_CORRECTIONS_DB"
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "correction-memory.sqlite3"

CONTEXT = 3            # characters of context stored on each side of a change
MIN_CONTEXT_TOTAL = 3  # a context rule needs at least this much context in total
MIN_PATTERN = 4        # left + old + right must be at least this long
MAX_CORE = 20          # longer changed spans are treated as rewrites
MAX_UTTERANCE = 40     # longer segments never become whole-utterance rules (privacy)
MIN_UTTERANCE = 4      # normalized characters
MIN_SIMILARITY = 0.6   # below this the edit is a rewrite, not a correction
MAX_HUNKS = 4          # more separate changes in one segment = rewrite
PHRASE_MIN_DOCS = 2    # independent documents required for a phrase rule
PHRASE_MAX_LEN_DIFF = 2
KINDS = ("utterance", "context", "phrase")
SCOPES = ("zh", "en")

log = logging.getLogger(__name__)


class CorrectionMemoryError(Exception):
    """The correction database could not be used (locked, corrupt, unwritable...)."""


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #
_CN_NUMERALS = set("零〇一二三四五六七八九十百千萬万億亿兩两壹貳贰參叁肆伍陸陆柒捌玖拾佰仟")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_sep(ch: str) -> bool:
    """Whitespace, punctuation or symbol."""
    return ch.isspace() or unicodedata.category(ch)[0] in "PSZ"


def normalize(text: str) -> str:
    """NFKC, casefold, and drop whitespace/punctuation (for whole-utterance matching)."""
    t = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(ch for ch in t if not _is_sep(ch))


def _strip_seps(text: str) -> str:
    return "".join(ch for ch in text if not _is_sep(ch))


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return 0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2FA1F


def _is_word(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def detect_scope(language: Any, texts: Iterable[str] = ()) -> str:
    """'zh' or 'en'.  Uses the language hint when it is explicit, else the text."""
    lang = str(language or "").strip().lower()
    if lang.startswith("zh") or lang in {"chinese", "cmn", "yue", "mandarin"}:
        return "zh"
    if lang.startswith("en") or lang == "english":
        return "en"
    sample = "".join(t for t in texts if isinstance(t, str))[:20000]
    cjk = sum(1 for ch in sample if _is_cjk(ch))
    letters = sum(1 for ch in sample if ch.isalpha())
    return "zh" if letters and cjk / letters >= 0.3 else "en"


def _numberish(old: str, new: str) -> bool:
    """Any digit, or a change that touches Chinese numerals."""
    if any(unicodedata.category(ch)[0] == "N" for ch in old + new):
        return True
    changed = set(old) ^ set(new)
    return any(ch in _CN_NUMERALS for ch in changed)


# --------------------------------------------------------------------------- #
# Learning: turn (machine text, human text) into rule signatures
# --------------------------------------------------------------------------- #
def _hunks(before: str, after: str) -> tuple[float, list[list[int]]]:
    sm = difflib.SequenceMatcher(None, before, after, autojunk=False)
    raw: list[list[int]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        # Latin text: widen to whole words so "teh" -> "the", not "eh" -> "he".
        first = (before[i1:i2] or after[j1:j2])[:1]
        last = (before[i1:i2] or after[j1:j2])[-1:]
        if first and _is_word(first):
            while i1 > 0 and j1 > 0 and _is_word(before[i1 - 1]) and before[i1 - 1] == after[j1 - 1]:
                i1 -= 1
                j1 -= 1
        if last and _is_word(last):
            while i2 < len(before) and j2 < len(after) and _is_word(before[i2]) and before[i2] == after[j2]:
                i2 += 1
                j2 += 1
        raw.append([i1, i2, j1, j2])
    merged: list[list[int]] = []
    for h in raw:
        # Changes separated by fewer than 2 unchanged characters form one edit.
        if merged and h[0] - merged[-1][1] < 2 and h[2] - merged[-1][3] < 2:
            merged[-1][1] = max(merged[-1][1], h[1])
            merged[-1][3] = max(merged[-1][3], h[3])
        else:
            merged.append(h)
    return sm.ratio(), merged


def _basic_ok(old: str, new: str) -> bool:
    if old == new:
        return False
    if _strip_seps(old) == _strip_seps(new):  # punctuation / spacing only
        return False
    if len(old) > MAX_CORE or len(new) > MAX_CORE:
        return False
    return not _numberish(old, new)


def _phrase_ok(old: str, new: str, scope: str, before: str, i1: int, i2: int) -> bool:
    if not _basic_ok(old, new):
        return False
    if any(_is_sep(ch) and not (scope == "en" and ch == " ") for ch in old + new):
        return False
    if old != old.strip() or new != new.strip():
        return False
    if len(old) < 2 or len(new) < 2 or abs(len(old) - len(new)) > PHRASE_MAX_LEN_DIFF:
        return False
    if old in new:  # would match again inside its own replacement
        return False
    if scope == "en":
        if (i1 > 0 and _is_word(before[i1 - 1])) or (i2 < len(before) and _is_word(before[i2])):
            return False
    return True


def extract_signatures(before: str, after: str, scope: str) -> list[dict[str, str]]:
    """Safe rule signatures for one human edit of one segment (may be empty)."""
    before = (before or "").strip()
    after = (after or "").strip()
    if not before or not after or before == after:
        return []
    ratio, hunks = _hunks(before, after)
    if ratio < MIN_SIMILARITY or not hunks or len(hunks) > MAX_HUNKS:
        return []
    pieces = [(before[i1:i2], after[j1:j2], i1, i2) for i1, i2, j1, j2 in hunks]
    # Any unsafe change (numbers, long rewrite) blocks the whole segment.
    if any(_numberish(o, n) or len(o) > MAX_CORE or len(n) > MAX_CORE for o, n, _, _ in pieces):
        return []
    real = [(o, n, i1, i2) for o, n, i1, i2 in pieces if _strip_seps(o) != _strip_seps(n)]
    if not real:
        return []  # punctuation-only edit
    sigs: list[dict[str, str]] = []
    nb = normalize(before)
    if MIN_UTTERANCE <= len(nb) and len(before) <= MAX_UTTERANCE and nb != normalize(after):
        sigs.append({"kind": "utterance", "match_key": nb, "left": "", "old": before,
                     "right": "", "new": after})
    for old, new, i1, i2 in real:
        if not _basic_ok(old, new):
            continue
        left, right = before[max(0, i1 - CONTEXT):i1], before[i2:i2 + CONTEXT]
        pattern_old, pattern_new = left + old + right, left + new + right
        if (len(left) + len(right) >= MIN_CONTEXT_TOTAL and len(pattern_old) >= MIN_PATTERN
                and pattern_old not in pattern_new and _strip_seps(pattern_old)):
            sigs.append({"kind": "context", "match_key": left + "\x1f" + old + "\x1f" + right,
                         "left": left, "old": old, "right": right, "new": new})
        phrases = [(old, new, i1, i2)]
        if scope == "zh" and len(old) == 1 and len(new) == 1 and _is_cjk(old) and _is_cjk(new):
            # One-character homophone: candidate two-character phrases with each neighbour.
            # Only the one that independent documents agree on can ever become a rule.
            if i1 > 0 and _is_cjk(before[i1 - 1]):
                phrases.append((before[i1 - 1] + old, before[i1 - 1] + new, i1 - 1, i2))
            if i2 < len(before) and _is_cjk(before[i2]):
                phrases.append((old + before[i2], new + before[i2], i1, i2 + 1))
        for p_old, p_new, p1, p2 in phrases:
            if _phrase_ok(p_old, p_new, scope, before, p1, p2):
                sigs.append({"kind": "phrase", "match_key": p_old, "left": "", "old": p_old,
                             "right": "", "new": p_new})
    return sigs


# --------------------------------------------------------------------------- #
# Applying rules (pure functions)
# --------------------------------------------------------------------------- #
def apply_text(text: str, rules: list[dict[str, Any]], scope: str = "zh") -> tuple[str, list[dict[str, Any]]]:
    """Apply applicable rules once, without re-scanning replaced text.

    Returns (new_text, corrections) where each correction records the minimal
    changed span: rule_id, kind, pos (index in the original text), old, new,
    left/right (up to 3 characters of surrounding original text).
    """
    if not isinstance(text, str) or not text.strip():
        return text, []
    key = normalize(text)
    for r in rules:
        if r["kind"] == "utterance" and r["match_key"] == key and r["new"].strip():
            # Keep this segment's own leading/trailing spacing and punctuation.
            lead, _, trail = _edges(text)
            new_text = lead + _edges(r["new"])[1] + trail
            return new_text, [{"rule_id": r["id"], "kind": "utterance", "pos": 0, "old": text,
                               "new": new_text, "left": "", "right": ""}]
    cands: list[tuple[int, int, int, int, dict[str, Any]]] = []
    for r in rules:
        if r["kind"] == "context":
            pattern = r["left"] + r["old"] + r["right"]
            idx = text.find(pattern)
            while idx != -1:
                s = idx + len(r["left"])
                cands.append((0, -len(pattern), s, s + len(r["old"]), r))
                idx = text.find(pattern, idx + 1)
        elif r["kind"] == "phrase":
            idx = text.find(r["old"])
            while idx != -1:
                s, e = idx, idx + len(r["old"])
                bounded = scope != "en" or ((s == 0 or not _is_word(text[s - 1]))
                                            and (e == len(text) or not _is_word(text[e])))
                if bounded:
                    cands.append((1, -len(r["old"]), s, e, r))
                idx = text.find(r["old"], idx + 1)
    cands.sort(key=lambda c: (c[0], c[1], c[2]))
    chosen: list[tuple[int, int, dict[str, Any]]] = []
    for _, _, s, e, r in cands:
        if any(s < ce and cs < e or s == cs or (s == e and cs < s < ce) or (cs == ce and s < cs < e)
               for cs, ce, _ in chosen):
            continue
        chosen.append((s, e, r))
    if not chosen:
        return text, []
    chosen.sort(key=lambda c: c[0])
    out, last, corrections = [], 0, []
    for s, e, r in chosen:
        out.append(text[last:s])
        out.append(r["new"])
        corrections.append({"rule_id": r["id"], "kind": r["kind"], "pos": s, "old": text[s:e],
                            "new": r["new"], "left": text[max(0, s - CONTEXT):s],
                            "right": text[e:e + CONTEXT]})
        last = e
    out.append(text[last:])
    new_text = "".join(out)
    if not new_text.strip():
        return text, []
    return new_text, corrections


def _valid_corrections(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    out = []
    for ac in value:
        if (isinstance(ac, dict) and isinstance(ac.get("rule_id"), int) and not isinstance(ac.get("rule_id"), bool)
                and isinstance(ac.get("pos"), int) and all(isinstance(ac.get(k), str) for k in ("old", "new", "left", "right"))
                and ac.get("kind") in KINDS):
            out.append(ac)
    return out


def _edges(text: str) -> tuple[str, str, str]:
    """(leading separators, core, trailing separators)."""
    i, j = 0, len(text)
    while i < j and _is_sep(text[i]):
        i += 1
    while j > i and _is_sep(text[j - 1]):
        j -= 1
    return text[:i], text[i:j], text[j:]


def _present(ac: dict[str, Any], final: str) -> bool:
    """Is this automatic correction still in the human's text?

    False means the human undid it or replaced it with something else; both
    count as a rejection.  For a whole-utterance correction only its changed
    spans (with context) must survive, so edits elsewhere do not reject it.
    """
    if ac["kind"] != "utterance":
        return (ac["left"] + ac["new"] + ac["right"]) in final
    old, new = ac["old"], ac["new"]
    if normalize(final) == normalize(new):
        return True
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    spans = [new[max(0, j1 - CONTEXT):j2 + CONTEXT] for tag, _, _, j1, j2 in sm.get_opcodes() if tag != "equal"]
    return bool(spans) and all(sp in final for sp in spans)


def _rebuild(asr: str, corrections: list[dict[str, Any]]) -> str | None:
    """ASR text with the given corrections applied (None if spans do not line up)."""
    out, last = [], 0
    for ac in sorted(corrections, key=lambda a: a["pos"]):
        if ac["kind"] == "utterance":
            return ac["new"] if len(corrections) == 1 else None
        s = ac["pos"]
        if s < last or asr[s:s + len(ac["old"])] != ac["old"]:
            return None
        out.append(asr[last:s])
        out.append(ac["new"])
        last = s + len(ac["old"])
    out.append(asr[last:])
    return "".join(out)


def prune_auto_corrections(segment: dict[str, Any], new_text: str) -> None:
    """After a human edit, keep only automatic corrections still present in the text.

    ``asr_text`` (the original recognition) is always kept for audit.
    """
    acs = _valid_corrections(segment.get("auto_corrections"))
    keep = [ac for ac in acs if _present(ac, new_text)]
    if keep:
        segment["auto_corrections"] = keep
    else:
        segment.pop("auto_corrections", None)


def count_auto_corrections(payload: dict[str, Any]) -> int:
    return sum(len(_valid_corrections(s.get("auto_corrections")))
               for s in payload.get("segments") or [] if isinstance(s, dict))


def replay_payload(payload: dict[str, Any], prior: dict[str, Any]) -> dict[str, Any]:
    """Re-import of an already ingested source: reuse exactly the corrections it got.

    Never consults the current rules, so re-importing a source cannot pick up a
    rule learned in the meantime or correct a segment twice.  A prior version
    without the engine marker (ingested before this feature) gets nothing.
    """
    out = copy.deepcopy(payload)
    marker = prior.get("auto_correction") if isinstance(prior, dict) else None
    if not isinstance(marker, dict):
        return out
    prior_segs = prior.get("segments") or []
    for i, s in enumerate(out.get("segments") or []):
        p = prior_segs[i] if i < len(prior_segs) else None
        if (isinstance(s, dict) and isinstance(p, dict) and _valid_corrections(p.get("auto_corrections"))
                and isinstance(p.get("asr_text"), str) and p["asr_text"] == s.get("text")):
            s["asr_text"] = p["asr_text"]
            s["text"] = p["text"]
            s["auto_corrections"] = copy.deepcopy(p["auto_corrections"])
    out["auto_correction"] = copy.deepcopy(marker)
    return out


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK (kind IN ('utterance','context','phrase')),
        scope TEXT NOT NULL CHECK (scope IN ('zh','en')),
        match_key TEXT NOT NULL,
        left_ctx TEXT NOT NULL DEFAULT '',
        old TEXT NOT NULL,
        right_ctx TEXT NOT NULL DEFAULT '',
        new TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
        deleted INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0,1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (kind, scope, match_key, new))""",
    """CREATE TABLE IF NOT EXISTS observations (
        source_app TEXT NOT NULL, doc_key TEXT NOT NULL, seg_key TEXT NOT NULL,
        kind TEXT NOT NULL, scope TEXT NOT NULL, match_key TEXT NOT NULL,
        left_ctx TEXT NOT NULL, old TEXT NOT NULL, right_ctx TEXT NOT NULL, new TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (source_app, doc_key, seg_key, kind, match_key, new))""",
    "CREATE INDEX IF NOT EXISTS idx_obs_sig ON observations (kind, scope, match_key, new)",
    "CREATE INDEX IF NOT EXISTS idx_obs_old ON observations (scope, old)",
    """CREATE TABLE IF NOT EXISTS applications (
        rule_id INTEGER NOT NULL, source_app TEXT NOT NULL, doc_key TEXT NOT NULL,
        seg_key TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (rule_id, source_app, doc_key, seg_key))""",
    """CREATE TABLE IF NOT EXISTS rejections (
        rule_id INTEGER NOT NULL, source_app TEXT NOT NULL, doc_key TEXT NOT NULL,
        seg_key TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (rule_id, source_app, doc_key, seg_key))""",
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL,
        source_app TEXT NOT NULL DEFAULT '', doc_key TEXT NOT NULL DEFAULT '',
        rule_id INTEGER, detail TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TRIGGER IF NOT EXISTS events_append_only_u BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS events_append_only_d BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END""",
]
SCHEMA_VERSION = 1


def db_path(path: str | os.PathLike[str] | None = None) -> Path:
    return Path(path or os.environ.get(ENV_VAR) or DEFAULT_PATH)


def _check_key(value: Any, name: str, limit: int = 300) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"{name} must be a non-empty string of at most {limit} characters")
    return value


class Memory:
    """Shared correction memory backed by one SQLite file (safe across processes)."""

    def __init__(self, path: str | os.PathLike[str] | None = None, timeout: float = 10.0) -> None:
        self.path = db_path(path)
        self.timeout = timeout
        self._init_lock = threading.Lock()
        self._ready = False

    # -- connection handling --------------------------------------------- #
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=self.timeout, isolation_level=None,
                               check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
            # Switching to WAL needs an exclusive lock and does not wait on busy_timeout,
            # so two apps opening a brand-new file at once must retry briefly.
            deadline = time.monotonic() + self.timeout
            while str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.OperationalError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            conn.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            conn.close()
            raise
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._ready:
            return
        with self._init_lock:
            if self._ready:
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise CorrectionMemoryError("訂正資料庫版本較新，請更新程式")
                for stmt in _SCHEMA:
                    conn.execute(stmt)
                if version < SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            self._ready = True

    @contextmanager
    def _tx(self, write: bool = True) -> Iterator[sqlite3.Connection]:
        try:
            conn = self._connect()
        except (sqlite3.Error, OSError) as e:
            raise CorrectionMemoryError(f"無法開啟訂正資料庫：{type(e).__name__}") from e
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        except sqlite3.Error as e:
            raise CorrectionMemoryError(f"訂正資料庫暫時無法使用：{type(e).__name__}") from e
        finally:
            conn.close()

    @staticmethod
    def _event(c: sqlite3.Connection, action: str, source_app: str = "", doc_key: str = "",
               rule_id: int | None = None, **detail: Any) -> None:
        c.execute("INSERT INTO events (at, action, source_app, doc_key, rule_id, detail) VALUES (?,?,?,?,?,?)",
                  (_now(), action, source_app, doc_key, rule_id, json.dumps(detail, ensure_ascii=False)))

    # -- rule status -------------------------------------------------------- #
    def _rules(self, c: sqlite3.Connection, scope: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT r.*, "
               " (SELECT COUNT(DISTINCT CASE WHEN o.doc_key LIKE 'audio:%' THEN o.doc_key ELSE o.source_app || char(31) || o.doc_key END) FROM observations o"
               "   WHERE o.kind=r.kind AND o.scope=r.scope AND o.match_key=r.match_key AND o.new=r.new) AS support,"
               " (SELECT COUNT(*) FROM applications a WHERE a.rule_id=r.id) AS applied,"
               " (SELECT COUNT(*) FROM rejections j WHERE j.rule_id=r.id) AS rejected"
               " FROM rules r WHERE r.deleted=0" + (" AND r.scope=?" if scope else "") + " ORDER BY r.updated_at DESC, r.id DESC")
        rows = [dict(r) for r in c.execute(sql, (scope,) if scope else ())]
        # Evidence of a *different* correction for the same phrase anywhere blocks phrase rules.
        phrase_olds = {(r["scope"], r["old"]) for r in rows if r["kind"] == "phrase"}
        rivals: dict[tuple[str, str], set[str]] = {}
        for sc, old in phrase_olds:
            rivals[(sc, old)] = {x[0] for x in c.execute(
                "SELECT DISTINCT new FROM observations WHERE scope=? AND old=? AND kind IN ('phrase','context')",
                (sc, old))}
        for r in rows:
            r["min_support"] = PHRASE_MIN_DOCS if r["kind"] == "phrase" else 1
            # Any enabled human evidence competes, even if it was later undone somewhere:
            # disagreeing humans mean "conflict" until the user disables or deletes one.
            r["live"] = bool(r["enabled"] and r["support"] >= 1)
        groups: dict[tuple[str, str, str], set[str]] = {}
        for r in rows:
            if r["live"]:
                groups.setdefault((r["kind"], r["scope"], r["match_key"]), set()).add(r["new"])
        # Context rules for the same fragment whose contexts can match the same place
        # (one context extends the other) but disagree on the replacement conflict too.
        by_old: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in rows:
            if r["live"] and r["kind"] == "context":
                by_old.setdefault((r["scope"], r["old"]), []).append(r)
        context_conflicts: set[int] = set()
        for same in by_old.values():
            for a in same:
                for b in same:
                    if (a["new"] != b["new"]
                            and (a["left_ctx"].endswith(b["left_ctx"]) or b["left_ctx"].endswith(a["left_ctx"]))
                            and (a["right_ctx"].startswith(b["right_ctx"]) or b["right_ctx"].startswith(a["right_ctx"]))):
                        context_conflicts.update((a["id"], b["id"]))
        for r in rows:
            conflict = len(groups.get((r["kind"], r["scope"], r["match_key"]), set())) > 1
            conflict = conflict or r["id"] in context_conflicts
            if r["kind"] == "phrase" and rivals.get((r["scope"], r["old"]), set()) - {r["new"]}:
                conflict = True
            if not r["enabled"]:
                status = "disabled"
            elif r["support"] < r["min_support"]:
                status = "inactive"
            elif r["rejected"] >= r["support"]:
                status = "rejected"
            elif conflict:
                status = "conflict"
            else:
                status = "active"
            r["status"] = status
        return rows

    @staticmethod
    def _public(r: dict[str, Any]) -> dict[str, Any]:
        return {"id": r["id"], "kind": r["kind"], "scope": r["scope"], "old": r["old"], "new": r["new"],
                "left": r["left_ctx"], "right": r["right_ctx"], "enabled": bool(r["enabled"]),
                "status": r["status"], "support": r["support"], "applied": r["applied"],
                "rejected": r["rejected"], "created_at": r["created_at"], "updated_at": r["updated_at"]}

    def list_rules(self) -> list[dict[str, Any]]:
        with self._tx(write=False) as c:
            return [self._public(r) for r in self._rules(c)]

    def active_rules(self, scope: str) -> list[dict[str, Any]]:
        if scope not in SCOPES:
            raise ValueError("unknown scope")
        with self._tx(write=False) as c:
            return self._active(c, scope)

    def _active(self, c: sqlite3.Connection, scope: str) -> list[dict[str, Any]]:
        return [{"id": r["id"], "kind": r["kind"], "match_key": r["match_key"], "left": r["left_ctx"],
                 "old": r["old"], "right": r["right_ctx"], "new": r["new"]}
                for r in self._rules(c, scope) if r["status"] == "active"]

    def set_enabled(self, rule_id: int, enabled: bool) -> dict[str, Any]:
        if isinstance(rule_id, bool) or not isinstance(rule_id, int) or not isinstance(enabled, bool):
            raise ValueError("invalid rule update")
        with self._tx() as c:
            cur = c.execute("UPDATE rules SET enabled=?, updated_at=? WHERE id=? AND deleted=0",
                            (int(enabled), _now(), rule_id))
            if cur.rowcount != 1:
                raise KeyError(rule_id)
            self._event(c, "enable" if enabled else "disable", rule_id=rule_id)
            return next(self._public(r) for r in self._rules(c) if r["id"] == rule_id)

    def delete_rule(self, rule_id: int) -> None:
        """Soft delete: the rule disappears and the same correction is not learned again."""
        if isinstance(rule_id, bool) or not isinstance(rule_id, int):
            raise ValueError("invalid rule id")
        with self._tx() as c:
            cur = c.execute("UPDATE rules SET deleted=1, enabled=0, updated_at=? WHERE id=? AND deleted=0",
                            (_now(), rule_id))
            if cur.rowcount != 1:
                raise KeyError(rule_id)
            self._event(c, "delete", rule_id=rule_id)

    # -- ingestion ---------------------------------------------------------- #
    def apply_payload(self, payload: dict[str, Any], *, source_app: str, doc_key: str,
                      seg_prefix: str = "", language: Any = None) -> dict[str, Any]:
        """Return a corrected copy of a freshly recognized transcript payload.

        Segments that already carry ``auto_corrections`` are left alone, and the
        payload gets an ``auto_correction`` marker so downstream importers know
        it has been processed (and must not apply rules again).
        """
        _check_key(source_app, "source_app", 40)
        _check_key(doc_key, "doc_key")
        if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
            raise ValueError("payload requires segments")
        out = copy.deepcopy(payload)
        if isinstance(out.get("auto_correction"), dict):
            return out
        segs = out["segments"]
        scope = detect_scope(language if language is not None else out.get("language"),
                             (s.get("text", "") for s in segs if isinstance(s, dict)))
        rules = self.active_rules(scope)
        applied: list[tuple[int, str]] = []
        total = 0
        for i, s in enumerate(segs):
            if not isinstance(s, dict) or not isinstance(s.get("text"), str) or s.get("auto_corrections"):
                continue
            new_text, acs = apply_text(s["text"], rules, scope)
            if acs:
                s["asr_text"] = s["text"]
                s["text"] = new_text
                s["auto_corrections"] = acs
                total += len(acs)
                applied += [(ac["rule_id"], seg_prefix + str(i)) for ac in acs]
        out["auto_correction"] = {"engine": ENGINE, "scope": scope, "applied": total}
        if applied:
            with self._tx() as c:
                now = _now()
                c.executemany("INSERT OR IGNORE INTO applications VALUES (?,?,?,?,?)",
                              [(rid, source_app, doc_key, seg, now) for rid, seg in applied])
                self._event(c, "apply", source_app, doc_key, applied=total)
        return out

    # -- learning ----------------------------------------------------------- #
    def learn(self, source_app: str, doc_key: str, scope: str,
              items: Iterable[tuple[str, dict[str, Any], str]]) -> dict[str, int]:
        """Record successfully saved human text edits.

        items: (seg_key, machine_segment, final_text).  Idempotent: repeating
        the same save changes nothing.  Speaker names, summaries and AI-polished
        text must not be passed here.
        """
        _check_key(source_app, "source_app", 40)
        _check_key(doc_key, "doc_key")
        if scope not in SCOPES:
            raise ValueError("unknown scope")
        prepared = []
        for seg_key, base, final in items:
            _check_key(seg_key, "seg_key", 200)
            if not isinstance(base, dict) or not isinstance(final, str):
                continue
            machine = base.get("text") if isinstance(base.get("text"), str) else ""
            acs = _valid_corrections(base.get("auto_corrections"))
            asr = base.get("asr_text") if isinstance(base.get("asr_text"), str) else machine
            rejected = [ac for ac in acs if not _present(ac, final)]
            kept = [ac for ac in acs if ac not in rejected]
            learn_base = machine
            if acs:
                rebuilt = _rebuild(asr, kept)
                learn_base = rebuilt if rebuilt is not None else machine
            sigs = extract_signatures(learn_base, final, scope)
            prepared.append((seg_key, acs, rejected, sigs, asr, final))

        summary = {"learned": 0, "forgotten": 0, "rejected": 0, "segments": 0}
        with self._tx() as c:
            now = _now()
            touched_phrases: set[tuple[str, str]] = set()
            active: list[dict[str, Any]] | None = None
            for seg_key, acs, rejected, sigs, asr, final in prepared:
                rej_ids = {ac["rule_id"] for ac in rejected}
                if rejected:
                    # Undo of an automatic correction: rules that would make the same change to
                    # this original text (e.g. the context rule behind a whole-utterance rule)
                    # are rejected for this segment too.
                    if active is None:
                        active = [r for r in self._active(c, scope) if r["kind"] != "utterance"]
                    _, shadow = apply_text(asr, active, scope)
                    rej_ids |= {ac["rule_id"] for ac in shadow if not _present(ac, final)}
                for rid in rej_ids:
                    cur = c.execute("INSERT OR IGNORE INTO rejections VALUES (?,?,?,?,?)",
                                    (rid, source_app, doc_key, seg_key, now))
                    summary["rejected"] += cur.rowcount
                for ac in acs:
                    if ac["rule_id"] not in rej_ids:  # restored by the user: no longer a rejection
                        c.execute("DELETE FROM rejections WHERE rule_id=? AND source_app=? AND doc_key=? AND seg_key=?",
                                  (ac["rule_id"], source_app, doc_key, seg_key))
                existing = {(r["kind"], r["match_key"], r["new"]) for r in c.execute(
                    "SELECT kind, match_key, new FROM observations WHERE source_app=? AND doc_key=? AND seg_key=?",
                    (source_app, doc_key, seg_key))}
                wanted = {(s["kind"], s["match_key"], s["new"]) for s in sigs}
                if existing == wanted:
                    continue
                summary["segments"] += 1
                for kind, mk, _new in existing | wanted:
                    if kind == "phrase":
                        touched_phrases.add((mk, _new))
                c.execute("DELETE FROM observations WHERE source_app=? AND doc_key=? AND seg_key=?",
                          (source_app, doc_key, seg_key))
                summary["forgotten"] += len(existing - wanted)
                summary["learned"] += len(wanted - existing)
                for s in sigs:
                    c.execute("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (source_app, doc_key, seg_key, s["kind"], scope, s["match_key"],
                               s["left"], s["old"], s["right"], s["new"], now))
                    if s["kind"] != "phrase":
                        self._upsert_rule(c, s, scope, now)
            for old, new in touched_phrases:
                docs = c.execute(
                    "SELECT COUNT(DISTINCT CASE WHEN doc_key LIKE 'audio:%' THEN doc_key ELSE source_app || char(31) || doc_key END) FROM observations"
                    " WHERE kind='phrase' AND scope=? AND match_key=? AND new=?", (scope, old, new)).fetchone()[0]
                if docs >= PHRASE_MIN_DOCS:
                    self._upsert_rule(c, {"kind": "phrase", "match_key": old, "left": "", "old": old,
                                          "right": "", "new": new}, scope, now)
            if summary["segments"] or summary["rejected"]:
                self._event(c, "learn", source_app, doc_key, **summary)
        return summary

    @staticmethod
    def _upsert_rule(c: sqlite3.Connection, s: dict[str, str], scope: str, now: str) -> None:
        cur = c.execute(
            "INSERT OR IGNORE INTO rules (kind, scope, match_key, left_ctx, old, right_ctx, new, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (s["kind"], scope, s["match_key"], s["left"], s["old"], s["right"], s["new"], now, now))
        if not cur.rowcount:  # existing (possibly deleted: stays deleted)
            c.execute("UPDATE rules SET updated_at=? WHERE kind=? AND scope=? AND match_key=? AND new=? AND deleted=0",
                      (now, s["kind"], scope, s["match_key"], s["new"]))


_instances: dict[str, Memory] = {}
_instances_lock = threading.Lock()


def memory() -> Memory:
    """Process-wide Memory for the configured path (re-reads the env override)."""
    key = str(db_path())
    with _instances_lock:
        if key not in _instances:
            _instances[key] = Memory(key)
        return _instances[key]
