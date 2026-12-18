<#
.SYNOPSIS
    Update the Procibattle checkout that generates Eve's worlds.
.DESCRIPTION
    Procibattle is under active development: new kits, variants and level features land often. This
    pulls the current tree and then proves Eve can still use it (catalogue, one level build, one
    prop build). If a sync breaks the bridge, eve/procibridge.py is the only file that needs fixing.
    Note: a new level format is announced in level.json's "format" field (currently
    procibattle.level/1); Eve only reads that one.
.EXAMPLE
    .\scripts\sync_procibattle.ps1
    .\scripts\sync_procibattle.ps1 -Ref main -SkipVerify
#>
param(
    [string]$Ref = "HEAD",
    [switch]$SkipVerify
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$proc = Join-Path $root "Procibattle"
if (-not (Test-Path (Join-Path $proc ".git"))) {
    Write-Error "no Procibattle git checkout at $proc (set EVE_PROCIBATTLE_DIR in .env)"
}
Push-Location $proc
try {
    $before = (git rev-parse --short HEAD) 2>$null
    Write-Host "Procibattle at $before, pulling $Ref"
    git fetch --all --prune
    git pull --ff-only origin $Ref
    $after = (git rev-parse --short HEAD)
    Write-Host "now at $after"
    if ($before -ne $after) {
        Write-Host "changed assets:"
        git diff --name-only "$before" "$after" -- procibattle | Select-Object -First 30
    }
}
finally { Pop-Location }
if ($SkipVerify) { return }
Push-Location $root
try {
    Write-Host "`nverifying the bridge..."
    python -m eve world kits --kit items,interior | Select-Object -First 12
    python -m eve world build --asset interior/room --variant tavern --seed 7
}
finally { Pop-Location }
