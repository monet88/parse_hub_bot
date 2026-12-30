$ErrorActionPreference = "SilentlyContinue"

$repoDir = Split-Path -Parent $PSScriptRoot
$healthUrl = "http://127.0.0.1:8788/health"
$dockerExe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
$logDir = Join-Path $env:LOCALAPPDATA "parse-hub-bot"
$logFile = Join-Path $logDir "watchdog.log"

$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\ParseHubBotWatchdog", [ref]$createdNew)
if (-not $createdNew) {
    exit 0
}

function Write-Log([string]$msg) {
    if (-not (Test-Path $logDir)) {
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    }
    if ((Test-Path $logFile) -and (Get-Item $logFile).Length -gt 131072) {
        $tail = Get-Content $logFile -Tail 100
        Set-Content -Path $logFile -Value $tail -Encoding UTF8
    }
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    Add-Content -Path $logFile -Value "[$ts] $msg" -Encoding UTF8
}

function Test-BotHealth {
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 3
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

try {
    if (Test-BotHealth) {
        exit 0
    }

    Write-Log "Health check failed; checking Docker daemon..."
    docker info 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        if (-not (Test-Path $dockerExe)) {
            Write-Log "ERROR: Docker Desktop executable not found at $dockerExe"
            exit 1
        }
        Write-Log "Docker daemon down; launching Docker Desktop..."
        Start-Process -FilePath "explorer.exe" -ArgumentList "`"$dockerExe`""
        $ready = $false
        for ($i = 0; $i -lt 45; $i++) {
            Start-Sleep -Seconds 2
            docker info 2>&1 | Out-Null
            if ($LASTEXITCODE -eq 0) {
                $ready = $true
                break
            }
        }
        if (-not $ready) {
            Write-Log "ERROR: Docker daemon did not become ready within 90s"
            exit 1
        }
        Write-Log "Docker daemon ready."
    }

    $state = (docker inspect --format "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}" parse_bot 2>$null)
    if ($state -eq "running|starting") {
        Write-Log "parse_bot is starting; waiting 20s..."
        Start-Sleep -Seconds 20
        if (Test-BotHealth) {
            Write-Log "parse_bot became healthy."
            exit 0
        }
        $state = (docker inspect --format "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}" parse_bot 2>$null)
    }

    if ($state -eq "running|unhealthy") {
        Write-Log "parse_bot is unhealthy; restarting container..."
        docker restart parse_bot 2>&1 | Out-Null
    } elseif ($state -notlike "running|healthy") {
        Write-Log "parse_bot state='$state'; running docker compose up -d..."
        Push-Location $repoDir
        try {
            docker compose up -d 2>&1 | Out-Null
        } finally {
            Pop-Location
        }
    }

    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Seconds 2
        if (Test-BotHealth) {
            Write-Log "RECOVERED: parse_bot healthy."
            exit 0
        }
    }
    Write-Log "WARNING: parse_bot still not healthy after recovery attempt."
} finally {
    if ($mutex) {
        $mutex.ReleaseMutex() | Out-Null
        $mutex.Dispose()
    }
}
