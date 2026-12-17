from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.schemas.models import Segment
from app.storage.store import SessionNotFound, TranscriptStore


@pytest.fixture
def store(tmp_path) -> TranscriptStore:
    return TranscriptStore(tmp_path)


def seg(i: int, text: str = "你好") -> Segment:
    return Segment(segment_id=f"S{i:03d}", start_time=i, end_time=i + 0.5, language="zh-TW", text=text)


def test_create_get_list(store, tmp_path):
    s = store.create("會議", "zh", "mock")
    files = list(tmp_path.glob(f"*_{s.session_id}.json"))
    assert len(files) == 1 and files[0].name[:10].count("-") == 2
    data = json.loads(files[0].read_text("utf-8"))
    assert data["schema_version"] == 1 and data["status"] == "recording" and data["segments"] == []
    assert store.get(s.session_id).title == "會議"
    assert [x.session_id for x in store.list()] == [s.session_id]


def test_default_title(store):
    assert store.create("  ", "auto", "mock").title.startswith("錄音 ")


def test_final_dedup_by_segment_id(store):
    s = store.create("", "zh", "mock")
    assert store.upsert_final(s.session_id, seg(1)) is True
    assert store.upsert_final(s.session_id, seg(1, "不同的字")) is False
    assert store.upsert_final(s.session_id, seg(2)) is True
    got = store.get(s.session_id).segments
    assert [x.segment_id for x in got] == ["S001", "S002"] and got[0].text == "你好"


def test_concurrent_writes_keep_every_segment(store):
    s = store.create("", "zh", "mock")
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: store.upsert_final(s.session_id, seg(i)), range(40)))
    assert len(store.get(s.session_id).segments) == 40
    assert not list(store.dir.glob("*.tmp"))  # 暫存檔都清掉了


@pytest.mark.parametrize("bad", ["../../etc/passwd", "..", "abc", "", "*", "00000000-0000-0000-0000-000000000000/../x"])
def test_invalid_ids_rejected(store, bad):
    with pytest.raises(SessionNotFound):
        store.get(bad)


def test_recover_interrupted_keeps_text(store):
    a = store.create("", "zh", "mock")
    b = store.create("", "zh", "mock")
    store.upsert_final(a.session_id, seg(1))
    store.set_status(b.session_id, "completed")
    assert store.recover_interrupted() == [a.session_id]
    got = store.get(a.session_id)
    assert got.status == "interrupted" and got.segments[0].text == "你好" and got.error


def test_corrupt_file_skipped(store):
    store.create("", "zh", "mock")
    (store.dir / "2026-01-01_broken.json").write_text("{not json", "utf-8")
    assert len(store.list()) == 1


def test_delete(store):
    s = store.create("", "zh", "mock")
    store.delete(s.session_id)
    with pytest.raises(SessionNotFound):
        store.get(s.session_id)
