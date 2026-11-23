@echo off
cd /d "%~dp0"
if exist "D:\python\python.exe" (
  "D:\python\python.exe" -m socketlab
) else (
  python -m socketlab
)
pause
