@echo off
setlocal enabledelayedexpansion

REM One-click bootstrap + run (Windows)
cd /d "%~dp0"

echo [1/6] Checking Python...
set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
  where python >nul 2>nul && set "PY_CMD=python"
)
if not defined PY_CMD (
  echo [ERROR] Python 3 not found. Please install Python 3.10+ and retry.
  exit /b 1
)

echo [2/6] Creating virtual environment if missing...
if not exist ".venv\Scripts\python.exe" (
  %PY_CMD% -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create .venv
    exit /b 1
  )
)

echo [3/6] Installing dependencies...
call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip setuptools wheel
if errorlevel 1 (
  echo [ERROR] pip upgrade failed.
  exit /b 1
)
python -m pip install -r requirements.full.txt
if errorlevel 1 (
  echo [ERROR] Dependency install failed.
  exit /b 1
)

echo [4/6] Ensuring config.yaml exists...
if not exist "config.yaml" (
  copy /Y "config.example.yaml" "config.yaml" >nul
  echo [INFO] Created config.yaml from config.example.yaml
)

echo [4.5/6] Optional Playwright browser install for tieba_post...
findstr /R /C:"^[ ]*tieba_delivery_mode:[ ]*\"*tieba_post\"*" "config.yaml" >nul
if not errorlevel 1 (
  python -m playwright install chromium
)

echo [5/6] Optional checks for external tools...
where adb >nul 2>nul
if errorlevel 1 echo [WARN] adb not found in PATH. tieba_chat mode may fail.
where appium >nul 2>nul
if errorlevel 1 echo [WARN] appium not found in PATH. tieba_chat mode may fail.

echo [6/6] Launching main program (GUI)...
python -m src.gui
set "EC=%ERRORLEVEL%"
if not "%EC%"=="0" (
  echo [WARN] GUI exited with code %EC%. Trying CLI daemon fallback...
  python -m src.main --config .\config.yaml run-daemon --interval 120
  exit /b %ERRORLEVEL%
)
exit /b 0
