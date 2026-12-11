#Requires -Version 5.1
<#
.SYNOPSIS
  Stop the processes started by scripts/demo-up.ps1 (does not delete data).
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Continue'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$StateFile = Join-Path $RepoRoot '.scratch\demo-local\state.json'
if (-not (Test-Path $StateFile)) {
  Write-Host "No demo state found at $StateFile (nothing to stop)."
  exit 0
}
$state = Get-Content -Path $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
foreach ($name in @('frontend_pid', 'worker_pid', 'backend_pid', 'stub_pid')) {
  $pidValue = $state.$name
  if ($pidValue) {
    # /T kills the npm -> node tree started by demo-up.
    & taskkill /PID ([int]$pidValue) /T /F *> $null
    if ($LASTEXITCODE -eq 0) {
      Write-Host "Stopped $name ($pidValue)"
    }
    else {
      Write-Host "$name ($pidValue) was already stopped"
    }
  }
}
Write-Host 'Demo processes stopped. Containers keep running (docker compose stop / down as needed).'
exit 0
