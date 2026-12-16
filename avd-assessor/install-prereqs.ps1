<#
.SYNOPSIS
  Installs the prerequisites of the AVD Migration Assessor on Windows, skipping every component whose
  installed version is already the minimum version or newer.
.DESCRIPTION
  Python 3.10+, Azure CLI 2.60+, jq 1.6+, Git for Windows (Git Bash 4+ with curl, git).
  A missing component is installed with winget; an older one is upgraded with winget.
.PARAMETER CheckOnly
  Only reports the installed versions; installs nothing.
.EXAMPLE
  .\install-prereqs.ps1 -CheckOnly
  .\install-prereqs.ps1
#>
param([switch]$CheckOnly)
$ErrorActionPreference = 'Stop'

function Update-SessionPath {
    $env:Path = @([Environment]::GetEnvironmentVariable('Path', 'Machine'), [Environment]::GetEnvironmentVariable('Path', 'User')) -join ';'
}

function ConvertTo-Version([string]$text) {
    if ($text -match '(\d+)\.(\d+)(?:\.(\d+))?') {
        return [version]::new([int]$Matches[1], [int]$Matches[2], [int]($(if ($Matches[3]) { $Matches[3] } else { 0 })))
    }
    return $null
}

function Invoke-Quiet([scriptblock]$block) {
    # stderr output (e.g. az warnings) must not turn into a terminating error under 'Stop'
    $ErrorActionPreference = 'Continue'
    try { $global:LASTEXITCODE = 0; $out = & $block 2>$null; if ($LASTEXITCODE) { return $null }; return ($out | Out-String).Trim() } catch { return $null }
}

function Get-PythonVersion {
    # py launcher first: python.exe in WindowsApps may be the Microsoft Store stub
    $v = Invoke-Quiet { py -3 -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" }
    if (-not $v) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notmatch '\\WindowsApps\\') {
            $v = Invoke-Quiet { python -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" }
        }
    }
    ConvertTo-Version $v
}

function Get-AzVersion {
    if (-not (Get-Command az -ErrorAction SilentlyContinue)) { return $null }
    $json = Invoke-Quiet { az version -o json }
    if (-not $json) { return $null }
    try { ConvertTo-Version ($json | ConvertFrom-Json).'azure-cli' } catch { $null }
}

function Get-JqVersion {
    if (-not (Get-Command jq -ErrorAction SilentlyContinue)) { return $null }
    ConvertTo-Version (Invoke-Quiet { jq --version })
}

function Get-GitBash {
    $candidates = @($env:AVD_BASH, "$env:ProgramFiles\Git\bin\bash.exe", "$env:LOCALAPPDATA\Programs\Git\bin\bash.exe")
    $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
}

function Get-GitBashVersion {
    $bash = Get-GitBash
    if (-not $bash) { return $null }
    $v = ConvertTo-Version (Invoke-Quiet { & $bash --version })
    # Git Bash ships curl; without it the migration steps cannot call Azure
    if ($v -and -not (Invoke-Quiet { & $bash -c 'command -v curl' })) { return $null }
    $v
}

function Get-GitVersion {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { return $null }
    ConvertTo-Version (Invoke-Quiet { git --version })
}

$components = @(
    @{ Name = 'Python';      Min = [version]'3.10.0'; Get = ${function:Get-PythonVersion};  Id = 'Python.Python.3.12'; Upgrade = $false }
    @{ Name = 'Azure CLI';   Min = [version]'2.60.0'; Get = ${function:Get-AzVersion};      Id = 'Microsoft.AzureCLI'; Upgrade = $true }
    @{ Name = 'jq';          Min = [version]'1.6.0';  Get = ${function:Get-JqVersion};      Id = 'jqlang.jq';          Upgrade = $true }
    @{ Name = 'Git Bash';    Min = [version]'4.0.0';  Get = ${function:Get-GitBashVersion}; Id = 'Git.Git';            Upgrade = $true }
    @{ Name = 'Git';         Min = [version]'2.0.0';  Get = ${function:Get-GitVersion};     Id = 'Git.Git';            Upgrade = $true }
)

$winget = Get-Command winget -ErrorAction SilentlyContinue
$done = @{}
$failed = @()
foreach ($c in $components) {
    $current = & $c.Get
    if ($current -and $current -ge $c.Min) {
        Write-Host ("[ok]      {0,-10} {1} (>= {2})" -f $c.Name, $current, $c.Min) -ForegroundColor Green
        continue
    }
    $state = if ($current) { "$current is older than $($c.Min)" } else { 'not found' }
    if ($CheckOnly) {
        Write-Host ("[missing] {0,-10} {1}" -f $c.Name, $state) -ForegroundColor Yellow
        $failed += $c.Name
        continue
    }
    if ($done.ContainsKey($c.Id)) { $current = & $c.Get }
    elseif (-not $winget) {
        Write-Host ("[missing] {0,-10} {1}: winget is not available, install it manually (see DEPLOYMENT.md)" -f $c.Name, $state) -ForegroundColor Red
        $failed += $c.Name
        continue
    }
    else {
        # Python: install the recommended version side by side (py -3 picks the newest); others: upgrade in place
        $verb = if ($current -and $c.Upgrade) { 'upgrade' } else { 'install' }
        Write-Host ("[{0}] {1,-10} {2} -> winget {0} {3}" -f $verb, $c.Name, $state, $c.Id) -ForegroundColor Cyan
        & winget $verb -e --id $c.Id --accept-source-agreements --accept-package-agreements --disable-interactivity
        if ($LASTEXITCODE -and $verb -eq 'upgrade') {
            # not installed by winget (e.g. MSI): winget install replaces it with the latest version
            & winget install -e --id $c.Id --accept-source-agreements --accept-package-agreements --disable-interactivity
        }
        $done[$c.Id] = $true
        Update-SessionPath
        $current = & $c.Get
    }
    if ($current -and $current -ge $c.Min) {
        Write-Host ("[ok]      {0,-10} {1}" -f $c.Name, $current) -ForegroundColor Green
    } else {
        Write-Host ("[failed]  {0,-10} still {1}: open a new PowerShell and re-run, or install it manually" -f $c.Name, $(if ($current) { $current } else { 'not found' })) -ForegroundColor Red
        $failed += $c.Name
    }
}

if ($failed) {
    Write-Host "`nMissing or too old: $($failed -join ', ')" -ForegroundColor Yellow
    exit 1
}
Write-Host "`nAll prerequisites are installed. Open a new PowerShell if something was installed, then run .\run.ps1" -ForegroundColor Green
