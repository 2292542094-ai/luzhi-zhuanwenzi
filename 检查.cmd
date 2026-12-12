@echo off
chcp 65001 >nul
title 录屏转文字 - 一键体检
cd /d "%~dp0"
set "HERE=%~dp0"
set "PY=%HERE%.venv\Scripts\python.exe"

if not exist "%PY%" set "PY=python.exe"

if exist "%HERE%tools\ffmpeg\bin\ffmpeg.exe" set "PATH=%HERE%tools\ffmpeg\bin;%PATH%"
set "PYTHONIOENCODING=utf-8"

"%PY%" "%HERE%检查.py"
echo.
echo （上面这份输出可以整段复制给 AI）
pause
