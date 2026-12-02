param([string]$ResultsRoot = (Join-Path $PSScriptRoot 'results'))

$ErrorActionPreference = 'Stop'

function Percentile([double[]]$Values, [double]$P) {
    if ($Values.Count -eq 0) { return 0 }
    $sorted = $Values | Sort-Object
    $index = [Math]::Ceiling(($P / 100) * $sorted.Count) - 1
    return [Math]::Round($sorted[[Math]::Max(0, $index)], 2)
}

$rows = foreach ($directory in Get-ChildItem $ResultsRoot -Directory | Sort-Object Name) {
    if (Test-Path (Join-Path $directory.FullName '.invalid')) { continue }
    $jtl = Join-Path $directory.FullName 'results.jtl'
    if (-not (Test-Path $jtl)) { continue }
    $samples = @(Import-Csv $jtl)
    if ($samples.Count -eq 0) { continue }
    $times = [double[]]@($samples | ForEach-Object { [double]$_.elapsed })
    $success = @($samples | Where-Object success -eq 'true').Count
    $start = ($samples | Measure-Object timeStamp -Minimum).Minimum
    $end = ($samples | ForEach-Object { [double]$_.timeStamp + [double]$_.elapsed } | Measure-Object -Maximum).Maximum
    $seconds = [Math]::Max(0.001, ($end - [double]$start) / 1000)
    [pscustomobject]@{
        Run = $directory.Name
        Requests = $samples.Count
        Successful = $success
        Errors = $samples.Count - $success
        ErrorPercent = [Math]::Round((($samples.Count - $success) * 100 / $samples.Count), 2)
        AverageMs = [Math]::Round(($times | Measure-Object -Average).Average, 2)
        MedianMs = Percentile $times 50
        P90Ms = Percentile $times 90
        P95Ms = Percentile $times 95
        P99Ms = Percentile $times 99
        MinMs = ($times | Measure-Object -Minimum).Minimum
        MaxMs = ($times | Measure-Object -Maximum).Maximum
        RequestsPerSecond = [Math]::Round($samples.Count / $seconds, 2)
    }
}

$csv = Join-Path $ResultsRoot 'summary.csv'
$rows | Export-Csv $csv -NoTypeInformation -Encoding utf8
$html = Join-Path $ResultsRoot 'summary.html'
$style = @'
<style>
body { font-family: Arial, sans-serif; margin: 32px; color: #202124; }
table { border-collapse: collapse; width: 100%; }
th, td { border: 1px solid #d9dce1; padding: 8px 10px; text-align: right; }
th:first-child, td:first-child { text-align: left; }
th { background: #f2f4f7; }
h1 { margin-bottom: 6px; }
p { color: #5f6368; }
</style>
'@
$body = $rows | ConvertTo-Html -Fragment
@"
<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><title>В ЧАРТЕ — нагрузочное тестирование</title>$style</head>
<body><h1>Сводка нагрузочного тестирования «В ЧАРТЕ»</h1>
<p>Изолированный стенд: Nginx → FastAPI → PostgreSQL. Ошибки определяются по HTTP-ответу и проверкам содержимого.</p>
$body
<p>Подробные графики каждого запуска находятся в соответствующем каталоге report/index.html.</p>
</body></html>
"@ | Set-Content $html -Encoding utf8
$rows | Format-Table -AutoSize
Write-Host "Summary: $csv"
Write-Host "HTML summary: $html"
