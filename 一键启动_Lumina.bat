@echo off
chcp 65001 >nul
title Lumina Agent Quick Launcher
set "PROJECT_DIR=%~dp0"
if exist "%PROJECT_DIR%quick_start.py" goto :run
if exist "D:\反重力D盘项目\agent平台构建\quick_start.py" set "PROJECT_DIR=D:\反重力D盘项目\agent平台构建\"
if exist "%PROJECT_DIR%quick_start.py" goto :run
echo [ERROR] quick_start.py not found. Please place this bat in the project folder or use a shortcut.
pause
exit /b 1
:run
cd /d "%PROJECT_DIR%"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Python was not found in PATH.
    pause
    exit /b 1
)
python quick_start.py
echo.
pause
