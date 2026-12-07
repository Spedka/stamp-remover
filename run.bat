@echo off
rem Stamp Remover launcher for Windows. Double-click this file.
rem First run sets up a private Python environment in .venv (needs internet);
rem later runs start straight away.
setlocal
cd /d "%~dp0"

rem The pinned libraries have prebuilt packages for Python 3.9 - 3.13.
set "PY="
for %%V in (3.12 3.13 3.11 3.10 3.9) do (
  if not defined PY (
    py -%%V -c "import sys" >nul 2>&1 && set "PY=py -%%V"
  )
)
if not defined PY (
  python -c "import sys; sys.exit(not ((3, 9) <= sys.version_info[:2] <= (3, 13)))" >nul 2>&1 && set "PY=python"
)
if not defined PY (
  echo Python 3.9 to 3.13 is required.
  echo Install Python 3.12 from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo First run: setting up, this takes a minute...
  %PY% -m venv .venv || goto :fail
)

rem Install requirements on first run, and again whenever requirements.txt changes.
fc /b requirements.txt .venv\requirements-installed.txt >nul 2>&1
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install --upgrade pip || goto :fail
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :fail
  copy /y requirements.txt .venv\requirements-installed.txt >nul
)

".venv\Scripts\python.exe" app.py
pause
exit /b 0

:fail
echo.
echo Setup failed - see the messages above.
pause
exit /b 1
