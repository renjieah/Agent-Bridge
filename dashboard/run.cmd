@echo off
setlocal
where uv >nul 2>nul
if errorlevel 1 goto use_python
uv run --project "%~dp0.." python -B "%~dp0dashboard.py" %*
exit /b %ERRORLEVEL%

:use_python
python -B "%~dp0dashboard.py" %*
