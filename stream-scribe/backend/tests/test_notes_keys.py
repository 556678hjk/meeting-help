"""會議整理、下載資料包、OpenAI 金鑰設定（和 audio-transcriber 共用）。不連 OpenAI。"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import zipfile

import httpx
import pytest

from app import keys, notes
from app.exports import to_markdown
from app.recording import AudioRecorder, ffmpeg_exe
from app.schemas.models import Segment
from conftest import tone

KEY = "sk-proj-" + "a" * 48
KEY2 = "sk-proj-" + "b" * 48


def finished(c, provider="openai", texts=("我們下週要開會", "Let's review the model"), status="completed"):
    """直接在資料夾裡建立一場已經結束的錄音（不經過 WebSocket）。"""
    store = c.app.state.store
    s = store.create("週會 A/B", "auto", provider)
    for i, t in enumerate(texts):
        store.upsert_final(s.session_id, Segment(segment_id=f"S{i + 1:03d}", start_time=i * 5.0, end_time=i * 5.0 + 4,
                                                 language="en" if t.isascii() else "zh-TW", text=t,
                                                 translation=f"譯文{i + 1}" if i == 0 else None))
    store.set_status(s.session_id, status, duration=12.0)
    return s.session_id


def fake_summarize(calls):
    async def run(segments, key, model):
        calls.append((len(segments), key, model))
        return ({"purpose": "確認進度", "key_points": ["討論模型"], "conclusions": ["下週再開會"],
                 "todos": [{"text": "寄出報價單", "owner": "小明", "done": False}],
                 "model": model, "created_at": "2026-12-21T12:00:00Z", "segment_count": len(segments),
                 "elapsed_seconds": 1.2},
                {"requests": 1, "input_tokens": 500, "output_tokens": 80})
    return run


# ------------------------------------------------------------ 金鑰
def test_key_save_is_shared_and_takes_effect(make_client, settings):
    settings.shared_env_file.write_text("# 註解\nHF_TOKEN=hf_x\n", "utf-8")
    c = make_client()
    c.app.state.list_models = lambda key: asyncio.sleep(0, ["gpt-5.4-mini"])
    assert c.get("/api/settings/openai").json()["configured"] is False
    assert next(p for p in c.get("/api/info").json()["providers"] if p["id"] == "openai")["available"] is False

    assert c.put("/api/settings/openai", json={"api_key": "key_abc"}).status_code == 400  # Key ID 不是金鑰
    r = c.put("/api/settings/openai", json={"api_key": f"  {KEY}  "})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["configured"] and body["verified"] and KEY not in json.dumps(body) and body["masked"].endswith("aaaa")
    # 存在共用的 audio-transcriber/.env，其他設定保留
    text = settings.shared_env_file.read_text("utf-8")
    assert f"OPENAI_API_KEY={KEY}" in text and "HF_TOKEN=hf_x" in text and "# 註解" in text
    # 不用重新啟動就生效
    info = c.get("/api/info").json()
    assert next(p for p in info["providers"] if p["id"] == "openai")["available"] is True
    assert info["translation"]["available"] and info["notes"]["available"]
    assert info["openai_key"]["source"] == "audio-transcriber/.env（共用）"
    assert KEY not in json.dumps(info)

    # 自己的 .env 也有舊金鑰：一起換掉；清除時兩邊都刪
    settings.own_env_files[0].write_text(f"ASR_PROVIDER=openai\nOPENAI_API_KEY={KEY}\n", "utf-8")
    assert c.put("/api/settings/openai", json={"api_key": KEY2}).status_code == 200
    assert f"OPENAI_API_KEY={KEY2}" in settings.own_env_files[0].read_text("utf-8")
    assert settings.openai_api_key == KEY2
    assert c.delete("/api/settings/openai").json()["configured"] is False
    assert "OPENAI_API_KEY" not in settings.shared_env_file.read_text("utf-8")
    assert settings.own_env_files[0].read_text("utf-8") == "ASR_PROVIDER=openai\n"
    assert "HF_TOKEN=hf_x" in settings.shared_env_file.read_text("utf-8")


def test_key_rejected_by_openai_is_not_saved(make_client, settings):
    c = make_client()

    async def bad(key):
        raise keys.KeySettingError("OpenAI API 金鑰無效，請確認是否複製完整")
    c.app.state.list_models = bad
    r = c.put("/api/settings/openai", json={"api_key": KEY})
    assert r.status_code == 400 and "無效" in r.json()["detail"]
    assert not settings.shared_env_file.exists()


def test_key_saved_when_offline(make_client, settings):
    c = make_client()

    async def offline(key):
        raise httpx.ConnectError("no network")
    c.app.state.list_models = offline
    r = c.put("/api/settings/openai", json={"api_key": KEY})
    assert r.status_code == 200 and r.json()["verified"] is False
    assert settings.openai_api_key == KEY


def test_key_without_audio_transcriber_folder(settings, tmp_path):
    settings.shared_env_file = tmp_path / "missing" / ".env"
    keys.save_key(settings, KEY)
    assert not settings.shared_env_file.exists()
    assert f"OPENAI_API_KEY={KEY}" in settings.own_env_files[0].read_text("utf-8")
    assert settings.openai_api_key == KEY


def test_list_models_filters_chat_models():
    def handler(req):
        assert req.headers["authorization"] == f"Bearer {KEY}"
        return httpx.Response(200, json={"data": [{"id": i} for i in (
            "gpt-5.4-mini", "gpt-5.4", "gpt-live-transcribe", "text-embedding-3-small", "gpt-4o-2024-08-06", "o3")]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert asyncio.run(keys.list_models(KEY, client)) == ["gpt-5.4", "gpt-5.4-mini", "o3"]
    unauthorized = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    with pytest.raises(keys.KeySettingError):
        asyncio.run(keys.list_models(KEY, unauthorized))


# ------------------------------------------------------------ 會議整理
def test_notes_generate_edit_and_list(make_client, settings):
    settings.openai_api_key = KEY
    c = make_client()
    calls = []
    c.app.state.summarize = fake_summarize(calls)
    sid = finished(c)
    r = c.post(f"/api/sessions/{sid}/notes", json={})
    assert r.status_code == 200, r.text
    s = r.json()
    assert calls == [(2, KEY, settings.summary_model)]
    assert s["notes"]["purpose"] == "確認進度" and s["notes"]["todos"][0]["owner"] == "小明"
    assert s["usage"]["notes"] == {"requests": 1, "input_tokens": 500, "output_tokens": 80}
    assert c.get("/api/sessions").json()[0]["has_notes"] is True

    # 修改：勾選待辦、改文字。產生時的資訊（模型、時間）不能被瀏覽器改掉
    edited = {**s["notes"], "purpose": "確認施工進度", "model": "hacked", "todos": [
        {"text": "寄出報價單", "owner": "小明", "done": True}, {"text": "新增的", "owner": "", "done": False}]}
    r = c.put(f"/api/sessions/{sid}/notes", json=edited)
    assert r.status_code == 200
    n = c.get(f"/api/sessions/{sid}").json()["notes"]
    assert n["purpose"] == "確認施工進度" and n["todos"][0]["done"] is True and len(n["todos"]) == 2
    assert n["model"] == settings.summary_model and n["edited_at"]

    # 指定模型
    c.post(f"/api/sessions/{sid}/notes", json={"model": "gpt-5.4"})
    assert calls[-1][2] == "gpt-5.4"


def test_notes_errors(make_client, settings):
    settings.openai_api_key = ""
    c = make_client()
    sid = finished(c)
    r = c.post(f"/api/sessions/{sid}/notes", json={})
    assert r.status_code == 400 and "金鑰" in r.json()["detail"]
    assert c.put(f"/api/sessions/{sid}/notes", json={"purpose": "x"}).status_code == 404  # 還沒有整理
    empty = finished(c, texts=())
    settings.openai_api_key = KEY
    assert c.post(f"/api/sessions/{empty}/notes", json={}).status_code == 400

    async def boom(segments, key, model):
        raise notes.NotesError("OpenAI 帳戶額度不足")
    c.app.state.summarize = boom
    r = c.post(f"/api/sessions/{sid}/notes", json={})
    assert r.status_code == 502 and "額度" in r.json()["detail"]
    assert c.get(f"/api/sessions/{sid}").json()["notes"] is None
    assert c.post("/api/sessions/..%2Fx/notes", json={}).status_code == 404


def test_notes_refused_while_recording(make_client, settings):
    settings.openai_api_key = KEY
    c = make_client()
    sid = finished(c, status="recording")
    c.app.state.active.add(sid)
    assert c.post(f"/api/sessions/{sid}/notes", json={}).status_code == 409


def test_mock_session_gets_mock_notes_without_key(make_client, settings):
    settings.openai_api_key = ""
    c = make_client()
    sid = finished(c, provider="mock")
    n = c.post(f"/api/sessions/{sid}/notes", json={}).json()["notes"]
    assert n["model"] == "mock" and n["purpose"].startswith("【模擬】")


def test_summarize_chunks_and_merges():
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body["messages"])
        assert body["response_format"] == {"type": "json_object"}
        merge = "合併" in body["messages"][0]["content"]
        out = ({"purpose": "整場", "key_points": ["a", " ", "b"], "conclusions": [], "todos": [
                    {"text": "做 X", "owner": "小華"}, {"text": " "}, "做 Y"]} if merge
               else {"purpose": "部分", "key_points": ["p"], "conclusions": [], "todos": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 10}})
    segs = [Segment(segment_id=f"S{i}", start_time=i, text="字" * 30) for i in range(5)]
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    original = notes.CHUNK_CHARS
    notes.CHUNK_CHARS = 80  # 每行 38 字：每部分兩段
    try:
        out, usage = asyncio.run(notes.summarize(segs, KEY, "gpt-5.4-mini", client))
    finally:
        notes.CHUNK_CHARS = original
    assert len(seen) == 4  # 3 個部分 + 合併
    assert "第 1/3 部分" in seen[0][1]["content"] and "[00:00] " in seen[0][1]["content"]
    assert out["purpose"] == "整場" and out["key_points"] == ["a", "b"]
    assert out["todos"] == [{"text": "做 X", "owner": "小華", "done": False}, {"text": "做 Y", "owner": "", "done": False}]
    assert usage == {"requests": 4, "input_tokens": 400, "output_tokens": 40}
    assert out["model"] == "gpt-5.4-mini" and out["segment_count"] == 5


def test_summarize_auth_error():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    with pytest.raises(notes.NotesError, match="無效"):
        asyncio.run(notes.summarize([Segment(segment_id="S1", text="你好")], KEY, "m", client))


# ------------------------------------------------------------ 下載資料包
def read_zip(r) -> zipfile.ZipFile:
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(r.content))


@pytest.mark.skipif(ffmpeg_exe() is None, reason="沒有 ffmpeg")
def test_package_with_audio_notes_csv_md(make_client, settings):
    settings.openai_api_key = KEY
    c = make_client()
    c.app.state.summarize = fake_summarize([])
    sid = finished(c)
    store = c.app.state.store
    rec = AudioRecorder(store.audio_path(sid), 16000)
    rec.start()
    rec.write(tone(1.0))
    assert rec.close() is None
    store.set_audio_file(sid, store.audio_path(sid).name)
    c.post(f"/api/sessions/{sid}/notes", json={})

    r = c.get(f"/api/sessions/{sid}/package")
    assert "attachment" in r.headers["content-disposition"] and ".zip" in r.headers["content-disposition"]
    z = read_zip(r)
    assert sorted(z.namelist()) == sorted(["錄音.mp3", "逐字稿.csv", "即時會議記錄.md"])
    assert z.read("錄音.mp3") == store.audio_path(sid).read_bytes()

    raw = z.read("逐字稿.csv").decode("utf-8")
    assert raw.startswith("\ufeff")  # Excel 打開中文不會亂碼
    rows = list(csv.reader(io.StringIO(raw.lstrip("\ufeff"))))
    assert rows[0] == ["段落", "開始", "結束", "語言", "內容", "翻譯"]
    assert rows[1] == ["S001", "00:00:00", "00:00:04", "zh-TW", "我們下週要開會", "譯文1"]
    assert rows[2][4] == "Let's review the model" and rows[2][5] == ""

    md = z.read("即時會議記錄.md").decode("utf-8")
    assert md.startswith("# 週會 A/B\n")
    assert "## 會議整理" in md and "- [ ] 寄出報價單（負責：小明）" in md and "### 會議結論" in md
    assert "## 逐字稿" in md and "- **00:00** 我們下週要開會\n  - 譯文1" in md
    assert "會議整理 580 token" in md


def test_package_without_audio_or_notes(make_client):
    c = make_client()
    sid = finished(c, provider="mock")
    z = read_zip(c.get(f"/api/sessions/{sid}/package"))
    assert sorted(z.namelist()) == ["即時會議記錄.md", "逐字稿.csv"]
    md = z.read("即時會議記錄.md").decode("utf-8")
    assert "## 會議整理" not in md and "模擬模式" in md
    assert c.get("/api/sessions/not-a-uuid/package").status_code == 404


def test_markdown_escapes_user_text(make_client):
    c = make_client()
    sid = finished(c, texts=("# 不是標題 *不是粗體*",))
    md = to_markdown(c.app.state.store.get(sid))
    assert "\\# 不是標題 \\*不是粗體\\*" in md
