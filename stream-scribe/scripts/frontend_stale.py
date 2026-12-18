"""start.bat 用：前端要不要重新建置？

比較前端原始檔和上次建置結果（frontend/dist/index.html）的修改時間。
git pull 拉下來的檔案修改時間是拉下來的時間，所以更新程式後也會被偵測到。

結束代碼（給 start.bat 判斷）：
    0  不用做事（建置結果是最新的）
    1  要重新建置（npm run build）
    2  要先安裝套件再建置（package.json 變了，或還沒安裝過）
"""
from __future__ import annotations

import sys
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
# 會影響建置結果的檔案（node_modules、dist 不算）
SOURCES = ("src", "public", "index.html", "package.json", "package-lock.json",
           "vite.config.ts", "tsconfig.json")
INSTALL_INPUTS = ("package.json", "package-lock.json")


def newest(paths) -> float:
    latest = 0.0
    for p in paths:
        if p.is_dir():
            latest = max([latest, *(f.stat().st_mtime for f in p.rglob("*") if f.is_file())])
        elif p.is_file():
            latest = max(latest, p.stat().st_mtime)
    return latest


def check(frontend: Path = FRONTEND) -> tuple[int, str]:
    # npm install 完成時會寫入 node_modules/.package-lock.json
    installed = frontend / "node_modules" / ".package-lock.json"
    if not installed.is_file() or newest(frontend / n for n in INSTALL_INPUTS) > installed.stat().st_mtime:
        return 2, "前端套件需要安裝或更新"
    built = frontend / "dist" / "index.html"
    if not built.is_file():
        return 1, "前端還沒建置過"
    if newest(frontend / n for n in SOURCES) > built.stat().st_mtime:
        return 1, "前端程式有更新"
    return 0, "前端是最新的"


if __name__ == "__main__":
    code, reason = check()
    print(reason)
    sys.exit(code)
