Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvExe = Join-Path $ProjectRoot ".venv\Scripts\job-searcher.exe"
$LogDir = Join-Path $ProjectRoot "logs"
$SchedulerLog = Join-Path $LogDir "scheduler.log"

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

if (-not (Test-Path $VenvExe)) {
    $Msg = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') | ERROR | Brak pliku: $VenvExe"
    Add-Content -Path $SchedulerLog -Value $Msg -Encoding UTF8
    exit 127
}

Push-Location $ProjectRoot
$StartStamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Add-Content -Path $SchedulerLog -Value "$StartStamp | START | args=$($args -join ' ')" -Encoding UTF8

$ExitCode = 1
try {
    & $VenvExe @args
    $ExitCode = $LASTEXITCODE
} catch {
    Add-Content -Path $SchedulerLog -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') | EXCEPTION | $_" -Encoding UTF8
    $ExitCode = 1
} finally {
    Pop-Location
    $EndStamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $SchedulerLog -Value "$EndStamp | END | exit_code=$ExitCode" -Encoding UTF8
}

exit $ExitCode