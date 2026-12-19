#Fetch the VRM animation pack: BVH clips + the rigs they were authored for, then convert.

#  .\scripts\fetch_vrm_pack.ps1            clips and models

#  .\scripts\fetch_vrm_pack.ps1 -ClipsOnly skip the 115 MB of models

param([switch]$ClipsOnly, [switch]$ModelsOnly,

      [string]$Repo = "balrogbob/VRM-Assets-Pack-For-eve",

      [string]$Branch = "main")

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot

Set-Location $root

$raw = "https://raw.githubusercontent.com/$Repo/$Branch"



# chosen for what Eve can do with a body: standing, sitting, walking, reaching, pointing, dancing,

# and the body language that goes under an expression. The pack has ~112; these 36 cover the verbs.

$clips = @(

  "neutral_idle","neutral","neutral2","sit_idle","kneel_idle","laying_idle",

  "action_walk","action_jog","action_run","action_jump","action_crouch","action_standup",

  "action_laydown","action_crawling",

  "action_pickingup","action_pat","action_greeting","action_gaming","action_attention_seeking",

  "dance_1","dance_dab","dance_northern_soul_spin",

  "joy","sadness","anger","fear","surprise","disgust","confusion","curiosity","approval",

  "disapproval","embarrassment","gratitude","pride","excitement","love","amusement","admiration")

$models = @("Aera","Dhahlia","Epithet","Lara Lightland","Onyx","Velara")



if (-not $ModelsOnly) {

    $dir = Join-Path $root "work\vrm_pack"

    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    
    $got = 0

    foreach ($clip in $clips) {

        $out = Join-Path $dir "$clip.bvh"

        if (Test-Path $out) { continue }

        try {

            Invoke-WebRequest -Uri "$raw/animation/$clip.bvh" -OutFile $out -TimeoutSec 180 -UseBasicParsing

            $got++

            Write-Host ("  clip {0,-28} {1:N0} KB" -f $clip, ((Get-Item $out).Length / 1KB))

        } catch { Write-Warning ("  clip {0} failed: {1}" -f $clip, $_.Exception.Message) }

    }

    Write-Host "$got clips fetched into work\vrm_pack"

}



if (-not $ClipsOnly) {

    $modelDir = Join-Path $root "web\samples\models"

    New-Item -ItemType Directory -Force -Path $modelDir | Out-Null

    foreach ($model in $models) {

        $out = Join-Path $modelDir "$model.vrm"

        if (Test-Path $out) { continue }

        Write-Host "  fetching $model.vrm (~20 MB)"

        try {

            Invoke-WebRequest -Uri ($raw + "/model/" + [uri]::EscapeDataString("$model.vrm")) `

                              -OutFile $out -TimeoutSec 900 -UseBasicParsing

        } catch { Write-Warning ("  model {0} failed: {1}" -f $model, $_.Exception.Message) }

    }

}



if (-not $ModelsOnly) {

    python (Join-Path $root "scripts\bvh_pack.py")

}

Write-Host ""

Write-Host "done. clips: web\animations, bodies: web\samples\models, provenance: web\animations\CREDITS.md"

Write-Host "the model folder is not in the release zip (115 MB); RUN_EVE works without it."

