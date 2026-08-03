$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    Write-Host "[ERROR] .venv was not found. Run scripts\install.ps1 first." -ForegroundColor Red
    exit 1
}
if (-not (Test-Path ".env")) {
    Write-Host "[ERROR] .env was not found. Run scripts\install.ps1 first." -ForegroundColor Red
    exit 1
}

$Existing = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($Existing) {
    Write-Host "[ERROR] Port 8000 is already in use. Stop the existing process or change the port." -ForegroundColor Red
    exit 1
}

$Python = ".\.venv\Scripts\python.exe"
& $Python scripts\doctor.py
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Configuration doctor failed. Fix the errors above before starting." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host "Starting Auto Model Gateway at http://127.0.0.1:8000" -ForegroundColor Cyan
Write-Host "Keep this window open. Press Ctrl+C to stop." -ForegroundColor DarkGray
& $Python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
