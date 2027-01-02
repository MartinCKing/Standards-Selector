@echo off
setlocal

set "BASE=C:\Users\mking\OneDrive\Standards-Selector"
set "PYTHON=C:\Users\mking\AppData\Local\Python\pythoncore-3.14-64\python.exe"
set "SCRIPT=%BASE%\automation\Turkey_Download.py"
set "OUTPUT=%BASE%\references\titck"

cd /d "%BASE%\automation" || exit /b 1

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HHmmss"') do set "STAMP=%%I"

if not exist "%OUTPUT%" mkdir "%OUTPUT%"

echo Starting Turkey download: %STAMP%

"%PYTHON%" "%SCRIPT%" --output "%OUTPUT%\%STAMP%" --max-pages 20 --timeout 90 > "%OUTPUT%\%STAMP%.log" 2>&1

set "RESULT=%ERRORLEVEL%"

echo Download finished with exit code %RESULT%
echo Log: %OUTPUT%\%STAMP%.log

exit /b %RESULT%