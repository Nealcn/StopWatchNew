@echo off
cd /d %~dp0
title VoiceStick Desktop

rem ============================================================
rem  VoiceStick Desktop Launcher - double click to run
rem
rem  This file is a thin wrapper: it re-launches itself through
rem  wscript (which has no console at all) and exits immediately.
rem  The real work happens in the hidden copy, where failures are
rem  reported with a message box instead of console output.
rem
rem  Bypass the hidden mode with:  this-file.bat --console
rem  (keeps a console window open - use it for debugging)
rem
rem  NOTE: this file must stay pure ASCII. cmd.exe parses .bat files
rem  using the ANSI code page at parse time, so non-ASCII bytes here
rem  turn into garbage commands. Chinese text lives in the .ps1
rem  helper scripts instead.
rem ============================================================

set "HIDDEN=0"
if /i "%~1"=="--hidden" (
    set "HIDDEN=1"
    goto :work
)
if /i "%~1"=="--console" goto :console

rem ---- hand off to a hidden copy of this script ----
start "" wscript.exe "%~dp0tools\launch_hidden.vbs" "%~f0" --hidden
exit /b 0

:console
chcp 65001 >nul

:work
if "%HIDDEN%"=="0" (
    echo.
    echo   VoiceStick Desktop - starting...
    echo.
)

rem ---------- 1. Find Python ----------
rem Try: conda -> ESP-IDF bundled -> PATH
set "PY="
set "PYW="

for %%P in (
    "D:\Program\miniconda\python.exe"
    "D:\Program\miniconda3\python.exe"
    "%USERPROFILE%\miniconda3\python.exe"
    "%USERPROFILE%\anaconda3\python.exe"
    "D:\esp-idf\python_env\idf5.5_py3.10_env\Scripts\python.exe"
) do (
    if not defined PY if exist %%P (
        set "PY=%%~P"
        set "PYW=%%~dpPpythonw.exe"
    )
)

if not defined PY (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PY (
            set "PY=%%P"
            set "PYW=%%~dpnpythonw.exe"
        )
    )
)

if not defined PY (
    call :fail "err_nopython"
    exit /b 1
)

rem ---------- 2. Check dependencies ----------
"%PY%" -c "import PyQt5, bleak, aiohttp" >nul 2>&1
if errorlevel 1 (
    if "%HIDDEN%"=="0" echo   Missing deps, installing ^(may take a minute^)...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        call :fail "err_depinstall"
        exit /b 1
    )
    if "%HIDDEN%"=="0" echo   Deps installed.
)

rem ---------- 3. Already running? ----------
set "MAIN=%~dp0main.py"
set "EXISTING="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -File "%~dp0tools\check_instance.ps1" -MainPath "%MAIN%"`) do (
    if not "%%P"=="" set "EXISTING=%%P"
)

if defined EXISTING (
    if "%HIDDEN%"=="0" (
        echo   [OK] Already running - PID %EXISTING%. Nothing to do.
        ping -n 4 127.0.0.1 >nul
    ) else (
        rem hidden mode: pop a message box, otherwise the double-click
        rem looks like it did nothing (the app is already in the tray).
        powershell -NoProfile -File "%~dp0tools\show_msg.ps1" -Key "already_running" -Arg2 "%EXISTING%" >nul 2>&1
    )
    endlocal
    exit /b 0
)

rem ---------- 4. Launch ----------
if not exist "%PYW%" set "PYW=%PY%"

if "%HIDDEN%"=="0" echo   Launching ^(tray icon will appear^)...
start "" "%PYW%" "%MAIN%"

ping -n 4 127.0.0.1 >nul

rem ---------- 5. Report ----------
set "NOWRUNNING="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -File "%~dp0tools\check_instance.ps1" -MainPath "%MAIN%"`) do (
    if not "%%P"=="" set "NOWRUNNING=%%P"
)

if not defined NOWRUNNING (
    call :fail "err_startfailed"
    exit /b 1
)

if "%HIDDEN%"=="0" (
    echo.
    echo   [OK] Started - PID %NOWRUNNING%.
    echo.
    echo     - Tray icon: right-click for Settings / Pair / Quit
    echo     - First run: right-click tray -^> Pair -^> scan and pick VS-XXXX
    echo     - The watch must be on its "Voice Input" page to advertise BLE
    echo     - Debugging: run run_debug.bat
    echo.
)
rem hidden mode: stay silent on success - the tray icon appearing IS the feedback.
rem A dialog on every launch would be noise.

endlocal
exit /b 0

rem ============================================================
rem  :fail <key> - report a failure
rem
rem  Hidden mode -> message box (the user has no console to read).
rem  Console mode -> echo + pause.
rem
rem  The Chinese text lives in tools\show_msg.ps1 (UTF-8 there, so
rem  cmd never has to deal with non-ASCII bytes).
rem ============================================================
:fail
if "%HIDDEN%"=="0" (
    echo.
    echo   [ERROR] %~1
    echo.
    pause
) else (
    powershell -NoProfile -File "%~dp0tools\show_msg.ps1" -Key "%~1" >nul 2>&1
)
goto :eof
