@echo off
REM ===========================================================================
REM What Windows Task Scheduler calls. Do NOT point the task at python.exe --
REM this wrapper does four things the task cannot.
REM
REM   1. cd /d fixes the working directory. Task Scheduler starts processes in
REM      C:\Windows\System32 unless "Start in" is set, and every relative path
REM      in the project resolves against wherever it starts.
REM   2. Picks the venv interpreter, so the scheduled run uses the Python you
REM      tested with rather than whatever PATH resolves to under stored
REM      credentials. Those differ, and the difference is miserable to debug.
REM   3. FAILS LOUDLY when the interpreter is missing, instead of falling back
REM      to a system python that may lack tzdata or be the wrong version.
REM   4. exit /b %errorlevel% propagates the exit code. WITHOUT THAT LINE every
REM      run reports success in "Last Run Result", including failures.
REM
REM Set PROJECT below to this folder. It is not derived from %~dp0 on purpose:
REM an explicit path fails obviously when wrong, where a derived one silently
REM works from the wrong place if the file is ever copied.
REM ===========================================================================

set "PROJECT=C:\Users\Drago\auto_run"

cd /d "%PROJECT%" || (
    echo [%date% %time%] FATAL: cannot cd to %PROJECT% >> "%PROJECT%\logs\stdout.log"
    exit /b 2
)

if not exist logs mkdir logs

REM -- choose the interpreter -------------------------------------------------
REM A venv created under WSL has .venv/bin/python and NO .venv\Scripts, so
REM checking only for Scripts would silently fall through to system python.
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY if exist "venv\Scripts\python.exe" set "PY=venv\Scripts\python.exe"

if not defined PY (
    echo [%date% %time%] FATAL: no Windows venv found at .venv\Scripts\python.exe >> logs\stdout.log
    echo   A venv created inside WSL does not work here -- Task Scheduler runs >> logs\stdout.log
    echo   Windows cmd.exe, not WSL. Create one from a Windows terminal: >> logs\stdout.log
    echo       py -3.13 -m venv .venv >> logs\stdout.log
    echo       .venv\Scripts\activate >> logs\stdout.log
    echo       pip install -r requirements.txt >> logs\stdout.log
    exit /b 2
)

REM -- prove it runs before trusting it ---------------------------------------
"%PY%" -c "import sys; assert sys.version_info >= (3,11)" 2>> logs\stdout.log
if errorlevel 1 (
    echo [%date% %time%] FATAL: %PY% is missing or older than 3.11 >> logs\stdout.log
    exit /b 2
)

echo. >> logs\stdout.log
echo ======== %date% %time% ======== >> logs\stdout.log

REM The digest is a PHASE inside run_daily.py, not a second command, so the
REM email describes the run that just happened and one failure cannot leave
REM the other half un-run. Control it with [digest] in config.toml.
"%PY%" run_daily.py >> logs\stdout.log 2>&1
set RC=%errorlevel%

echo [%date% %time%] exit %RC% >> logs\stdout.log
exit /b %RC%
