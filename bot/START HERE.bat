@echo off
rem Double-click to start Claude's strategy on an OANDA PRACTICE account.
rem The next line starts this file again in a window that stays open whatever happens.
if not "%~1"=="stay" cmd /k call "%~f0" stay & exit /b
title Practice bot
cd /d "%~dp0"

if not exist "practice_bot.py" goto notunzipped
if not exist "..\strategies\claude.py" goto notunzipped

set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>nul && set "PY=python"
if not defined PY goto nopython
echo Found Python:
%PY% --version
%PY% practice_bot.py run
echo.
echo The bot has stopped. If you did not stop it, the reason is in the lines above.
exit /b

:notunzipped
echo The bot's other files are not next to this one.
echo Close this window, right-click the zip file, choose "Extract All",
echo and start the bot from the extracted folder, not from inside the zip.
exit /b

:nopython
echo Python was not found on this computer.
echo Install it from https://www.python.org/downloads/ and start this file again.
echo If the installer shows "Add python.exe to PATH", tick it.
exit /b
