"""End-to-end tests through the HTTP entry points of meeting-hub and audio-transcriber.

Everything is isolated: temporary data directories, a temporary shared correction
database (MEETING_CORRECTIONS_DB), a stub speech recognizer, and fake local
services/APIs.  No real meeting data is read and no network request is made.
Synthetic text only.

Requires fastapi + httpx (TestClient).  Run from the repository root:
    python -m unittest discover -s shared/tests -v
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MEETING_CORRECTIONS_DB"] = str(Path(TMP.name) / "shared" / "corrections.sqlite3")
os.environ["MEETING_HUB_DATA"] = str(Path(TMP.name) / "hub")
os.environ.setdefault("PREVIEW_OWNER_LOGIN", "synthetic-owner")
for sub in ("shared", "meeting-hub", "audio-transcriber"):
    sys.path.insert(0, str(ROOT / sub))
# Optional: extra site-packages appended *after* the interpreter's own (e.g. to borrow
# httpx/websockets/python-dotenv from another local Python without installing anything).
for extra in filter(None, os.environ.get("CORRECTION_TEST_EXTRA_SITE", "").split(os.pathsep)):
    sys.path.append(extra)

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

# Stub recognizer: the uploaded "audio" file is the JSON result to return.
_stub = types.ModuleType("transcriber")
_stub.run = lambda src, work_dir, **kw: json.loads(Path(src).read_bytes())
_stub.DIARIZATION_REPOS = []
sys.modules.setdefault("transcriber", _stub)

import correction_memory as cm  # noqa: E402

hub_app = workflow = paid_mode = audio_app = None
HUB = AUDIO = None
SESSIONS: dict[str, dict] = {}


def setUpModule():
    global hub_app, workflow, paid_mode, audio_app, HUB, AUDIO
    if TestClient is None:
        raise unittest.SkipTest("fastapi/httpx not installed")
    import hub_app as _hub  # noqa: E402
    import workflow as _wf  # noqa: E402
    import paid_mode as _paid  # noqa: E402
    import app as _audio  # noqa: E402
    hub_app, workflow, paid_mode, audio_app = _hub, _wf, _paid, _audio
    jobs_dir = Path(TMP.name) / "audio-jobs"
    jobs_dir.mkdir()
    audio_app.DATA = jobs_dir  # never touch the real job folder
    audio_app.load_config = lambda: {"hf_token": None, "offline": True}  # never read .env
    HUB, AUDIO = TestClient(hub_app.app), TestClient(audio_app.app)

    def fake_local_call(base, path, method="GET", **kwargs):
        if base == hub_app.AUDIO:
            r = AUDIO.get(path)
            if r.status_code >= 400:
                raise hub_app.HTTPException(502, "Local tool returned error")
            return r.json()
        if base == hub_app.LIVE and path.startswith("/api/sessions/"):
            return SESSIONS[path.rsplit("/", 1)[1]]
        raise hub_app.HTTPException(503, "unavailable in test")

    for mod in (hub_app, workflow, paid_mode):
        mod.local_call = fake_local_call
    threading.Thread(target=audio_app.worker, daemon=True).start()


def tearDownModule():
    cm._instances.clear()
    if hub_app is not None:
        hub_app.store.close()


# --------------------------------------------------------------------------- helpers
def new_meeting():
    r = HUB.post("/api/meetings", json={"title": "合成測試會議", "date": "2026-01-01"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def live_finish(mid, texts, sid=None):
    sid = sid or str(uuid.uuid4())
    SESSIONS[sid] = {"session_id": sid, "status": "completed", "language": "zh",
                     "segments": [{"segment_id": i, "text": t, "start_time": i * 2.0, "end_time": i * 2.0 + 1.5,
                                   "speaker": "S1"} for i, t in enumerate(texts)]}
    with closing(sqlite3.connect(hub_app.JOBS)) as c, c:
        c.execute("INSERT OR IGNORE INTO live_links(mid,sid,save_audio,mode) VALUES(?,?,0,'local')", (mid, sid))
    r = HUB.post(f"/api/meetings/{mid}/live/{sid}/finish", json={})
    assert r.status_code == 200, r.text
    return sid, r.json()["version"]


def transcript(mid, vid):
    r = HUB.get(f"/api/meetings/{mid}/transcripts/{vid}")
    assert r.status_code == 200, r.text
    return r.json()["payload"]


def review(mid, vid, texts, speakers=None):
    names = speakers or {"S1": "S1"}
    sp = next(iter(names))
    r = HUB.post(f"/api/meetings/{mid}/transcripts/{vid}/review",
                 json={"segments": [{"text": t, "speaker": sp} for t in texts], "speakers": names})
    assert r.status_code == 200, r.text
    return r.json()


def audio_job(texts):
    result = {"duration": 10.0, "language": "zh", "diarized": True, "speakers": {"S1": "講者 1", "S2": "講者 2"},
              "segments": [{"start": i * 3.0, "end": i * 3.0 + 2.0, "speaker": "S2" if i % 2 else "S1", "text": t}
                           for i, t in enumerate(texts)]}
    r = AUDIO.post("/api/jobs", files={"file": ("synthetic.wav", io.BytesIO(json.dumps(result).encode()), "audio/wav")},
                   data={"model": "large-v3", "language": "zh", "diarize": "false"})
    assert r.status_code == 200, r.text
    jid = r.json()["id"]
    for _ in range(200):
        job = AUDIO.get(f"/api/jobs/{jid}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.02)
    assert job["status"] == "done", job
    return jid, AUDIO.get(f"/api/jobs/{jid}/result").json()


def audio_save(jid, doc, learn=None, version="original"):
    q = f"?version={version}" + (f"&learn={learn}" if learn is not None else "")
    r = AUDIO.put(f"/api/jobs/{jid}/result{q}", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def rules():
    return HUB.get("/api/corrections").json()["rules"]


def rule_for(new_text, kind=None):
    return [r for r in rules() if r["new"] == new_text and (kind is None or r["kind"] == kind)]


# --------------------------------------------------------------------------- tests
class SharedMemoryAcrossApps(unittest.TestCase):
    def test_hub_review_teaches_audio_transcriber(self):
        wrong, right = "請把綠色圓柱放在架子上層", "請把綠色圓柱放在櫃子上層"
        mid = new_meeting()
        _, v = live_finish(mid, [wrong, "這句合成內容不需要修改"])
        saved = review(mid, v["version_id"], [right, "這句合成內容不需要修改"], {"S1": "合成甲方"})
        self.assertGreater(saved["corrections"]["learned"], 0)
        # Saving the same review again neither creates a version nor learns again.
        again = review(mid, v["version_id"], [right, "這句合成內容不需要修改"], {"S1": "合成甲方"})
        self.assertFalse(again["created"])
        self.assertEqual(again["corrections"]["learned"], 0)
        self.assertTrue(all(r["support"] == 1 for r in rule_for(right)))
        # Speaker names are never learned.
        self.assertFalse([r for r in rules() if "合成甲方" in r["old"] + r["new"]])

        jid, result = audio_job([wrong, "完全無關的另一個合成句子"])
        s0, s1 = result["segments"]
        self.assertEqual(s0["text"], right)
        self.assertEqual(s0["asr_text"], wrong)
        self.assertEqual((s0["start"], s0["end"], s0["speaker"]), (0.0, 2.0, "S1"))
        self.assertEqual(s0["auto_corrections"][0]["kind"], "utterance")
        self.assertEqual(s1["text"], "完全無關的另一個合成句子")
        self.assertNotIn("asr_text", s1)
        self.assertEqual(result["auto_correction"]["applied"], 1)
        self.assertEqual(rule_for(right, "utterance")[0]["applied"], 1)

    def test_audio_save_teaches_hub_live_with_context(self):
        jid, result = audio_job(["測試站的濾網要每週清洗", "旁邊這句保持原樣"])
        result["segments"][0]["text"] = "測試站的濾網要每週清潔"
        res = audio_save(jid, result)  # autosave while typing: nothing learned
        self.assertNotIn("corrections", res)
        self.assertFalse(rule_for("測試站的濾網要每週清潔"))
        res = audio_save(jid, result, learn="0")  # user finished editing segment 0
        self.assertGreater(res["corrections"]["learned"], 0)
        self.assertEqual(audio_save(jid, result, learn="0")["corrections"]["learned"], 0)  # duplicate save
        # AI-polished version edits are never learned.
        self.assertNotIn("corrections", audio_save(jid, dict(result, polished={"model": "x"}), learn="0",
                                                       version="polished"))

        mid = new_meeting()
        sid, v = live_finish(mid, ["另一台機器的濾網要每週清洗乾淨", "與濾網無關的合成句子"])
        p = transcript(mid, v["version_id"])
        s0, s1 = p["segments"]
        self.assertEqual(s0["text"], "另一台機器的濾網要每週清潔乾淨")
        self.assertEqual(s0["asr_text"], "另一台機器的濾網要每週清洗乾淨")
        self.assertEqual((s0["start_time"], s0["end_time"], s0["speaker"]), (0.0, 1.5, "S1"))
        self.assertEqual(s0["auto_corrections"][0]["kind"], "context")
        self.assertEqual(s1["text"], "與濾網無關的合成句子")

        # Re-finishing the same session (the page does this on every open) is idempotent,
        # even after a new rule that matches the session was learned in between.
        jid2, r2 = audio_job(["與濾網無關的合成句子"])
        r2["segments"][0]["text"] = "與濾芯無關的合成句子"
        audio_save(jid2, r2, learn="0")
        r = HUB.post(f"/api/meetings/{mid}/live/{sid}/finish", json={})
        self.assertFalse(r.json()["version"]["created"])
        self.assertEqual(r.json()["version"]["version_id"], v["version_id"])

    def test_batch_import_does_not_apply_twice(self):
        mid = new_meeting()
        _, v = live_finish(mid, ["量測報告的表格欄位錯置"])
        review(mid, v["version_id"], ["量測報告的表格欄位錯誤"])
        jid, result = audio_job(["量測報告的表格欄位錯置", "其他合成句子"])
        self.assertEqual(result["segments"][0]["text"], "量測報告的表格欄位錯誤")
        applied_before = {r["id"]: r["applied"] for r in rules()}
        with closing(sqlite3.connect(hub_app.JOBS)) as c, c:
            c.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (mid, uuid.uuid4().hex, jid, "synthetic.wav", "submitted"))
        r = HUB.post(f"/api/meetings/{mid}/jobs/{jid}/import")
        self.assertEqual(r.status_code, 200, r.text)
        stored = transcript(mid, r.json()["version_id"])
        self.assertEqual(stored["segments"], result["segments"])
        self.assertEqual({r["id"]: r["applied"] for r in rules()}, applied_before)

    def test_paid_ingestion_corrected_and_memory_not_sent(self):
        mid = new_meeting()
        _, v = live_finish(mid, ["付費模式的合成句子提到梯形圖"])
        review(mid, v["version_id"], ["付費模式的合成句子提到梯型圖"])
        sent = []

        class Resp:
            status_code = 200

            def __init__(self, data):
                self.data = data

            def json(self):
                return self.data

        def fake_post(url, **kw):
            sent.append((url, kw.get("json"), kw.get("data")))
            if url.endswith("/audio/transcriptions"):
                return Resp({"segments": [{"text": "付費模式的合成句子提到梯形圖", "speaker": "A", "start": 0, "end": 2}],
                             "usage": {"seconds": 2}})
            return Resp({"choices": [{"message": {"content": "{}"}}], "usage": {"total_tokens": 1}})

        src = Path(paid_mode.UPLOADS) / "synthetic.wav"
        src.write_bytes(b"RIFF0000WAVE")
        jid = uuid.uuid4().hex[:12]
        with mock.patch.object(paid_mode, "config", lambda: {"OPENAI_API_KEY": "sk-synthetic", "OPENAI_MODEL": "m"}), \
                mock.patch.object(paid_mode.requests, "post", fake_post):
            paid_mode.worker(mid, jid, src, "zh", True, "synthetic.wav")
        versions = [x for x in HUB.get(f"/api/meetings/{mid}").json()["meeting"]["transcripts"] if x["source_id"] == jid]
        self.assertEqual(len(versions), 2)  # recognition, then recognition + notes
        for x in versions:
            s = transcript(mid, x["version_id"])["segments"][0]
            self.assertEqual(s["text"], "付費模式的合成句子提到梯型圖")
            self.assertEqual(s["asr_text"], "付費模式的合成句子提到梯形圖")
        chat = [body for url, body, _ in sent if url.endswith("/chat/completions")]
        self.assertTrue(chat)
        blob = json.dumps(chat, ensure_ascii=False) + json.dumps([d for _, _, d in sent], ensure_ascii=False, default=str)
        self.assertIn("梯型圖", blob)  # corrected transcript text is what gets summarized
        for leaked in ("asr_text", "auto_corrections", "梯形圖", "rule_id"):
            self.assertNotIn(leaked, blob)

    def test_conflicts_are_not_auto_applied(self):
        mid = new_meeting()
        _, v = live_finish(mid, ["衝突測試的丙丁方案"])
        review(mid, v["version_id"], ["衝突測試的丙丁企劃"])
        jid, result = audio_job(["衝突測試的丙丁方案"])
        self.assertEqual(result["segments"][0]["text"], "衝突測試的丙丁企劃")  # one source: applied
        jid2, r2 = audio_job(["衝突測試的丙丁方案。"])
        r2["segments"][0]["text"] = "衝突測試的丙丁規劃。"  # a human disagrees
        audio_save(jid2, r2, learn="0")
        _, r3 = audio_job(["衝突測試的丙丁方案"])
        self.assertEqual(r3["segments"][0]["text"], "衝突測試的丙丁方案")
        self.assertNotIn("auto_corrections", r3["segments"][0])
        statuses = {r["new"]: r["status"] for r in rules() if r["old"].startswith("衝突測試") and r["kind"] == "utterance"}
        self.assertEqual(statuses, {"衝突測試的丙丁企劃": "rejected", "衝突測試的丙丁規劃。": "conflict"})
        self.assertFalse([r for r in rules() if r["old"] in ("企劃", "衝突測試的丙丁企劃")])  # no chained rule

    def test_undo_in_hub_records_rejection(self):
        mid = new_meeting()
        _, v = live_finish(mid, ["還原測試的戊己文件放這"])
        review(mid, v["version_id"], ["還原測試的戊己檔案放這"])
        mid2 = new_meeting()
        _, v2 = live_finish(mid2, ["還原測試的戊己文件放這", "旁邊的合成句"])
        p = transcript(mid2, v2["version_id"])
        self.assertEqual(p["segments"][0]["text"], "還原測試的戊己檔案放這")
        saved = review(mid2, v2["version_id"], [p["segments"][0]["asr_text"], "旁邊的合成句"])  # 還原原文
        self.assertGreaterEqual(saved["corrections"]["rejected"], 1)
        manual = transcript(mid2, saved["version_id"])
        self.assertNotIn("auto_corrections", manual["segments"][0])
        self.assertEqual(manual["segments"][0]["asr_text"], "還原測試的戊己文件放這")  # audit kept
        self.assertEqual(transcript(mid2, v2["version_id"])["segments"][0]["text"], "還原測試的戊己檔案放這")  # history intact
        self.assertFalse(rule_for("還原測試的戊己文件放這"))  # no reverse rule
        _, r = audio_job(["還原測試的戊己文件放這"])
        self.assertEqual(r["segments"][0]["text"], "還原測試的戊己文件放這")

    def test_undo_in_audio_transcriber(self):
        mid = new_meeting()
        _, v = live_finish(mid, ["音檔還原的壬癸表單在此"])
        review(mid, v["version_id"], ["音檔還原的壬癸表格在此"])
        jid, result = audio_job(["音檔還原的壬癸表單在此"])
        seg = result["segments"][0]
        self.assertEqual(seg["text"], "音檔還原的壬癸表格在此")
        seg["text"] = seg["asr_text"]  # 「還原原文」button
        res = audio_save(jid, result, learn="0")
        self.assertGreaterEqual(res["corrections"]["rejected"], 1)
        stored = AUDIO.get(f"/api/jobs/{jid}/result").json()["segments"][0]
        self.assertNotIn("auto_corrections", stored)
        self.assertEqual(stored["asr_text"], "音檔還原的壬癸表單在此")
        _, r = audio_job(["音檔還原的壬癸表單在此"])
        self.assertEqual(r["segments"][0]["text"], "音檔還原的壬癸表單在此")

    def test_rule_management_in_both_uis(self):
        jid, result = audio_job(["管理測試的子丑名單"])
        result["segments"][0]["text"] = "管理測試的子丑清單"
        audio_save(jid, result, learn="0")
        hub_rules = rules()
        self.assertEqual(hub_rules, AUDIO.get("/api/corrections").json()["rules"])  # one shared database
        rid = rule_for("管理測試的子丑清單", "utterance")[0]["id"]
        ctx = [r["id"] for r in rules() if r["kind"] != "utterance" and r["old"] in ("名", "名單")]
        r = AUDIO.patch(f"/api/corrections/{rid}", json={"enabled": False})
        self.assertEqual(r.json()["status"], "disabled")
        for c in ctx:
            HUB.patch(f"/api/corrections/{c}", json={"enabled": False})
        self.assertEqual(rule_for("管理測試的子丑清單", "utterance")[0]["status"], "disabled")
        _, out = audio_job(["管理測試的子丑名單"])
        self.assertEqual(out["segments"][0]["text"], "管理測試的子丑名單")
        self.assertEqual(HUB.delete(f"/api/corrections/{rid}").status_code, 200)
        self.assertNotIn(rid, [r["id"] for r in AUDIO.get("/api/corrections").json()["rules"]])
        self.assertEqual(AUDIO.delete(f"/api/corrections/{rid}").status_code, 404)
        self.assertEqual(HUB.patch("/api/corrections/999999", json={"enabled": True}).status_code, 404)
        self.assertEqual(HUB.patch(f"/api/corrections/{rid}", json={"enabled": "yes"}).status_code, 400)
        self.assertEqual(AUDIO.put(f"/api/jobs/{jid}/result?learn=abc", json=result).status_code, 400)

    def test_memory_unavailable_does_not_break_saving(self):
        good = os.environ["MEETING_CORRECTIONS_DB"]
        blocker = Path(TMP.name) / "not-a-dir"
        blocker.write_text("x", "utf-8")
        mid = new_meeting()
        _, v = live_finish(mid, ["錯誤處理的合成句子"])  # created while the DB still works
        jid, result = audio_job(["錯誤處理的另一個句子"])
        os.environ["MEETING_CORRECTIONS_DB"] = str(blocker / "db.sqlite3")
        try:
            saved = review(mid, v["version_id"], ["錯誤處理的合成語句"])
            self.assertTrue(saved["created"])
            self.assertIn("error", saved["corrections"])
            result["segments"][0]["text"] = "錯誤處理的另一個語句"
            res = audio_save(jid, result, learn="0")
            self.assertTrue(res["ok"])
            self.assertIn("error", res["corrections"])
            self.assertEqual(AUDIO.get(f"/api/jobs/{jid}/result").json()["segments"][0]["text"], "錯誤處理的另一個語句")
            sid, v2 = live_finish(new_meeting(), ["資料庫故障時的新錄音"])
            self.assertTrue(v2["created"])
            self.assertEqual(HUB.get("/api/corrections").status_code, 503)
        finally:
            os.environ["MEETING_CORRECTIONS_DB"] = good

    def test_pages_offer_correction_ui(self):
        hub_page = HUB.get("/").text
        self.assertIn('id="correctionDialog"', hub_page)
        self.assertIn("訂正資料庫", hub_page)
        audio_page = AUDIO.get("/").text
        self.assertIn('id="corrDialog"', audio_page)
        self.assertIn("訂正資料庫", AUDIO.get("/app.js").text)

    def test_runtime_data_is_git_ignored(self):
        import subprocess
        r = subprocess.run(["git", "check-ignore", "-q", "data/correction-memory.sqlite3"], cwd=ROOT)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(cm.DEFAULT_PATH, ROOT / "data" / "correction-memory.sqlite3")


if __name__ == "__main__":
    unittest.main()
