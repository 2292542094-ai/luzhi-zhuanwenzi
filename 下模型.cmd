@echo off
chcp 65001 >nul
title 录屏转文字 - 下识别模型（只跑一次，断了可重跑）
cd /d "%~dp0"

set "HERE=%~dp0"
set "ASR_MODEL_DIR=%HERE%models"
set "ASR_MODEL=%~1"
if "%ASR_MODEL%"=="" set "ASR_MODEL=large-v3"
set "PYTHONIOENCODING=utf-8"

set "PYEXE=%HERE%.venv\Scripts\python.exe"
if not exist "%PYEXE%" (
  echo 还没装环境。先双击「装依赖.cmd」，再双击我。
  pause
  exit /b 1
)

echo 正在下模型 %ASR_MODEL%（ModelScope 优先，断了会接着下）
echo.
"%PYEXE%" -u "%HERE%下模型.py" %ASR_MODEL%
if errorlevel 1 (
  echo.
  echo 没下完。网络不稳的时候直接重跑本文件，会从断点继续。
  pause
  exit /b 1
)
echo.
echo 模型好了，现在可以双击「启动.cmd」了。
timeout /t 3 >nul
