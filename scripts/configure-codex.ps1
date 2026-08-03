$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$EnvPath = Join-Path $Root ".env"
$CodexHome = Join-Path $env:USERPROFILE ".codex"
$ConfigPath = Join-Path $CodexHome "config.toml"

if (-not (Test-Path $EnvPath)) {
    throw ".env was not found. Run scripts\install.ps1 first."
}

$CodexKeyLine = Get-Content $EnvPath | Where-Object { $_ -match '^AMG_CODEX_KEY=(.+)$' } | Select-Object -First 1
if (-not $CodexKeyLine -or $CodexKeyLine -notmatch '^AMG_CODEX_KEY=(.+)$') {
    throw "AMG_CODEX_KEY is missing from .env."
}
$CodexKey = $Matches[1].Trim()
if (-not $CodexKey -or $CodexKey -match "[`r`n]") {
    throw "AMG_CODEX_KEY in .env is invalid."
}

New-Item -ItemType Directory -Force $CodexHome | Out-Null
[Environment]::SetEnvironmentVariable("AMG_CODEX_KEY", $CodexKey, "User")

$Original = if (Test-Path $ConfigPath) {
    [System.IO.File]::ReadAllText($ConfigPath)
} else {
    ""
}

$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$BackupPath = "$ConfigPath.backup-$Stamp"
if (Test-Path $ConfigPath) {
    Copy-Item -LiteralPath $ConfigPath -Destination $BackupPath
}

function Set-TopLevelTomlValue {
    param(
        [Parameter(Mandatory = $true)][string]$Text,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Value
    )

    $Lines = [System.Collections.Generic.List[string]]::new()
    foreach ($Line in ($Text -split "`r?`n")) { $Lines.Add($Line) }
    $FirstTable = $Lines.Count
    for ($Index = 0; $Index -lt $Lines.Count; $Index++) {
        if ($Lines[$Index] -match '^\s*\[') { $FirstTable = $Index; break }
    }
    for ($Index = 0; $Index -lt $FirstTable; $Index++) {
        if ($Lines[$Index] -match ("^\s*" + [regex]::Escape($Name) + "\s*=")) {
            $Lines[$Index] = "$Name = $Value"
            return ($Lines -join "`r`n")
        }
    }
    $Lines.Insert($FirstTable, "$Name = $Value")
    return ($Lines -join "`r`n")
}

function Set-TomlTable {
    param(
        [Parameter(Mandatory = $true)][string]$Text,
        [Parameter(Mandatory = $true)][string]$TableName,
        [Parameter(Mandatory = $true)][string[]]$Body
    )

    $Lines = [System.Collections.Generic.List[string]]::new()
    foreach ($Line in ($Text -split "`r?`n")) { $Lines.Add($Line) }
    $Header = "[$TableName]"
    $Start = -1
    for ($Index = 0; $Index -lt $Lines.Count; $Index++) {
        if ($Lines[$Index].Trim() -eq $Header) { $Start = $Index; break }
    }
    if ($Start -ge 0) {
        $End = $Lines.Count
        for ($Index = $Start + 1; $Index -lt $Lines.Count; $Index++) {
            if ($Lines[$Index] -match '^\s*\[') { $End = $Index; break }
        }
        $Lines.RemoveRange($Start, $End - $Start)
    } else {
        $Start = $Lines.Count
    }
    if ($Start -gt 0 -and $Lines[$Start - 1].Trim()) {
        $Lines.Insert($Start, "")
        $Start++
    }
    $Block = @($Header) + $Body
    for ($Offset = 0; $Offset -lt $Block.Count; $Offset++) {
        $Lines.Insert($Start + $Offset, $Block[$Offset])
    }
    return ($Lines -join "`r`n").TrimEnd() + "`r`n"
}

$Updated = Set-TopLevelTomlValue -Text $Original -Name "model" -Value '"auto"'
$Updated = Set-TopLevelTomlValue -Text $Updated -Name "model_provider" -Value '"auto_model_gateway"'
$Updated = Set-TomlTable -Text $Updated -TableName "model_providers.auto_model_gateway" -Body @(
    'name = "Auto Model Gateway"',
    'base_url = "http://127.0.0.1:8000/v1"',
    'env_key = "AMG_CODEX_KEY"',
    'wire_api = "responses"',
    'requires_openai_auth = false',
    'supports_websockets = false',
    'request_max_retries = 0',
    'stream_max_retries = 0',
    'stream_idle_timeout_ms = 600000'
)

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try {
    [System.IO.File]::WriteAllText($ConfigPath, $Updated, $Utf8NoBom)
    & codex --strict-config --version | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Codex rejected the updated configuration."
    }
} catch {
    if (Test-Path $BackupPath) {
        Copy-Item -LiteralPath $BackupPath -Destination $ConfigPath -Force
    } elseif (Test-Path $ConfigPath) {
        Remove-Item -LiteralPath $ConfigPath -Force
    }
    throw
}

Write-Host "Codex is configured to use model 'auto' through Auto Model Gateway." -ForegroundColor Green
Write-Host "Config: $ConfigPath"
if (Test-Path $BackupPath) { Write-Host "Backup: $BackupPath" }
Write-Host "Restart Codex completely so it inherits AMG_CODEX_KEY."
