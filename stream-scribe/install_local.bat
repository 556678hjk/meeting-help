@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
rem 安裝本機 Faster-Whisper（只有 NVIDIA 顯示卡的電腦需要）
where nvidia-smi >nul 2>nul || (
  echo 沒有偵測到 NVIDIA 顯示卡（找不到 nvidia-smi）。
  echo 沒有顯示卡的電腦請使用 OpenAI 即時轉錄，不需要安裝本機模型。
  pause
  exit /b 1
)
nvidia-smi -L
if not exist "backend\.venv\Scripts\python.exe" python -m venv backend\.venv || goto :fail
echo 安裝 faster-whisper 與 CUDA 執行檔（約 1.5 GB，需要幾分鐘）...
backend\.venv\Scripts\python -m pip install -r backend\requirements-local.txt || goto :fail
echo.
echo 完成。第一次使用本機模型時會下載 large-v3（約 3 GB）；如果 audio-transcriber 已經下載過，會直接共用。
pause
exit /b 0
:fail
echo 安裝失敗，請看上面的錯誤訊息。
pause
exit /b 1
