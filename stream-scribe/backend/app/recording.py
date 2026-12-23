"""保存錄音：把收到的 PCM16 音訊邊錄邊壓成 MP3。

- 用 imageio-ffmpeg 內附的 ffmpeg（pip 安裝，不用另外裝），沒有的話才找系統的 ffmpeg
- 邊錄邊寫：MP3 是一格一格獨立的，程式中途被關掉，已經寫進去的部分還是能播
- 暫停的那段補上靜音，讓錄音裡的時間 = 逐字稿每段的時間（都包含暫停）
- 寫檔在背景執行緒做，不會卡住收音訊和辨識
"""
from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Optional

log = logging.getLogger("streamscribe.recording")

AUDIO_EXT = ".mp3"
BITRATE = "64k"            # 單聲道語音：64 kbps 很清楚，一小時約 28 MB
MB_PER_HOUR = 28
SILENCE_CHUNK = 1.0        # 補靜音時每次寫幾秒


def ffmpeg_exe() -> Optional[str]:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 —— 沒裝 imageio-ffmpeg：找系統的
        return shutil.which("ffmpeg")


def recording_info() -> dict:
    ok = ffmpeg_exe() is not None
    return {"available": ok, "format": "mp3", "mb_per_hour": MB_PER_HOUR,
            "reason": None if ok else "找不到 ffmpeg：請重新執行 start.bat（會自動安裝需要的套件）"}


class RecordingError(RuntimeError):
    pass


class AudioRecorder:
    def __init__(self, path: Path, sample_rate: int):
        self.path = Path(path)
        self.sample_rate = sample_rate
        self.proc: Optional[subprocess.Popen] = None
        self.q: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self.thread: Optional[threading.Thread] = None
        self.error: Optional[str] = None
        self.bytes_written = 0
        self.seconds = 0.0          # 已經交給錄音的長度（含補的靜音）

    def start(self) -> None:
        exe = ffmpeg_exe()
        if not exe:
            raise RecordingError(recording_info()["reason"])
        cmd = [exe, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "s16le", "-ar", str(self.sample_rate), "-ac", "1", "-i", "pipe:0",
               "-c:a", "libmp3lame", "-b:a", BITRATE, "-f", "mp3", str(self.path)]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, creationflags=flags)
        except OSError as e:
            raise RecordingError(f"無法啟動 ffmpeg：{e}") from e
        self.thread = threading.Thread(target=self._pump, name="audio-recorder", daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        assert self.proc and self.proc.stdin
        while True:
            data = self.q.get()
            if data is None:
                break
            if self.error:
                continue  # 已經壞了：丟掉，等關閉
            try:
                self.proc.stdin.write(data)
                self.bytes_written += len(data)
            except OSError as e:  # ffmpeg 意外結束（例如磁碟滿了）
                self.error = f"錄音檔寫入失敗：{e}"
                log.warning(self.error)
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def write(self, pcm: bytes) -> None:
        """收到的音訊（PCM16 mono）。不會卡住：放進佇列，由背景執行緒寫。"""
        if self.proc is not None:
            self.q.put(bytes(pcm))
            self.seconds += len(pcm) / 2 / self.sample_rate

    def write_silence(self, seconds: float) -> None:
        """補上靜音（暫停的時間），讓錄音時間和逐字稿時間對齊。"""
        remaining = int(seconds * self.sample_rate)
        step = int(SILENCE_CHUNK * self.sample_rate)
        while remaining > 0:
            n = min(step, remaining)
            self.write(b"\0\0" * n)
            remaining -= n

    def close(self, timeout: float = 60.0) -> Optional[str]:
        """寫完剩下的、等 ffmpeg 收尾。會花一點時間（在背景執行緒呼叫）。回傳錯誤訊息或 None。"""
        if self.proc is None:
            return self.error
        self.q.put(None)
        if self.thread:
            self.thread.join(timeout)
        # 不用 communicate()：stdin 已經由 _pump 關掉，macOS / Linux 版的 communicate()
        # 會先 flush stdin，丟出「flush of closed file」。改成等 ffmpeg 結束再讀 stderr。
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            self.error = self.error or "錄音檔收尾逾時，最後一段可能不完整"
        else:
            if self.proc.returncode != 0 and not self.error:
                err = self.proc.stderr.read() if self.proc.stderr else b""
                self.error = "錄音檔壓縮失敗：" + (err or b"").decode("utf-8", "replace").strip()[:200]
        if self.proc.stderr:
            self.proc.stderr.close()
        self.proc = None
        return self.error
