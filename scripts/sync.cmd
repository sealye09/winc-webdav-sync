@echo off
call "%~dp0run.cmd" --cli sync
exit /b %ERRORLEVEL%
