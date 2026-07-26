@echo off
chcp 65001 >nul
title Code Agent - zapuskator koda (LM Studio)
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo [!] Python ne nayden v PATH. Postav Python 3 i povtori.
    pause
    exit /b 1
)

python -c "import lmstudio" 2>nul
if errorlevel 1 (
    echo [*] Stavlyu zavisimost lmstudio...
    python -m pip install -r requirements.txt
)

echo.
echo Otkroy v brauzere:  http://127.0.0.1:8777
echo (LM Studio dolzhen byt zapushchen, server :1234)
echo Ctrl+C - stop
echo.
start "" http://127.0.0.1:8777
python code_agent.py
pause
