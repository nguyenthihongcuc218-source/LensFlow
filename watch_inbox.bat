@echo off
cd /d "%~dp0"
powershell -ExecutionPolicy Bypass -File "%~dp0workflow.ps1" watch
pause
