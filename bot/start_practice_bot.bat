@echo off
rem Double-click to start Claude's strategy on an OANDA PRACTICE account.
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Get it from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)
py -m pip install --quiet -r requirements.txt
if errorlevel 1 (
  echo The Python packages could not be installed. Check your internet connection and run this again.
  pause
  exit /b 1
)
py practice_bot.py run
pause
