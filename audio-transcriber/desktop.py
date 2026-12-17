"""會議錄音逐字稿：桌面版。啟動伺服器，並在獨立的應用程式視窗（不是瀏覽器分頁）打開網頁。

由「會議逐字稿.exe」用 .venv 的 pythonw 執行（沒有黑色視窗）。關掉視窗時伺服器也會一起停止。
如果已經有伺服器在跑（例如 start.bat 開著），就直接開視窗連過去，不會再開一個。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
HOST, PORT = "127.0.0.1", 8765
URL = f"http://{HOST}:{PORT}"
LOG = BASE / "data" / "desktop.log"

# pythonw 沒有主控台：把輸出寫到記錄檔，出錯時才查得到原因
if sys.stdout is None or sys.stderr is None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout = sys.stderr = open(LOG, "a", encoding="utf-8", buffering=1)
    print(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 啟動 =====")

import webview  # noqa: E402


def server_running() -> bool:
    try:
        with urllib.request.urlopen(URL + "/api/info", timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def busy_jobs() -> int:
    """還在處理或排隊中的工作數；查不到就當作 0。"""
    try:
        with urllib.request.urlopen(URL + "/api/jobs", timeout=2) as r:
            jobs = json.load(r)
        return sum(j.get("status") in ("queued", "running") for j in jobs)
    except Exception:  # noqa: BLE001
        return 0


def start_server():
    import uvicorn

    import app

    server = uvicorn.Server(uvicorn.Config(app.app, host=HOST, port=PORT, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(600):  # 第一次載入 torch 等套件比較久，最多等 60 秒
        if server.started:
            return server, thread
        if not thread.is_alive():
            raise RuntimeError("伺服器啟動失敗，詳細原因請看 data/desktop.log")
        time.sleep(0.1)
    raise RuntimeError("伺服器啟動逾時，詳細原因請看 data/desktop.log")


def main() -> None:
    own_server = None
    if not server_running():
        own_server = start_server()

    webview.settings["ALLOW_DOWNLOADS"] = True  # 匯出 TXT / SRT / CSV 要用到
    window = webview.create_window("會議錄音逐字稿", URL, width=1400, height=900, min_size=(900, 600))

    def on_closing():
        # 只有這個視窗自己開的伺服器才會跟著關；處理中的工作會被中斷，先問一下
        if recording["on"] and not window.create_confirmation_dialog(
                "正在錄音",
                "正在錄音中，關閉視窗的話這段錄音會不見（還沒有存檔）。\n\n建議先按「停止並轉逐字稿」。確定要關閉嗎？"):
            return False
        if own_server is None:
            return True
        n = busy_jobs()
        if n and not window.create_confirmation_dialog(
                "還有工作在處理中",
                f"還有 {n} 個錄音正在處理或排隊。關閉視窗會中斷處理（下次打開時會從頭重新處理）。\n\n確定要關閉嗎？"):
            return False
        return True

    recording = {"on": False}

    def set_recording(on):  # 網頁在開始／停止錄音時呼叫（pywebview.api.set_recording）
        recording["on"] = bool(on)

    window.expose(set_recording)

    def allow_microphone():
        # 網頁內建的 WebView2 每次開啟都會跳出麥克風權限詢問；這是自己的本機網頁，直接允許麥克風
        try:
            import System
            from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState

            def on_permission(_, args):
                if args.PermissionKind == CoreWebView2PermissionKind.Microphone and args.Uri.startswith(URL):
                    args.State = CoreWebView2PermissionState.Allow

            def hook():
                window.native.webview.CoreWebView2.PermissionRequested += on_permission

            window.native.Invoke(System.Action(hook))  # WebView2 只能在視窗的執行緒操作
        except Exception as e:  # noqa: BLE001 —— 失敗的話只是會跳出詢問視窗
            print(f"無法自動允許麥克風：{e}")

    hooked = []

    def on_loaded():
        if not hooked:  # 每次重新整理都會觸發 loaded，只要掛一次
            hooked.append(True)
            allow_microphone()

    window.events.loaded += on_loaded
    window.events.closing += on_closing
    webview.start()

    if own_server is not None:
        server, thread = own_server
        server.should_exit = True
        thread.join(timeout=10)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, f"{e}", "會議錄音逐字稿：無法啟動", 0x10)
        sys.exit(1)
