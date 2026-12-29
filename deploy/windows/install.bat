@echo off
cd /d "%~dp0"
setlocal
set PYTHONUTF8=1
for %%S in (bridge gateway hermes center) do if exist ".runtime\%%S.pid" (
  echo Run center-stop.bat and stop.bat before installing or updating.
  goto fail
)
if not exist ".runtime\bootstrap\Scripts\uv.exe" (
  python -m venv .runtime\bootstrap || goto fail
  .runtime\bootstrap\Scripts\python.exe -m pip install uv || goto fail
)
set "UV=%CD%\.runtime\bootstrap\Scripts\uv.exe"
if not exist .runtime\gateway\Scripts\python.exe "%UV%" venv --python 3.12 .runtime\gateway || goto fail
if not exist .runtime\bridge\Scripts\python.exe "%UV%" venv --python 3.12 .runtime\bridge || goto fail
"%UV%" pip install --python .runtime\gateway\Scripts\python.exe -r ..\voice-gateway\requirements.txt python-dotenv zstandard "mcp>=1.10,<2" || goto fail
"%UV%" pip install --python .runtime\bridge\Scripts\python.exe -r ..\..\examples\xiaozhi\pyproject.toml python-dotenv || goto fail
call .\center-install.bat || goto fail
.runtime\gateway\Scripts\python.exe -u install.py || goto fail
echo Installation complete. Review settings.local.json before start.bat.
exit /b 0
:fail
echo Installation failed. See the message above.
pause
exit /b 1
