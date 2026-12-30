@echo off
title AnyVM
cd /d "%~dp0"
set "PY=py"
where py >nul 2>nul || set "PY=%LocalAppData%\Programs\Python\Python313\python.exe"
if not "%PY%"=="py" if not exist "%PY%" winget install -e --id Python.Python.3.13 --scope user
if not exist "%ProgramFiles%\qemu\qemu-system-x86_64.exe" winget install -e --id SoftwareFreedomConservancy.QEMU
"%PY%" anyvm.py %* || pause
