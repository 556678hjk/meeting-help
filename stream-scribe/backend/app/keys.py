"""在網頁上設定 OpenAI 金鑰：和 audio-transcriber 共用同一個 .env。

- 存到共用的 audio-transcriber/.env（audio-transcriber 的「AI 潤稿設定」也是改這個檔）
- stream-scribe 自己的 .env 也有設定金鑰的話，一起更新（不然那把舊金鑰會優先）
- 保留檔案裡其他設定和註解；先寫暫存檔再取代
- 金鑰只回傳遮住的樣子（sk-…abcd），不會把完整金鑰送回瀏覽器
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import httpx

KEY = "OPENAI_API_KEY"
HEADER = ("# 會議工具共用的金鑰設定（等同帳號密碼，不要分享、不要上傳到 GitHub）\n"
          "# OPENAI_API_KEY：OpenAI API 金鑰  https://platform.openai.com/api-keys\n")
KEY_HINT = ("這不是 OpenAI API 金鑰。金鑰是 sk- 開頭、很長的一串字（例如 sk-proj-…）；"
            "key_ 開頭的是金鑰的編號（Key ID），不能使用。")
SKIP_MODELS = ("embedding", "whisper", "tts", "dall-e", "image", "audio", "realtime",
               "moderation", "transcribe", "search", "davinci", "babbage")


class KeySettingError(ValueError):
    pass


def mask(key: str) -> str:
    return f"{key[:3]}…{key[-4:]}" if len(key) > 12 else "…"


def check_format(key: str) -> None:
    if not key.startswith("sk-") or len(key) < 40 or re.search(r"\s", key):
        raise KeySettingError(KEY_HINT)


def _set_line(path: Path, value: str | None, create: bool) -> bool:
    """把 path 裡的 OPENAI_API_KEY 改成 value（None = 刪掉）。檔案沒有這一行時：create 才新增。回傳有沒有改。"""
    lines = path.read_text("utf-8-sig").splitlines() if path.is_file() else []
    out, found = [], False
    for line in lines:
        k = line.strip().partition("=")[0].strip().upper() if "=" in line and not line.strip().startswith("#") else None
        if k == KEY:
            if not found and value:
                out.append(f"{KEY}={value}")
            found = True
            continue
        out.append(line)
    if not found:
        if not create or not value:
            return False
        if not lines:
            out = HEADER.splitlines() + [""]
        out.append(f"{KEY}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out).rstrip("\n") + "\n", "utf-8")
    os.replace(tmp, path)
    return True


def save_key(settings, key: str | None) -> None:
    """key = None：清除。"""
    shared = settings.shared_env_file
    if shared.parent.is_dir():
        _set_line(shared, key, create=True)
        for p in settings.own_env_files:  # 自己的 .env 有舊金鑰：一起改（清除時一起刪）
            _set_line(p, key, create=False)
    else:  # 沒有 audio-transcriber 資料夾：存在 stream-scribe/.env
        _set_line(settings.own_env_files[0], key, create=True)
        for p in settings.own_env_files[1:]:
            _set_line(p, key, create=False)


async def list_models(key: str, client: httpx.AsyncClient | None = None) -> list[str]:
    """這把金鑰可以用的對話模型（同時確認金鑰有效）。金鑰無效時丟 KeySettingError。"""
    own = client is None
    client = client or httpx.AsyncClient(timeout=15)
    try:
        r = await client.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"})
    finally:
        if own:
            await client.aclose()
    if r.status_code == 401:
        raise KeySettingError("OpenAI API 金鑰無效，請確認是否複製完整")
    r.raise_for_status()
    ids = [m["id"] for m in r.json().get("data", [])]
    ids = [i for i in ids if i.startswith(("gpt", "o")) and not any(s in i for s in SKIP_MODELS)
           and not re.search(r"-\d{4}-\d{2}-\d{2}$|-\d{4}$|preview", i)]
    return sorted(ids)
