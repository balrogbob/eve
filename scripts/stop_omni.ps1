<#
.SYNOPSIS
    Stop the local llama.cpp body (llama-server) that scripts/launch_omni.ps1 started.
.DESCRIPTION
    Terminates the process recorded in logs/omni.pid, then falls back to killing any
    llama-server.exe owned by this user so a lost pid file cannot strand the GPU.
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    python -m eve omni stop
    $stray = @(Get-Process llama-server -ErrorAction SilentlyContinue)
    if ($stray) {
        Write-Host "cleaning up $($stray.Count) stray llama-server process(es)"
        $stray | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
    }
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $root "logs\omni.pid")
}
finally { Pop-Location }
