@echo off
REM Starts the Claude usage admin server. Keep this window open.
cd /d "%~dp0"
where python >nul 2>nul || (echo Python 3 is not installed. Get it from https://www.python.org/downloads/ & pause & exit /b 1)
python server.py %*
pause
