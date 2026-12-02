param(
    [ValidateSet('smoke', 'baseline', 'normal', 'peak', 'stress', 'spike', 'soak')]
    [string]$Profile = 'smoke',
    [string]$JMeterPath = '',
    [switch]$Rebuild
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$compose = Join-Path $PSScriptRoot 'docker-compose.yml'
$jmx = Join-Path $PSScriptRoot 'vcharte.jmx'
if (-not $JMeterPath) {
    $JMeterPath = (Get-Command jmeter -ErrorAction SilentlyContinue).Source
}
if (-not $JMeterPath -or -not (Test-Path -LiteralPath $JMeterPath -PathType Leaf)) {
    throw 'Install JMeter and add it to PATH, or provide -JMeterPath.'
}

function Invoke-Compose {
    docker compose -f $compose @args
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed: $($args[0])" }
}

$profiles = @{
    smoke    = @{ threads = 2;   ramp = 2;  duration = 30 }
    baseline = @{ threads = 5;   ramp = 15; duration = 300 }
    normal   = @{ threads = 25;  ramp = 60; duration = 300 }
    peak     = @{ threads = 50;  ramp = 60; duration = 600 }
    stress   = @{ threads = 150; ramp = 90; duration = 900 }
    spike    = @{ threads = 100; ramp = 10; duration = 120 }
    soak     = @{ threads = 50;  ramp = 60; duration = 1800 }
}
$load = $profiles[$Profile]

if ($Rebuild -or -not (Test-Path (Join-Path $root 'frontend/dist/index.html'))) {
    Push-Location (Join-Path $root 'frontend')
    try {
        npm ci --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' }
        npm run build
        if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
    }
    finally { Pop-Location }

    Invoke-Compose up -d --build db api web
}
else {
    Invoke-Compose up -d db api web
}

$deadline = (Get-Date).AddMinutes(3)
do {
    try {
        $health = Invoke-RestMethod 'http://127.0.0.1:18080/api/v1/health' -TimeoutSec 3
        if ($health.status -eq 'ok') { break }
    }
    catch { Start-Sleep -Seconds 2 }
} while ((Get-Date) -lt $deadline)
if ($health.status -ne 'ok') { throw 'Load-test stand did not become healthy.' }

# Use the existing fixture generator with a fixed week and RNG seed.
Invoke-Compose exec -T api python -c "from datetime import date; from database.db import connect; from database.seed import seed; db=connect(); seed(db, weeks=4, last_week=date(2026, 11, 23)) if not db.execute('SELECT EXISTS (SELECT 1 FROM chart_runs)').fetchone()[0] else None; db.close()"
$games = Invoke-RestMethod 'http://127.0.0.1:18080/api/v1/categories/games/trends?limit=1' -TimeoutSec 10
if (-not $games.items[0].key) { throw 'No game trend available for JMeter.' }

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$resultRoot = Join-Path $PSScriptRoot "results\$stamp-$Profile"
$report = Join-Path $resultRoot 'report'
New-Item -ItemType Directory -Path $resultRoot -Force | Out-Null

$jtl = Join-Path $resultRoot 'results.jtl'
& $JMeterPath -n -t $jmx -j (Join-Path $resultRoot 'jmeter.log') `
    "-Jthreads=$($load.threads)" "-Jramp=$($load.ramp)" "-Jduration=$($load.duration)" `
    -l $jtl -e -o $report
if ($LASTEXITCODE -ne 0) { throw "JMeter failed with exit code $LASTEXITCODE" }

$containers = @(Invoke-Compose ps -q db api web)
docker stats --no-stream --format '{{json .}}' @containers | Set-Content (Join-Path $resultRoot 'docker-stats.jsonl')
Invoke-Compose logs --no-color api web | Set-Content (Join-Path $resultRoot 'service.log')

Write-Host "Report: $(Join-Path $report 'index.html')"
$samples = @(Import-Csv -LiteralPath $jtl)
$failures = @($samples | Where-Object success -ne 'true')
if (-not $samples.Count -or $failures.Count) {
    throw "JMeter recorded $($failures.Count) failures in $($samples.Count) samples."
}
