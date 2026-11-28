@echo off
rem JobRadar setup for Windows 10/11. Double-click this file once.
cd /d "%~dp0"
title JobRadar setup

set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY (where python >nul 2>nul && set PY=python)
if not defined PY (
  echo Python is not installed.
  echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH", then run this file again.
  pause
  exit /b 1
)

echo.
echo [1/3] Installing Playwright (used to read Naukri, Indeed, Foundit, LinkedIn, Internshala)...
%PY% -m pip install --upgrade playwright
if errorlevel 1 echo Playwright could not be installed. JobRadar will still work, without those five sites.

echo.
echo [2/3] First scan. A Chrome window opens for a few minutes, please don't close it...
%PY% jobradar.py scan --force

echo.
echo [3/3] Starting JobRadar in the background (it also starts automatically when you log in)...
%PY% jobradar.py install

start "" http://127.0.0.1:8765
echo.
echo Done. Open http://127.0.0.1:8765 and click Preferences to set your experience, salary, cities and roles.
pause
