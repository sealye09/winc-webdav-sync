@echo off
call "%~dp0run.cmd" --cli test
exit /b %ERRORLEVEL%
