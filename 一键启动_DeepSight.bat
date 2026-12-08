@echo off
chcp 65001 >nul
title DeepSight Agent Quick Launcher
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Python was not found in PATH. Please install Python or run quick_start.py in PyCharm.
    pause
    exit /b 1
)

python quick_start.py
echo.
pause
