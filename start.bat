@echo off
setlocal
set "PROJECT_DIR=%~dp0"

if not exist "%PROJECT_DIR%.venv\Scripts\pythonw.exe" (
    echo Virtual environment not found. Run install.bat first.
    exit /b 1
)

wscript.exe "%PROJECT_DIR%start.vbs"
exit /b %ERRORLEVEL%
