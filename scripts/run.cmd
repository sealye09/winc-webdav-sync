@echo off
rem Locate Python 3.10+ and run main.py. Extra arguments are passed to main.py.
rem Works even when the PATH Winc sees lacks the interpreter (for example when
rem Python is installed through mise, uv, or only available to the py launcher).
setlocal EnableExtensions DisableDelayedExpansion

set "PY_EXE="
set "PY_FLAGS="
set "WDS_MAIN=%~dp0..\main.py"

rem Interpreter names already on PATH.
for %%N in (python.exe python3.exe) do (
    for /f "delims=" %%P in ('where %%N 2^>nul') do call :try_python "%%P"
)

rem Common install locations that need not be on PATH.
call :try_versions "%MISE_INSTALLS_DIR%\python\*"
call :try_versions "%LOCALAPPDATA%\mise\installs\python\*"
call :try_versions "%USERPROFILE%\.local\share\mise\installs\python\*"
call :try_versions "%SystemDrive%\.mise-installs\python\*"
call :try_versions "%LOCALAPPDATA%\Programs\Python\Python3*"
call :try_versions "%ProgramFiles%\Python3*"
call :try_versions "%APPDATA%\uv\python\*"
call :try_versions "%LOCALAPPDATA%\uv\python\*"
call :try_python "%USERPROFILE%\.local\bin\python.exe"
call :try_python "%USERPROFILE%\.local\bin\python3.exe"

rem The Windows Python launcher.
for /f "delims=" %%P in ('where py.exe 2^>nul') do call :try_py "%%P"
call :try_py "%SystemRoot%\py.exe"
call :try_py "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe"

if not defined PY_EXE (
    >&2 echo Python 3.10 or newer was not found. Install Python 3 from https://www.python.org/ and add it to PATH.
    exit /b 9009
)

"%PY_EXE%" %PY_FLAGS% -B "%WDS_MAIN%" %*
exit /b %ERRORLEVEL%

:try_versions
if defined PY_EXE exit /b 0
for /d %%D in ("%~1") do call :try_python "%%~fD\python.exe"
if defined PY_EXE exit /b 0
for /d %%D in ("%~1") do call :try_python "%%~fD\python3.exe"
exit /b 0

:try_python
if defined PY_EXE exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
set "PY_EXE=%~1"
exit /b 0

:try_py
if defined PY_EXE exit /b 0
if not exist "%~1" exit /b 0
"%~1" -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
set "PY_EXE=%~1"
set "PY_FLAGS=-3"
exit /b 0
