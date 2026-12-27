@echo off
setlocal DisableDelayedExpansion
if "%~1"=="" goto usage
if not exist "%~dp0mmd_preflight.cmd" goto missing
if not exist "%~dp0mmd_preflight.py" goto missing

rem Defer both expansions until CALL parses the command to keep literal file names.
call "%%~dp0mmd_preflight.cmd" %%*
set "result=%errorlevel%"
goto finish

:missing
echo Keep both launchers next to mmd_preflight.py or create a shortcut instead.
set "result=2"
goto finish

:usage
echo Drag a project folder, .pmm, or .emm file onto mmd_preflight_drop.cmd.
set "result=2"

:finish
echo(
echo Exit code %result%
pause
exit /b %result%
