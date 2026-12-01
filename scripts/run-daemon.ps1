param(
    [string]$Home = $PSScriptRoot + "\..",
    [int]$SliceSeconds = 1200,
    [int]$RestartDelay = 15
)

$ErrorActionPreference = "Stop"
Set-Location $Home
$env:PYTHONIOENCODING = "utf-8"

Write-Host "[dashforge] daemon starting in $Home" -ForegroundColor Cyan
while ($true) {
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "[$stamp] run slice $SliceSeconds sec" -ForegroundColor Green
    try {
        python -m dashforge run --seconds $SliceSeconds
    }
    catch {
        Write-Host "[$stamp] crash: $_" -ForegroundColor Red
    }
    Write-Host "[$stamp] restart in $RestartDelay sec" -ForegroundColor Yellow
    Start-Sleep -Seconds $RestartDelay
}
