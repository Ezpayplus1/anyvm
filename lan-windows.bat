@echo off
rem Puts VMs on the same LAN as this PC. Undo: open ncpa.cpl and delete "Network Bridge" and "AnyVM-LAN".
title AnyVM LAN setup
net session >nul 2>nul || (powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" & exit /b)
set "TAPCTL=%ProgramFiles%\OpenVPN\bin\tapctl.exe"
if not exist "%TAPCTL%" winget install -e --id OpenVPNTechnologies.OpenVPN
if not exist "%TAPCTL%" (echo Could not install the network driver. & pause & exit /b 1)
"%TAPCTL%" list | find "AnyVM-LAN" >nul || "%TAPCTL%" create --name AnyVM-LAN --hwid root\tap0901
echo.
echo Last step, in the window that opens:
echo   1. Click your LAN card (Ethernet), hold Ctrl, click AnyVM-LAN
echo   2. Right-click and choose Bridge Connections
echo Your internet will drop for a moment. Then start AnyVM again.
start ncpa.cpl
pause
