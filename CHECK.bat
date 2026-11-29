@echo off
rem Health check for troubleshooting: Python, records, backups, server, firewall, addresses, recorded errors. Changes nothing.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\check-system.ps1"
