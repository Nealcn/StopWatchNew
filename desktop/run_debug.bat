@echo off
chcp 65001 >nul
cd /d %~dp0

rem 调试模式：保留控制台 + DEBUG 级日志。
rem 能看到 ASR 响应的原始 payload（排查 utterances 分句是否返回）。
rem 用法：先关掉正在运行的实例，再双击本文件；录一句后看控制台输出。

set "PY="
if exist "D:\Program\miniconda\python.exe" set "PY=D:\Program\miniconda\python.exe"
if not defined PY if exist "%USERPROFILE%\miniconda3\python.exe" set "PY=%USERPROFILE%\miniconda3\python.exe"
if not defined PY if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"
if not defined PY (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY set "PY=%%P"
    )
)
if not defined PY (
    echo [错误] 找不到 python.exe。请用「启动桌面端.bat」，它会自动找 Python。
    pause
    exit /b 1
)

set VOICESTICK_LOG_LEVEL=DEBUG
"%PY%" main.py
pause
