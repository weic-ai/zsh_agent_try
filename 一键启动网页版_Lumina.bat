@echo off
chcp 65001 >nul
title Lumina Studio Web Server
set "PROJECT_DIR=%~dp0"
if exist "%PROJECT_DIR%launch_web.py" goto :run
if exist "D:\反重力D盘项目\agent平台构建\launch_web.py" set "PROJECT_DIR=D:\反重力D盘项目\agent平台构建\"
if exist "%PROJECT_DIR%launch_web.py" goto :run
echo [ERROR] launch_web.py not found. Please place this bat in the project folder or use a shortcut.
pause
exit /b 1
:run
cd /d "%PROJECT_DIR%"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
python launch_web.py
pause
