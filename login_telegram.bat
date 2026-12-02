@echo off
cd /d "%~dp0"
if not exist ".env" (
    echo [ERROR] File .env belum ada. Salin .env.example ke .env dan isi TG_API_ID + TG_API_HASH dulu.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m telecord.tg_login
pause
