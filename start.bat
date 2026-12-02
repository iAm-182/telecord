@echo off
cd /d "%~dp0"
if not exist ".env" (
    echo [ERROR] File .env belum ada. Salin .env.example ke .env dan isi kredensial dulu.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" run.py
pause
