"""Unit tests for the shared correction memory. Synthetic text only, temporary DBs only.

Run:  python -m unittest discover -s shared/tests -v
"""
from __future__ import annotations

import copy
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import correction_memory as cm  # noqa: E402

# Synthetic sentences (invented; no real names or meetings).
WRONG = "請把藍色方塊放到倉庫左側"
RIGHT = "請把藍色方塊放到倉庫左邊"


def seg(text, **extra):
    return {"text": text, "start": 1.0, "end": 2.5, "speaker": "S1", **extra}


def payload(*texts, language="zh"):
    return {"language": language, "segments": [seg(t) for t in texts]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.tmp.name) / "mem.sqlite3"
        self.mem = cm.Memory(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def learn(self, doc, before, after, key="0", app="hub", scope="zh", base=None):
        return self.mem.learn(app, doc, scope, [(key, base or {"text": before}, after)])

    def apply(self, *texts, doc="new", language="zh"):
        return self.mem.apply_payload(payload(*texts, language=language), source_app="audio", doc_key=doc)


class Extraction(unittest.TestCase):
    def test_utterance_and_context(self):
        sigs = cm.extract_signatures(WRONG, RIGHT, "zh")
        kinds = {s["kind"] for s in sigs}
        self.assertEqual(kinds, {"utterance", "context", "phrase"})
        ctx = next(s for s in sigs if s["kind"] == "context")
        self.assertEqual((ctx["old"], ctx["new"]), ("側", "邊"))
        self.assertLessEqual(len(ctx["left"]), cm.CONTEXT)
        self.assertLessEqual(len(ctx["right"]), cm.CONTEXT)

    def test_unsafe_edits_not_learned(self):
        self.assertEqual(cm.extract_signatures("會議在三點開始", "會議在四點開始", "zh"), [])  # numeral
        self.assertEqual(cm.extract_signatures("版本 2 已上線了", "版本 3 已上線了", "zh"), [])  # digit
        self.assertEqual(cm.extract_signatures("好的我們開始吧", "好的，我們開始吧。", "zh"), [])  # punctuation
        self.assertEqual(cm.extract_signatures("今天天氣很好適合散步", "下週再討論預算的細節", "zh"), [])  # rewrite
        self.assertEqual(cm.extract_signatures("同樣的文字", "同樣的文字", "zh"), [])

    def test_short_text_single_char_not_general(self):
        sigs = cm.extract_signatures("在見", "再見", "zh")
        self.assertFalse([s for s in sigs if s["kind"] in ("utterance", "context")])
        self.assertTrue(all(len(s["old"]) >= 2 for s in sigs))  # only a 2-char phrase candidate

    def test_english_word_boundaries(self):
        sigs = cm.extract_signatures("please review teh draft today", "please review the draft today", "en")
        phrase = [s for s in sigs if s["kind"] == "phrase"]
        self.assertEqual([(s["old"], s["new"]) for s in phrase], [("teh", "the")])


class Memory(Base):
    def test_exact_utterance_applied_with_original_kept(self):
        self.learn("doc-a", WRONG, RIGHT)
        out = self.apply("請把藍色方塊放到倉庫左側。")  # punctuation variant, same utterance
        s = out["segments"][0]
        self.assertEqual(s["text"], RIGHT + "。")  # the segment keeps its own trailing punctuation
        self.assertEqual(s["asr_text"], "請把藍色方塊放到倉庫左側。")
        self.assertEqual((s["start"], s["end"], s["speaker"]), (1.0, 2.5, "S1"))
        self.assertEqual(s["auto_corrections"][0]["kind"], "utterance")
        self.assertEqual(out["auto_correction"]["applied"], 1)

    def test_context_applied_unrelated_unchanged(self):
        self.learn("doc-a", WRONG, RIGHT)
        out = self.apply("箱子先放到倉庫左側再說", "這是一段無關的句子左側")
        self.assertEqual(out["segments"][0]["text"], "箱子先放到倉庫左邊再說")
        self.assertEqual(out["segments"][0]["auto_corrections"][0]["kind"], "context")
        self.assertEqual(out["segments"][1]["text"], "這是一段無關的句子左側")
        self.assertNotIn("asr_text", out["segments"][1])

    def test_same_audio_import_does_not_count_as_independent_document(self):
        self.learn("audio:abc", "please review teh draft today", "please review the draft today", app="audio", scope="en")
        self.learn("audio:abc", "please review teh draft today", "please review the draft today", app="hub", scope="en")
        out = self.apply("teh invoice is ready", language="en")
        self.assertEqual(out["segments"][0]["text"], "teh invoice is ready")
        self.learn("audio:def", "we received teh invoice earlier", "we received the invoice earlier", app="audio", scope="en")
        out = self.apply("teh minutes are ready", language="en")
        self.assertEqual(out["segments"][0]["text"], "the minutes are ready")

    def test_phrase_needs_two_independent_docs(self):
        self.learn("doc-a", "我們用新的排成系統處理", "我們用新的排程系統處理")
        self.learn("doc-a", "排成表要更新", "排程表要更新", key="1")  # same document
        self.assertEqual(self.apply("下週的排成很滿")["segments"][0]["text"], "下週的排成很滿")
        self.learn("doc-b", "主管看過排成了嗎", "主管看過排程了嗎")
        self.assertEqual(self.apply("下週的排成很滿")["segments"][0]["text"], "下週的排程很滿")

    def test_conflicting_corrections_not_applied(self):
        self.learn("doc-a", "測試用的甲乙計畫", "測試用的甲乙企劃")
        self.learn("doc-b", "測試用的甲乙計畫", "測試用的甲乙規劃")
        out = self.apply("測試用的甲乙計畫")
        self.assertEqual(out["segments"][0]["text"], "測試用的甲乙計畫")
        statuses = {r["new"]: r["status"] for r in self.mem.list_rules() if r["kind"] == "utterance"}
        self.assertEqual(statuses, {"測試用的甲乙企劃": "conflict", "測試用的甲乙規劃": "conflict"})

    def test_conflicting_phrase_blocked(self):
        for doc in ("d1", "d2"):
            self.learn(doc, "請檢查甲乙標記", "請檢查丙丁標記")
        self.assertEqual(self.apply("新的甲乙")["segments"][0]["text"], "新的丙丁")
        self.learn("d3", "甲乙不一定錯", "戊己不一定錯")
        rules = [r for r in self.mem.list_rules() if r["kind"] == "phrase"]
        self.assertTrue(rules and all(r["status"] == "conflict" for r in rules))
        self.assertEqual(self.apply("新的甲乙")["segments"][0]["text"], "新的甲乙")

    def test_duplicate_save_does_not_double_learn(self):
        first = self.learn("doc-a", WRONG, RIGHT)
        second = self.learn("doc-a", WRONG, RIGHT)
        self.assertGreater(first["learned"], 0)
        self.assertEqual(second, {"learned": 0, "forgotten": 0, "rejected": 0, "segments": 0})
        self.assertTrue(all(r["support"] == 1 for r in self.mem.list_rules()))

    def test_reedit_replaces_previous_observation(self):
        self.learn("doc-a", WRONG, "請把藍色方塊放到倉庫左方")
        self.learn("doc-a", WRONG, RIGHT)  # the user changed their mind
        out = self.apply(WRONG)
        self.assertEqual(out["segments"][0]["text"], RIGHT)
        stale = [r for r in self.mem.list_rules() if r["new"].endswith("左方")]
        self.assertTrue(stale and all(r["status"] == "inactive" for r in stale))
        # Reverting their own correction forgets it entirely.
        self.learn("doc-a", WRONG, WRONG)
        self.assertEqual(self.apply(WRONG)["segments"][0]["text"], WRONG)

    def test_undo_records_rejection_not_reverse_rule(self):
        self.learn("doc-a", WRONG, RIGHT)
        out = self.apply(WRONG, doc="doc-new")
        machine = out["segments"][0]
        res = self.mem.learn("audio", "doc-new", "zh", [("0", machine, machine["asr_text"])])
        self.assertEqual(res["rejected"], 2)  # the utterance rule and its sibling context rule
        self.assertEqual(res["learned"], 0)
        self.assertFalse([r for r in self.mem.list_rules() if r["new"] == WRONG])
        rule = next(r for r in self.mem.list_rules() if r["kind"] == "utterance")
        self.assertEqual(rule["status"], "rejected")
        self.assertEqual(self.apply(WRONG, doc="doc-3")["segments"][0]["text"], WRONG)
        # Repeating the same undo save does not count twice.
        again = self.mem.learn("audio", "doc-new", "zh", [("0", machine, machine["asr_text"])])
        self.assertEqual(again["rejected"], 0)

    def test_auto_correction_kept_by_human_is_not_relearned(self):
        self.learn("doc-a", WRONG, RIGHT)
        machine = self.apply(WRONG, doc="doc-b")["segments"][0]
        res = self.mem.learn("audio", "doc-b", "zh", [("0", machine, machine["text"])])
        self.assertEqual(res["learned"], 0)
        self.assertTrue(all(r["support"] == 1 for r in self.mem.list_rules()))

    def test_disable_enable_delete(self):
        self.learn("doc-a", WRONG, RIGHT)
        rid = next(r["id"] for r in self.mem.list_rules() if r["kind"] == "utterance")
        ctx = [r["id"] for r in self.mem.list_rules() if r["kind"] == "context"]
        for r in ctx:
            self.mem.set_enabled(r, False)
        self.assertEqual(self.mem.set_enabled(rid, False)["status"], "disabled")
        self.assertEqual(self.apply(WRONG)["segments"][0]["text"], WRONG)
        self.assertEqual(self.mem.set_enabled(rid, True)["status"], "active")
        self.assertEqual(self.apply(WRONG)["segments"][0]["text"], RIGHT)
        self.mem.delete_rule(rid)
        self.assertNotIn(rid, [r["id"] for r in self.mem.list_rules()])
        self.learn("doc-z", WRONG, RIGHT)  # same correction again: stays deleted
        self.assertFalse([r for r in self.mem.list_rules() if r["kind"] == "utterance"])
        with self.assertRaises(KeyError):
            self.mem.delete_rule(rid)
        with self.assertRaises(KeyError):
            self.mem.set_enabled(99999, True)

    def test_not_recursive(self):
        for doc in ("d1", "d2"):
            self.learn(doc, "這裡寫甲乙就好", "這裡寫乙丙就好")
        for doc in ("d3", "d4"):
            self.learn(doc, "那邊寫乙丙才行", "那邊寫丙丁才行")
        out = self.apply("新句子甲乙")
        self.assertEqual(out["segments"][0]["text"], "新句子乙丙")

    def test_language_scope(self):
        self.mem.learn("hub", "d1", "en", [("0", {"text": "please review teh draft today"}, "please review the draft today")])
        self.mem.learn("hub", "d2", "en", [("0", {"text": "teh numbers look fine"}, "the numbers look fine")])
        out_en = self.apply("we read teh notes", language="en")
        self.assertEqual(out_en["segments"][0]["text"], "we read the notes")
        self.assertEqual(self.apply("we read tehran notes", language="en")["segments"][0]["text"], "we read tehran notes")
        out_zh = self.apply("中文裡的 teh 字樣", language="zh")
        self.assertEqual(out_zh["segments"][0]["text"], "中文裡的 teh 字樣")

    def test_marked_payload_not_reapplied(self):
        self.learn("doc-a", WRONG, RIGHT)
        once = self.apply(WRONG)
        twice = self.mem.apply_payload(once, source_app="hub", doc_key="other")
        self.assertEqual(twice, once)

    def test_replay(self):
        self.learn("doc-a", WRONG, RIGHT)
        prior = self.apply(WRONG, "其他句子")
        fresh = payload(WRONG, "其他句子")
        replayed = cm.replay_payload(fresh, prior)
        self.assertEqual(replayed, prior)
        legacy = payload(WRONG)
        self.assertEqual(cm.replay_payload(payload(WRONG), legacy), legacy)  # no marker: nothing

    def test_prune(self):
        self.learn("doc-a", WRONG, RIGHT)
        s = copy.deepcopy(self.apply(WRONG)["segments"][0])
        cm.prune_auto_corrections(s, "完全改寫過的文字")
        self.assertNotIn("auto_corrections", s)
        self.assertEqual(s["asr_text"], WRONG)  # original kept for audit

    def test_persistence(self):
        self.learn("doc-a", WRONG, RIGHT)
        reopened = cm.Memory(self.path)
        self.assertEqual(reopened.apply_payload(payload(WRONG), source_app="audio", doc_key="x")["segments"][0]["text"], RIGHT)
        con = sqlite3.connect(self.path)
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute("DELETE FROM events")
        con.close()

    def test_privacy_minimal_spans(self):
        long_before = "這是一段很長的合成句子，用來確認資料庫只保存必要的片段與前後文，而不是整段內容。其中有一個錯字叫做測式結果"
        long_after = long_before.replace("測式", "測試")
        self.learn("doc-a", long_before, long_after)
        rules = self.mem.list_rules()
        self.assertTrue(rules)
        for r in rules:
            self.assertLessEqual(len(r["left"] + r["old"] + r["right"]), 2 * cm.CONTEXT + cm.MAX_CORE)
        self.assertFalse([r for r in rules if r["kind"] == "utterance"])  # too long for whole-utterance

    def test_error_handling(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x", "utf-8")
        bad = cm.Memory(blocker / "mem.sqlite3")  # parent is a file
        with self.assertRaises(cm.CorrectionMemoryError):
            bad.list_rules()
        corrupt = Path(self.tmp.name) / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a database" * 100)
        with self.assertRaises(cm.CorrectionMemoryError):
            cm.Memory(corrupt).apply_payload(payload(WRONG), source_app="audio", doc_key="x")
        with self.assertRaises(ValueError):
            self.mem.learn("hub", "", "zh", [])
        with self.assertRaises(ValueError):
            self.mem.learn("hub", "d", "fr", [])

    def test_concurrent_writers(self):
        errors = []
        gate = threading.Barrier(6)

        def worker(n):
            try:
                m = cm.Memory(self.path)  # separate instance, like a separate process
                gate.wait()  # all open the brand-new database at the same moment
                for k in range(15):
                    m.learn("hub" if n % 2 else "audio", f"doc-{n}", "zh",
                            [(str(k), {"text": f"第{n}組的合成句子甲乙"}, f"第{n}組的合成句子乙丙")])
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        con = sqlite3.connect(self.path)
        self.assertEqual(con.execute("SELECT COUNT(DISTINCT doc_key) FROM observations").fetchone()[0], 6)
        con.close()

    def test_env_override(self):
        old = os.environ.get(cm.ENV_VAR)
        os.environ[cm.ENV_VAR] = str(self.path)
        try:
            self.assertEqual(cm.memory().path, self.path)
        finally:
            if old is None:
                os.environ.pop(cm.ENV_VAR, None)
            else:
                os.environ[cm.ENV_VAR] = old


if __name__ == "__main__":
    unittest.main()
