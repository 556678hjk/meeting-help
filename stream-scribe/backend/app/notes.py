"""會議整理：用 OpenAI 的語言模型，從逐字稿整理出會議目的、重點、結論、待辦事項。

和 audio-transcriber 的「AI 重點整理」同樣的做法和格式；即時逐字稿沒有分辨發言人，
所以待辦事項改成「事項 + 負責人（逐字稿有提到才填）」。
逐字稿太長時切成幾個部分分別整理，再合併成一份。
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Optional

import httpx

from .schemas.models import Segment

NOTES_PROMPT = """你是專業的會議記錄整理員。輸入是一場會議的即時逐字稿，每行格式是「[時間] 內容」，可能中英混合。

請整理出：
- 會議目的：一到兩句話。
- 會議重點：討論了什麼、提出哪些資訊或問題，每點一句話。
- 會議結論：做了哪些決定、達成哪些共識。
- 待辦事項：要做的事，以及負責的人。

規則：
- 只根據逐字稿的內容，不要猜測或補充逐字稿沒有的資訊。
- 逐字稿沒有明確提到的項目就留空；目的不明確時寫「逐字稿中沒有明確說明」。
- 待辦事項要具體寫出「做什麼」，有提到期限就寫進去（例如「下週五前寄出報價單給客戶」）；只列出會議中明確被指派或有人答應要做的事。負責人只在逐字稿有提到時填寫，沒有就留空字串。
- 語音辨識可能有錯字，請依上下文理解；人名、專有名詞照逐字稿寫。
- 使用繁體中文、台灣用語。

【輸出格式（固定）】
只輸出 JSON，格式如下；沒有內容的項目用空陣列 []：
{
  "purpose": "會議目的",
  "key_points": ["會議重點"],
  "conclusions": ["會議結論"],
  "todos": [{"text": "待辦事項", "owner": "負責人或空字串"}]
}"""

MERGE_PROMPT = """以下是同一場會議依時間切成幾個部分後，各部分的整理結果（JSON 陣列）。
請合併成整場會議的一份整理，格式和每個部分相同：
{"purpose": "...", "key_points": [...], "conclusions": [...], "todos": [{"text": "...", "owner": "..."}]}
重複的內容合併，後面部分推翻前面的決定時以後面為準。使用繁體中文、台灣用語。只輸出 JSON。"""

CHUNK_CHARS = 40000   # 逐字稿太長時，每部分的字數
API_URL = "https://api.openai.com/v1/chat/completions"


class NotesError(RuntimeError):
    pass


def stamp(sec: Optional[float]) -> str:
    if sec is None:
        return "--:--"
    s = int(sec)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def transcript_parts(segments: list[Segment], limit: Optional[int] = None) -> list[str]:
    limit = limit or CHUNK_CHARS
    lines = [f"[{stamp(s.start_time)}] {s.text}" for s in segments if s.is_final and s.text.strip()]
    parts, cur, size = [], [], 0
    for line in lines:
        if cur and size + len(line) > limit:
            parts.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line)
    if cur:
        parts.append("\n".join(cur))
    return parts


def _strs(v) -> list[str]:
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def clean(data: dict) -> dict:
    todos = []
    for t in data.get("todos") or []:
        if isinstance(t, dict) and str(t.get("text") or "").strip():
            todos.append({"text": str(t["text"]).strip(), "owner": str(t.get("owner") or "").strip(), "done": False})
        elif isinstance(t, str) and t.strip():
            todos.append({"text": t.strip(), "owner": "", "done": False})
    return {"purpose": str(data.get("purpose") or "").strip(), "key_points": _strs(data.get("key_points")),
            "conclusions": _strs(data.get("conclusions")), "todos": todos}


def _add(total: dict, usage: Optional[dict]) -> None:
    if not usage:
        return
    total["requests"] = total.get("requests", 0) + 1
    total["input_tokens"] = total.get("input_tokens", 0) + (usage.get("prompt_tokens") or 0)
    total["output_tokens"] = total.get("output_tokens", 0) + (usage.get("completion_tokens") or 0)


async def _chat_json(client: httpx.AsyncClient, key: str, model: str, system: str, user: str,
                     usage: dict) -> dict:
    body = {"model": model, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    last: Exception | None = None
    for attempt in range(3):
        try:
            r = await client.post(API_URL, json=body, headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError as e:
            last = NotesError(f"無法連線到 OpenAI：{e}")
            await asyncio.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 401:
            raise NotesError("OpenAI API 金鑰無效")
        if r.status_code == 404:
            raise NotesError(f"找不到模型 {model}，請換一個模型")
        if not r.is_success:
            try:
                detail = r.json()["error"]["message"][:200]
            except Exception:  # noqa: BLE001
                detail = r.text[:200]
            if "quota" in detail.lower():
                raise NotesError("OpenAI 帳戶額度不足：" + detail)
            if r.status_code in (429, 500, 502, 503, 504):
                last = NotesError(f"OpenAI 暫時無法使用（{r.status_code}）：{detail}")
                await asyncio.sleep(3 * (attempt + 1))
                continue
            raise NotesError(f"OpenAI 回傳錯誤（{r.status_code}）：{detail}")
        data = r.json()
        _add(usage, data.get("usage"))
        try:
            return json.loads(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError) as e:
            last = NotesError(f"OpenAI 回傳的格式不正確：{e}")
    raise last or NotesError("會議整理失敗")


async def summarize(segments: list[Segment], key: str, model: str,
                    client: Optional[httpx.AsyncClient] = None) -> tuple[dict, dict]:
    """回傳（會議整理, 用量）。"""
    parts = transcript_parts(segments)
    if not parts:
        raise NotesError("這份逐字稿沒有任何文字，無法整理")
    t0 = time.monotonic()
    own = client is None
    client = client or httpx.AsyncClient(timeout=300)
    usage: dict = {}
    try:
        if len(parts) == 1:
            data = await _chat_json(client, key, model, NOTES_PROMPT, parts[0], usage)
        else:
            partial = [await _chat_json(client, key, model, NOTES_PROMPT,
                                        f"（這是會議的第 {i + 1}/{len(parts)} 部分）\n{p}", usage)
                       for i, p in enumerate(parts)]
            data = await _chat_json(client, key, model, MERGE_PROMPT, json.dumps(partial, ensure_ascii=False), usage)
    finally:
        if own:
            await client.aclose()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {**clean(data), "model": model, "created_at": now, "segment_count": sum(p.count("\n") + 1 for p in parts),
            "elapsed_seconds": round(time.monotonic() - t0, 1)}, usage


async def mock_summarize(segments: list[Segment]) -> tuple[dict, None]:
    """模擬模式的逐字稿：不呼叫 OpenAI，產生標明「模擬」的固定整理（只用來測試流程）。"""
    texts = [s.text for s in segments if s.is_final and s.text.strip()]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {"purpose": "【模擬】這是模擬模式產生的會議整理，不是 AI 整理的結果",
            "key_points": [f"【模擬】{t[:40]}" for t in texts[:3]],
            "conclusions": ["【模擬】沒有真的整理"],
            "todos": [{"text": "【模擬】設定 OpenAI 金鑰後用真實辨識錄一場", "owner": "", "done": False}],
            "model": "mock", "created_at": now, "segment_count": len(texts), "elapsed_seconds": 0.0}, None
