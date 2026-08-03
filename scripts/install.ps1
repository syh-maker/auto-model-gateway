$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Find-Python {
    $Candidates = @(
        @{ Command = "py"; Args = @("-3.12") },
        @{ Command = "py"; Args = @("-3.11") },
        @{ Command = "python"; Args = @() },
        @{ Command = "python3"; Args = @() }
    )
    foreach ($Candidate in $Candidates) {
        $Found = Get-Command $Candidate.Command -ErrorAction SilentlyContinue
        if (-not $Found) { continue }
        try {
            $Version = & $Candidate.Command @($Candidate.Args) -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $Version -in @("3.11", "3.12", "3.13")) {
                return $Candidate
            }
        } catch { }
    }
    return $null
}

$Python = Find-Python
if (-not $Python) {
    Write-Host "[ERROR] Python 3.11, 3.12, or 3.13 was not found. Install Python and enable the py launcher or Add Python to PATH." -ForegroundColor Red
    exit 1
}
$PythonCommand = $Python.Command
$PythonArgs = $Python.Args
$Version = & $PythonCommand @PythonArgs -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
Write-Host "Using Python $Version via $PythonCommand $($PythonArgs -join ' ')" -ForegroundColor Cyan

if (-not (Test-Path ".env")) {
    $HermesKey = & $PythonCommand @PythonArgs -c "import secrets; print(secrets.token_urlsafe(32))"
    $CodexKey = & $PythonCommand @PythonArgs -c "import secrets; print(secrets.token_urlsafe(32))"
    $ClaudeCodeKey = & $PythonCommand @PythonArgs -c "import secrets; print(secrets.token_urlsafe(32))"
    $OpenClawKey = & $PythonCommand @PythonArgs -c "import secrets; print(secrets.token_urlsafe(32))"
    $AdminKey = & $PythonCommand @PythonArgs -c "import secrets; print(secrets.token_urlsafe(40))"
    $StoreSecret = & $PythonCommand @PythonArgs -c "import secrets; print(secrets.token_urlsafe(48))"
    $KeysJson = '{"hermes":"' + $HermesKey + '","codex":"' + $CodexKey + '","claude-code":"' + $ClaudeCodeKey + '","openclaw":"' + $OpenClawKey + '"}'
    $EnvContent = @"
AMG_CONFIG=config/models.yaml
AMG_API_KEY=
AMG_API_KEYS=$KeysJson
AMG_ADMIN_API_KEY=$AdminKey
AMG_HERMES_KEY=$HermesKey
AMG_CODEX_KEY=$CodexKey
AMG_CLAUDE_CODE_KEY=$ClaudeCodeKey
AMG_OPENCLAW_KEY=$OpenClawKey
AMG_STORE_SECRET=$StoreSecret
AMG_ALLOW_UNAUTHENTICATED=false
AMG_PENDING_DB=data/pending.sqlite3
AMG_MAX_REQUEST_BYTES=33554432
AMG_CONFIG_MAX_BYTES=2097152
AMG_LOG_LEVEL=INFO
PRIMARY_API_KEY=
PRIMARY_API_KEY_2=
PRIMARY_API_KEY_3=
SECONDARY_API_KEY=
SECONDARY_API_KEY_2=
SECONDARY_API_KEY_3=
LOCAL_API_KEY=
"@
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText((Join-Path $Root ".env"), $EnvContent, $Utf8NoBom)
    [Environment]::SetEnvironmentVariable("AMG_CODEX_KEY", $CodexKey, "User")
    Write-Host "Created .env with separate platform client, admin, and encryption secrets." -ForegroundColor Green
    Write-Host "AMG_CODEX_KEY was also saved as a Windows user environment variable." -ForegroundColor Green
} else {
    Write-Host ".env already exists; it was not overwritten. Existing keys were preserved."
}

# Keep the Codex client credential synchronized even when .env already existed
# (for example after moving the gateway directory to another Windows machine).
$CodexKeyLine = Get-Content ".env" | Where-Object { $_ -match '^AMG_CODEX_KEY=(.+)$' } | Select-Object -First 1
if ($CodexKeyLine -and $CodexKeyLine -match '^AMG_CODEX_KEY=(.+)$') {
    $PersistedCodexKey = $Matches[1].Trim()
    if ($PersistedCodexKey -and $PersistedCodexKey -notmatch "[`r`n]") {
        [Environment]::SetEnvironmentVariable("AMG_CODEX_KEY", $PersistedCodexKey, "User")
        Write-Host "AMG_CODEX_KEY is synchronized with the Windows user environment." -ForegroundColor Green
    }
} else {
    Write-Warning "AMG_CODEX_KEY is missing from .env; Codex cannot authenticate to the gateway."
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    & $PythonCommand @PythonArgs -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Creating the virtual environment failed with exit code $LASTEXITCODE" }
}

$VenvPython = ".\.venv\Scripts\python.exe"
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "Upgrading pip failed with exit code $LASTEXITCODE" }
& $VenvPython -m pip install -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) { throw "Installing dependencies failed with exit code $LASTEXITCODE" }
& $VenvPython -m compileall -q app scripts tests
if ($LASTEXITCODE -ne 0) { throw "Python compilation checks failed with exit code $LASTEXITCODE" }
& $VenvPython -m ruff check app scripts tests
if ($LASTEXITCODE -ne 0) { throw "Ruff checks failed with exit code $LASTEXITCODE" }
& $VenvPython -m bandit -q -r app scripts
if ($LASTEXITCODE -ne 0) { throw "Bandit checks failed with exit code $LASTEXITCODE" }
& $VenvPython -m pytest -q
if ($LASTEXITCODE -ne 0) { throw "Pytest failed with exit code $LASTEXITCODE" }
& $VenvPython scripts\evaluate_router.py
if ($LASTEXITCODE -ne 0) { throw "Router evaluation failed with exit code $LASTEXITCODE" }
& $VenvPython -m pip check
if ($LASTEXITCODE -ne 0) { throw "Dependency consistency checks failed with exit code $LASTEXITCODE" }
& $VenvPython scripts\doctor.py --allow-no-upstream
if ($LASTEXITCODE -ne 0) { throw "Installation diagnostics failed with exit code $LASTEXITCODE" }

Write-Host ""
Write-Host "Installation and checks completed." -ForegroundColor Green
Write-Host "1. Open .env and configure PRIMARY_API_KEY/SECONDARY_API_KEY, or configure a tested local provider."
Write-Host "2. Use AMG_HERMES_KEY in Hermes and AMG_CODEX_KEY in Codex."
Write-Host "3. Keep AMG_ADMIN_API_KEY and AMG_STORE_SECRET private."
Write-Host "4. Run scripts\start.ps1 or double-click start-gateway.bat."
Write-Host "5. Open http://127.0.0.1:8000/docs"
