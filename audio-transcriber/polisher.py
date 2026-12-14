"""用 OpenAI 的語言模型潤飾逐字稿：修正錯字、刪除語助詞、修正斷句位置。

每段的時間和發言人都不變；模型只回傳每段修正後的文字。
斷句修正的做法：相鄰、同一位發言人的兩段之間可以搬移文字；
某段整段應該併到前一段時，模型回傳空字串，程式再把時間合併過去。
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import requests

DEFAULT_BASE_URL = "https://api.openai.com/v1"
CHUNK_CHARS = 2500   # 每次送出的字數上限
WORKERS = 4          # 同時送出幾個請求

# 使用者可以在網頁上修改 *_DEFAULT 的部分；*_FORMAT（輸出格式）一定會加在後面，程式要靠它讀取結果
POLISH_DEFAULT = """你是會議逐字稿的校對員。輸入是語音辨識產生的逐字稿片段，每段有 id、發言人和文字。

請只做以下三件事：
1. 修正錯字：語音辨識常把字聽成同音或近音的錯字，依上下文改成正確的字。
2. 刪除語助詞：刪掉沒有意義的填充詞和口吃重複，例如「嗯」「呃」「啊」、當作填充用的「那個」「就是」「然後」、重複的「我我我」。有實際意思的保留。
3. 修正斷句位置：如果一句話被切在兩個相鄰片段的中間，把文字搬到正確的片段，只能在「相鄰且同一位發言人」的片段之間搬移。如果某段整段應該併進前一段，把它的 text 設為空字串 ""，並把文字接在前一段後面。

規則：
- 不要改寫句子、不要摘要、不要加入原文沒有的內容，盡量保留說話者原本的用詞。
- 不確定是不是錯字時，保留原文。
- 使用繁體中文、台灣用語、全形標點符號（英文單字和數字維持原樣）。"""

POLISH_FORMAT = """【輸出格式（固定）】
輸入是 JSON：{"segments": [{"id": 0, "speaker": "...", "text": "..."}, ...]}
每個 id 都要輸出剛好一次，順序和輸入相同，不可以新增或刪除 id，也不可以改發言人。
只輸出 JSON，格式：{"segments": [{"id": 0, "text": "..."}, ...]}"""


class PolishError(RuntimeError):
    pass


def list_models(api_key: str, base_url: str = DEFAULT_BASE_URL) -> list[str]:
    """這把 API 金鑰可以用的對話模型（用來確認金鑰有效、讓使用者選模型）。"""
    r = requests.get(f"{base_url.rstrip('/')}/models",
                     headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
    if r.status_code == 401:
        raise PolishError("OpenAI API 金鑰無效，請確認是否複製完整")
    r.raise_for_status()
    skip = ("embedding", "whisper", "tts", "dall-e", "image", "audio", "realtime",
            "moderation", "transcribe", "search", "davinci", "babbage")
    ids = [m["id"] for m in r.json().get("data", [])]
    ids = [i for i in ids if i.startswith(("gpt", "o")) and not any(s in i for s in skip)
           and not re.search(r"-\d{4}-\d{2}-\d{2}$|-\d{4}$|preview", i)]  # 帶日期的舊版本不列出
    return sorted(ids)


def _chunks(segments: list[dict]) -> list[list[int]]:
    out, cur, size = [], [], 0
    for i, s in enumerate(segments):
        n = len(s["text"])
        if cur and size + n > CHUNK_CHARS:
            out.append(cur)
            cur, size = [], 0
        cur.append(i)
        size += n
    if cur:
        out.append(cur)
    return out


def _call(api_key: str, model: str, base_url: str, system: str, payload: list[dict]) -> dict[int, str]:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": json.dumps({"segments": payload}, ensure_ascii=False)}],
        "response_format": {"type": "json_object"},
    }
    last = None
    for attempt in range(3):
        try:
            r = requests.post(f"{base_url.rstrip('/')}/chat/completions", json=body,
                              headers={"Authorization": f"Bearer {api_key}"}, timeout=180)
            if r.status_code == 401:
                raise PolishError("OpenAI API 金鑰無效")
            if r.status_code == 404:
                raise PolishError(f"找不到模型 {model}，請換一個模型")
            if r.status_code in (429, 500, 502, 503, 504):
                try:
                    detail = r.json()["error"]["message"]
                except Exception:  # noqa: BLE001
                    detail = r.text[:200]
                if "quota" in detail.lower():
                    raise PolishError("OpenAI 帳戶額度不足：" + detail)
                last = PolishError(f"OpenAI 暫時無法使用（{r.status_code}）：{detail}")
                time.sleep(3 * (attempt + 1))
                continue
            if not r.ok:
                try:
                    detail = r.json()["error"]["message"]
                except Exception:  # noqa: BLE001
                    detail = r.text[:200]
                raise PolishError(f"OpenAI 回傳錯誤（{r.status_code}）：{detail}")
            content = r.json()["choices"][0]["message"]["content"]
            data = json.loads(content)
            got = {int(x["id"]): str(x.get("text", "")) for x in data["segments"]}
            if set(got) != {p["id"] for p in payload}:
                raise ValueError("回傳的段落編號和送出的不一致")
            return got
        except PolishError:
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            last = e
            time.sleep(2)
    raise PolishError(f"潤稿失敗：{last}")


def polish(result: dict, api_key: str, model: str, *, base_url: str = DEFAULT_BASE_URL,
           glossary: str = "", prompt: str | None = None,
           progress: Callable[[float], None] = lambda p: None) -> dict:
    """回傳潤稿後的新 result（不修改傳入的 result）。"""
    segs = [dict(s) for s in result["segments"]]
    speakers = result.get("speakers", {})
    system = (prompt or POLISH_DEFAULT).strip()
    if glossary.strip():
        system += "\n\n以下是這場會議會出現的人名、專有名詞，聽起來相近的字請改成這些：\n" + glossary.strip()
    system += "\n\n" + POLISH_FORMAT

    chunks = _chunks(segs)
    done = [0]

    def run(idx: list[int]) -> dict[int, str]:
        payload = [{"id": i, "speaker": speakers.get(segs[i]["speaker"], segs[i]["speaker"]),
                    "text": segs[i]["text"]} for i in idx]
        got = _call(api_key, model, base_url, system, payload)
        done[0] += 1
        progress(done[0] / len(chunks))
        return got

    texts: dict[int, str] = {}
    with ThreadPoolExecutor(WORKERS) as pool:
        for got in pool.map(run, chunks):
            texts.update(got)

    # 套用修正；空字串的段落把時間併進前一段（同一位發言人），否則併進下一段
    out: list[dict] = []
    pending_start = None
    for i, s in enumerate(segs):
        text = texts.get(i, s["text"]).strip()
        if not text:
            if out and out[-1]["speaker"] == s["speaker"]:
                out[-1]["end"] = max(out[-1]["end"], s["end"])
            elif pending_start is None:
                pending_start = s["start"]
            continue
        s["text"] = text
        if pending_start is not None:
            s["start"] = min(s["start"], pending_start)
            pending_start = None
        out.append(s)

    used = {s["speaker"] for s in out}
    new = dict(result, segments=out,
               speakers={k: v for k, v in speakers.items() if k in used} or speakers,
               polished={"model": model, "time": time.time()})
    return new


# ---------------------------------------------------------------- AI 重點整理
SUMMARY_DEFAULT = """你是專業的會議記錄整理員。輸入是一場會議的逐字稿，每行格式是「[時間] 發言人（代號）：內容」。

請整理出：
- 會議目的：一到兩句話。
- 會議重點：討論了什麼、提出哪些資訊或問題，每點一句話。
- 會議結論：做了哪些決定、達成哪些共識。
- 各發言人重點：每位發言人提出的主要觀點、報告內容。
- 各發言人待辦事項：每位發言人要負責的事。

規則：
- 只根據逐字稿的內容，不要猜測或補充逐字稿沒有的資訊。
- 逐字稿沒有明確提到的項目就留空；目的不明確時寫「逐字稿中沒有明確說明」。
- 待辦事項要具體寫出「做什麼」，有提到期限就寫進去（例如「下週五前寄出報價單給客戶」）；只列出會議中明確被指派或本人答應要做的事。
- 每一位有實質發言的人都要列出；只有幾句招呼語的人可以省略。
- 語音辨識可能有錯字，請依上下文理解；人名、專有名詞照逐字稿寫。
- 使用繁體中文、台灣用語。"""

SUMMARY_FORMAT = """【輸出格式（固定）】
只輸出 JSON，格式如下；沒有內容的項目用空陣列 []；speakers 的 id 使用逐字稿括號裡的代號（例如 S1）：
{
  "purpose": "會議目的",
  "key_points": ["會議重點"],
  "conclusions": ["會議結論"],
  "speakers": [{"id": "S1", "points": ["這位發言人的重點"], "todos": ["這位發言人的待辦事項"]}]
}"""

MERGE_PROMPT = """以下是同一場會議依時間切成幾個部分後，各部分的整理結果（JSON 陣列）。
請合併成整場會議的一份整理，格式和每個部分相同：
{"purpose": "...", "key_points": [...], "conclusions": [...], "speakers": [{"id": "S1", "points": [...], "todos": [...]}]}
重複的內容合併，後面部分推翻前面的決定時以後面為準。使用繁體中文、台灣用語。只輸出 JSON。"""

SUMMARY_CHUNK = 40000  # 逐字稿太長時，每部分的字數


def _chat_json(api_key: str, model: str, base_url: str, system: str, user: str) -> dict:
    body = {"model": model, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    last = None
    for attempt in range(3):
        try:
            r = requests.post(f"{base_url.rstrip('/')}/chat/completions", json=body,
                              headers={"Authorization": f"Bearer {api_key}"}, timeout=300)
            if r.status_code == 401:
                raise PolishError("OpenAI API 金鑰無效")
            if r.status_code == 404:
                raise PolishError(f"找不到模型 {model}，請換一個模型")
            if not r.ok:
                try:
                    detail = r.json()["error"]["message"]
                except Exception:  # noqa: BLE001
                    detail = r.text[:200]
                if "quota" in detail.lower():
                    raise PolishError("OpenAI 帳戶額度不足：" + detail)
                if r.status_code in (429, 500, 502, 503, 504):
                    last = PolishError(f"OpenAI 暫時無法使用（{r.status_code}）：{detail}")
                    time.sleep(3 * (attempt + 1))
                    continue
                raise PolishError(f"OpenAI 回傳錯誤（{r.status_code}）：{detail}")
            return json.loads(r.json()["choices"][0]["message"]["content"])
        except PolishError:
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            last = e
            time.sleep(2)
    raise PolishError(f"重點整理失敗：{last}")


def _clean_summary(data: dict, speaker_ids: set[str]) -> dict:
    def strs(v):
        return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []
    speakers = []
    for s in data.get("speakers") or []:
        if isinstance(s, dict) and s.get("id") in speaker_ids:
            speakers.append({"id": s["id"], "points": strs(s.get("points")),
                             "todos": [{"text": t, "done": False} for t in strs(s.get("todos"))]})
    return {"purpose": str(data.get("purpose") or "").strip(),
            "key_points": strs(data.get("key_points")), "conclusions": strs(data.get("conclusions")),
            "speakers": speakers}


def summarize(result: dict, api_key: str, model: str, *, base_url: str = DEFAULT_BASE_URL,
              prompt: str | None = None, progress: Callable[[float], None] = lambda p: None) -> dict:
    names = result.get("speakers", {})
    system = (prompt or SUMMARY_DEFAULT).strip() + "\n\n" + SUMMARY_FORMAT

    def stamp(sec: float) -> str:
        sec = int(sec)
        return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60:02d}:{sec % 60:02d}"

    lines = [f"[{stamp(s['start'])}] {names.get(s['speaker'], s['speaker'])}（{s['speaker']}）：{s['text']}"
             for s in result["segments"]]
    parts, cur, size = [], [], 0
    for line in lines:
        if cur and size + len(line) > SUMMARY_CHUNK:
            parts.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line)
    if cur:
        parts.append(cur)

    progress(0.05)
    if len(parts) == 1:
        data = _chat_json(api_key, model, base_url, system, "\n".join(parts[0]))
    else:
        partial = []
        for i, p in enumerate(parts):
            partial.append(_chat_json(api_key, model, base_url, system,
                                      f"（這是會議的第 {i + 1}/{len(parts)} 部分）\n" + "\n".join(p)))
            progress(0.05 + 0.8 * (i + 1) / len(parts))
        data = _chat_json(api_key, model, base_url, MERGE_PROMPT, json.dumps(partial, ensure_ascii=False))
    progress(1)
    return {**_clean_summary(data, set(names)), "model": model, "time": time.time()}
