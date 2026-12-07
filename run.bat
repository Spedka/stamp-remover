@echo off
rem Stamp Remover launcher for Windows. Double-click this file.
rem First run sets up a private Python environment in .venv - needs internet.
rem Later runs start straight away.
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
rem Reuse an existing setup if it still works.
if not exist ".venv\" goto :find_python
".venv\Scripts\python.exe" -c "import sys" >nul 2>&1
if not errorlevel 1 goto :install
echo The previous setup no longer works - Python was probably reinstalled.
echo Rebuilding it...
rmdir /s /q ".venv"

:find_python
rem Any Python 3.9 or newer works. Prefer 3.12 / 3.13, the tested versions.
set "PY="
for %%V in (3.12 3.13 3.14 3.15 3.11 3.10 3.9) do (
  if not defined PY (
    py -%%V -c "import sys" >nul 2>&1 && set "PY=py -%%V"
  )
)
if defined PY goto :make_venv
py -3 -c "import sys; assert sys.hexversion >= 0x03090000" >nul 2>&1 && set "PY=py -3"
if defined PY goto :make_venv
python -c "import sys; assert sys.hexversion >= 0x03090000" >nul 2>&1 && set "PY=python"
if defined PY goto :make_venv
echo Python is not installed, or is too old.
echo.
echo Install it from https://www.python.org/downloads/ - on the first screen
echo of the installer tick "Add python.exe to PATH" - then run this again.
echo.
echo Or use StampRemover.exe instead, which needs no Python - see README.md.
goto :stop

:make_venv
echo First run: setting up. This takes a minute or two...
%PY% -m venv .venv
if errorlevel 1 goto :fail

:install
rem Install the app's components on first run and whenever requirements.txt changes.
fc /b requirements.txt ".venv\requirements-installed.txt" >nul 2>&1
if not errorlevel 1 goto :run
echo Installing the components the app needs...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
".venv\Scripts\python.exe" -m pip install --only-binary=:all: -r requirements.txt
if errorlevel 1 goto :fail
copy /y requirements.txt ".venv\requirements-installed.txt" >nul

:run
".venv\Scripts\python.exe" app.py
echo.
echo Stamp Remover has stopped.
goto :stop

:fail
echo.
echo Setup failed - see the messages above.
echo Installing Python 3.12 from https://www.python.org/downloads/ usually fixes
echo this. Or use StampRemover.exe instead, which needs no Python - see README.md.

:stop
echo.
pause
exit /b 1
