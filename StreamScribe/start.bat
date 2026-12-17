@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---- 後端：第一次執行時建立 Python 虛擬環境並安裝套件
if not exist "backend\.venv\Scripts\python.exe" (
  echo [1/3] 建立 Python 環境並安裝套件（只有第一次）...
  python -m venv backend\.venv || goto :nopython
  backend\.venv\Scripts\python -m pip install -q --upgrade pip
  backend\.venv\Scripts\python -m pip install -q -r backend\requirements.txt || goto :fail
)

rem ---- 前端：沒有 build 過就 build（改了前端程式後，刪掉 frontend\dist 再執行一次）
if not exist "frontend\dist\index.html" (
  echo [2/3] 安裝並建置前端（只有第一次）...
  where npm >nul 2>nul || goto :nonode
  pushd frontend
  call npm install --no-fund --no-audit || (popd & goto :fail)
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
