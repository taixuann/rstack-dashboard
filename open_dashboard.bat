@echo off
setlocal
cd /d "%~dp0"

set "PY_CMD="
for %%P in ("py -3" "python" "python3") do (
    if not defined PY_CMD (
        %%~P -c "import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)" >nul 2>&1
        if not errorlevel 1 set "PY_CMD=%%~P"
    )
)

if not defined PY_CMD (
    echo Python 3 was not found on this computer.
    echo Install Python 3 from https://www.python.org/downloads/ ^(check "Add python.exe to PATH"^).
    pause
    exit /b 1
)

%PY_CMD% dashboard\build_dashboard.py --intake --serve --open
if errorlevel 1 (
    echo.
    echo Dashboard failed to start. See the error above.
    pause
    exit /b 1
)
