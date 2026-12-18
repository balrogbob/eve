<#
.SYNOPSIS
    Prove every layer of Eve on this machine, in order, and print a pass / fail / skip table.
.DESCRIPTION
    Each step is independent: a failure is reported and the run continues, so one missing thing
    (an API key, an avatar file) does not hide the state of the rest.

      1 unit tests            pytest
      2 audio dll             python -m eve.audio --list
      3 audio round trip      record the mic for 2 s, write the wav, decode it, play it
      4 body                  doctor --start, which loads LFM3-Omni onto the Arc over Vulkan
      5 mouth                 eve say (TTS plus playback through the native device)
      6 ears                  eve listen (record, transcribe)
      7 eyes                  eve see (grab the desktop, describe it)
      8 world                 eve world build (Procibattle room plus props)
      9 brain                 eve models (poll /v1/models)   - skipped with no API key
     10 agent                 eve chat                       - skipped with no API key
     11 gui                   serve the page on --GuiPort and fetch / and /api/health

    A step is SKIPPED, not failed, when the machine cannot satisfy its precondition: no brain key,
    or -Quick / -NoRecord. The GUI step deliberately uses its own port so it never collides with an
    Eve that is already running on 8790.
.EXAMPLE
    .\scripts\selftest.ps1
    .\scripts\selftest.ps1 -Quick
    .\scripts\selftest.ps1 -GuiPort 8901
#>
param(
    [switch]$Quick,
    [switch]$NoRecord,
    [switch]$SkipOmniStart,
    [int]$GuiPort = 8899,
    [string]$ChatPrompt = "Look at your world and tell me in one sentence what you see."
)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$results = [system.collections.generic.list[object]]::new()
$sw = [System.Diagnostics.Stopwatch]::new()

function Add-Result {
    param([string]$Name, [string]$State, [double]$Seconds)
    [void]$results.Add([pscustomobject]@{ Name = $Name; State = $State; Seconds = [math]::Round($Seconds, 1) })
}

function Invoke-Step {
    param([string]$Name, [scriptblock]$Body, [int]$BudgetMs = 120000)
    $local = [System.Diagnostics.Stopwatch]::new()
    $local.Start()
    Write-Host ""
    Write-Host "== $Name" -ForegroundColor Cyan
    $ok = $false
    try {
        $output = & $Body 2>&1 | Out-String
        $code = $LASTEXITCODE
        $ok = ($null -eq $code) -or ($code -eq 0)
        if ($output) { Write-Host ($output.Trim()) }
    }
    catch {
        Write-Host (($_ | Out-String).Trim()) -ForegroundColor Red
    }
    $local.Stop()
    if ($local.Elapsed.TotalMilliseconds -gt $BudgetMs) {
        Write-Host ("  (took {0}s, over the {1}ms budget)" -f [math]::Round($local.Elapsed.TotalSeconds), $BudgetMs) -ForegroundColor DarkYellow
    }
    Add-Result $Name $(if ($ok) { "pass" } else { "fail" }) $local.Elapsed.TotalSeconds
    return $ok
}

function Invoke-Skip {
    param([string]$Name, [string]$Because)
    Write-Host ""
    Write-Host ("== {0}  SKIPPED: {1}" -f $Name, $Because) -ForegroundColor DarkYellow
    Add-Result $Name "skip" 0
}

# is a brain worth asking? an unset key is a configuration state, not a defect
$brainKey = ""
try { $brainKey = ((python -m eve config brain_api_key 2>$null | Out-String).Trim()) } catch { }
$haveBrain = -not [string]::IsNullOrWhiteSpace($brainKey)

$sw.Start()

[void](Invoke-Step "unit tests" { python -m pytest tests -q -p no:warnings --tb=short } 600000)

[void](Invoke-Step "audio: native device list" {
    python -m eve.audio --list
    if ($LASTEXITCODE -ne 0) { exit 1 }
})

if ($NoRecord) {
    Invoke-Skip "audio: record 2 s and play it back" "-NoRecord"
}
else {
    [void](Invoke-Step "audio: record 2 s and play it back" {
        # --roundtrip records, writes the wav, decodes it back and plays it, in one process
        python -m eve.audio --roundtrip --seconds 2 --out data/tests/selftest_mic.wav
    } 180000)
}

if ($Quick) {
    Invoke-Skip "body: health and modalities" "-Quick"
    Invoke-Skip "mouth: say with the local voice" "-Quick"
    Invoke-Skip "ears: record the microphone and transcribe" "-Quick"
    Invoke-Skip "eyes: describe the screen" "-Quick"
    Invoke-Skip "world: generate the room and its props" "-Quick"
}
else {
    $startFlag = if ($SkipOmniStart) { @() } else { @("--start") }
    [void](Invoke-Step "body: health and modalities" {
        python -m eve doctor @startFlag --wait 900
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } 900000)

    [void](Invoke-Step "mouth: say with the local voice" {
        python -m eve say "Hello. I am Eve. This voice is generated on this machine, on an Intel Arc, by LFM3-Omni."
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } 180000)

    [void](Invoke-Step "ears: record the microphone and transcribe" {
        python -m eve listen 3
    } 180000)

    [void](Invoke-Step "eyes: describe the screen" {
        python -m eve see "What is open on this screen?"
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } 240000)

    [void](Invoke-Step "world: generate the room and its props" {
        python -m eve world build
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } 240000)
}

if (-not $haveBrain) {
    Invoke-Skip "brain: poll the model list" "no EVE_BRAIN_API_KEY set - put one in .env or the controls drawer"
    Invoke-Skip "agent: one turn end to end" "no EVE_BRAIN_API_KEY set"
}
else {
    [void](Invoke-Step "brain: poll the model list" {
        python -m eve models
        if ($LASTEXITCODE -ne 0) { exit 1 }
    } 90000)

    if (-not $Quick) {
        [void](Invoke-Step "agent: one turn end to end" {
            python -m eve chat $ChatPrompt -v --no-speak --no-world
            if ($LASTEXITCODE -ne 0) { exit 1 }
        } 300000)
    }
}

[void](Invoke-Step "gui: serve the page and the api" {
    $proc = Start-Process -FilePath "python" -ArgumentList "-m","eve","gui","--no-browser","--no-world","--port",$GuiPort `
        -PassThru -WindowStyle Hidden
    Start-Sleep -Seconds 6
    try {
        $page = (Invoke-WebRequest -Uri "http://127.0.0.1:$GuiPort/" -UseBasicParsing -TimeoutSec 20).Content
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$GuiPort/api/health" -TimeoutSec 20
        if ($page -notmatch "three.module.js") { throw "the page never references its module source" }
        # only a map at the start of a line is a real element; the boot guard also contains the
        # tag inside its own source string, which the browser never parses as markup
        $real = ([regex]::Matches($page, '(?m)^<script type="importmap">')).Count
        if ($real -ne 1) { throw "expected exactly one import map element, found $real" }
        if ($page -notmatch '"/vendor/three/build/three.module.js"') { throw "the page is not using the vendored three.js - run scripts/fetch_assets.ps1" }
        if (-not $health.omni) { throw "health has no body section" }
        # count the map elements the browser will actually parse, not the one inside the boot
        # guard's own source string
        $maps = $real
        Write-Host ("  page {0} bytes, import maps {1}, omni {2}, renderer {3}, avatar {4}" -f `
            $page.Length, $maps, $health.omni.state, $health.body.clients, $health.body.avatar)
    }
    finally {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    }
} 90000)

$sw.Stop()

Write-Host ""
Write-Host "================ selftest ================" -ForegroundColor Cyan
$colour = @{ pass = "Green"; fail = "Red"; skip = "DarkYellow" }
$mark = @{ pass = "PASS"; fail = "FAIL"; skip = "SKIP" }
foreach ($r in $results) {
    Write-Host ("  [{0}] {1,-46} {2,6}s" -f $mark[$r.State], $r.Name, $r.Seconds) -ForegroundColor $colour[$r.State]
}
$failed = @($results | Where-Object { $_.State -eq "fail" })
$skipped = @($results | Where-Object { $_.State -eq "skip" })
Write-Host "------------------------------------------"
Write-Host ("  {0} passed, {1} failed, {2} skipped in {3}s" -f `
    ($results.Count - $failed.Count - $skipped.Count), $failed.Count, $skipped.Count, [math]::Round($sw.Elapsed.TotalSeconds))
if ($skipped.Count) { Write-Host ("  skipped: {0}" -f ($skipped.Name -join ", ")) -ForegroundColor DarkYellow }
if ($failed.Count) {
    Write-Host ("  failed:  {0}" -f ($failed.Name -join ", ")) -ForegroundColor Red
    exit 1
}
exit 0
