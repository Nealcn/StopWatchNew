@echo off
chcp 65001 >nul
cd /d %~dp0

rem 后台启动（无控制台窗口）。
rem 完整版「启动桌面端.bat」会自动探测 Python、缺依赖时自动装 —— 优先用它。
rem 这里保留一个精简入口，方便已经配好环境的人快速启动。

set "PY="
if exist "D:\Program\miniconda\pythonw.exe" set "PY=D:\Program\miniconda\pythonw.exe"
if not defined PY if exist "%USERPROFILE%\miniconda3\pythonw.exe" set "PY=%USERPROFILE%\miniconda3\pythonw.exe"
if not defined PY if exist "%USERPROFILE%\anaconda3\pythonw.exe" set "PY=%USERPROFILE%\anaconda3\pythonw.exe"
if not defined PY (
    for /f "delims=" %%P in ('where pythonw 2^>nul') do (
        if not defined PY set "PY=%%P"
    )
)
if not defined PY (
    echo [错误] 找不到 pythonw.exe。请用「启动桌面端.bat」，它会自动找 Python。
    pause
    exit /b 1
)

start "" "%PY%" "%~dp0main.py"
