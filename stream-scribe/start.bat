@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---- 後端：第一次執行時建立 Python 虛擬環境
if not exist "backend\.venv\Scripts\python.exe" (
  echo [1/3] 建立 Python 環境（只有第一次）...
  python -m venv backend\.venv || goto :nopython
  backend\.venv\Scripts\python -m pip install -q --upgrade pip
)
rem      套件：第一次、或 requirements.txt 有更新（包括 git pull 拉下來的）就安裝
backend\.venv\Scripts\python scripts\backend_deps.py || goto :fail

rem ---- 前端：沒建置過、或前端程式有更新（包括 git pull 拉下來的）就自動重新建置
rem      結束代碼 0 = 最新、1 = 要建置、2 = 要先安裝套件再建置
backend\.venv\Scripts\python scripts\frontend_stale.py
set FE=%ERRORLEVEL%
if %FE% GEQ 1 (
  where npm >nul 2>nul || goto :nonode
  pushd frontend
  if %FE% GEQ 2 (
    echo [2/3] 安裝前端套件...
    call npm install --no-fund --no-audit || (popd & goto :fail)
  )
  echo [2/3] 建置前端...
  call npm run build || (popd & goto :fail)
  popd
)

echo [3/3] 啟動 StreamScribe：http://127.0.0.1:8770
echo        這個視窗要保持開著，關掉就會停止。
start "" http://127.0.0.1:8770
cd backend
.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8770
goto :eof

:nopython
echo 找不到 Python。請先安裝 Python 3.10 以上版本（安裝時勾選 Add to PATH）。
pause
exit /b 1
:nonode
echo 找不到 Node.js。請先安裝 Node.js 18 以上版本。
pause
exit /b 1
:fail
echo 安裝失敗，請看上面的錯誤訊息。
pause
exit /b 1
