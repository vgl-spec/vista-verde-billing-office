# Health check for troubleshooting. Started by CHECK.bat. Changes nothing.
#
# -Unattended: never wait for Enter (automated tests). Exit code 1 = at least one FAIL.
param([switch]$Unattended)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'common.ps1')
Set-Location -LiteralPath $script:Root

Write-Host ''
$python = Find-Python
if (-not $python) {
    Write-Host '  FAIL  Python 3.11 or newer was not found. Double-click SETUP.bat first.' -ForegroundColor Red
    if (-not $Unattended) { Read-Host '  Press Enter to close' | Out-Null }
    exit 1
}
Invoke-Python $python @('tools\check_system.py')
$result = $LASTEXITCODE

Write-Host ''
Write-Host '  Network' -ForegroundColor Cyan
foreach ($name in @($script:FirewallRule, "$($script:FirewallRule) (Python)")) {
    if (Test-FirewallRule $name) { Write-Host "  OK    firewall opening '$name'" }
    else { Write-Host "  WARN  no firewall opening '$name': the other computers cannot connect. Run SETUP.bat." -ForegroundColor Yellow }
}
$pythonExe = "$(Invoke-Python $python @('-c', 'import sys; print(sys.executable)'))".Trim()
if (@(Get-PythonBlockRules $pythonExe).Count) {
    Write-Host '  WARN  Windows blocks Python on this network: the other computers cannot connect. Run SETUP.bat.' -ForegroundColor Yellow
}
if (Test-ScheduledTask $script:TaskName) { Write-Host '  OK    starts by itself when this computer signs in' }
else { Write-Host '  WARN  does not start by itself: double-click "Start Billing Server" each morning.' -ForegroundColor Yellow }
if (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Host "  OK    program version $(git log -1 --format='%h of %cd' --date=format:'%B %d, %Y')"
} else {
    Write-Host '  WARN  Git is missing: UPDATE.bat cannot download new versions.' -ForegroundColor Yellow
}
Write-Addresses
if (-not $Unattended) { Read-Host '  Press Enter to close' | Out-Null }
exit $result
