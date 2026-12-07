@echo off
rem Stamp Remover launcher for Windows. Double-click this file.
rem Needs only Python 3.9 or newer: everything else is included in this
rem folder, so there is nothing to install and no internet needed.
setlocal
cd /d "%~dp0"
title Stamp Remover

if exist "app.py" goto :have_files
echo This needs to run from the extracted folder, not from inside the zip.
echo.
echo Right-click the downloaded zip, choose "Extract All...", open the
echo extracted folder and double-click run.bat there.
goto :stop

:have_files
set "PY="
py -3 -c "import sys; assert sys.hexversion >= 0x03090000" >nul 2>&1 && set "PY=py -3"
if defined PY goto :run
python -c "import sys; assert sys.hexversion >= 0x03090000" >nul 2>&1 && set "PY=python"
if defined PY goto :run
python3 -c "import sys; assert sys.hexversion >= 0x03090000" >nul 2>&1 && set "PY=python3"
if defined PY goto :run
echo Python is not installed, or is too old.
echo.
echo Install it from https://www.python.org/downloads/ - on the first screen
echo of the installer tick "Add python.exe to PATH" - then run this again.
goto :stop

:run
%PY% app.py
echo.
echo Stamp Remover has stopped.

:stop
echo.
pause
