@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONPATH="
set "PYTHONHOME="
".venv\Scripts\python.exe" -B -m tools.local %*
if errorlevel 1 pause
endlocal
