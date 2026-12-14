@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 第一次使用，請先執行 setup.bat 安裝。
  pause
  exit /b 1
)
".venv\Scripts\python.exe" app.py
pause
