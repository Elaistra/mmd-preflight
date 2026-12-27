@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
if "%~1"=="" goto usage

if defined PREFLIGHT_PYTHON if exist "%PREFLIGHT_PYTHON%" goto configured

where py >nul 2>&1
if errorlevel 1 goto check_python
py -3 -B -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
if errorlevel 1 goto check_python
py -3 -B -X utf8 "%~dp0mmd_preflight.py" %*
exit /b %errorlevel%

:check_python
where python >nul 2>&1
if errorlevel 1 goto missing_python
python -B -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
if errorlevel 1 goto missing_python
python -B -X utf8 "%~dp0mmd_preflight.py" %*
exit /b %errorlevel%

:configured
"%PREFLIGHT_PYTHON%" -B -X utf8 "%~dp0mmd_preflight.py" %*
exit /b %errorlevel%

:missing_python
echo Python 3.12 or newer was not found in PATH. 1>&2
echo Install Python 3.12+ or set PREFLIGHT_PYTHON to your python.exe path. 1>&2
exit /b 2

:usage
echo Drag a project folder, .pmm, or .emm file onto this script, or run:
echo   mmd_preflight.cmd TARGET [--referenced-only] [--gate 0^|1^|2^|3] [--out FOLDER] [--baseline-dir FOLDER]
exit /b 2
