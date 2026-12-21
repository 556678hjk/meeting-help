"""REST API 與 WebSocket 完整流程。"""
from __future__ import annotations

import json
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from app.asr import ASREvent
from conftest import ScriptedASR, chunks, new_session, receive_until, silence, tone

START = {"type": "start", "sample_rate": 16000, "encoding": "pcm16", "channels": 1}


def stream(ws, pcm: bytes, realtime: bool = False):
    for c in chunks(pcm):
        ws.send_bytes(c)
        if realtime:  # 跟真的麥克風一樣，每 100 ms 送一包
            time.sleep(0.1)


# ------------------------------------------------------------ REST
def test_rest_crud_and_export(make_client):
    c = make_client()
    info = c.get("/api/info").json()
    assert info["default_provider"] == "mock" and any(p["id"] == "mock" and p["mock"] for p in info["providers"])
    sid = new_session(c, title="週會")
    assert [s["session_id"] for s in c.get("/api/sessions").json()] == [sid]
    assert c.get(f"/api/sessions/{sid}").json()["title"] == "週會"
    r = c.get(f"/api/sessions/{sid}/export?format=json")
    assert r.status_code == 200 and json.loads(r.content)["session_id"] == sid
    assert "attachment" in r.headers["content-disposition"]
    txt = c.get(f"/api/sessions/{sid}/export?format=txt").text
    assert "週會" in txt and "模擬模式" in txt
    assert c.get(f"/api/sessions/{sid}/export?format=pdf").status_code == 422
    assert c.delete(f"/api/sessions/{sid}").status_code == 204
    assert c.get(f"/api/sessions/{sid}").status_code == 404


def test_rest_rejects_bad_ids(make_client):
    c = make_client()
    assert c.get("/api/sessions/..%2F..%2Fsecret").status_code == 404
    assert c.get("/api/sessions/not-a-uuid").status_code == 404
    assert c.post("/api/sessions", json={"language": "fr"}).status_code == 422


# ------------------------------------------------------------ WebSocket（mock）
def test_ws_mock_full_flow(make_client):
    c = make_client()
    sid = new_session(c, "zh")
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        ready, _ = receive_until(ws, "ready")
        assert ready["mock"] is True and ready["sample_rate"] == 16000
        stream(ws, silence(0.3) + tone(2.0) + silence(1.0))
        final, seen = receive_until(ws, "final")
        partials = [m for m in seen if m["type"] == "partial"]
        assert partials and all(p["segment_id"] == final["segment_id"] == "S001" for p in partials)
        assert final["text"].startswith("【模擬】") and final["language"] == "zh-TW"
        # final 送到用戶端時，JSON 已經寫入
        assert c.get(f"/api/sessions/{sid}").json()["segments"][0]["text"] == final["text"]
        ws.send_json({"type": "stop"})
        done, _ = receive_until(ws, "completed")
        assert done["complete"] is True and done["segment_count"] == 1
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["status"] == "completed" and s["complete"] is True and s["duration_seconds"] > 0
    assert len(s["segments"]) == 1 and s["segments"][0]["is_final"] is True


def test_ws_stop_flushes_last_utterance(make_client):
    c = make_client()
    sid = new_session(c, "en")
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, tone(1.0))          # 還在說話就按停止
        ws.send_json({"type": "stop"})
        done, seen = receive_until(ws, "completed")
        finals = [m for m in seen if m["type"] == "final"]
        assert len(finals) == 1 and finals[0]["language"] == "en"
    assert len(c.get(f"/api/sessions/{sid}").json()["segments"]) == 1


def test_ws_silence_only(make_client):
    c = make_client()
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, silence(2.0))
        ws.send_json({"type": "stop"})
        done, seen = receive_until(ws, "completed")
        assert done["segment_count"] == 0 and not [m for m in seen if m["type"] in ("partial", "final")]


def test_ws_mixed_language_auto(make_client):
    c = make_client()
    sid = new_session(c, "auto")
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, tone(1.0) + silence(1.0) + tone(1.0) + silence(1.0))
        ws.send_json({"type": "stop"})
        receive_until(ws, "completed")
    segs = c.get(f"/api/sessions/{sid}").json()["segments"]
    assert [s["language"] for s in segs] == ["zh-TW", "en"]
    assert [s["segment_id"] for s in segs] == ["S001", "S002"]


# ------------------------------------------------------------ WebSocket（腳本 adapter：邊界情況）
def test_ws_duplicate_final_ignored(make_client):
    ev = ASREvent("final", "k1", "第一句", 0.0, 1.0, "zh")
    adapter = ScriptedASR(on_finish=[ev, ev, ASREvent("partial", "k1", "遲到", 0.0, 1.0, "zh"),
                                     ASREvent("final", "k2", "第二句", 1.0, 2.0, "zh")])
    c = make_client(adapter)
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, tone(2.0))
        ws.send_json({"type": "stop"})
        _, seen = receive_until(ws, "completed")
    finals = [m for m in seen if m["type"] == "final"]
    assert [f["text"] for f in finals] == ["第一句", "第二句"]
    assert not [m for m in seen if m["type"] == "partial"]
    assert [s["text"] for s in c.get(f"/api/sessions/{sid}").json()["segments"]] == ["第一句", "第二句"]


def test_ws_stop_timeout_marks_incomplete(make_client):
    adapter = ScriptedASR(on_finish=[ASREvent("final", "k1", "有收到", 0.0, 1.0, "zh")], hang=True)
    c = make_client(adapter)
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, tone(1.0))
        t0 = time.monotonic()
        ws.send_json({"type": "stop"})
        done, _ = receive_until(ws, "completed")
        assert done["complete"] is False and time.monotonic() - t0 < 5
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["status"] == "completed" and s["complete"] is False and s["segments"][0]["text"] == "有收到"


def test_ws_disconnect_marks_interrupted_and_keeps_finals(make_client):
    adapter = ScriptedASR(on_audio=[ASREvent("final", "k1", "已確認", 0.0, 0.5, "zh")])
    c = make_client(adapter)
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, tone(0.5))
        receive_until(ws, "final")
    # 斷線處理在伺服器端非同步完成，稍等一下
    for _ in range(50):
        s = c.get(f"/api/sessions/{sid}").json()
        if s["status"] != "recording":
            break
        time.sleep(0.05)
    assert s["status"] == "interrupted" and s["segments"][0]["text"] == "已確認"


def test_ws_asr_error_reported(make_client):
    c = make_client(ScriptedASR(error_after_audio="金鑰無效（測試）"))
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        stream(ws, tone(0.2))
        err, _ = receive_until(ws, "error")
        assert err["code"] == "asr_error" and "金鑰無效" in err["message"]
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["status"] == "error" and "金鑰無效" in s["error"]


def test_ws_pause_drops_audio_and_time_includes_pause(make_client):
    adapter = ScriptedASR(on_finish=[ASREvent("final", "k1", "繼續後", 1.0, 2.0, "zh")])
    c = make_client(adapter)
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        assert receive_until(ws, "status")[0]["status"] == "recording"  # 開始時的狀態
        stream(ws, tone(1.0), realtime=True)
        ws.send_json({"type": "pause"})
        assert receive_until(ws, "status")[0]["status"] == "paused"
        assert c.get(f"/api/sessions/{sid}").json()["status"] == "paused"
        stream(ws, tone(0.5))          # 暫停中送的音訊要被丟掉
        time.sleep(0.6)
        ws.send_json({"type": "resume"})
        assert receive_until(ws, "status")[0]["status"] == "recording"
        stream(ws, tone(1.0), realtime=True)
        ws.send_json({"type": "stop"})
        receive_until(ws, "completed")
    assert adapter.audio_bytes == 2 * 16000 * 2   # 只有暫停以外的 2 秒
    seg = c.get(f"/api/sessions/{sid}").json()["segments"][0]
    # 音訊時間 1.0 秒 = 錄了 1 秒 + 暫停約 0.6 秒之後
    assert 1.5 <= seg["start_time"] < 2.2 and seg["end_time"] - seg["start_time"] == pytest.approx(1.0)


def test_ws_bad_start_and_reuse(make_client):
    c = make_client()
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json({"type": "start", "sample_rate": 8000})
        assert receive_until(ws, "error")[0]["code"] == "bad_format"
    # 已經結束（error / interrupted）的 session 不能再接
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        assert ws.receive_json()["code"] == "invalid_state"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    with c.websocket_connect("/ws/transcribe/not-a-uuid") as ws:
        assert ws.receive_json()["code"] == "not_found"


def test_ws_bad_audio_and_message(make_client):
    c = make_client()
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        ws.send_bytes(b"\x01\x02\x03")
        assert receive_until(ws, "error")[0]["code"] == "bad_audio"
        ws.send_text("hello")
        assert receive_until(ws, "error")[0]["code"] == "bad_message"
        ws.send_json({"type": "stop"})
        receive_until(ws, "completed")


def test_delete_active_session_refused(make_client):
    c = make_client()
    sid = new_session(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        assert c.delete(f"/api/sessions/{sid}").status_code == 409
        ws.send_json({"type": "stop"})
        receive_until(ws, "completed")
    assert c.delete(f"/api/sessions/{sid}").status_code == 204


def test_info_data_dir_and_open_folder(make_client, settings, monkeypatch):
    import os
    import subprocess
    opened = []
    monkeypatch.setattr(os, "startfile", lambda p: opened.append(str(p)), raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: opened.append(args[-1]))
    c = make_client()
    info = c.get("/api/info").json()
    assert info["data_dir"] == str(settings.data_dir.resolve())
    r = c.post("/api/open-folder")
    assert r.status_code == 204 and opened == [str(settings.data_dir.resolve())]
    # 不接受瀏覽器指定路徑：多送的內容一律忽略，只開逐字稿資料夾
    c.post("/api/open-folder", json={"path": "C:\\Windows"})
    assert opened[-1] == str(settings.data_dir.resolve())


def test_second_server_does_not_interrupt_live_recording(settings):
    """同一個資料夾開兩個伺服器：後開的不能把前一個正在錄音的 session 標成中斷。"""
    from fastapi.testclient import TestClient

    from app.asr import create_adapter
    from app.main import create_app

    def app():
        return create_app(settings, lambda n: create_adapter(n, settings))

    with TestClient(app()) as first:
        sid = new_session(first)  # 狀態 recording，第一個伺服器正在用
        with TestClient(app()) as second:
            assert second.get(f"/api/sessions/{sid}").json()["status"] == "recording"
    # 兩個都關掉之後再開：這時候才是真的異常結束，要標成中斷
    with TestClient(app()) as third:
        s = third.get(f"/api/sessions/{sid}").json()
        assert s["status"] == "interrupted" and "伺服器" in s["error"]


def test_completed_clears_old_error(make_client):
    c = make_client()
    sid = new_session(c)
    store = c.app.state.store
    store.set_status(sid, "interrupted", error="舊的錯誤")
    store.set_status(sid, "completed")
    assert c.get(f"/api/sessions/{sid}").json()["error"] is None
