"""start.bat 用：requirements.txt 改過（例如 git pull 拉到新套件）就重新安裝後端套件。

安裝成功後在 .venv 裡寫一個記號檔，之後只有 requirements.txt 比記號檔新才會再裝。
結束代碼：0 = 最新或安裝成功，1 = 安裝失敗。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
REQS = BACKEND / "requirements.txt"
STAMP = BACKEND / ".venv" / ".requirements-installed"


def stale(reqs: Path = REQS, stamp: Path = STAMP) -> bool:
    return not stamp.is_file() or reqs.stat().st_mtime > stamp.stat().st_mtime


def main() -> int:
    if not stale():
        return 0
    print("[1/3] 安裝／更新後端套件...")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(REQS)])
    if r.returncode != 0:
        return 1
    STAMP.write_text("ok\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
