@echo off
cd /d "%~dp0"
if not exist .runtime\center\Scripts\python.exe (
  call .\center-install.bat || (pause & exit /b 1)
)
.runtime\center\Scripts\python.exe -X utf8 center_host.py open
if errorlevel 1 pause
