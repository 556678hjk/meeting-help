"""匯出：TXT、CSV（逐字稿）、Markdown（即時會議記錄）、ZIP 資料包（錄音 + CSV + Markdown）。"""
from __future__ import annotations

import csv
import io
import re
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .schemas.models import Session

PROVIDER_NAME = {"openai": "OpenAI 即時轉錄", "local": "本機 Faster-Whisper", "mock": "模擬模式（不是真實辨識）"}
STATUS_NAME = {"recording": "錄音中", "paused": "已暫停", "completed": "已完成", "interrupted": "中斷", "error": "錯誤"}
WEEK = "一二三四五六日"


def fmt_ts(t: Optional[float]) -> str:
    if t is None:
        return "--:--:--"
    t = int(t)
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


def short_ts(t: Optional[float]) -> str:
    if t is None:
        return "--:--"
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def local_time(iso: str) -> str:
    """2026-12-21T12:54:55Z → 2026/12/21（一）20:54（這台電腦的時區）"""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return iso
    return f"{d.year}/{d.month}/{d.day}（{WEEK[d.weekday()]}）{d.hour:02d}:{d.minute:02d}"


def _num(n: float) -> str:
    return f"{int(round(n)):,}"


def _seconds(sec: float) -> str:
    s = int(round(sec))
    return f"{s} 秒" if s < 60 else (f"{s // 60} 分 {s % 60} 秒" if s % 60 else f"{s // 60} 分")


def usage_text(s: Session) -> str:
    parts = []
    tr = s.usage.get("transcribe") or {}
    if tr.get("seconds") is not None:
        parts.append(f"辨識 {_seconds(tr['seconds'])}")
    elif tr.get("input_tokens") or tr.get("output_tokens"):
        parts.append(f"辨識 {_num(tr.get('input_tokens', 0) + tr.get('output_tokens', 0))} token")
    for kind, name in (("translate", "翻譯"), ("notes", "會議整理")):
        u = s.usage.get(kind) or {}
        if u.get("input_tokens") or u.get("output_tokens"):
            parts.append(f"{name} {_num(u.get('input_tokens', 0) + u.get('output_tokens', 0))} token")
    return " · ".join(parts)


def safe_name(title: str) -> str:
    """檔名用：去掉 Windows 不能用的字元。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title).strip(" .")
    return name[:80] or "逐字稿"


def to_txt(s: Session) -> str:
    lines = [s.title, f"建立時間：{s.created_at}　ASR：{s.asr_provider}", ""]
    if s.asr_provider == "mock":
        lines.insert(1, "※ 模擬模式產生的文字，不是真實語音辨識結果")
    for seg in s.segments:
        if not seg.text:
            continue
        lines.append(f"[{fmt_ts(seg.start_time)}] {seg.text}")
        if seg.translation:
            lines.append(f"{' ' * 11}→ {seg.translation}")
    return "\n".join(lines) + "\n"


def to_csv(s: Session) -> str:
    """逐字稿 CSV（Excel 直接開：UTF-8 BOM、CRLF）。"""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["段落", "開始", "結束", "語言", "內容", "翻譯"])
    for seg in s.segments:
        if seg.text:
            w.writerow([seg.segment_id, fmt_ts(seg.start_time), fmt_ts(seg.end_time), seg.language or "",
                        seg.text, seg.translation or ""])
    return "\ufeff" + buf.getvalue()


def _md_escape(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>#|])", r"\\\1", text)


def to_markdown(s: Session) -> str:
    """即時會議記錄：基本資料、會議整理（有的話）、完整逐字稿。"""
    e = _md_escape
    out = [f"# {e(s.title)}", ""]
    info = [f"- 會議時間：{local_time(s.created_at)}",
            f"- 長度：{short_ts(s.duration_seconds)}",
            f"- 辨識：{PROVIDER_NAME.get(s.asr_provider, s.asr_provider)}"]
    if s.status != "completed":
        info.append(f"- 狀態：{STATUS_NAME.get(s.status, s.status)}" + (f"（{e(s.error)}）" if s.error else ""))
    if usage_text(s):
        info.append(f"- 用量：{usage_text(s)}")
    out += info + [""]
    if s.asr_provider == "mock":
        out += ["> ⚠ 這份是模擬模式產生的文字，不是真實語音辨識結果。", ""]
    if s.complete is False:
        out += ["> ⚠ 停止時等待最後結果逾時，最後一段文字可能不完整。", ""]

    n = s.notes
    if n:
        out += ["## 會議整理", "", "### 會議目的", "", e(n.purpose) or "（無）", ""]
        for title, items in (("會議重點", n.key_points), ("會議結論", n.conclusions)):
            out += [f"### {title}", ""] + ([f"- {e(x)}" for x in items] or ["（無）"]) + [""]
        out += ["### 待辦事項", ""]
        out += [f"- [{'x' if t.done else ' '}] {e(t.text)}" + (f"（負責：{e(t.owner)}）" if t.owner else "")
                for t in n.todos] or ["（無）"]
        out += ["", f"*由 {e(n.model)} 整理於 {local_time(n.created_at)}"
                + ("，之後有手動修改" if n.edited_at else "") + "*", ""]

    out += ["## 逐字稿", ""]
    segs = [x for x in s.segments if x.text]
    if not segs:
        out.append("（沒有任何文字）")
    for seg in segs:
        out.append(f"- **{short_ts(seg.start_time)}** {e(seg.text)}")
        if seg.translation:
            out.append(f"  - {e(seg.translation)}")
    return "\n".join(out).rstrip() + "\n"


def build_package(s: Session, audio: Optional[Path]) -> Path:
    """ZIP 資料包：錄音.mp3（有的話）、逐字稿.csv、即時會議記錄.md。回傳暫存檔路徑（用完要刪）。"""
    tmp = tempfile.NamedTemporaryFile(prefix="streamscribe_", suffix=".zip", delete=False)
    tmp.close()
    now = datetime.now(timezone.utc).astimezone().timetuple()[:6]
    with zipfile.ZipFile(tmp.name, "w") as z:
        def text(name: str, content: str) -> None:
            info = zipfile.ZipInfo(name, now)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.flag_bits |= 0x800  # 檔名是 UTF-8（Windows 檔案總管才不會亂碼）
            z.writestr(info, content.encode("utf-8"))

        if audio and audio.is_file():
            z.write(audio, f"錄音{audio.suffix}", compress_type=zipfile.ZIP_STORED)  # MP3 已經壓縮過
        text("逐字稿.csv", to_csv(s))
        text("即時會議記錄.md", to_markdown(s))
    return Path(tmp.name)
