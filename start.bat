@echo off
REM SPDX-License-Identifier: GPL-3.0-or-later
setlocal enabledelayedexpansion
chcp 65001 >nul
title Snapgent Bridge (Gemini + VS Code)
cd /d "%~dp0"

if not exist "%~dp0logs" mkdir "%~dp0logs" >nul 2>nul

if not exist "%~dp0bridge.py" (
    echo.
    echo   ERROR: bridge.py not found next to start.bat.
    echo.
    pause
    exit /b 1
)

if not exist "%~dp0vscode_mcp.py" (
    echo.
    echo   ERROR: vscode_mcp.py not found next to start.bat.
    echo.
    pause
    exit /b 1
)

REM Find a working Python 3.9+ executable (skip Windows Store stub).
set "PY_EXE="
where py >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%p in ('py -3 -c "import sys; print(sys.executable) if sys.version_info >= (3, 9) else sys.exit(1)" 2^>nul') do (
        if not defined PY_EXE set "PY_EXE=%%p"
    )
)
if not defined PY_EXE (
    for /f "delims=" %%p in ('python -c "import sys; print(sys.executable) if sys.version_info >= (3, 9) else sys.exit(1)" 2^>nul') do (
        if not defined PY_EXE set "PY_EXE=%%p"
    )
)
if not defined PY_EXE (
    for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if exist "%%~d\python.exe" (
            "%%~d\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul
            if not errorlevel 1 if not defined PY_EXE set "PY_EXE=%%~d\python.exe"
        )
    )
)

if not defined PY_EXE (
    echo.
    echo   ERROR: Python 3.9 or newer was not found.
    echo   Install Python 3.9+ and make sure python or py is on PATH.
    echo.
    pause
    exit /b 1
)

if not defined ZS_EXTENSION_ID (
    echo.
    echo   Find the extension ID at chrome://extensions ^(Developer mode^).
    set /p "ZS_EXTENSION_ID=Enter the snapgentV3 extension ID: "
)
"%PY_EXE%" -c "import re,sys; sys.exit(0 if re.fullmatch(r'[a-p]{32}', sys.argv[1]) else 1)" "%ZS_EXTENSION_ID%" >nul 2>nul
if errorlevel 1 (
    echo.
    echo   ERROR: ZS_EXTENSION_ID must be the 32-character ID shown at chrome://extensions.
    echo.
    pause
    exit /b 1
)

echo.
echo   Using Python: "%PY_EXE%"
"%PY_EXE%" -c "import websockets" >nul 2>nul
if errorlevel 1 (
    echo   Installing required dependency: websockets...
    "%PY_EXE%" -m pip install --user websockets >nul 2>nul
    "%PY_EXE%" -c "import websockets" >nul 2>nul
    if errorlevel 1 (
        "%PY_EXE%" -m pip install websockets
    )
    "%PY_EXE%" -c "import websockets" >nul 2>nul
    if errorlevel 1 (
        echo.
        echo   ERROR: Could not install 'websockets'. Run:
        echo     "%PY_EXE%" -m pip install websockets
        echo.
        pause
        exit /b 1
    )
)

echo   Configuring VS Code MCP server...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup-config.ps1" -PythonPath "%PY_EXE%"
if errorlevel 1 (
    echo.
    echo   ERROR: Could not configure the VS Code MCP connection.
    echo   Check the message above, then run start.bat again.
    echo.
    pause
    exit /b 1
)

REM Free the bridge port if a previous instance is still listening.
set "OLDPID="
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :17613 ^| findstr LISTENING 2^>nul') do (
    set "OLDPID=%%a"
)
if defined OLDPID (
    echo   Replacing previous bridge ^(pid !OLDPID!^) on port 17613...
    taskkill /F /T /PID !OLDPID! >nul 2>nul
    timeout /t 1 /nobreak >nul
)

echo.
echo   +--------------------------------------------------+
echo   ^| Snapgent Bridge (Gemini + VS Code) is running.   ^|
echo   ^| Keep this window open while you use the agent.   ^|
echo   ^| Minimise it freely - closing it stops the bridge.^|
echo   +--------------------------------------------------+
echo.

"%PY_EXE%" "%~dp0bridge.py"
set "BRIDGE_EXIT=%errorlevel%"

echo.
if not "%BRIDGE_EXIT%"=="0" (
    echo   Bridge stopped with ERROR code %BRIDGE_EXIT%.
) else (
    echo   Bridge stopped normally.
)
echo   Press any key to close.
pause >nul
exit /b 0
