@echo off
title KSP Flight Tablet (demo)
cd /d "%~dp0"
python -u ksp_flight_tablet.py --demo
echo.
echo The script has stopped.
pause
