@echo off
setlocal
cd /d "%~dp0"
".runtime\bridge\Scripts\python.exe" -X utf8 echo_reference.py %*
if errorlevel 1 echo Check failed. Read the message above.
pause
