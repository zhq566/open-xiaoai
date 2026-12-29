@echo off
cd /d "%~dp0"
".runtime\gateway\Scripts\python.exe" -X utf8 manage.py stop
if errorlevel 1 pause
