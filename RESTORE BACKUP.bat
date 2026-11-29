@echo off
rem Puts the records back to an earlier backup. Keeps the present records first and asks for the reason.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\restore-backup.ps1"
