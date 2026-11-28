@echo off
rem Starts the English CC companion in the system tray (no console window).
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -m ecc_companion
