@echo off
setlocal
where py >nul 2>nul
if errorlevel 1 goto use_python
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if errorlevel 1 goto use_python
py -3 -B "%~dp0quickstart_revert.py" %*
exit /b %errorlevel%
:use_python
where python >nul 2>nul
if errorlevel 1 goto missing_python
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if errorlevel 1 goto missing_python
python -B "%~dp0quickstart_revert.py" %*
exit /b %errorlevel%
:missing_python
echo Python 3.10 or newer is required. Install Python, then run python -m pip install -r requirements.txt
exit /b 1
