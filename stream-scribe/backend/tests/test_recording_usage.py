"""保存錄音（MP3）與用量記錄。"""
from __future__ import annotations

import re
import subprocess
import time

import pytest

from app.asr import ASREvent
from app.asr.openai_realtime import parse_usage
from app.recording import AudioRecorder, ffmpeg_exe
from conftest import ScriptedASR, chunks, receive_until, tone

START = {"type": "start", "sample_rate": 16000, "encoding": "pcm16", "channels": 1}

needs_ffmpeg = pytest.mark.skipif(ffmpeg_exe() is None, reason="沒有 ffmpeg")


def mp3_seconds(path) -> float:
    """用 ffmpeg 讀出檔案長度（解碼整個檔案，確定能播）。"""
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path), "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr
    h, m, s = re.findall(r"time=(\d+):(\d+):([\d.]+)", r.stderr)[-1]
    return int(h) * 3600 + int(m) * 60 + float(s)


def create(c, **extra) -> str:
    r = c.post("/api/sessions", json={"title": "錄音", "language": "zh", **extra})
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


# ------------------------------------------------------------ 錄音
@needs_ffmpeg
def test_recorder_writes_audio_and_silence(tmp_path):
    rec = AudioRecorder(tmp_path / "a.mp3", 16000)
    rec.start()
    rec.write(tone(1.0))
    rec.write_silence(2.5)
    rec.write(tone(0.5))
    assert rec.close() is None
    assert mp3_seconds(tmp_path / "a.mp3") == pytest.approx(4.0, abs=0.15)


@needs_ffmpeg
def test_ws_records_audio_with_pause_filled(make_client):
    c = make_client(ScriptedASR(on_finish=[ASREvent("final", "k1", "有錄音", 0.0, 1.0, "zh")]))
    info = c.get("/api/info").json()["recording"]
    assert info["available"] and info["format"] == "mp3"
    sid = create(c, record_audio=True)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        for ch in chunks(tone(1.0)):
            ws.send_bytes(ch)
            time.sleep(0.1)            # 跟真的麥克風一樣即時送
        ws.send_json({"type": "pause"})
        receive_until(ws, "status")
        receive_until(ws, "status")            # 等到 paused
        time.sleep(1.0)
        ws.send_json({"type": "resume"})
        receive_until(ws, "status")
        for ch in chunks(tone(1.0)):
            ws.send_bytes(ch)
            time.sleep(0.1)            # 跟真的麥克風一樣即時送
        ws.send_json({"type": "stop"})
        _, seen = receive_until(ws, "completed")
    assert not [m for m in seen if m.get("code") == "audio_warning"]
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["record_audio"] and s["audio_file"].endswith(f"{sid}.mp3")
    lst = c.get("/api/sessions").json()[0]
    assert lst["has_audio"] is True
    r = c.get(f"/api/sessions/{sid}/audio")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert r.headers.get("accept-ranges") == "bytes"
    assert "attachment" in c.get(f"/api/sessions/{sid}/audio?download=1").headers["content-disposition"]
    # 錄音長度 = session 長度（暫停和等待的時間都補了靜音），點時間跳過去才會對
    path = c.app.state.store.audio_path(sid)
    assert mp3_seconds(path) == pytest.approx(s["duration_seconds"], abs=0.4)
    assert mp3_seconds(path) >= 2.9
    assert c.delete(f"/api/sessions/{sid}").status_code == 204
    assert not path.exists()


def test_no_audio_by_default(make_client):
    c = make_client(ScriptedASR())
    sid = create(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        ws.send_bytes(tone(0.1))
        ws.send_json({"type": "stop"})
        receive_until(ws, "completed")
    assert c.get(f"/api/sessions/{sid}").json()["audio_file"] is None
    assert c.get("/api/sessions").json()[0]["has_audio"] is False
    assert c.get(f"/api/sessions/{sid}/audio").status_code == 404
    assert not c.app.state.store.audio_path(sid).exists()


def test_audio_endpoint_rejects_bad_ids(make_client):
    c = make_client()
    assert c.get("/api/sessions/..%2F..%2Fsecret/audio").status_code == 404
    assert c.get("/api/sessions/not-a-uuid/audio").status_code == 404


def test_record_audio_refused_without_ffmpeg(make_client, monkeypatch):
    import app.api.sessions as sessions
    c = make_client()
    monkeypatch.setattr(sessions, "recording_info", lambda: {"available": False, "reason": "找不到 ffmpeg"})
    r = c.post("/api/sessions", json={"title": "x", "language": "zh", "record_audio": True})
    assert r.status_code == 400 and "ffmpeg" in r.text


# ------------------------------------------------------------ 用量
def test_parse_usage():
    assert parse_usage({"type": "duration", "seconds": 6}) == {"requests": 1, "seconds": 6}
    tok = parse_usage({"type": "tokens", "input_tokens": 50, "output_tokens": 8,
                       "input_token_details": {"audio_tokens": 45}})
    assert tok["input_tokens"] == 50 and tok["output_tokens"] == 8 and tok["requests"] == 1
    assert parse_usage(None) is None


def test_usage_accumulated_per_session(make_client):
    u = {"requests": 1, "seconds": 2.5}
    c = make_client(ScriptedASR(on_finish=[
        ASREvent("final", "k1", "第一句", 0.0, 1.0, "zh", usage=u),
        ASREvent("final", "k1", "第一句", 0.0, 1.0, "zh", usage=u),     # 重複 final：不重複計算
        ASREvent("final", "k2", "", 1.0, 2.0, "zh", usage={"requests": 1, "seconds": 1}),  # 空白也計費
        ASREvent("final", "k3", "第三句", 2.0, 3.0, "zh", usage=u),
    ]))
    sid = create(c)
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        ws.send_bytes(tone(0.1))
        ws.send_json({"type": "stop"})
        receive_until(ws, "completed")
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["usage"]["transcribe"] == {"requests": 3, "seconds": 6.0}
    assert c.get("/api/sessions").json()[0]["usage"]["transcribe"]["seconds"] == 6.0
