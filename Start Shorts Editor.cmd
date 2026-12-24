@echo off
title Shorts Editor - close this window to stop
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo The editor isn't set up yet. Double-click Setup.cmd in this folder first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m editor serve --open
if errorlevel 1 pause
