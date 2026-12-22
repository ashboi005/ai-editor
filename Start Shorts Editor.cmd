@echo off
title Shorts Editor - close this window to stop
cd /d "%~dp0"
".venv\Scripts\python.exe" -m editor serve --open
if errorlevel 1 pause
