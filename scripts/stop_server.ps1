# Stop the backend started by scripts\run_server.ps1 (pid file first, then port owner).
#   pwsh -File scripts\stop_server.ps1           # stop on 8010
param(
    [int]$Port = 8010
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root "logs\server.$Port.pid"

$targets = @()
if (Test-Path $pidFile) {
    $saved = (Get-Content $pidFile -Raw).Trim()
    if ($saved -match '^\d+$') { $targets += [int]$saved }
}

foreach ($conn in (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) {
    if ($targets -notcontains $conn.OwningProcess) { $targets += $conn.OwningProcess }
}

if (-not $targets) {
    Write-Output "nothing listening on $Port"
    if (Test-Path $pidFile) { Remove-Item $pidFile -Force }
    exit 0
}

foreach ($id in $targets) {
    $proc = Get-Process -Id $id -ErrorAction SilentlyContinue
    if ($proc) {
        Stop-Process -Id $id -Force
        Write-Output "stopped pid $id ($($proc.ProcessName))"
    }
}

if (Test-Path $pidFile) { Remove-Item $pidFile -Force }
Start-Sleep -Seconds 1
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    Write-Output "warning: port $Port still held"
    exit 1
}
Write-Output "port $Port released"
