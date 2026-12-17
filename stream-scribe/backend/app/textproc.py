"""辨識文字的後處理：中文轉繁體（台灣用語），用 OpenCC（可選，沒裝就不轉）。"""
from __future__ import annotations

from functools import lru_cache
from typing import Optional


@lru_cache(maxsize=1)
def _converter():
    try:
        from opencc import OpenCC
    except ImportError:
        return None
    return OpenCC("s2twp")


def is_chinese(lang: Optional[str]) -> bool:
    return bool(lang) and lang.lower().split("-")[0] in ("zh", "cmn", "yue")


def guess_language(text: str) -> Optional[str]:
    """服務沒有回報語言時（例如 gpt-live-transcribe）：有中文字就是中文，只有英文字母就是英文，其他不猜。"""
    if any("\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" for ch in text):
        return "zh"
    if any(ch.isascii() and ch.isalpha() for ch in text):
        return "en"
    return None


def postprocess(text: str, language: Optional[str], traditional: bool) -> tuple[str, Optional[str]]:
    """回傳（處理後文字, 語言標記）。中文且開啟轉換時輸出 zh-TW。"""
    if not language:
        language = guess_language(text)
    if traditional and is_chinese(language):
        conv = _converter()
        if conv is not None:
            return conv.convert(text), "zh-TW"
    return text, language
