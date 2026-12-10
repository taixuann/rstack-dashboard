@echo off
cd /d "%~dp0"
python dashboard\build_dashboard.py --intake --serve --open
