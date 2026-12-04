# Start the backend as a detached process (survives this shell / agent session).
# Why this exists: uvicorn writes INFO logs to stderr, so `pwsh ... 2>&1 | Tee-Object`
# makes PowerShell raise NativeCommandError and the job exits with code 1 even though
# the server is healthy. Redirecting through Start-Process avoids that entirely.
#
#   pwsh -File scripts\run_server.ps1            # start on 8010 (default)
#   pwsh -File scripts\run_server.ps1 -Port 8010 -Restart
param(
    [int]$Port = 8010,
    [string]$Py = 'C:\Users\28321\anaconda3\envs\langchain_latest\python.exe',
    [switch]$Restart
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
New-Item -ItemType Directory -Force -Path 'logs' | Out-Null

function Test-Port([int]$p) {
    $conn = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    return [bool]$conn
}

if ($Restart -and (Test-Port $Port)) {
    & (Join-Path $PSScriptRoot 'stop_server.ps1') -Port $Port
    Start-Sleep -Seconds 2
}

if (Test-Port $Port) {
    $owner = (Get-NetTCPConnection -LocalPort $Port -State Listen | Select-Object -First 1).OwningProcess
    Write-Output "already listening on $Port (pid $owner) - pass -Restart to replace it"
    exit 0
}

$stdout = Join-Path $root 'logs\server.out.log'
$stderr = Join-Path $root 'logs\server.err.log'
$proc = Start-Process -FilePath $Py `
    -ArgumentList @('-m', 'uvicorn', 'backend.app.main:app', '--host', '127.0.0.1', '--port', "$Port", '--log-level', 'warning') `
    -WorkingDirectory $root -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $stdout -RedirectStandardError $stderr

$proc.Id | Set-Content (Join-Path $root "logs\server.$Port.pid") -Encoding ASCII
Write-Output "started pid $($proc.Id), waiting for /api/health ..."

for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 750
    try {
        $h = Invoke-RestMethod "http://127.0.0.1:$Port/api/health" -TimeoutSec 3
        Write-Output "ready: status=$($h.status) db=$($h.database.ok) bus=$($h.event_bus.mode) agent=$($h.agent.ok)"
        Write-Output "open http://127.0.0.1:$Port/  (admin/admin123, cs01/cs123456)"
        exit 0
    } catch {
        if ($proc.HasExited) {
            Write-Output "process exited early (code $($proc.ExitCode)) - see logs\server.err.log"
            exit 1
        }
    }
}

Write-Output "still not healthy after 30s - see logs\server.err.log"
exit 1
