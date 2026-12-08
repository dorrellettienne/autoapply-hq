@echo off
cd /d "%~dp0.."
".venv\Scripts\python.exe" -m pytest tests\test_project_end_to_end.py -v --tb=short
exit /b %errorlevel%
