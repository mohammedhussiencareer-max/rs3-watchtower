@echo off
title The Watchtower — Installer
cd /d "%~dp0"
echo ===================================================
echo   The Watchtower v2.0 - RS3 Multi-Client Installer
echo ===================================================
echo.

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=py -3"
) else (
    where python >nul 2>nul
    if %errorlevel%==0 (
        set "PY_CMD=python"
    ) else (
        echo [ERROR] Python 3.10+ was not found on your PATH.
        echo Please install Python 3.12 from https://www.python.org/downloads/
        echo and check "Add python.exe to PATH" during installation.
        echo.
        pause
        exit /b 1
    )
)

echo Using Python: %PY_CMD%
echo Installing required packages...
echo.
%PY_CMD% -m pip install --upgrade -r requirements.txt
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] Package installation failed. Check your internet connection and try again.
    pause
    exit /b 1
)

echo.
echo ===================================================
echo   Installation complete!
echo   Double-click Run_Watchtower.bat to start.
echo ===================================================
echo.
pause
