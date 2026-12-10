@echo off
cd /d "%~dp0"
echo Checking the flight tablet files (demo copy on port 8099)...
python check_tablet.py
pause
