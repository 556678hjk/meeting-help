"""下載資料包（ZIP）：錄音檔、逐字稿 CSV、會議記錄 Markdown。

- 錄音.<原本的副檔名>：上傳或錄下來的原始檔
- 逐字稿.csv：開始、結束、發言人、內容（Excel 直接開：UTF-8 BOM、CRLF）
- 逐字稿(AI潤稿).csv：有 AI 潤稿版才有
- 會議記錄.md：會議時間、長度、發言人、AI 重點整理（有的話）、完整逐字稿（有潤稿版就用潤稿版）
"""
from __future__ import annotations

import csv
import io
import re
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

WEEK = "一二三四五六日"


def fmt_time(sec: float, full: bool = False) -> str:
    s = int(sec or 0)
    h, m, s = s // 3600, s // 60 % 60, s % 60
    if full:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_meeting(ts: float) -> str:
    d = datetime.fromtimestamp(ts)
    return f"{d.year}/{d.month}/{d.day}（{WEEK[d.weekday()]}）{d.hour:02d}:{d.minute:02d}"


def safe_name(name: str) -> str:
    """檔名用：去掉副檔名和 Windows 不能用的字元。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", Path(name or "").stem).strip(" .")
    return name[:80] or "逐字稿"


def _speaker(result: dict, sid: str) -> str:
    return (result.get("speakers") or {}).get(sid) or sid or ""


def to_csv(result: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["開始", "結束", "發言人", "內容"])
    for s in result.get("segments", []):
        w.writerow([fmt_time(s["start"], True), fmt_time(s["end"], True), _speaker(result, s.get("speaker")), s["text"]])
    return "\ufeff" + buf.getvalue()


def _esc(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>#|])", r"\\\1", str(text))


def to_markdown(result: dict, summary: Optional[dict], meeting: dict, polished: bool) -> str:
    """meeting：{"time": 時間戳, "source": 說明}；polished：逐字稿用的是不是 AI 潤稿版。"""
    e = _esc
    name = lambda sid: e(_speaker(result, sid))  # noqa: E731
    out = [f"# {e(safe_name(result.get('filename') or ''))}", "",
           f"- 會議時間：{fmt_meeting(meeting['time'])}（依據：{meeting['source']}）",
           f"- 長度：{fmt_time(result.get('duration', 0))}",
           f"- 錄音檔：{e(result.get('filename') or '')}"]
    used = list(dict.fromkeys(s.get("speaker") for s in result.get("segments", []) if s.get("speaker")))
    if result.get("diarized") and used:
        out.append(f"- 發言人：{'、'.join(name(sid) for sid in used)}")
    out.append("")

    if summary:
        def filled(items):
            return [t for t in items if (t if isinstance(t, str) else t.get("text", "")).strip()]

        def bullets(items, empty="（逐字稿中沒有明確提到）"):
            return [f"- {e(t)}" for t in filled(items)] or [empty]

        out += ["## 重點整理", "", "### 會議目的", "", e(summary.get("purpose") or "（逐字稿中沒有明確說明）"), "",
                "### 會議重點", "", *bullets(summary.get("key_points", [])), "",
                "### 會議結論", "", *bullets(summary.get("conclusions", [])), ""]
        speakers = summary.get("speakers", [])
        with_points = [sp for sp in speakers if filled(sp.get("points", []))]
        if with_points:
            out += ["### 各發言人重點整理", ""]
            for sp in with_points:
                out += [f"**{name(sp['id'])}**", "", *bullets(sp["points"]), ""]
        out += ["### 各發言人待辦事項", ""]
        with_todos = [sp for sp in speakers if filled(sp.get("todos", []))]
        if not with_todos:
            out += ["（會議中沒有明確指派的待辦事項）", ""]
        for sp in with_todos:
            out += [f"**{name(sp['id'])}**", "",
                    *[f"- [{'x' if t.get('done') else ' '}] {e(t['text'])}" for t in filled(sp["todos"])], ""]
        if summary.get("model"):
            when = f" 整理於 {fmt_meeting(summary['time'])}" if summary.get("time") else ""
            out += [f"*由 {e(summary['model'])}{when}*", ""]

    out += ["## 逐字稿" + ("（AI 潤稿版）" if polished else ""), ""]
    segs = [s for s in result.get("segments", []) if s.get("text", "").strip()]
    if not segs:
        out.append("（沒有任何文字）")
    for s in segs:
        who = f" {name(s['speaker'])}：" if s.get("speaker") and result.get("diarized") else " "
        out.append(f"- **{fmt_time(s['start'])}**{who}{e(s['text'])}")
    return "\n".join(out).rstrip() + "\n"


def build(audio: Optional[Path], original: dict, polished: Optional[dict], summary: Optional[dict],
          meeting: dict) -> Path:
    """建立 ZIP，回傳暫存檔路徑（用完要刪）。"""
    tmp = tempfile.NamedTemporaryFile(prefix="transcript_", suffix=".zip", delete=False)
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w") as z:
        def text(name: str, content: str) -> None:
            z.writestr(zipfile.ZipInfo(name, datetime.now().timetuple()[:6]), content.encode("utf-8"),
                       compress_type=zipfile.ZIP_DEFLATED)

        if audio and audio.is_file():
            z.write(audio, f"錄音{audio.suffix}", compress_type=zipfile.ZIP_STORED)  # 音檔多半已經壓縮過
        text("逐字稿.csv", to_csv(original))
        if polished:
            text("逐字稿(AI潤稿).csv", to_csv(polished))
        text("會議記錄.md", to_markdown(polished or original, summary, meeting, polished is not None))
    return Path(tmp.name)
