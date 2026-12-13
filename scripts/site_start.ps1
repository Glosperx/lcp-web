<#
Starts the lcp-web site on this Windows PC: Docker Desktop (if it is not running), a VRAM check
(Gemma needs ~7.3 GiB of the card free, otherwise WDDM silently spills it into shared memory and
readings get ~2x slower), the container (docker compose up -d), a wait for /api/health, Tailscale
Funnel on the site's port (LCP_PORT in .env, 8000) when Tailscale is installed, then the GPU's
speed: the server loads Gemma only when it is needed (LCP_GPU_IDLE_S), so the script asks for it
(POST /api/warm), waits until /api/health says "gpu": "ready" and reads the speed of the fixed
prompt the server reads after loading (on the RTX 2070 SUPER ~1000 tokens/s when the model is all
in VRAM, ~500 when part of it was paged into shared memory). The amount of shared memory alone does
not tell: ~200 MiB was already the slow state. The model is freed again after the idle time.

Double-click scripts\site_start.cmd, or:  pwsh -File scripts\site_start.ps1 [-Yes]
  -Yes   do not stop when VRAM is too full (only warn)
#>
param([switch]$Yes)

$repo = Split-Path $PSScriptRoot -Parent

function Get-EnvValue([string]$name, [string]$default) {
    # A setting from the repo's .env (the last line that sets it), or $default
    $v = $null
    $f = Join-Path $repo '.env'
    if (Test-Path $f) {
        foreach ($l in Get-Content $f) { if ($l -match "^\s*$name\s*=\s*(.*?)\s*$") { $v = $Matches[1] -replace '^[''"]|[''"]$' } }
    }
    if ($v) { $v } else { $default }
}

$port = Get-EnvValue 'LCP_PORT' '8000'
$idle = [int](Get-EnvValue 'LCP_GPU_IDLE_S' '600')
$ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $ts) {
    $ts = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (-not (Test-Path $ts)) { $ts = $null }
}
$healthUrl = "http://127.0.0.1:$port/api/health"
# MiB the card must have free before the model loads (necessary, not sufficient: see the speed
# check). On the 8 GiB RTX 2070 SUPER this leaves ~700 MiB to the desktop.
$vramNeed = 7490

function Test-Engine { docker info --format '{{.ServerVersion}}' 2>$null | Out-Null; $LASTEXITCODE -eq 0 }
function Get-Health { curl.exe -s -o NUL -m 5 -w '%{http_code}' $healthUrl }
function Get-Vram {
    # Total and used MiB of the first card, or $null when nvidia-smi is missing or fails
    try { $v = nvidia-smi --query-gpu=memory.total,memory.used --format=csv,noheader,nounits 2>$null } catch { return $null }
    if ($LASTEXITCODE -ne 0 -or -not $v) { return $null }
    $t, $u = ($v | Select-Object -First 1) -split ',\s*'
    [pscustomobject]@{ Total = [int]$t; Used = [int]$u; Free = [int]$t - [int]$u }
}
function Get-GpuMemory([string]$kind) {
    # MiB per process from the "GPU Process Memory" counters (kind: Dedicated or Shared)
    $samples = (Get-Counter "\GPU Process Memory(*)\$kind Usage" -ErrorAction SilentlyContinue).CounterSamples
    $samples | Where-Object { $_.InstanceName -match '^pid_(\d+)_' } | ForEach-Object {
        $p = Get-Process -Id ([int]$Matches[1]) -ErrorAction SilentlyContinue
        [pscustomobject]@{ App = $(if ($p) { $p.ProcessName } else { '?' }); Bytes = $_.CookedValue }
    } | Group-Object App | ForEach-Object {
        [pscustomobject]@{ App = $_.Name; MiB = [int](($_.Group | Measure-Object Bytes -Sum).Sum / 1MB) }
    } | Sort-Object MiB -Descending
}

Write-Host '== lcp-web: pornire =='

# 1. Docker Desktop
if (-not (Test-Engine)) {
    Write-Host 'Docker Desktop nu ruleaza, il pornesc...'
    docker desktop start 2>$null | Out-Null
    $t0 = Get-Date
    while (-not (Test-Engine)) {
        if (((Get-Date) - $t0).TotalSeconds -gt 180) {
            Write-Host 'Docker nu a pornit in 3 minute. Porneste Docker Desktop manual si reia.' -ForegroundColor Red
            exit 1
        }
        Start-Sleep 3
    }
    Write-Host ('Docker pornit in {0:N0} s.' -f ((Get-Date) - $t0).TotalSeconds)
}

# 2. VRAM check and container
Push-Location $repo
$running = docker compose ps -q api 2>$null
if ($running) {
    Write-Host 'Containerul ruleaza deja.'
} else {
    if ($null -eq (Get-Vram)) {
        Write-Host 'nvidia-smi nu raspunde: nu pot verifica VRAM-ul. Verifica driverul NVIDIA.' -ForegroundColor Yellow
    }
    while (($vr = Get-Vram) -and $vr.Free -lt $vramNeed) {
        Write-Host "VRAM liber inainte de pornire: $($vr.Free) MiB din $($vr.Total) (trebuie $vramNeed)." -ForegroundColor Yellow
        Write-Host 'Modelul nu ar mai incapea in placa si analiza ar fi ~2x mai lenta. Ce foloseste placa:'
        Get-GpuMemory Dedicated | Where-Object MiB -ge 30 | Format-Table -AutoSize | Out-String | Write-Host
        if ($Yes) { Write-Host 'Continui oricum (-Yes).'; break }
        $a = Read-Host 'Inchide aplicatiile (Firefox, jocuri, al doilea monitor) si apasa Enter ca sa reverific, sau scrie c ca sa continui oricum'
        if ($a -eq 'c') { break }
    }
    if ($vr = Get-Vram) { Write-Host "VRAM inainte de pornire: $($vr.Used) MiB ocupat, $($vr.Free) MiB liber." }
    docker compose up -d
    if ($LASTEXITCODE -ne 0) { Pop-Location; Write-Host 'docker compose up a esuat.' -ForegroundColor Red; exit 1 }
}
Pop-Location

# 3. Wait until the models are loaded
Write-Host -NoNewline 'Astept serverul (incarcarea modelelor dureaza ~45 s)'
$t0 = Get-Date
do {
    $code = Get-Health
    if ($code -eq '200') { break }
    if ($code -eq '500') {
        Write-Host ''
        Write-Host 'Serverul raporteaza eroare. Detalii: docker compose logs api' -ForegroundColor Red
        exit 1
    }
    Write-Host -NoNewline '.'
    Start-Sleep 3
} while (((Get-Date) - $t0).TotalSeconds -lt 300)
Write-Host ''
if ($code -ne '200') {
    Write-Host "Serverul nu a raspuns in 5 minute (ultimul cod: $code). Detalii: docker compose logs api" -ForegroundColor Red
    exit 1
}
Write-Host ('Server gata in {0:N0} s.' -f ((Get-Date) - $t0).TotalSeconds) -ForegroundColor Green

# 4. Tailscale Funnel (the public address), when Tailscale is installed
$siteUrl = "http://localhost:$port"
if (-not $ts) {
    Write-Host "Tailscale nu e instalat: site-ul e doar pe acest PC ($siteUrl), fara adresa publica." -ForegroundColor Yellow
} else {
    $fs = & $ts funnel status 2>&1 | Out-String
    if ($fs -notmatch 'Funnel on' -or $fs -notmatch "127\.0\.0\.1:$port\b") {
        Write-Host "Funnel nu e pornit pe portul $port, il pornesc..."
        & $ts funnel --bg $port | Out-Null
        $fs = & $ts funnel status 2>&1 | Out-String
    }
    $m = [regex]::Match($fs, 'https://[A-Za-z0-9.-]+\.ts\.net')
    if ($fs -match 'Funnel on' -and $m.Success) {
        $siteUrl = $m.Value
        Write-Host "Funnel pornit: $siteUrl"
    } else {
        Write-Host 'Funnel nu a pornit. Verifica Tailscale (iconita din bara) si ca Funnel e permis in tailnet.' -ForegroundColor Red
    }
}

# 5. Speed and VRAM after loading Gemma (the server loads it on demand; /api/warm asks for it)
$warm = curl.exe -s -o NUL -m 10 -w '%{http_code}' -X POST -H 'Content-Type: text/plain' -d '{}' "http://127.0.0.1:$port/api/warm"
if ($warm -eq '401') {
    Write-Host 'Codul de acces e pornit, deci nu pot cere incarcarea modelului; viteza apare in /api/health dupa primul text.' -ForegroundColor Yellow
} else {
    Write-Host -NoNewline 'Incarc modelul pe placa (~15-45 s)'
    $t0 = Get-Date
    do {
        try { $h = curl.exe -s -m 5 $healthUrl | ConvertFrom-Json } catch { $h = $null }
        if ($h -and $h.gpu -eq 'ready') { break }
        Write-Host -NoNewline '.'
        Start-Sleep 3
    } while (((Get-Date) - $t0).TotalSeconds -lt 180)
    Write-Host ''
}
$shared =(Get-GpuMemory Shared | Where-Object App -eq 'vmwp' | Measure-Object MiB -Sum).Sum
$dedicated = (Get-GpuMemory Dedicated | Where-Object App -eq 'vmwp' | Measure-Object MiB -Sum).Sum
Write-Host "VRAM acum: $((Get-Vram).Used) MiB; containerul: $dedicated MiB dedicati, $shared MiB shared."
try { $h = curl.exe -s -m 5 $healthUrl | ConvertFrom-Json } catch { $h = $null }
if ($null -eq $h -or $null -eq $h.tok_s) {
    Write-Host 'Nu pot citi viteza din /api/health.' -ForegroundColor Yellow
} elseif ($h.slow) {
    Write-Host "Placa merge incet: $($h.tok_s) tokeni/s la proba de viteza (sub LCP_SLOW_TOK_S; pe RTX 2070 SUPER normal ~1000). Daca modelul a trecut partial in memoria shared, analiza e ~2x mai lenta: inchide aplicatiile care folosesc placa (Firefox, al doilea monitor), apoi ruleaza site_stop si site_start. Pe alta placa, pune LCP_SLOW_TOK_S in .env la ~70% din viteza ei normala." -ForegroundColor Yellow
} else {
    Write-Host "Viteza: $($h.tok_s) tokeni/s la proba (pe RTX 2070 SUPER normal ~1000)."
}
if ($idle -gt 0) {
    Write-Host ('Modelul se descarca de pe placa dupa {0:N0} minute fara texte (LCP_GPU_IDLE_S in .env) si se reincarca la primul vizitator.' -f ($idle / 60))
} else {
    Write-Host 'Modelul ramane pe placa tot timpul (LCP_GPU_IDLE_S=0 in .env).'
}
Write-Host "Site pornit: $siteUrl" -ForegroundColor Green
