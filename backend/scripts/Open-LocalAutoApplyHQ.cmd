@echo off
cd /d "%~dp0.."
title AutoApply HQ - Local workspace
.venv\Scripts\python.exe -m hiringcafe_autoapply.services.local_hq --live
if errorlevel 1 pause
