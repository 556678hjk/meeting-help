"""打包成「會議逐字稿.exe」的小程式：用這個資料夾的 .venv 執行 desktop.py，不出現黑色視窗。

exe 只負責啟動，不含任何套件，所以修改程式後不需要重新打包。
exe 必須放在 audio-transcriber 資料夾裡（和 desktop.py、.venv 同一層）；要放桌面請用「建立捷徑」。
"""
import ctypes
import subprocess
import sys
from pathlib import Path

base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
pythonw = base / ".venv" / "Scripts" / "pythonw.exe"
script = base / "desktop.py"


def error(msg: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, msg, "會議錄音逐字稿", 0x10)
    sys.exit(1)


if not script.exists():
    error(f"找不到 desktop.py。\n\n這個 exe 要放在 audio-transcriber 資料夾裡才能執行；"
          f"想放在桌面的話，請對它按右鍵 →「建立捷徑」，把捷徑拖到桌面。\n\n目前位置：{base}")
if not pythonw.exists():
    error("還沒有安裝需要的套件。\n\n請先執行同一個資料夾裡的 setup.bat，安裝完成後再打開。")

subprocess.Popen([str(pythonw), str(script)], cwd=str(base),
                 creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
                 close_fds=True)
