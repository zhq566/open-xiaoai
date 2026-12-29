@echo off
cd /d "%~dp0"
.runtime\center\Scripts\python.exe -X utf8 center_host.py stop
if errorlevel 1 pause
