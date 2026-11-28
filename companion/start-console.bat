@echo off
rem Runs the companion in this console with live logs (for debugging).
cd /d "%~dp0"
".venv\Scripts\python.exe" -m ecc_companion --no-tray
pause
