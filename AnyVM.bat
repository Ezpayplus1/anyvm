@echo off
title AnyVM
cd /d "%~dp0"
if exist "%SystemRoot%\System32\WinHvPlatform.dll" goto ready
echo Turning on the Windows VM accelerator. This happens only once.
echo Click Yes in the next window.
powershell -NoProfile -Command "Start-Process dism -ArgumentList '/online /enable-feature /featurename:HypervisorPlatform /all /norestart' -Verb RunAs -Wait"
echo Restart this PC later to make VMs run at full speed.
pause
:ready
set "PY=py"
where py >nul 2>nul || set "PY=%LocalAppData%\Programs\Python\Python313\python.exe"
if not "%PY%"=="py" if not exist "%PY%" winget install -e --id Python.Python.3.13 --scope user
if not exist "%ProgramFiles%\qemu\qemu-system-x86_64.exe" winget install -e --id SoftwareFreedomConservancy.QEMU
"%PY%" anyvm.py %* || pause
