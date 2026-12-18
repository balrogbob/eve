<#
.SYNOPSIS
    Start the local body: LFM3-Omni-2B on llama.cpp with the Vulkan backend.
.DESCRIPTION
    Thin wrapper over `python -m eve omni start`, so the flags live in one place (eve/omni.py).
    It loads the main GGUF plus the mmproj projector onto the Intel Arc, waits for /health, and
    prints the modalities the server reports. Logs go to logs/omni.log, the pid to logs/omni.pid.
    Stop it with scripts/stop_omni.ps1 or `python -m eve omni stop`.
.EXAMPLE
    .\scripts\launch_omni.ps1
    .\scripts\launch_omni.ps1 -Device Vulkan0 -Ctx 8192
#>
param(
    [string]$Device = "",
    [int]$Ctx = 0,
    [int]$Port = 0,
    [switch]$Restart
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    if ($Device) { python -m eve config omni_device $Device | Out-Null }
    if ($Ctx)    { python -m eve config omni_ctx $Ctx | Out-Null }
    if ($Port)   { python -m eve config omni_port $Port | Out-Null }
    if ($Restart) { python -m eve omni restart } else { python -m eve omni start }
    exit $LASTEXITCODE
}
finally { Pop-Location }
