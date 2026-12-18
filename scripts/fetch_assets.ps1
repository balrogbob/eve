#requires -version 5
<#
.SYNOPSIS
  Vendor the JavaScript assets the Eve web app needs into web/vendor and web/samples.

.DESCRIPTION
  Idempotent: every step skips a file that already exists with bytes, unless -Force is given.
  Uses curl.exe (must be on PATH). Versions are pinned:
      three                 0.187.0   (r187)
      @pixiv/three-vrm      3.6.1
  The three r187 modules Procibattle already carries are copied out of the Procibattle checkout
  (that tree is the frozen source for them); everything else comes from jsDelivr, pinned. After
  the explicit list is in place the script walks the local import graph and fetches every module
  a vendored file still imports, looping until all local imports resolve. web/vendor/README.txt
  records the final file list with versions, licenses and provenance.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/fetch_assets.ps1
  powershell -ExecutionPolicy Bypass -File scripts/fetch_assets.ps1 -Force
#>
[CmdletBinding()]
param(
  [switch]$Force,                                  # re-download everything
  [switch]$NoSample,                               # skip the sample VRM download
  [string]$ThreeVersion = '0.187.0',
  [string]$VrmVersion = '3.6.1',
  [string]$SampleRef = 'v3.6.1',                   # git ref holding the pixiv example models
  [string]$SampleUrl = '',                         # override the auto-discovered sample VRM
  [string]$ProcibattleRoot = ''                    # root of the Procibattle checkout
)

$ErrorActionPreference = 'Stop'

# ------------------------------------------------------------------ paths
$ScriptRoot = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$Root   = Split-Path -Parent $ScriptRoot
$Web    = Join-Path $Root 'web'
$Vendor = Join-Path $Web 'vendor'
$Three  = Join-Path $Vendor 'three'
$VrmDir = Join-Path $Vendor 'three-vrm'
$Samples = Join-Path $Web 'samples'
$VrmBundle = Join-Path $VrmDir 'three-vrm.module.js'

$JsdelivrThree = "https://cdn.jsdelivr.net/npm/three@$ThreeVersion/"
$JsdelivrVrm   = "https://cdn.jsdelivr.net/npm/@pixiv/three-vrm@$VrmVersion/"

# each managed vendor dir maps to the URL prefix its root-relative paths are fetched from
$RootBases = [ordered]@{}
$RootBases[$Three]  = $JsdelivrThree
$RootBases[$VrmDir] = $JsdelivrVrm

$script:Failures = New-Object System.Collections.Generic.List[string]
$script:Warnings = New-Object System.Collections.Generic.List[string]
$script:Fetched  = New-Object System.Collections.Generic.List[object]
$script:Copied   = New-Object System.Collections.Generic.List[string]
$script:Present  = New-Object System.Collections.Generic.List[string]
$script:BareImports = New-Object System.Collections.Generic.HashSet[string]
$script:GaveUp = New-Object System.Collections.Generic.HashSet[string]

function Write-Log([string]$msg) { Write-Host "[assets] $msg" }
function Write-Warn2([string]$msg) {
  Write-Host "[assets] WARN: $msg" -ForegroundColor Yellow; $script:Warnings.Add($msg)
}
function Note-Fail([string]$msg) { Write-Host "[assets] FAIL: $msg" -ForegroundColor Red; $script:Failures.Add($msg) }

function Ensure-Dir([string]$dir) {
  if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
}

function Test-FileOk([string]$path, [int]$minBytes = 1) {
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
  return ((Get-Item -LiteralPath $path).Length -ge $minBytes)
}

function Vendor-Path([string]$baseDir, [string]$rel) {
  $parts = @($rel -split '/')
  $p = $baseDir
  foreach ($seg in $parts) { $p = Join-Path $p $seg }
  return $p
}

# curl.exe download; -f makes an http error a non-zero exit so an error page never lands on disk.
function Invoke-CurlDownload([string]$url, [string]$dest) {
  Ensure-Dir (Split-Path -Parent $dest)
  $tmp = "$dest.tmp"
  if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
  $curlArgs = @('--fail', '--silent', '--show-error', '--location', '--retry', '3',
                '--retry-delay', '1', '--connect-timeout', '15', '--max-time', '900',
                '--user-agent', 'eve-fetch-assets', '--output', $tmp, $url)
  $stderr = ''
  try { $stderr = (& curl.exe @curlArgs 2>&1 | Out-String).Trim() } catch { $stderr = "$_" }
  $code = $LASTEXITCODE
  if ($code -ne 0 -or -not (Test-FileOk $tmp)) {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
    Write-Warn2 "download failed (curl exit $code) $url $stderr"
    return $null
  }
  $len = (Get-Item -LiteralPath $tmp).Length
  Move-Item -LiteralPath $tmp -Destination $dest -Force
  $script:Fetched.Add([pscustomobject]@{ path = $dest; bytes = $len; url = $url }) | Out-Null
  Write-Log ("got {0,10} bytes  {1}" -f $len, $url)
  return $len
}

# fetch one root-relative path of the npm three package (build/... or examples/jsm/...)
function Get-ThreeFile([string]$rel) {
  $dest = Vendor-Path $Three $rel
  if ((Test-FileOk $dest) -and -not $Force) {
    $script:Present.Add("web/vendor/three/$rel") | Out-Null
    return $true
  }
  $len = Invoke-CurlDownload ($JsdelivrThree + $rel) $dest
  return ($null -ne $len)
}

# ------------------------------------------------------------------ step 1: r187 from Procibattle
$ProcibattleCarries = @(
  'LICENSE',
  'build/three.module.js',
  'build/three.core.js',
  'examples/jsm/controls/OrbitControls.js',
  'examples/jsm/controls/TransformControls.js',
  'examples/jsm/loaders/GLTFLoader.js',
  'examples/jsm/utils/BufferGeometryUtils.js',
  'examples/jsm/utils/SkeletonUtils.js'
)

function Find-ProcibattleThree {
  $candidates = @()
  if ($env:EVE_VENDOR_THREE) { $candidates += $env:EVE_VENDOR_THREE }
  if ($ProcibattleRoot) { $candidates += (Join-Path $ProcibattleRoot 'procibattle/gui/static/vendor/three') }
  $candidates += @(
    (Join-Path $Root 'Procibattle/procibattle/gui/static/vendor/three'),
    (Join-Path $Root '..\Procibattle\procibattle\gui\static\vendor\three'),
    (Join-Path $Root 'Procibattle/gui/static/vendor/three')
  )
  foreach ($c in $candidates) {
    if ($c -and (Test-FileOk (Join-Path $c 'build/three.module.js'))) { return $c }
  }
  return $null
}

Write-Log "project root : $Root"
Write-Log "web root     : $Web"
foreach ($d in @($Web, $Vendor, $Three, $VrmDir, $Samples, (Join-Path $Web 'js'), (Join-Path $Web 'css'))) {
  Ensure-Dir $d
}

$revWant = ($ThreeVersion -split '\.')[1]
$threeSrc = Find-ProcibattleThree
$copyFromProcibattle = $false
if ($threeSrc) {
  $coreText = ''
  if (Test-FileOk (Join-Path $threeSrc 'build/three.core.js')) {
    $coreText = Get-Content -LiteralPath (Join-Path $threeSrc 'build/three.core.js') -Raw -Encoding UTF8
  }
  if ($coreText -match ("REVISION\s*=\s*'" + $revWant + "'")) {
    $copyFromProcibattle = $true
    Write-Log "three r$revWant will be copied from Procibattle: $threeSrc"
  } else {
    Write-Warn2 "Procibattle three is not r$revWant; using jsDelivr for the whole three package"
  }
} else {
  Write-Log 'no Procibattle three tree found; everything three-related comes from jsDelivr'
}

foreach ($rel in $ProcibattleCarries) {
  $dest = Vendor-Path $Three $rel
  if ((Test-FileOk $dest) -and -not $Force) { $script:Present.Add("web/vendor/three/$rel") | Out-Null; continue }
  $did = $false
  if ($copyFromProcibattle) {
    $src = Vendor-Path $threeSrc $rel
    if (Test-FileOk $src) {
      Ensure-Dir (Split-Path -Parent $dest)
      Copy-Item -LiteralPath $src -Destination $dest -Force
      $script:Copied.Add("web/vendor/three/$rel") | Out-Null
      Write-Log ("copy {0,10} bytes  {1}  (Procibattle)" -f (Get-Item -LiteralPath $dest).Length, $rel)
      $did = $true
    }
  }
  if (-not $did) {
    if (-not (Get-ThreeFile $rel)) { Note-Fail "no source for three/$rel" }
  }
}
Write-Log ("three modules copied from Procibattle this run: {0}" -f $script:Copied.Count)

# ------------------------------------------------------------------ step 2: addons Procibattle lacks
# EffectComposer drags in Pass.js / ShaderPass.js / MaskPass.js / CopyShader.js by itself; the
# math/ and libs/ entries are whatever the downloaded files actually import (step 4 resolves that).
$WantedAddons = @(
  'examples/jsm/loaders/DRACOLoader.js',
  'examples/jsm/loaders/OBJLoader.js',
  'examples/jsm/environments/RoomEnvironment.js',
  'examples/jsm/postprocessing/EffectComposer.js',
  'examples/jsm/postprocessing/RenderPass.js',
  'examples/jsm/postprocessing/ShaderPass.js',
  'examples/jsm/postprocessing/MaskPass.js',
  'examples/jsm/postprocessing/OutputPass.js',
  'examples/jsm/postprocessing/UnrealBloomPass.js',
  'examples/jsm/shaders/CopyShader.js',
  'examples/jsm/shaders/LuminosityHighPassShader.js',
  'examples/jsm/shaders/OutputShader.js'
)
# optional: licence/provenance notes, and the draco gltf decoder set DRACOLoader loads at runtime
$OptionalFiles = @(
  'examples/jsm/libs/draco/gltf/draco_decoder.js',
  'examples/jsm/libs/draco/gltf/draco_wasm_wrapper.js',
  'examples/jsm/libs/draco/gltf/draco_decoder.wasm',
  'examples/jsm/libs/draco/README.md'
)
foreach ($rel in $WantedAddons) {
  if (-not (Get-ThreeFile $rel)) { Note-Fail "missing three/$rel" }
}
foreach ($rel in $OptionalFiles) {
  if (-not (Get-ThreeFile $rel)) { Write-Warn2 "optional file not fetched: three/$rel" }
}

# ------------------------------------------------------------------ step 3: @pixiv/three-vrm bundle
if ((Test-FileOk $VrmBundle 1000) -and -not $Force) {
  Write-Log 'three-vrm bundle already present, skipping'
  $script:Present.Add('web/vendor/three-vrm/three-vrm.module.js') | Out-Null
} elseif ($null -eq (Invoke-CurlDownload ($JsdelivrVrm + 'lib/three-vrm.module.js') $VrmBundle)) {
  Note-Fail 'could not fetch the @pixiv/three-vrm bundle'
}
if (-not (Test-FileOk (Join-Path $VrmDir 'LICENSE'))) {
  foreach ($u in @(($JsdelivrVrm + 'LICENSE'), ($JsdelivrVrm + 'LICENSE.md'))) {
    $len = Invoke-CurlDownload $u (Vendor-Path $VrmDir 'LICENSE')
    if ($null -ne $len) { break }
  }
  if (-not (Test-FileOk (Join-Path $VrmDir 'LICENSE'))) { Write-Warn2 'no LICENSE for three-vrm (MIT, pixiv)' }
}

# ------------------------------------------------------------------ step 4: resolve the local import graph
function Get-RootInfo([string]$filePath) {
  $full = [IO.Path]::GetFullPath($filePath)
  foreach ($dir in $RootBases.Keys) {
    $dirFull = [IO.Path]::GetFullPath($dir)
    if ($full.StartsWith($dirFull + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
      $rel = $full.Substring($dirFull.Length).TrimStart('\', '/') -replace '\\', '/'
      return [pscustomobject]@{ dir = $dirFull; rel = $rel; base = $RootBases[$dir] }
    }
  }
  return $null
}

function Resolve-RelPath([string]$fromRel, [string]$spec) {
  $dirParts = @($fromRel -split '/')
  if ($dirParts.Count -gt 1) { $dirParts = $dirParts[0..($dirParts.Count - 2)] } else { $dirParts = @() }
  $stack = New-Object System.Collections.Generic.List[string]
  foreach ($p in $dirParts) { if ($p) { $stack.Add($p) } }
  foreach ($tok in ($spec -split '/')) {
    if ($tok -eq '' -or $tok -eq '.') { continue }
    if ($tok -eq '..') {
      if ($stack.Count -eq 0) { return $null }
      $stack.RemoveAt($stack.Count - 1)
      continue
    }
    $stack.Add($tok)
  }
  return ($stack -join '/')
}

function Get-ImportSpecs([string]$path) {
  $text = Get-Content -LiteralPath $path -Raw -Encoding UTF8
  $specs = New-Object System.Collections.Generic.HashSet[string]
  # single-quoted powershell strings: '' is one literal apostrophe, a double quote needs no escape
  $patterns = @(
    '\bfrom\s*["'']([^"''\s]+)["'']',
    '\bimport\s*\(\s*["'']([^"''\s]+)["'']',
    '\bimport\s+["'']([^"''\s]+)["'']'
  )
  foreach ($p in $patterns) {
    foreach ($m in [regex]::Matches($text, $p)) { [void]$specs.Add($m.Groups[1].Value) }
  }
  return $specs
}

Write-Log 'resolving the local import graph'
$pass = 0
for ($pass = 1; $pass -le 12; $pass++) {
  $missing = [ordered]@{}
  foreach ($dir in $RootBases.Keys) {
    if (-not (Test-Path -LiteralPath $dir)) { continue }
    foreach ($fi in (Get-ChildItem -Recurse -File -LiteralPath $dir -Filter '*.js')) {
      $info = Get-RootInfo $fi.FullName
      if (-not $info) { continue }
      foreach ($spec in (Get-ImportSpecs $fi.FullName)) {
        if ($spec -match '^https?:') { continue }
        $target = $null
        if ($spec.StartsWith('three/addons/')) {
          $target = Vendor-Path $Three ('examples/jsm/' + $spec.Substring('three/addons/'.Length))
        } elseif ($spec.StartsWith('./') -or $spec.StartsWith('../')) {
          $rel = Resolve-RelPath $info.rel $spec
          if ($null -eq $rel) { continue }   # escapes the package: leave it to the import map
          $target = Vendor-Path $info.dir $rel
        } else {
          [void]$script:BareImports.Add($spec)   # 'three', '@pixiv/...', colour-space names: import map
          continue
        }
        $key = [IO.Path]::GetFullPath($target)
        if ($script:GaveUp.Contains($key)) { continue }
        if (-not (Test-FileOk $key)) {
          if (-not $missing.Contains($key)) { $missing[$key] = $key }
        }
      }
    }
  }
  if ($missing.Count -eq 0) { Write-Log "pass ${pass}: every local import resolves"; break }
  Write-Log "pass ${pass}: fetching $($missing.Count) still-imported file(s)"
  foreach ($key in @($missing.Keys)) {
    $info = Get-RootInfo $key
    if (-not $info) { continue }
    $rel = $key.Substring($info.dir.Length).TrimStart('\', '/') -replace '\\', '/'
    if ($null -eq (Invoke-CurlDownload ($info.base + $rel) $key)) {
      Note-Fail "unresolvable local import: $rel"
      [void]$script:GaveUp.Add($key)
    }
  }
}

# ------------------------------------------------------------------ step 5: a small public sample VRM
$sampleName = ''
$sampleUrlUsed = ''
if ($NoSample) {
  Write-Log 'sample VRM skipped (-NoSample)'
} else {
  $existing = @(Get-ChildItem -File -LiteralPath $Samples -Filter '*.vrm' -ErrorAction SilentlyContinue |
                Where-Object { $_.Length -gt 100000 } | Sort-Object Length)
  if ($existing.Count -gt 0 -and -not $Force -and -not $SampleUrl) {
    $sampleName = $existing[0].Name
    Write-Log "sample VRM already present: $sampleName"
  } else {
    Write-Log 'discovering a small public sample VRM from the pixiv/three-vrm examples'
    if (-not $SampleUrl) {
      $api = "https://api.github.com/repos/pixiv/three-vrm/contents/packages/three-vrm/examples/models?ref=$SampleRef"
      $json = ''
      try { $json = (& curl.exe --fail --silent --show-error --location --max-time 60 $api | Out-String) } catch { $json = '' }
      $list = $null
      if ($json) { try { $list = $json | ConvertFrom-Json } catch { $list = $null } }
      if ($list) {
        $vrms = @($list | Where-Object { $_.type -eq 'file' -and $_.name -match '(?i)\.vrm$' } | Sort-Object size)
        Write-Log ("model listing has {0} .vrm file(s): {1}" -f $vrms.Count, (($vrms | ForEach-Object { "$($_.name) $($_.size)" }) -join '; '))
        if ($vrms.Count -gt 0) {
          $sampleUrlUsed = [string]$vrms[0].download_url
          $sampleName = [string]$vrms[0].name
        }
      } else { Write-Warn2 'GitHub contents API returned nothing for the models directory' }
    }
    if (-not $sampleUrlUsed -and $SampleUrl) {
      $sampleUrlUsed = $SampleUrl
      $sampleName = [IO.Path]::GetFileName(($SampleUrl -split '\?')[0])
    }
    if (-not $sampleUrlUsed) {
      $sampleName = 'VRM1_Constraint_Twist_Sample.vrm'
      $sampleUrlUsed = "https://raw.githubusercontent.com/pixiv/three-vrm/$SampleRef/packages/three-vrm/examples/models/$sampleName"
      Write-Log 'falling back to the pinned example model URL'
    }
    $dest = Join-Path $Samples ($sampleName -replace '[^A-Za-z0-9._-]', '_')
    if ($null -eq (Invoke-CurlDownload $sampleUrlUsed $dest)) {
      Note-Fail "sample VRM download failed: $sampleUrlUsed"
    } else {
      $sampleName = Split-Path -Leaf $dest
    }
  }
}

# the web app lists development VRMs through this manifest (a 404 is tolerated by the client)
$sampleFiles = @(Get-ChildItem -File -LiteralPath $Samples -Filter '*.vrm' -ErrorAction SilentlyContinue |
                 Sort-Object Name | ForEach-Object {
                   [pscustomobject]@{ name = $_.Name; url = './samples/' + $_.Name; bytes = $_.Length }
                 })
$manifest = [ordered]@{
  schema = 'eve.samples/1'
  vrm = @($sampleFiles)
  note = 'development VRMs fetched by scripts/fetch_assets.ps1; the user avatar lives at data/uploads/avatar.vrm and is served from /api/avatar'
}
$manifestPath = Join-Path $Samples 'manifest.json'
($manifest | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $manifestPath -Encoding UTF8
Write-Log "wrote $manifestPath ($($sampleFiles.Count) vrm)"

# ------------------------------------------------------------------ step 6: three-vrm import and export audit
$audit = New-Object System.Collections.Generic.List[string]
if (Test-FileOk $VrmBundle 1000) {
  $text = Get-Content -LiteralPath $VrmBundle -Raw -Encoding UTF8
  $threeRefs = ([regex]::Matches($text, '\bfrom\s*["'']three["'']')).Count
  $relRefs = ([regex]::Matches($text, '\bfrom\s*["'']\.[^"'']+["'']')).Count
  $bare = @()
  foreach ($s in (Get-ImportSpecs $VrmBundle)) {
    if ($s -match '^(\.|/|https?:|\w+:)') { continue }
    if ($s -eq 'three') { continue }
    $bare += $s
  }
  $bare = @($bare | Sort-Object -Unique)
  Write-Log "three-vrm bundle: $threeRefs bare 'three' import(s), $relRefs relative import(s)"
  if ($bare.Count -gt 0) {
    Write-Warn2 "three-vrm imports specifiers the import map does not cover: $($bare -join ', ')"
  }
  $auditNotes = @(
    ('NOTE on the loading API: this bundle does NOT export VRMManager. web/js/avatar.js loads a'),
    ('VRM with GLTFLoader + register(new VRMLoaderPlugin(parser)) and then loader.parse(bytes),'),
    ('taking gltf.userData.vrm, which is the three-vrm 3.x way. VRMUtils.combineSkeletons,'),
    ('removeUnnecessaryVertices and rotateVRM0 do the performance and VRM 0.x orientation fixes.'),
    ('There is no VRMOutlineRenderer either: quality.outline drives MToonMaterial.isOutline plus'),
    ('outlineWidthFactor and outlineColorFactor, with an emissive fallback for non-mtoon materials.')
  )
  foreach ($l in $auditNotes) { $audit.Add($l) }
  $audit.Add('')
  $names = @()
  foreach ($mm in [regex]::Matches($text, 'export\s*\{([^}]*)\}')) {
    foreach ($tok in ($mm.Groups[1].Value -split ',')) {
      $n = ($tok -as [string]).Trim()
      if (-not $n) { continue }
      $n = ($n -split '\s+as\s+')[0].Trim()
      if ($n) { $names += $n }
    }
  }
  if ($names.Count -eq 0) {
    foreach ($mm in [regex]::Matches($text, '\bexport\s+(?:class|function|const|let|var)\s+([A-Za-z_$][\w$]*)')) {
      $names += $mm.Groups[1].Value
    }
  }
  $names = @($names | Sort-Object -Unique)
  $audit.Add("named exports found in the bundle ($($names.Count)):")
  foreach ($n in $names) { $audit.Add($n) }
  $audit.Add('')
  foreach ($sym in @('VRMManager', 'VRMUtils', 'VRMExpressionManager', 'VRMHumanoid', 'VRMExpressionPresetName',
                     'VRMOutlineRenderer', 'VRMFirstPerson', 'VRMLookAt', 'VRMSpringBone', 'VRMHumanBones')) {
    $present = $names -contains $sym
    if (-not $present) { $present = ($text -match ("\b" + $sym + "\b")) }
    $line = "symbol " + $sym + ": " + $(if ($present) { 'present' } else { 'ABSENT' })
    $audit.Add($line)
    if (-not $present) { Write-Log $line } else { Write-Log $line }
  }
  $auditPath = Join-Path $VrmDir 'EXPORTS.txt'
  $audit | Set-Content -LiteralPath $auditPath -Encoding UTF8
  Write-Log "wrote $auditPath ($($names.Count) named exports)"
}

# ------------------------------------------------------------------ step 7: web/vendor/README.txt
$lines = New-Object System.Collections.Generic.List[string]
$lines.Add('web/vendor - vendored JavaScript for the Eve web app (no build step, no npm install)')
$lines.Add('generated by scripts/fetch_assets.ps1 on ' + (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'))
$lines.Add('')
$lines.Add("pinned versions: three $ThreeVersion (r$revWant), @pixiv/three-vrm $VrmVersion")
$lines.Add('')
$lines.Add('licenses:')
$lines.Add("  three $ThreeVersion                MIT, three.js authors - web/vendor/three/LICENSE")
$lines.Add("  @pixiv/three-vrm $VrmVersion        MIT, pixiv Inc. - web/vendor/three-vrm/LICENSE")
$lines.Add('  examples/jsm/libs/draco/*          Apache-2.0, Google Draco - web/vendor/three/examples/jsm/libs/draco/README.md')
$lines.Add('  web/samples/*.vrm                  public example models from the pixiv/three-vrm repository,')
$lines.Add('                                     development use only; the user supplies their own avatar')
$lines.Add('')
$lines.Add('provenance tags:')
$lines.Add('  [procibattle] copied from the frozen r187 copy in the Procibattle checkout')
if ($threeSrc) { $lines.Add("                  source: $threeSrc") }
$lines.Add('  [jsdelivr]    fetched from https://cdn.jsdelivr.net/npm/... at the pinned versions above')
$lines.Add('')
$lines.Add('files:')
$allFiles = @()
foreach ($dir in $RootBases.Keys) {
  if (-not (Test-Path -LiteralPath $dir)) { continue }
  $allFiles += Get-ChildItem -Recurse -File -LiteralPath $dir
}
$copiedSet = New-Object System.Collections.Generic.HashSet[string]
foreach ($c in $script:Copied) { [void]$copiedSet.Add($c) }
foreach ($fi in ($allFiles | Sort-Object FullName)) {
  $relWeb = 'web/vendor/' + $fi.FullName.Substring($Vendor.Length).TrimStart('\', '/') -replace '\\', '/'
  $tag = '[jsdelivr]'
  if ($copiedSet.Contains($relWeb)) { $tag = '[procibattle]' }
  $lines.Add(('{0,10}  {1,-14} {2}' -f $fi.Length, $tag, $relWeb))
}
$lines.Add('')
$lines.Add('development sample VRMs:')
foreach ($s in $sampleFiles) { $lines.Add(('{0,10}  [github]       web/samples/{1}' -f $s.bytes, $s.name)) }
if ($sampleUrlUsed) { $lines.Add("  fetched from: $sampleUrlUsed") }
$lines.Add('')
$lines.Add('bare specifiers seen in the import graph that the import map resolves (not vendored):')
foreach ($b in @($script:BareImports | Sort-Object)) { $lines.Add("  $b") }
if ($script:Warnings.Count -gt 0) {
  $lines.Add('')
  $lines.Add('warnings:')
  foreach ($w in $script:Warnings) { $lines.Add("  $w") }
}
if ($script:Failures.Count -gt 0) {
  $lines.Add('')
  $lines.Add('PROBLEMS THIS RUN:')
  foreach ($f in $script:Failures) { $lines.Add("  $f") }
}
$readme = Join-Path $Vendor 'README.txt'
$lines | Set-Content -LiteralPath $readme -Encoding UTF8
Write-Log "wrote $readme ($($allFiles.Count) vendored files)"

# ------------------------------------------------------------------ done
if ($script:Failures.Count -gt 0) {
  Write-Host ''
  Write-Host "[assets] $($script:Failures.Count) problem(s):" -ForegroundColor Red
  foreach ($f in $script:Failures) { Write-Host "  - $f" -ForegroundColor Red }
  Write-Host '[assets] re-run the script (it skips what is already in place)' -ForegroundColor Red
  exit 1
}
Write-Host ''
Write-Host '[assets] ok. run the page with:' -ForegroundColor Green
Write-Host '           cd web  &&  python -m http.server 8791'
Write-Host '           then open  http://127.0.0.1:8791/?mock=1'
Write-Host '         with the Eve backend running:'
Write-Host '           python -m eve gui   ->   http://127.0.0.1:8790/'
exit 0
