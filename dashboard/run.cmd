@echo off
setlocal
if exist "%~dp0..\.venv\Scripts\python.exe" (
  "%~dp0..\.venv\Scripts\python.exe" -B "%~dp0dashboard.py" %*
  exit /b
)
where uv >nul 2>nul
if errorlevel 1 goto use_python
uv run --project "%~dp0.." python -B "%~dp0dashboard.py" %*
exit /b %ERRORLEVEL%

:use_python
python -B "%~dp0dashboard.py" %*
