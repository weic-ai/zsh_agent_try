@echo off
chcp 65001 >nul
title DeepSight Studio Web Server
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

python launch_web.py
pause
