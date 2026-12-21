"""中英即時翻譯：語言判斷、背景翻譯與存檔、失敗與逾時、OpenAI 呼叫（假伺服器，不連網）。"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from app.asr import ASREvent, create_adapter
from app.main import create_app
from app.translate import MockTranslator, OpenAITranslator, TranslateError, Translator, build_messages, target_for
from conftest import ScriptedASR, receive_until, tone

START = {"type": "start", "sample_rate": 16000, "encoding": "pcm16", "channels": 1}


class FakeTranslator(Translator):
    """記錄收到的內容；可以設定失敗或很慢。"""

    def __init__(self, fail: bool = False, delay: float = 0.0):
        self.fail, self.delay, self.calls = fail, delay, []

    async def translate(self, text, target, context):
        self.calls.append((text, target, list(context)))
        await asyncio.sleep(self.delay)
        if self.fail:
            raise TranslateError("假的錯誤")
        return f"<{target}>{text}", {"requests": 1, "input_tokens": 10, "output_tokens": 5}


@pytest.fixture
def client_with(settings):
    clients = []

    def make(adapter=None, translator: Translator | None = None, factory_error: Exception | None = None):
        def factory(mock: bool) -> Translator:
            if factory_error:
                raise factory_error
            return translator or MockTranslator()
        app = create_app(settings, (lambda _n: adapter) if adapter else (lambda n: create_adapter(n, settings)),
                         factory)
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.__exit__(None, None, None)


def run(c, adapter_events_sid, *, translate=True, language="auto"):
    r = c.post("/api/sessions", json={"title": "翻譯", "language": language, "translate": translate})
    assert r.status_code == 201, r.text
    sid = r.json()["session_id"]
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        for chunk in [tone(0.1)] * 3:
            ws.send_bytes(chunk)
        ws.send_json({"type": "stop"})
        _, seen = receive_until(ws, "completed")
    return sid, seen


# ------------------------------------------------------------ 單元
def test_target_for():
    assert target_for("zh-TW", "我們開會") == "en"
    assert target_for("en", "Let's go") == "zh-TW"
    assert target_for(None, "BIM 模型") == "en"          # 有中文字：中文
    assert target_for(None, "review the model") == "zh-TW"
    assert target_for(None, "123 456") is None            # 只有數字：不翻


def test_messages_mark_context_as_not_to_translate():
    msgs = build_messages("第三句", "en", ["第一句", "第二句"])
    assert "English" in msgs[0]["content"] and "never translate them" in msgs[0]["content"]
    assert msgs[1]["content"] == "CONTEXT:\n第一句\n第二句\n\nTRANSLATE:\n第三句"
    assert build_messages("Hi", "zh-TW", [])[1]["content"] == "TRANSLATE:\nHi"


# ------------------------------------------------------------ WebSocket
def test_translations_sent_and_saved(client_with):
    adapter = ScriptedASR(on_finish=[
        ASREvent("final", "k1", "我們先看模型", 0.0, 1.0, "zh"),
        ASREvent("final", "k2", "", 1.0, 1.5, "zh"),                 # 空白 final：不存、不翻
        ASREvent("final", "k3", "Let's review the BIM model", 1.5, 3.0, "en"),
        ASREvent("final", "k4", "2026", 3.0, 3.5, None),             # 只有數字：不翻
    ])
    tr = FakeTranslator()
    c = client_with(adapter, tr)
    sid, seen = run(c, None)
    got = {m["segment_id"]: m for m in seen if m["type"] == "translation"}
    assert got["S001"]["text"] == "<en>我們先看模型" and got["S001"]["language"] == "en"
    assert got["S003"]["text"] == "<zh-TW>Let's review the BIM model" and got["S003"]["language"] == "zh-TW"
    assert set(got) == {"S001", "S003"}
    # 翻譯在 completed 之前送完
    assert [m["type"] for m in seen].index("completed") > max(i for i, m in enumerate(seen) if m["type"] == "translation")
    # 上下文：第二句翻譯時帶著第一句（空白 final 不算）
    assert tr.calls[1] == ("Let's review the BIM model", "zh-TW", ["我們先看模型"])
    # 用量：翻了兩句
    assert c.get(f"/api/sessions/{sid}").json()["usage"]["translate"] == {
        "requests": 2, "input_tokens": 20, "output_tokens": 10}
    segs = {s["segment_id"]: s for s in c.get(f"/api/sessions/{sid}").json()["segments"]}
    assert segs["S001"]["translation"] == "<en>我們先看模型" and segs["S001"]["translation_language"] == "en"
    assert segs["S004"]["translation"] is None
    txt = c.get(f"/api/sessions/{sid}/export?format=txt").text
    assert "[00:00:00] 我們先看模型\n           → <en>我們先看模型" in txt


def test_no_translation_when_off(client_with):
    adapter = ScriptedASR(on_finish=[ASREvent("final", "k1", "你好", 0.0, 1.0, "zh")])
    tr = FakeTranslator()
    c = client_with(adapter, tr)
    sid, seen = run(c, None, translate=False)
    assert not [m for m in seen if m["type"] == "translation"] and tr.calls == []
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["translate"] is False and s["segments"][0]["translation"] is None


def test_translation_failure_does_not_stop_recording(client_with):
    adapter = ScriptedASR(on_finish=[ASREvent("final", "k1", "你好", 0.0, 1.0, "zh")])
    c = client_with(adapter, FakeTranslator(fail=True))
    sid, seen = run(c, None)
    warn = [m for m in seen if m["type"] == "error"]
    assert warn and warn[0]["code"] == "translate_warning" and "假的錯誤" in warn[0]["message"]
    assert warn[0]["segment_id"] == "S001"  # 前端靠這個把那一句標成「翻譯失敗」
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["status"] == "completed" and s["segments"][0]["text"] == "你好"
    assert s["segments"][0]["translation"] is None


def test_slow_translation_times_out_at_stop(client_with, settings):
    settings.final_timeout = 0.3
    adapter = ScriptedASR(on_finish=[ASREvent("final", "k1", "你好", 0.0, 1.0, "zh")])
    c = client_with(adapter, FakeTranslator(delay=5))
    sid, seen = run(c, None)
    warn = [m["message"] for m in seen if m["type"] == "error" and m["code"] == "translate_warning"]
    assert warn and "1 句沒翻譯完" in warn[0]
    assert c.get(f"/api/sessions/{sid}").json()["status"] == "completed"


def test_translator_unavailable_keeps_transcribing(client_with):
    adapter = ScriptedASR(on_finish=[ASREvent("final", "k1", "你好", 0.0, 1.0, "zh")])
    c = client_with(adapter, factory_error=TranslateError("沒有金鑰"))
    sid, seen = run(c, None)
    warn = [m["message"] for m in seen if m["type"] == "error" and m["code"] == "translate_warning"]
    assert warn and "只有逐字稿" in warn[0]
    assert c.get(f"/api/sessions/{sid}").json()["segments"][0]["text"] == "你好"


def test_mock_provider_uses_mock_translation(client_with):
    """模擬模式：真的走預設的翻譯工廠（MockTranslator），不需要金鑰。"""
    c = client_with()  # 預設 provider 是 mock、翻譯工廠回傳 MockTranslator
    r = c.post("/api/sessions", json={"title": "模擬", "language": "zh", "translate": True})
    sid = r.json()["session_id"]
    with c.websocket_connect(f"/ws/transcribe/{sid}") as ws:
        ws.send_json(START)
        receive_until(ws, "ready")
        for chunk in [tone(0.1)] * 20:
            ws.send_bytes(chunk)
        ws.send_json({"type": "stop"})
        _, seen = receive_until(ws, "completed")
    tr = [m for m in seen if m["type"] == "translation"]
    assert tr and tr[0]["text"].startswith("【模擬翻譯→英文】【模擬】")


def test_translate_requires_key_for_real_provider(client_with, settings):
    settings.openai_api_key = ""
    settings.enable_mock = True
    c = client_with()
    info = c.get("/api/info").json()["translation"]
    assert info["available"] is False and "金鑰" in info["reason"]
    r = c.post("/api/sessions", json={"title": "x", "language": "zh", "provider": "mock", "translate": True})
    assert r.status_code == 201  # 模擬模式不需要金鑰
    # 真實的辨識服務（本機 Whisper：不需要金鑰就能辨識）+ 翻譯：沒有金鑰要拒絕，並說明原因
    settings.local_allow_cpu = True
    local = next((p for p in c.get("/api/info").json()["providers"] if p["id"] == "local"), None)
    if not (local and local["available"]):
        pytest.skip("這台電腦沒有安裝 faster-whisper")
    r = c.post("/api/sessions", json={"title": "x", "language": "zh", "provider": "local", "translate": True})
    assert r.status_code == 400 and "金鑰" in r.json()["detail"]
    r = c.post("/api/sessions", json={"title": "x", "language": "zh", "provider": "local", "translate": False})
    assert r.status_code == 201


# ------------------------------------------------------------ OpenAITranslator（假的 HTTP 伺服器）
def _translator(handler) -> OpenAITranslator:
    t = OpenAITranslator("sk-test", "gpt-5.4-mini")
    t.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer sk-test"})
    return t


def test_openai_translator_request_and_retry():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(500, json={"error": {"message": "server busy"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": " Hello. "}}],
                                             "usage": {"prompt_tokens": 40, "completion_tokens": 3,
                                                       "prompt_tokens_details": {"cached_tokens": 0}}})

    t = _translator(handler)
    out = asyncio.run(t.translate("你好", "en", ["前一句"]))
    assert out[0] == "Hello." and len(calls) == 2
    assert out[1]["input_tokens"] == 40 and out[1]["output_tokens"] == 3 and out[1]["requests"] == 1
    import json
    body = json.loads(calls[1].content)
    assert body["model"] == "gpt-5.4-mini" and body["reasoning_effort"] == "none"
    assert body["messages"][1]["content"].endswith("TRANSLATE:\n你好")
    assert calls[1].headers["authorization"] == "Bearer sk-test"


def test_openai_translator_auth_error_not_retried():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(401, json={"error": {"message": "Incorrect API key"}})

    with pytest.raises(TranslateError, match="金鑰"):
        asyncio.run(_translator(handler).translate("你好", "en", []))
    assert len(calls) == 1
