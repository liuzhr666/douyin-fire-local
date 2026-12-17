@echo off
setlocal
set "PROJECT_DIR=%~dp0"

if not exist "%PROJECT_DIR%.venv\Scripts\python.exe" (
    echo Virtual environment not found. Run install.bat first.
    exit /b 1
)

"%PROJECT_DIR%.venv\Scripts\python.exe" "%PROJECT_DIR%run.py" --login
exit /b %ERRORLEVEL%
