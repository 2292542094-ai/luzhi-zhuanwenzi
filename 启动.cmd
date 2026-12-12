@echo off
chcp 65001 >nul
title 录屏转文字（关掉这个窗口 = 停掉工具）
cd /d "%~dp0"
set "HERE=%~dp0"
set "VENV=%HERE%.venv"

if not exist "%VENV%\Scripts\python.exe" (
  echo 还没装环境。先双击「装依赖.cmd」跑一遍，再双击我。
  pause
  exit /b 1
)

rem ---------- 数据都放在这个文件夹里，不上传、不外传 ----------
set "ASR_DATA=%HERE%data"
set "ASR_MODEL_DIR=%HERE%models"
set "ASR_DEVICE=auto"
set "ASR_PASSWORD="
set "PYTHONIOENCODING=utf-8"

rem ---------- 第一次跑自动下模型，走国内镜像快一些 ----------
set "HF_ENDPOINT=https://hf-mirror.com"
set "HF_HOME=%HERE%models\hf"
set "HF_HUB_DISABLE_XET=1"
set "HF_HUB_DISABLE_SYMLINKS_WARNING=1"

rem ---------- ffmpeg ----------
if exist "%HERE%tools\ffmpeg\bin\ffmpeg.exe" set "PATH=%HERE%tools\ffmpeg\bin;%PATH%"

if not exist "%ASR_DATA%" mkdir "%ASR_DATA%"
if not exist "%ASR_MODEL_DIR%" mkdir "%ASR_MODEL_DIR%"
if not exist "%HERE%_tmp" mkdir "%HERE%_tmp"
set "TMP=%HERE%_tmp"

rem ---------- 已经在跑就别起第二个（第二个会因端口被占直接退掉） ----------
netstat -ano | findstr "LISTENING" | findstr ":8766" >nul 2>nul
if not errorlevel 1 (
  echo 工具已经在跑了，直接开页面。
  start "" http://localhost:8766
  timeout /t 2 >nul
  exit /b 0
)

rem ---------- 模型没有就先下（断了会接着下，重复跑没事） ----------
if defined ASR_MODEL goto model_ok
nvidia-smi --query-gpu=name --format=csv,noheader >nul 2>nul
if errorlevel 1 (set "ASR_MODEL=small") else (set "ASR_MODEL=large-v3")
:model_ok
if not exist "%ASR_MODEL_DIR%\%ASR_MODEL%\model.bin" (
  echo 第一次用，先下识别模型 %ASR_MODEL%（中途断了重跑本文件即可，会接着下）
  "%VENV%\Scripts\python.exe" -u "%HERE%下模型.py" %ASR_MODEL%
  if errorlevel 1 (
    echo 模型没下完，网络恢复后重跑本文件会从断点继续。
    pause
    exit /b 1
  )
)

echo 正在启动，浏览器会自动打开 http://localhost:8766
echo 用完了直接关掉这个黑窗口。
echo.
start "" http://localhost:8766
"%VENV%\Scripts\python.exe" -m uvicorn app:app --host 127.0.0.1 --port 8766
pause
