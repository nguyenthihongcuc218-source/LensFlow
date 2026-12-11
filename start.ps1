$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location (Join-Path $root "backend")

$ffmpegBin = Join-Path $root "tools\ffmpeg\bin"
if (Test-Path $ffmpegBin) {
    $env:Path = "$ffmpegBin;$env:Path"
}

function Resolve-ProjectPython {
    param([string]$ProjectRoot)
    $localPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path $localPython) {
        try {
            $version = & $localPython --version 2>&1
            if ($LASTEXITCODE -eq 0 -and $version) {
                return $localPython
            }
        } catch { }
        Write-Host "[hint] local .venv broken, using system Python." -ForegroundColor Yellow
    }
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) {
        Write-Host "[failed] Python not found." -ForegroundColor Red
        Read-Host "Press Enter to close"
        exit 1
    }
    return $python.Source
}

function Stop-PortListeners {
    param([int]$Port)
    $listeners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    $procIds = $listeners | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($procId in $procIds) {
        if (-not $procId) { continue }
        try {
            Stop-Process -Id $procId -Force -ErrorAction Stop
            Write-Host "[hint] stopped old server PID $procId on port $Port" -ForegroundColor Yellow
        } catch {
            return $false
        }
    }
    Start-Sleep 1
    return -not (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Test-ServerFeatures {
    param([int]$Port)
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 2
        return [bool]$health.features.action_index
    } catch {
        return $false
    }
}

function Resolve-ServerPort {
    param([int[]]$Candidates = @(8768, 8770, 8771, 8772))
    foreach ($port in $Candidates) {
        if (Test-ServerFeatures -Port $port) {
            return $port
        }
    }
    foreach ($port in $Candidates) {
        Stop-PortListeners -Port $port | Out-Null
        if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
            return $port
        }
    }
    throw "No free port found in $($Candidates -join ', '). Close old python.exe windows and retry."
}

$py = Resolve-ProjectPython -ProjectRoot $root
$port = Resolve-ServerPort
$appUrl = "http://127.0.0.1:$port/app"
$alreadyRunning = Test-ServerFeatures -Port $port

Write-Host "================================================" -ForegroundColor Cyan
Write-Host "  AI Video Auto Editor" -ForegroundColor Cyan
Write-Host "  URL: $appUrl" -ForegroundColor Cyan
if ($alreadyRunning) {
    Write-Host "  New server already running on port $port. Opening browser only." -ForegroundColor Green
} elseif ($port -ne 8768) {
    Write-Host "  Port $port is used because 8768 is still occupied by an old server." -ForegroundColor Yellow
    Write-Host "  Close the old start.ps1 window to return to port 8768." -ForegroundColor Yellow
}
Write-Host "================================================`n" -ForegroundColor Cyan

$portFile = Join-Path $root "work\server.port"
New-Item -ItemType Directory -Force -Path (Split-Path $portFile) | Out-Null
Set-Content -Path $portFile -Value $port -Encoding ascii

Start-Process $appUrl

if ($alreadyRunning) {
    Write-Host "[server already running] Leave this window open only if you started the server here."
    Read-Host "Press Enter to close"
    exit 0
}

try {
    & $py -m uvicorn app.main:app --host 127.0.0.1 --port $port
} catch {
    Write-Host "`n[start failed] $_" -ForegroundColor Red
}

Write-Host "`n[server stopped]"
Read-Host "Press Enter to close"