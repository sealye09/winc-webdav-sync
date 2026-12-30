@echo off
call "%~dp0run.cmd" --cli upload
exit /b %ERRORLEVEL%
