@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "python312="
if defined VIRTUAL_ENV call :check "%VIRTUAL_ENV%\Scripts\python.exe"
if not defined python312 call :check "%CD%\.venv\Scripts\python.exe"
if not defined python312 (
    py -3.12 -I -c "import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32)" >nul 2>&1
    if not errorlevel 1 set "python312=py -3.12"
)
if not defined python312 call :check python
if not defined python312 (
    echo Cannot find 64-bit Python 3.12. Install it or activate a Python 3.12 environment first.
    set "result=103"
    goto finish
)
%python312% -X utf8 build.py %*
set "result=%errorlevel%"
:finish
if "%result%"=="0" (echo Build step completed.) else (echo Build failed. See messages above.)
popd
if "%~1"=="" pause
exit /b %result%

:check
%1 -I -c "import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32)" >nul 2>&1
if not errorlevel 1 set "python312=%1"
exit /b 0
