@echo off
chcp 65001 >nul
title 录屏转文字 - 装依赖（只需跑一次）
cd /d "%~dp0"
set "HERE=%~dp0"
set "VENV=%HERE%.venv"
set "PY="

echo ============================================
echo  第 1 步：找 Python
echo ============================================
for %%P in (python.exe python3.exe) do (
  if not defined PY (
    for /f "delims=" %%X in ('where %%P 2^>nul') do (
      if not defined PY set "PY=%%X"
    )
  )
)
if not defined PY (
  echo.
  echo 没找到 Python。请先去 https://www.python.org/downloads/ 下载安装
  echo 安装时**务必勾上** "Add Python to PATH"，装完重新双击本文件。
  echo.
  pause
  exit /b 1
)
echo 找到：%PY%
"%PY%" -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)"
if errorlevel 1 (
  echo.
  echo Python 版本太旧，需要 3.10 或更新。请装最新的 3.12。
  pause
  exit /b 1
)

echo.
echo ============================================
echo  第 2 步：建独立环境（不污染你电脑）
echo ============================================
if not exist "%VENV%\Scripts\python.exe" (
  echo 正在创建 .venv ...
  "%PY%" -m venv "%VENV%"
  if not exist "%VENV%\Scripts\python.exe" (
    echo 创建失败。可能被杀毒软件拦了，或者 Python 装坏了。
    pause
    exit /b 1
  )
) else (
  echo 已存在，跳过
)

echo.
echo ============================================
echo  第 3 步：装依赖（约 10 分钟，放着别动）
echo ============================================
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple --quiet
"%VENV%\Scripts\python.exe" -m pip install -r "%HERE%requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
  echo.
  echo 装依赖失败。复制最后几行报错去搜，或者换个网络再试一次。
  pause
  exit /b 1
)

echo.
echo ============================================
echo  第 4 步：修一个已知的兼容问题
echo ============================================
"%VENV%\Scripts\python.exe" "%HERE%fix_deps.py"

echo.
echo ============================================
echo  第 5 步：下载 ffmpeg（切片段、导出要用）
echo ============================================
if exist "%HERE%tools\ffmpeg\bin\ffmpeg.exe" (
  echo 已经有了，跳过
) else (
  echo 正在下载 ffmpeg（约 80MB）...
  mkdir "%HERE%tools" 2>nul
  powershell -NoProfile -Command "try { Invoke-WebRequest 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile '%HERE%tools\ffmpeg.zip' -UseBasicParsing; exit 0 } catch { exit 1 }"
  if errorlevel 1 (
    echo.
    echo ffmpeg 下载失败（网络问题）。不影响转写，但「切片段」和「导出」要用到它。
    echo 你可以手动下载 https://www.gyan.dev/ffmpeg/builds/ 里的 essentials 版，
    echo 解压后把文件夹改名成 tools\ffmpeg 就行。
  ) else (
    powershell -NoProfile -Command "Expand-Archive -Path '%HERE%tools\ffmpeg.zip' -DestinationPath '%HERE%tools\_ff' -Force; $d = Get-ChildItem '%HERE%tools\_ff' -Directory | Select-Object -First 1; New-Item -ItemType Directory -Force -Path '%HERE%tools\ffmpeg' | Out-Null; Copy-Item (Join-Path $d.FullName '*') '%HERE%tools\ffmpeg' -Recurse -Force; Remove-Item '%HERE%tools\_ff' -Recurse -Force; Remove-Item '%HERE%tools\ffmpeg.zip' -Force"
    if exist "%HERE%tools\ffmpeg\bin\ffmpeg.exe" (echo ffmpeg 装好了) else (echo ffmpeg 好像没解开，按上面的说明手动放一下)
  )
)

echo.
echo ============================================
echo  全部完成。以后双击「启动.cmd」就能用。
echo ============================================
echo.
echo 小提示：第一次转写要下载识别模型（1~3GB，看你有没有显卡），
echo 那一次会等得久一点，之后就好了。
echo.
pause
