@echo off
call "%~dp0run.cmd" --cli check
exit /b %ERRORLEVEL%
