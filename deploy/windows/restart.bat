@echo off
cd /d "%~dp0"
".runtime\gateway\Scripts\python.exe" -X utf8 -u manage.py restart
if errorlevel 1 pause
