param(
    [string]$TaskName = "IT-Job-Searcher-Daily",
    [string]$RunAt = "09:15",
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Usunieto zadanie '$TaskName' (jesli istnialo)."
    exit 0
}

if ($RunAt -notmatch '^\d{2}:\d{2}$') {
    throw "Parametr -RunAt musi miec format HH:mm, np. 08:00."
}
$ParsedTime = [DateTime]::ParseExact($RunAt, "HH:mm", [System.Globalization.CultureInfo]::InvariantCulture)

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$WrapperScript = Join-Path $PSScriptRoot "run_job_searcher.ps1"
if (-not (Test-Path $WrapperScript)) {
    throw "Nie znaleziono skryptu wrappera: $WrapperScript"
}

$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$WrapperScript`"" `
    -WorkingDirectory $ProjectRoot

$Trigger = New-ScheduledTaskTrigger -Daily -At $ParsedTime.ToString("HH:mm")

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

$UserId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
$Principal = New-ScheduledTaskPrincipal `
    -UserId $UserId `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Codzienny scraping, ewaluacja Gemini API i raport SMTP ofert IT." `
    -Force | Out-Null

Write-Host "Zarejestrowano zadanie '$TaskName' (codziennie o $($ParsedTime.ToString('HH:mm')))."
Write-Host "Podglad: Get-ScheduledTask -TaskName '$TaskName' | Get-ScheduledTaskInfo"
Write-Host "Reczny test: Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Usuniecie: .\scripts\setup_task.ps1 -TaskName '$TaskName' -Uninstall"