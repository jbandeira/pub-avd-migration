<#
.SYNOPSIS
  Starts the AVD Migration Assessor on Windows (PowerShell) on http://127.0.0.1:<Port>.
.EXAMPLE
  .\run.ps1
  .\run.ps1 -Port 8080
#>
param(
    [int]$Port = 5001,
    [string]$Venv = (Join-Path $env:LOCALAPPDATA 'avd-assessor-venv')
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# Python launcher (py) first: the python.exe of WindowsApps may be the Store stub
$python = if (Get-Command py -ErrorAction SilentlyContinue) { @('py', '-3') } elseif (Get-Command python -ErrorAction SilentlyContinue) { @('python') } else { $null }
if (-not (Test-Path (Join-Path $Venv 'Scripts\python.exe'))) {
    if (-not $python) { throw 'Python 3.10+ not found: run .\install-prereqs.ps1' }
    Write-Host "Creating the virtual environment $Venv"
    $pyArgs = @($python | Select-Object -Skip 1)
    & $python[0] @pyArgs -m venv $Venv
    if ($LASTEXITCODE) { throw 'python -m venv failed' }
}
$venvPython = Join-Path $Venv 'Scripts\python.exe'
& $venvPython -m pip install -q --disable-pip-version-check --only-binary=cryptography -r requirements.txt
if ($LASTEXITCODE) { throw 'pip install failed' }

# The migration steps need the Azure CLI, jq and Git Bash: warn now, the app blocks the execution at pre-flight
$gitBash = @("$env:ProgramFiles\Git\bin\bash.exe", "$env:LOCALAPPDATA\Programs\Git\bin\bash.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not (Get-Command az -ErrorAction SilentlyContinue)) { Write-Warning 'Azure CLI not found: run .\install-prereqs.ps1' }
if (-not (Get-Command jq -ErrorAction SilentlyContinue)) { Write-Warning 'jq not found: run .\install-prereqs.ps1' }
if (-not $gitBash -and -not $env:AVD_BASH) { Write-Warning 'Git Bash not found: run .\install-prereqs.ps1' }

$env:PORT = "$Port"
$env:PYTHONUTF8 = '1'
Write-Host "AVD Migration Assessor on http://127.0.0.1:$Port (Ctrl+C to stop)"
& $venvPython app.py
