"""中英即時翻譯：每一句 final 確認後翻成另一種語言（中文 → 英文、英文 → 繁體中文）。

只翻 final，不翻 partial：partial 一直在變，翻了也會被蓋掉，只會多花錢。
翻譯用 OpenAI 的文字模型（預設 gpt-5.4-mini，不開推理，一句約 1 秒）；
模擬模式用 MockTranslator，不連網、不花錢，只用來測試流程。
"""
from __future__ import annotations

import asyncio
from typing import Optional

import httpx

from .textproc import guess_language, is_chinese

OPENAI_URL = "https://api.openai.com/v1/chat/completions"

TARGET_NAME = {"en": "English", "zh-TW": "Traditional Chinese as used in Taiwan (台灣繁體中文)"}

SYSTEM_PROMPT = """You are a simultaneous interpreter for a live meeting. Translate the sentence after "TRANSLATE:" into {target}.
Rules:
- Output only the translation. No quotes, notes, romanization or explanations.
- Lines after "CONTEXT:" are earlier sentences, given only to help you understand; never translate them.
- Keep names, product names, acronyms and technical terms (e.g. BIM) as they are when there is no common translation.
- The sentence comes from speech recognition and may contain small errors; translate the most likely meaning.
- Keep it natural and concise, matching the speaker's tone."""


class TranslateError(RuntimeError):
    pass


def target_for(language: Optional[str], text: str) -> Optional[str]:
    """這句要翻成什麼：中文 → en，英文 → zh-TW；判斷不出語言（例如只有數字）就不翻。"""
    lang = language or guess_language(text)
    if is_chinese(lang):
        return "en"
    if lang and lang.lower().startswith("en"):
        return "zh-TW"
    return None


def build_messages(text: str, target: str, context: list[str]) -> list[dict]:
    user = ""
    if context:
        user += "CONTEXT:\n" + "\n".join(context) + "\n\n"
    user += "TRANSLATE:\n" + text
    return [{"role": "system", "content": SYSTEM_PROMPT.format(target=TARGET_NAME[target])},
            {"role": "user", "content": user}]


class Translator:
    name = "base"
    is_mock = False

    async def translate(self, text: str, target: str, context: list[str]) -> tuple[str, Optional[dict]]:
        """回傳（譯文, 用量）。用量例如 {"input_tokens": 120, "output_tokens": 20, "requests": 1}，沒有就是 None。"""
        raise NotImplementedError

    async def close(self) -> None:
        pass


class MockTranslator(Translator):
    """模擬模式：不呼叫任何服務，回傳標示清楚的假譯文。"""
    name = "mock"
    is_mock = True

    async def translate(self, text: str, target: str, context: list[str]) -> tuple[str, Optional[dict]]:
        await asyncio.sleep(0.05)
        return f"【模擬翻譯→{'英文' if target == 'en' else '中文'}】{text}", None  # 不花錢，沒有用量


class OpenAITranslator(Translator):
    name = "openai"

    def __init__(self, api_key: str, model: str, timeout: float = 15.0):
        self.model = model
        # 整個伺服器共用一個連線池：連線保持開著，之後每句不用再建立 TLS 連線（約省 0.3–1 秒）
        self.client = httpx.AsyncClient(headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout)

    async def translate(self, text: str, target: str, context: list[str]) -> tuple[str, Optional[dict]]:
        body = {"model": self.model, "messages": build_messages(text, target, context),
                "reasoning_effort": "none"}
        last: Exception | None = None
        for attempt in range(2):  # 暫時性錯誤（逾時、429、5xx）重試一次
            try:
                r = await self.client.post(OPENAI_URL, json=body)
            except httpx.HTTPError as e:
                last = e
            else:
                if r.status_code == 200:
                    data = r.json()
                    out = (data["choices"][0]["message"].get("content") or "").strip()
                    if not out:
                        raise TranslateError("翻譯服務回傳空白")
                    return out, _usage(data.get("usage"))
                msg = _error_message(r)
                if r.status_code in (401, 403):
                    raise TranslateError(f"OpenAI 金鑰無法使用翻譯（{msg}）")
                if r.status_code in (400, 404):
                    raise TranslateError(f"翻譯模型 {self.model} 無法使用（{msg}）")
                last = TranslateError(msg)
            if attempt == 0:
                await asyncio.sleep(0.5)
        raise TranslateError(f"翻譯失敗：{last}")

    async def close(self) -> None:
        await self.client.aclose()


def _usage(u: Optional[dict]) -> Optional[dict]:
    if not isinstance(u, dict):
        return None
    out = {"requests": 1, "input_tokens": u.get("prompt_tokens") or 0, "output_tokens": u.get("completion_tokens") or 0}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached:
        out["cached_tokens"] = cached
    return out


def _error_message(r: httpx.Response) -> str:
    try:
        return r.json()["error"]["message"][:200]
    except Exception:  # noqa: BLE001
        return f"HTTP {r.status_code}"


def translation_info(settings) -> dict:
    """給前端：翻譯能不能用、用哪個模型。模擬模式的錄音一律用模擬翻譯，不需要金鑰。"""
    ok = bool(settings.openai_api_key)
    return {"available": ok, "model": settings.translate_model, "cloud": True,
            "reason": None if ok else "還沒有設定 OpenAI API 金鑰（到「會議整理」頁設定）"}


def create_translator(settings, mock: bool) -> Translator:
    if mock:
        return MockTranslator()
    if not settings.openai_api_key:
        raise TranslateError("沒有設定 OPENAI_API_KEY，無法翻譯")
    return OpenAITranslator(settings.openai_api_key, settings.translate_model)
