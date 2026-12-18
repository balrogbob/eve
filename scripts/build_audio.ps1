<#
.SYNOPSIS
  Builds eve/audio/bin/eve_audio.dll (native/eve_audio.c + vendored miniaudio).
.DESCRIPTION
  cl.exe is not on PATH in a normal shell, so the script starts a Visual Studio developer
  environment first and drives the build through CMake + Ninja. If that is not possible it
  falls back to a single cl.exe command, which is all this DLL needs.
  Idempotent: exits 0 without touching anything when the DLL is newer than every source.
.PARAMETER Force
  Rebuild even if the DLL looks up to date.
.PARAMETER ClOnly
  Skip CMake/Ninja and use the direct cl.exe command (the fallback path).
.EXAMPLE
  pwsh -NoProfile -File scripts/build_audio.ps1
  pwsh -NoProfile -File scripts/build_audio.ps1 -Force
#>
[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$ClOnly
)

$ErrorActionPreference = 'Stop'

$root    = Split-Path -Parent $PSScriptRoot
$outDir  = Join-Path $root 'eve\audio\bin'
$dll     = Join-Path $outDir 'eve_audio.dll'
$build   = Join-Path $root 'build\native'
$clBuild = Join-Path $root 'build\cl'

$sources = @(
    (Join-Path $root 'native\eve_audio.c'),
    (Join-Path $root 'native\eve_audio.h'),
    (Join-Path $root 'native\vendor\miniaudio.h'),
    (Join-Path $root 'native\CMakeLists.txt'),
    $PSCommandPath
) | Where-Object { Test-Path -LiteralPath $_ }

function Find-VcVars64 {
    $candidates = @(
        'C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\Preview\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat',
        'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    return $null
}

# The commands go into a batch file: quoting a compound command from PowerShell through cmd is
# more trouble than this is worth, and vcvars64.bat only behaves itself when cmd runs it.
function Invoke-VcCommand([string]$vcvars, [string]$body, [string]$name) {
    $bat  = Join-Path $clBuild "$name.bat"
    $text = @(
        '@echo off',
        "call `"$vcvars`" >nul",
        'if errorlevel 1 exit /b 1',
        $body
    )
    Set-Content -LiteralPath $bat -Encoding Ascii -Value $text
    # Write-Host keeps the function's return value clean: only the exit code comes back.
    & cmd.exe /c "`"$bat`"" | ForEach-Object { Write-Host $_ }
    return $LASTEXITCODE
}

$newest = ($sources | ForEach-Object { (Get-Item -LiteralPath $_).LastWriteTimeUtc } |
           Measure-Object -Maximum).Maximum

if ((-not $Force) -and (Test-Path -LiteralPath $dll) -and
    ((Get-Item -LiteralPath $dll).LastWriteTimeUtc -ge $newest)) {
    $item = Get-Item -LiteralPath $dll
    Write-Host "up to date: $dll"
    Write-Host ("size:  {0:N0} KB  built {1}" -f [int]($item.Length / 1kb), $item.LastWriteTime)
    Write-Host 'pass -Force to rebuild'
    exit 0
}

foreach ($d in @($outDir, $build, $clBuild)) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

$vcvars = Find-VcVars64
if (-not $vcvars) {
    Write-Host 'no vcvars64.bat found: install Visual Studio 2022 Build Tools, or run this from a'
    Write-Host 'Developer Prompt with -ClOnly and cl.exe already on PATH.'
    exit 1
}
Write-Host "developer environment: $vcvars"

$rc        = 1
$haveCmake = [bool](Get-Command cmake.exe  -ErrorAction SilentlyContinue)
$haveNinja = [bool](Get-Command ninja.exe -ErrorAction SilentlyContinue)

if ((-not $ClOnly) -and $haveCmake -and $haveNinja) {
    Write-Host 'building with CMake + Ninja'
    $body = "cmake -S `"$root\native`" -B `"$build`" -G Ninja -DCMAKE_BUILD_TYPE=Release && " +
            "cmake --build `"$build`""
    $rc = Invoke-VcCommand $vcvars $body 'cmake'
    if ($rc -ne 0) {
        Write-Host "CMake/Ninja failed (exit $rc); falling back to cl.exe"
    }
} elseif (-not $ClOnly) {
    Write-Host "cmake=$haveCmake ninja=$haveNinja - building with cl.exe instead"
}

if ($rc -ne 0) {
    Write-Host 'building with cl.exe'
    $body = 'cl /nologo /O2 /MT /std:c11 /W3 /utf-8 /DEA_BUILD_DLL /D_CRT_SECURE_NO_WARNINGS ' +
            "`"$root\native\eve_audio.c`" /Fe:`"$dll`" /Fo:`"$clBuild\eve_audio.obj`" " +
            "/link /DLL /IMPLIB:`"$clBuild\eve_audio.lib`" " +
            'ole32.lib runtimeobject.lib uuid.lib oleaut32.lib'
    $rc = Invoke-VcCommand $vcvars $body 'cl'
}

if ($rc -eq 0 -and (Test-Path -LiteralPath $dll)) {
    $item = Get-Item -LiteralPath $dll
    Write-Host "built: $dll"
    Write-Host ("size:  {0:N0} KB  {1}" -f [int]($item.Length / 1kb), $item.LastWriteTime)
    exit 0
}

Write-Host "build failed (exit code $rc)"
exit 1
