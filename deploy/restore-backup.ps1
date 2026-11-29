# Puts the records back to an earlier backup. Started by "RESTORE BACKUP.bat" on the main computer.
# The checks and the copy are in tools\restore_backup.py; nothing is changed if any check fails.

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
Set-Location -LiteralPath $script:Root

Write-Host ''
Write-Host '  Vista Verde billing: restore a backup' -ForegroundColor Cyan
Write-Host ''
$python = Find-Python
if (-not $python) {
    Write-Host '  Python was not found. Double-click SETUP.bat first.' -ForegroundColor Red
    Read-Host '  Press Enter to close' | Out-Null
    exit 1
}
Invoke-Python $python @('tools\restore_backup.py')
Read-Host '  Press Enter to close' | Out-Null
