@echo off
setlocal
cd /d "%~dp0"
set "AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION=1"
set "PYTHONIOENCODING=utf-8"

echo ============================================================
echo  AutoFlow workflow orchestrator prototype
echo  http://127.0.0.1:8010
echo  Keep this window OPEN while using the page.
echo ============================================================
echo.

netstat -ano | findstr /r /c:":8010 .*LISTENING" >nul 2>nul
if not errorlevel 1 (
    echo Server already running on port 8010.
    if not "%AUTOFLOW_NO_BROWSER%"=="1" start "" "http://127.0.0.1:8010"
    timeout /t 2 >nul
    exit /b 0
)

set "PYCMD="
where py >nul 2>nul
if not errorlevel 1 set "PYCMD=py -3"
if not defined PYCMD if exist "%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" set "PYCMD=%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not defined PYCMD where python >nul 2>nul
if not errorlevel 1 if not defined PYCMD set "PYCMD=python"
if not defined PYCMD (
    echo [ERROR] No usable Python 3 found.
    echo         Install Python 3.9+ from https://www.python.org/downloads/
    echo.
    pause
    exit /b 1
)

echo Using interpreter: %PYCMD%
if not "%AUTOFLOW_NO_BROWSER%"=="1" (
    echo Starting... browser opens in 2 seconds.
    start "" cmd /c "timeout /t 2 >nul & start http://127.0.0.1:8010"
)
echo.

%PYCMD% server.py --port 8010

echo.
echo Server stopped. Press any key to close.
pause >nul
endlocal
