@echo off
chcp 65001 > nul
cd /d "%~dp0"
set /p VERSION=Версия для Releases (например 1.1.0; Enter — из файла VERSION): 
if "%VERSION%"=="" (
  python build_exe.py
) else (
  python build_exe.py --version %VERSION%
)
echo.
pause
