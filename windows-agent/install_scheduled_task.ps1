<#
.SYNOPSIS
    Install the SparkPulse Windows telemetry agent to start at boot, hidden.

.DESCRIPTION
    Primary mechanism: a Scheduled Task (ONSTART, SYSTEM, HIGHEST), which
    requires an elevated (Administrator) shell. When that is denied, the
    installer falls back to a launcher in the current user's Startup folder
    (starts at logon, hidden because it uses pythonw.exe). The chosen
    mechanism is printed at the end.

.PARAMETER TaskName
    Scheduled Task name (default: SparkPulseAgent).

.PARAMETER PythonExe
    Optional path to python.exe / pythonw.exe to use. When omitted the
    installer discovers pythonw.exe on PATH or in the usual install roots.
#>
[CmdletBinding()]
param(
    [string]$TaskName  = 'SparkPulseAgent',
    [string]$PythonExe = ''
)

$ErrorActionPreference = 'Stop'

$AgentDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Script   = Join-Path $AgentDir 'windows_agent.py'
if (-not (Test-Path $Script)) { throw "windows_agent.py not found next to this installer: $Script" }

function Find-Pythonw {
    param([string]$Hint)
    $candidates = @()
    if ($Hint) { $candidates += $Hint }
    foreach ($c in @('pythonw.exe', 'python.exe')) {
        $cmd = Get-Command $c -ErrorAction SilentlyContinue
        if ($cmd) { $candidates += $cmd.Source }
    }
    $candidates += @(
        Get-ChildItem "$env:LOCALAPPDATA\Programs\Python" -Filter 'pythonw.exe' -Recurse -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty FullName
    )
    $candidates += @(
        Get-ChildItem 'C:\Program Files\Python*' -Filter 'pythonw.exe' -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty FullName
    )
    foreach ($p in $candidates) {
        if (-not $p) { continue }
        if ($p -match 'pythonw\.exe$' -and (Test-Path $p)) { return $p }
        if ($p -match 'python\.exe$') {
            $w = Join-Path (Split-Path -Parent $p) 'pythonw.exe'
            if (Test-Path $w) { return $w }
        }
    }
    return $null
}

$pythonw = Find-Pythonw -Hint $PythonExe
if (-not $pythonw) { throw 'pythonw.exe not found; re-run with -PythonExe <full path to pythonw.exe>' }

Write-Host "pythonw : $pythonw"
Write-Host "script  : $Script"

$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

# schtasks needs the /TR value to be one quoted string whose inner quotes are
# backslash-escaped; building it as a single cmd.exe line preserves that
# (passing it as a PowerShell array element mangles the path-with-space case).
$trArg = '/TR "\"' + $pythonw + '\" \"' + $Script + '\""'
$mechanism = $null

if ($isAdmin) {
    Write-Host 'Elevated shell: creating boot Scheduled Task...'
    & cmd.exe /c ('schtasks /Create /TN "' + $TaskName + '" /SC ONSTART /RU SYSTEM /RL HIGHEST ' + $trArg + ' /F')
    if ($LASTEXITCODE -eq 0) {
        $mechanism = "scheduled-task:$TaskName"
    } else {
        Write-Warning "schtasks failed with exit code $LASTEXITCODE; falling back to Startup folder."
    }
} else {
    Write-Host 'Not elevated: a boot SYSTEM task needs Administrator. Using the Startup folder fallback.'
}

if (-not $mechanism) {
    $startup = [Environment]::GetFolderPath('Startup')
    if (-not (Test-Path $startup)) { New-Item -ItemType Directory -Path $startup -Force | Out-Null }
    $launcher = Join-Path $startup 'sparkpulse-agent.cmd'
    # pythonw.exe has no console -> the agent runs hidden at every user logon.
    $lines = @('@echo off', '"' + $pythonw + '" "' + $Script + '"')
    Set-Content -Path $launcher -Value $lines -Encoding ASCII
    $mechanism = "startup-folder:$launcher"
}

Write-Host ''
Write-Host "Installed via: $mechanism"

# Start it now so the endpoint is live without waiting for a reboot/logon.
if ($mechanism -like 'scheduled-task:*') {
    & cmd.exe /c ('schtasks /Run /TN "' + $TaskName + '"')
} else {
    Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', ($mechanism -replace '^startup-folder:', '') -WindowStyle Hidden
}
Write-Host 'Started.'
