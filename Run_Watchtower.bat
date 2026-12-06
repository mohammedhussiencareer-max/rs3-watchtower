@echo off
cd /d "%~dp0"
where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "watchtower\core.pyw" %*
    exit /b 0
)
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "watchtower\core.pyw" %*
    exit /b 0
)
start "" python "watchtower\core.pyw" %*
