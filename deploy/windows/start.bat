@echo off
cd /d "%~dp0"
if not exist ".runtime\gateway\Scripts\python.exe" (
  echo Please run install.bat first.
  pause
  exit /b 1
)
".runtime\gateway\Scripts\python.exe" -X utf8 -u manage.py start
if errorlevel 1 pause
