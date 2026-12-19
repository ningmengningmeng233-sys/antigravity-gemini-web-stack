@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
python "%~dp0tools\health-check.py" --headless %*
set "EC=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %EC%
