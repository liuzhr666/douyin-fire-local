@echo off
setlocal
set "PROJECT_DIR=%~dp0"

where py >nul 2>nul
if errorlevel 1 (
    echo Python launcher "py" was not found.
    exit /b 1
)

if not exist "%PROJECT_DIR%.venv\Scripts\python.exe" (
    py -3 -m venv "%PROJECT_DIR%.venv"
    if errorlevel 1 exit /b %ERRORLEVEL%
)

"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 exit /b %ERRORLEVEL%
"%PROJECT_DIR%.venv\Scripts\python.exe" -m pip install -r "%PROJECT_DIR%requirements.txt"
if errorlevel 1 exit /b %ERRORLEVEL%
"%PROJECT_DIR%.venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 exit /b %ERRORLEVEL%

echo Installation complete. Run login.bat to sign in to Douyin manually.
