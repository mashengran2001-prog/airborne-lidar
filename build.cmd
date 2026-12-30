@echo off
setlocal
pushd "%~dp0" || exit /b 1
where py >nul 2>&1
if errorlevel 1 (
    python -X utf8 build.py %*
) else (
    py -3.12 -X utf8 build.py %*
)
set "result=%errorlevel%"
if "%result%"=="0" (echo Build step completed.) else (echo Build failed. See messages above.)
popd
if "%~1"=="" pause
exit /b %result%
