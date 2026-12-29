@echo off
setlocal
cd /d "%~dp0"
set "UV=%CD%\.runtime\bootstrap\Scripts\uv.exe"
if not exist "%UV%" (
  echo Run install.bat first.
  exit /b 1
)
if exist .runtime\center.pid (
  echo Run center-stop.bat before updating the management center.
  exit /b 1
)
if not exist .runtime\center\Scripts\python.exe (
  "%UV%" venv --python 3.12 .runtime\center || exit /b 1
)
"%UV%" pip install --python .runtime\center\Scripts\python.exe -r center\requirements.txt || exit /b 1
exit /b 0
