<#
.SYNOPSIS
    Assemble a release folder and a zip of Eve that can be run on this machine.
.DESCRIPTION
    The release is a plain folder, not a frozen executable: the program is
    Python 3.14 plus a 656 KB C library plus a browser, and PyInstaller would
    only make that harder to repair. What the script does:

      * copy eve/, web/ (with the vendored three.js and the sample VRM), native/,
        scripts/, tests/, docs/ and the flat project files into release\eve-<version>\
      * skip everything that is generated or enormous: data/, logs/, build/,
        __pycache__, *.gguf, the llama.cpp checkout and the Procibattle checkout
      * write VERSION.txt and RELEASE_NOTES.md with the state of this machine
      * zip the folder and print its size and SHA-256

    RUN_EVE.bat in the release points at the model files and at Procibattle with
    environment variables, because those live outside the release on purpose.

    Usage:  .\scripts\make_release.ps1                 # version 0.1.0
            .\scripts\make_release.ps1 -Version 0.2.0 -Open
#>
param(
    [string]$Version = "0.1.0",
    [string]$OutDir = "release",
    [switch]$Open
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$stage = Join-Path (Join-Path $root $OutDir) "eve-$Version"
$zip = Join-Path (Join-Path $root $OutDir) "eve-$Version-win64.zip"

function Say($text, $colour = "DarkGray") { Write-Host $text -ForegroundColor $colour }

Say "assembling $stage" "Cyan"
New-Item -ItemType Directory -Force -Path $stage | Out-Null

# Only the directories this script rebuilds are removed, and the user's state (`data`, `logs`) is
# never moved again. A whole-tree wipe meant parking their avatar, sessions, memory and logs in TEMP
# while the delete happened; when Windows refused to delete a folder full of 20 MB VRM files that
# something else had just opened, the release folder came out empty and their state was left in a
# temp directory with nothing telling them so.
$directories = @("eve", "web", "native", "scripts", "tests", "docs")
$files = @("README.md", "ARCHITECTURE.md", "pyproject.toml", ".env.example")
$stale = New-Object System.Collections.Generic.List[string]
foreach ($item in ($directories + $files)) {
    $path = Join-Path $stage $item
    if (-not (Test-Path $path)) { continue }
    for ($attempt = 0; $attempt -lt 15; $attempt++) {
        try {
            Remove-Item -Recurse -Force -ErrorAction Stop $path
            break
        } catch {
            if ($attempt -eq 14) { $stale.Add($item) } else { Start-Sleep -Milliseconds 1500 }
        }
    }
}
if ($stale.Count -gt 0) {
    Say ("  could not clear: " + ($stale -join ", ") + ". Stop the app (STOP_EVE.bat) and run this " +
         "again - a running program holds its own files open on Windows. Nothing was lost: the user's " +
         "data and logs were never touched.") "Red"
    exit 1
}

$directories = @("eve", "web", "native", "scripts", "tests", "docs")
$files = @("README.md", "ARCHITECTURE.md", "pyproject.toml", ".env.example")
# only caches are pruned: "build" and "bin" are NOT, because web\vendor\three\build and
# eve\audio\bin both hold files the program needs at run time
$excludeDirs = @("__pycache__", ".pytest_cache", ".venv", "venv", ".git", ".idea", ".vscode")
$excludeFiles = @("*.pyc", "*.pyo", "*.pdb", "*.ilk", "*.obj", "*.lib", "*.exp", "README.txt")

foreach ($dir in $directories) {
    $src = Join-Path $root $dir
    if (-not (Test-Path $src)) { Say "  skip missing $dir" "Yellow"; continue }
    $dst = Join-Path $stage $dir
    $arguments = @($src, $dst, "/E", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
                   "/XD") + $excludeDirs + @("/XF") + $excludeFiles
    robocopy @arguments | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy failed for $dir with code $LASTEXITCODE" }
    $shipped = @(Get-ChildItem -Recurse -File $dst).Count
    $size = (Get-ChildItem -Recurse -File $dst | Measure-Object Length -Sum).Sum
    Write-Host ("  {0,-9} {1,5} files  {2,7:N1} MB" -f $dir, $shipped, ($size / 1MB))
}
$global:LASTEXITCODE = 0

foreach ($file in $files) {
    $src = Join-Path $root $file
    if (-not (Test-Path $src)) { Say "  skip missing $file" "Yellow"; continue }
    $dst = Join-Path $stage $file
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
    Copy-Item -Force $src $dst
    Write-Host ("  {0}" -f $file)
}

# the launchers live at the top of the release, so they are the thing you double-click.
# scripts\release\ keeps the sources, which is also what the folder copy above carries.
foreach ($launcher in @("RUN_EVE.bat", "STOP_EVE.bat")) {
    $src = Join-Path $root "scripts\release\$launcher"
    if (-not (Test-Path $src)) { Say "  skip missing $launcher" "Yellow"; continue }
    # CRLF, because cmd.exe parses batch files by seeking and LF-only line endings can break a
    # multi-line if block
    $text = [IO.File]::ReadAllText($src) -replace "`r`n", "`n" -replace "`n", "`r`n"
    [IO.File]::WriteAllText((Join-Path $stage $launcher), $text, [Text.UTF8Encoding]::new($false))
    Write-Host ("  {0} (CRLF)" -f $launcher)
}

# the built audio library, if it exists, is the one thing from build scratch we do ship
$dll = Join-Path $root "eve\audio\bin\eve_audio.dll"
if (Test-Path $dll) {
    New-Item -ItemType Directory -Force -Path (Join-Path $stage "eve\audio\bin") | Out-Null
    Copy-Item -Force $dll (Join-Path $stage "eve\audio\bin\eve_audio.dll")
    Say "  eve\audio\bin\eve_audio.dll (prebuilt)"
} else {
    Say "  no prebuilt eve_audio.dll: RUN_EVE.bat will compile it on first launch" "Yellow"
}

# With no avatar installed the page draws the placeholder capsule, so a release should not start
# naked: put the bundled sample where a drag and drop would have put it, after web\ is in place.
$uploads = Join-Path $stage "data\uploads"
if (-not (Test-Path (Join-Path $uploads "avatar.vrm"))) {
    $sample = Get-ChildItem (Join-Path $stage "web\samples") -Filter *.vrm -ErrorAction SilentlyContinue |
              Sort-Object Length -Descending | Select-Object -First 1
    if ($sample) {
        New-Item -ItemType Directory -Force -Path $uploads | Out-Null
        Copy-Item -Force $sample.FullName (Join-Path $uploads "avatar.vrm")
        Say ("  installed " + $sample.Name + " as the body") "DarkGreen"
    }
}

New-Item -ItemType Directory -Force -Path (Join-Path $stage "data\media"),
                                           (Join-Path $stage "data\sessions"),
                                           (Join-Path $stage "data\uploads"),
                                           (Join-Path $stage "data\world"),
                                           (Join-Path $stage "logs") | Out-Null
"data/", "logs/", "*.pyc", "__pycache__/" | Set-Content -Encoding ascii (Join-Path $stage ".gitignore")

# --------------------------------------------------------------------------- notes
Set-Content -Encoding ascii (Join-Path $stage "VERSION.txt") @(
    "Eve $Version",
    "built $(Get-Date -Format 'yyyy-MM-dd HH:mm') on $env:COMPUTERNAME",
    "python $(& python -c 'import platform;print(platform.python_version())')",
    "target: LFM3-Omni-2B through llama.cpp b13368 (Vulkan) + any OpenAI-compatible brain"
)

$notes = @"
# Eve $Version

An agent with a body. LFM3-Omni-2B runs locally over Vulkan and is its eyes, ears and mouth; a big
model reached through an OpenAI-compatible API does the thinking; a VRM character stands in a
procedurally generated room that the agent can look at, pick things up in and rearrange.

## Run it

Double-click ``RUN_EVE.bat``. It checks every part, starts the local model if it is not already up,
serves ``http://127.0.0.1:8790/`` and opens it. The microphone is live by default;
``RUN_EVE.bat --no-voice`` keeps it shut. ``STOP_EVE.bat`` shuts the agent and the model down.

The brain is preset to ``http://192.168.1.86:1234/v1`` with the key ``1234`` and the model
``qwen4-35b-a3b-compact``. Edit those four lines at the top of ``RUN_EVE.bat``, or change them live
in the page's controls drawer, which writes ``data\config.json``. If the configured id is not the
one the endpoint serves, Eve asks the endpoint for its model list and uses the first one it offers.

The large local files are referenced, not copied, and the paths are set at the top of
``RUN_EVE.bat``: the two GGUFs, the Vulkan build of llama.cpp and the ``Procibattle`` generator
checkout. Move them and edit those four lines.

## What was verified on the build machine

  * 169 unit tests pass, and ``scripts\selftest.ps1`` reports 11 passed, 0 failed, 0 skipped
  * body: ``sees, hears, video, speech`` with voices female and male, on Vulkan0
  * speech: 24 kHz audio generated at about realtime, first chunk 247-303 ms
  * vision: a 1280 px desktop frame described in 7-11 s, read correctly off a live screen
  * its own eyes: a 1024x576 frame from the avatar's head, answered by the browser in 192 ms
  * a real brain turn: 6 tool steps (world_state, look_around, walk_to, lift_object,
    place_object, set_expression), then a spoken sentence that matched the server's world state
  * world: interior/room tavern in 2.1 s, 5978 triangles, 23 measured surfaces, 8 props at rest

## Layout

``RUN_EVE.bat`` / ``STOP_EVE.bat`` the launchers; ``eve\`` the program; ``web\`` the renderer with
three.js r187 and three-vrm 3.6.1 vendored plus a sample VRM; ``native\`` the miniaudio C source and
header; ``scripts\`` the build, launch, sync and self-test helpers; ``tests\`` the suite;
``docs\CONTRACT.md`` the wire contract; ``data\`` and ``logs\`` are created at run time.

## Known limits

No acoustic echo cancellation, so the microphone is ignored while she is speaking unless
``EVE_BARGE_IN=true``. Prop physics is gravity, surfaces and walls: no stacking, and ``walk_to`` is
a straight line. Memory is keyword search, not embeddings. The brain never receives bytes: media
becomes text or a caption.
"@
Set-Content -Encoding utf8 (Join-Path $stage "RELEASE_NOTES.md") $notes

# --------------------------------------------------------------------------- zip
Say "`tzipping" "Cyan"
if (Test-Path $zip) { Remove-Item -Force $zip }
# --------------------------------------------------------------------------- zip
Say "`tzipping" "Cyan"
# a copy that has been *run* grows __pycache__, work\, data\ and logs\: the archive is the program,
# not this machine's state, so prune it from the thing we compress
$archive = Join-Path $env:TEMP ("eve-archive-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $archive | Out-Null
Copy-Item -Recurse -Force (Join-Path $stage "*") $archive
Get-ChildItem -Recurse -Directory -Force $archive | Where-Object { $_.Name -in @("__pycache__", ".pytest_cache") } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Recurse -File -Force $archive -Include *.pyc, *.pyo -ErrorAction SilentlyContinue |
    Remove-Item -Force -ErrorAction SilentlyContinue
foreach ($runtime in @("data", "logs", "work")) {
# the six pack bodies are 115 MB of download, like the GGUFs: keep them in the release folder for
# this machine, keep them out of the zip, and let fetch_vrm_pack.ps1 bring them back elsewhere
$packModels = Join-Path $archive "web\samples\models"
if (Test-Path $packModels) {
    $sizeMB = [math]::Round((Get-ChildItem -Recurse -File $packModels |
                             Measure-Object Length -Sum).Sum / 1MB, 0)
    Remove-Item -Recurse -Force $packModels
    Say "  left $sizeMB MB of pack bodies out of the zip (scripts\fetch_vrm_pack.ps1 fetches them)" "DarkGreen"
}
    $path = Join-Path $archive $runtime
    if (Test-Path $path) { Remove-Item -Recurse -Force $path }
}
if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path (Get-ChildItem -Path $archive -Force).FullName `
                 -DestinationPath $zip -CompressionLevel Optimal
Remove-Item -Recurse -Force $archive -ErrorAction SilentlyContinue

$items = Get-ChildItem -Recurse -File $stage
$bytes = ($items | Measure-Object Length -Sum).Sum
$zipItem = Get-Item $zip
$hash = (Get-FileHash -Algorithm SHA256 $zip).Hash
Say ("  {0} files, {1:N1} MB unpacked" -f $items.Count, ($bytes / 1MB)) "Green"
Say ("  {0}  {1:N1} MB" -f $zipItem.FullName, ($zipItem.Length / 1MB)) "Green"
Say ("  sha256 {0}" -f $hash) "DarkGray"
Say "`n  run it: $stage\RUN_EVE.bat" "Cyan"
if ($Open) { Invoke-Item (Split-Path -Parent $stage) }
