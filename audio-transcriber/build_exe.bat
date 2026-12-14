@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 請先執行 setup.bat 安裝。
  pause
  exit /b 1
)
echo 打包「會議逐字稿.exe」...
".venv\Scripts\python.exe" -m pip install -q pyinstaller
".venv\Scripts\python.exe" -m PyInstaller --onefile --noconsole --clean --name "會議逐字稿" ^
  --distpath . --workpath build --specpath build launcher.py
if errorlevel 1 (
  echo 打包失敗。
  pause
  exit /b 1
)
rmdir /s /q build
echo.
echo 完成！雙擊「會議逐字稿.exe」就會打開視窗。
pause
