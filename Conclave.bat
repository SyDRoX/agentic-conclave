@echo off
:: Run conclave (python -m conclave) from any directory.
:: Without arguments it serves the chat page and opens it in the browser.
:: Prefer the py launcher: a venv earlier on PATH (e.g. hermes) can shadow the real python.
setlocal
set "PY=python"
where py >nul 2>&1 && set "PY=py -3"
if defined PYTHONPATH (set "PYTHONPATH=%~dp0;%PYTHONPATH%") else (set "PYTHONPATH=%~dp0")
if "%~1"=="" (%PY% -m conclave ui) else (%PY% -m conclave %*)
exit /b %ERRORLEVEL%
