@echo off
title Build KSP Flight Tablet release
cd /d "%~dp0"
python -u build_release.py
echo.
pause
