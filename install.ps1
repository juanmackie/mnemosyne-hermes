<#
.SYNOPSIS
Install or remove the native zero-dependency Mnemosyne Hermes memory provider on Windows.
.DESCRIPTION
Installs mnemosyne-lite (editable) and ./integrations/hermes-provider into the selected
Hermes virtualenv, copies the plugin into $HERMES_HOME\plugins\mnemosyne, selects
memory.provider=mnemosyne, and runs read-only doctor verification. Never creates or opens
the memory database; only -Uninstall -Purge deletes stored memory.
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$Uninstall,
    [switch]$Purge,
    [string]$Venv = $env:HERMES_VENV,
    [string]$Python = "",
    [string]$HermesHome = $(if ($env:HERMES_HOME) { $env:HERMES_HOME } else { Join-Path $HOME ".hermes" }),
    [string]$DbPath = $env:MNEMOSYNE_DB_PATH
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProviderSrc = Join-Path $Root "integrations\hermes-provider"
$ProviderPkg = Join-Path $ProviderSrc "hermes_memory_provider"
$PluginTarget = Join-Path $HermesHome "plugins\mnemosyne"
$ConfigFile = Join-Path $HermesHome "config.yaml"
$DataRoot = Join-Path $HermesHome "mnemosyne"

function Fail([string]$Message) {
    Write-Error "ERROR: $Message"
    exit 1
}

function Confirm-Action([string]$Action) {
    if ($Yes) { return }
    $reply = Read-Host "Proceed with $Action? [y/N]"
    if ($reply -notmatch '^[Yy]') {
        Write-Host "Cancelled; nothing changed."
        exit 1
    }
}

function Test-ProviderDir([string]$Path) {
    return (Test-Path (Join-Path $Path "__init__.py")) -and (Test-Path (Join-Path $Path "plugin.yaml"))
}

if ($Python) {
    if (-not (Test-Path $Python)) { Fail "-Python does not exist: $Python" }
    $VenvPy = (Resolve-Path $Python).Path
    $Venv = Split-Path -Parent (Split-Path -Parent $VenvPy)
} else {
    if (-not $Venv) {
        $candidates = @(
            (Join-Path $env:LOCALAPPDATA "hermes\hermes-agent\venv"),
            (Join-Path $HermesHome "venv"),
            (Join-Path $HermesHome "hermes-agent\venv")
        )
        foreach ($cand in $candidates) {
            if ($cand -and (Test-Path (Join-Path $cand "Scripts\python.exe"))) {
                $Venv = $cand
                break
            }
        }
    }
    if (-not $Venv) { Fail "Could not find the Hermes venv; pass -Venv or -Python." }
    $VenvPy = Join-Path $Venv "Scripts\python.exe"
}
if (-not (Test-Path $VenvPy)) { Fail "Python not found at $VenvPy" }

$HermesCli = Join-Path $Venv "Scripts\hermes.exe"
if (-not (Test-Path $HermesCli)) {
    $cmd = Get-Command hermes -ErrorAction SilentlyContinue
    $HermesCli = if ($cmd) { $cmd.Source } else { "" }
}

if (-not $DbPath) {
    $DbPath = Join-Path $DataRoot "data\mnemosyne.db"
}

if ($Uninstall) {
    Write-Host "Hermes provider uninstall plan"
    Write-Host "  venv           : $Venv"
    Write-Host "  plugin dir     : $PluginTarget (removed)"
    Write-Host "  packages       : mnemosyne-hermes-provider, mnemosyne-lite (uninstalled)"
    Write-Host "  memory DB path : $DbPath ($(if ($Purge) { 'removed' } else { 'kept' }))"
    if ($DryRun) { Write-Host "`n-DryRun: no changes made."; exit 0 }
    Confirm-Action "uninstall"
    if (Test-Path $PluginTarget) {
        if (-not (Test-ProviderDir $PluginTarget)) {
            Fail "Refusing to remove $PluginTarget: not a Mnemosyne provider directory."
        }
        Remove-Item -Recurse -Force $PluginTarget
    }
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    foreach ($pkg in @("mnemosyne-hermes-provider", "mnemosyne-lite")) {
        if ($uv) { & $uv.Source pip uninstall --python $VenvPy $pkg 2>$null }
        else { & $VenvPy -m pip uninstall -y $pkg 2>$null }
    }
    if ($Purge) {
        if (Test-Path $DataRoot) { Remove-Item -Recurse -Force $DataRoot }
        foreach ($f in @($DbPath, "$DbPath-wal", "$DbPath-shm")) {
            if (Test-Path $f) { Remove-Item -Force $f }
        }
    }
    Write-Host "`nUninstalled. Restart the Hermes gateway."
    exit 0
}

if (-not (Test-Path $ProviderPkg)) { Fail "Provider package missing at $ProviderPkg" }
if (-not $HermesCli -and (Test-Path $ConfigFile) -and (-not $DryRun)) {
    Fail "Cannot select memory.provider: no Hermes CLI found in $Venv or on PATH; pass -Venv or -Python."
}

Write-Host "Hermes provider install plan"
Write-Host "  repo           : $Root"
Write-Host "  provider       : $ProviderPkg"
Write-Host "  venv           : $Venv"
Write-Host "  plugin target  : $PluginTarget (copy)"
Write-Host "  config         : $ConfigFile (memory.provider=mnemosyne)"
Write-Host "  memory DB path : $DbPath"
if ($DryRun) { Write-Host "`n-DryRun: no changes made."; exit 0 }
Confirm-Action "install"

$uv = Get-Command uv -ErrorAction SilentlyContinue
if ($uv) {
    & $uv.Source pip install --python $VenvPy -e $Root $ProviderSrc
} else {
    & $VenvPy -m pip install -e $Root $ProviderSrc
}
if ($LASTEXITCODE -ne 0) { Fail "Package installation failed." }

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $PluginTarget) | Out-Null
if (Test-Path $PluginTarget) {
    if (-not (Test-ProviderDir $PluginTarget)) {
        Fail "Refusing to overwrite $PluginTarget: not a Mnemosyne provider directory."
    }
    Remove-Item -Recurse -Force $PluginTarget
}
Copy-Item -Recurse -Force $ProviderPkg $PluginTarget

$env:HERMES_HOME = $HermesHome
if ($HermesCli) {
    & $HermesCli config set memory.provider mnemosyne
    if ($LASTEXITCODE -ne 0) { Fail "Failed to set memory.provider=mnemosyne." }
    & $HermesCli mnemosyne doctor --no-fix
    if ($LASTEXITCODE -ne 0) { Fail "hermes mnemosyne doctor --no-fix failed." }
} elseif (-not (Test-Path $ConfigFile)) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ConfigFile) | Out-Null
    Set-Content -Encoding UTF8 -Path $ConfigFile -Value "memory:`n  provider: mnemosyne`n"
}

Write-Host "`nInstalled native Mnemosyne provider. Restart the Hermes gateway."
Write-Host "Database (created on first write, not by this script): $DbPath"
