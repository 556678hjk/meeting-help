@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 建立 Python 環境並安裝套件（約 3 GB，需要一些時間）...
if not exist ".venv\Scripts\python.exe" python -m venv .venv
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
echo.
echo 安裝完成！之後執行 start.bat 就可以開始使用。
pause
