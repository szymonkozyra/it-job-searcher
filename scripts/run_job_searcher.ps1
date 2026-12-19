Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvExe = Join-Path $ProjectRoot ".venv\Scripts\job-searcher.exe"
$LogDir = Join-Path $ProjectRoot "logs"
$SchedulerLog = Join-Path $LogDir "scheduler.log"
$MaxSchedulerLogBytes = 2MB
$MaxCaptureBytes = 65536
$MaxCaptureLines = 150
$MaxCaptureChars = 16384
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

function Invoke-LogRotation {
    param([string]$Path, [long]$MaxBytes)
    if ((Test-Path -LiteralPath $Path -PathType Leaf) -and ((Get-Item -LiteralPath $Path).Length -ge $MaxBytes)) {
        Move-Item -LiteralPath $Path -Destination "$Path.1" -Force
    }
}

function Write-SchedulerLog {
    param([string]$Message)
    Invoke-LogRotation -Path $SchedulerLog -MaxBytes $MaxSchedulerLogBytes
    [System.IO.File]::AppendAllText($SchedulerLog, $Message + [Environment]::NewLine, $Utf8NoBom)
}

function Format-WinArg {
    param([string]$Value)
    if ($Value.Length -eq 0) {
        return '""'
    }
    if ($Value -notmatch '[\s"]') {
        return $Value
    }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

function Read-LogFileTail {
    param([string]$Path, [int]$MaxBytes = $MaxCaptureBytes)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return ""
    }
    $info = Get-Item -LiteralPath $Path
    if ($info.Length -eq 0) {
        return ""
    }
    if ($info.Length -le $MaxBytes) {
        return [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    }
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $null = $stream.Seek(-$MaxBytes, [System.IO.SeekOrigin]::End)
        $buffer = [byte[]]::new($MaxBytes)
        $read = $stream.Read($buffer, 0, $MaxBytes)
        return "[...obcieto poczatek wyjscia > $MaxBytes bajtow...]" + [Environment]::NewLine +
            [System.Text.Encoding]::UTF8.GetString($buffer, 0, $read)
    } finally {
        $stream.Dispose()
    }
}

function Protect-LogText {
    param([string]$Text)
    if ([string]::IsNullOrEmpty($Text)) {
        return ""
    }
    $keyPattern = '\b(?:[a-z0-9_-]{0,32}(?:api[_-]?key|token|password|secret)|key)'
    $lines = $Text -split "\r?\n"
    $inSensitiveField = $false
    $result = [System.Collections.Generic.List[string]]::new($lines.Count)

    foreach ($line in $lines) {
        $redacted = $line

        # Pydantic v2 ValidationError wypisuje nazwe pola w jednej linii, a input_value w kolejnej.
        if ($redacted -match '^\s*(?:[a-z0-9_.-]*(?:api[_-]?key|password|token|secret))\s*$') {
            $inSensitiveField = $true
        } elseif ([string]::IsNullOrWhiteSpace($redacted) -or $redacted -match '^\S') {
            $inSensitiveField = $false
        }

        if ($inSensitiveField -and $redacted -match 'input_value=') {
            $redacted = [regex]::Replace(
                $redacted,
                "(?i)(input_value=)(?:'(?:\\.|[^'\\])*'|""(?:\\.|[^""\\])*""|[^\s,\]]+)",
                '${1}***REDACTED***'
            )
        }

        $redacted = [regex]::Replace($redacted, 'AIza[0-9A-Za-z_\-]{20,}', '***REDACTED_API_KEY***')
        $redacted = [regex]::Replace(
            $redacted,
            "(?i)(""$keyPattern""[ \t]*:[ \t]*"")((?:\\.|[^""\\])+)("")",
            '${1}***REDACTED***${3}'
        )
        $redacted = [regex]::Replace(
            $redacted,
            "(?i)('$keyPattern'[ \t]*:[ \t]*')((?:\\.|[^'\\])+)(')",
            '${1}***REDACTED***${3}'
        )
        $redacted = [regex]::Replace(
            $redacted,
            "(?i)(\\""$keyPattern\\""[ \t]*:[ \t]*\\"")([^""]+?)(\\"")",
            '${1}***REDACTED***${3}'
        )
        $redacted = [regex]::Replace(
            $redacted,
            '(?i)((?:\\?[''"])?\bauthorization(?:\\?[''"])?[ \t]*[:=][ \t]*(?:\\?[''"])?(?:bearer|basic)[ \t]+)([^\s''",;}\\]+)',
            '${1}***REDACTED***'
        )
        $redacted = [regex]::Replace(
            $redacted,
            "(?i)($keyPattern[ \t]*[=:][ \t]*"")((?:\\.|[^""\\])+)("")",
            '${1}***REDACTED***${3}'
        )
        $redacted = [regex]::Replace(
            $redacted,
            "(?i)($keyPattern[ \t]*[=:][ \t]*')((?:\\.|[^'\\])+)(')",
            '${1}***REDACTED***${3}'
        )
        $redacted = [regex]::Replace(
            $redacted,
            "(?i)($keyPattern[ \t]*[=:][ \t]*)(?!['""\\])([^\s&'"",;#}\]]+)",
            '${1}***REDACTED***'
        )
        $result.Add($redacted)
    }

    return ($result -join [Environment]::NewLine)
}

function Limit-LogText {
    param([string]$Text)
    $trimmed = $Text.TrimEnd("`r", "`n")
    if ([string]::IsNullOrEmpty($trimmed)) {
        return ""
    }
    $lines = @($trimmed -split "\r?\n")
    if ($lines.Count -gt $MaxCaptureLines) {
        $lines = @("[...obcieto wczesniejsze linie...]") + $lines[($lines.Count - $MaxCaptureLines)..($lines.Count - 1)]
    }
    $joined = $lines -join [Environment]::NewLine
    if ($joined.Length -gt $MaxCaptureChars) {
        $joined = "[...obcieto poczatek...]" + [Environment]::NewLine +
            $joined.Substring($joined.Length - $MaxCaptureChars)
    }
    return $joined
}

if (-not (Test-Path -LiteralPath $VenvExe -PathType Leaf)) {
    Write-SchedulerLog "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') | ERROR | Brak pliku: $VenvExe"
    exit 127
}

$RunId = [guid]::NewGuid().ToString("N")
$StdoutTemp = Join-Path $LogDir ".tmp_stdout_$RunId.log"
$StderrTemp = Join-Path $LogDir ".tmp_stderr_$RunId.log"

$SafeArgs = Protect-LogText -Text ($args -join " ")
Write-SchedulerLog "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') | START | args=$SafeArgs"

$ExitCode = 1
Push-Location $ProjectRoot
try {
    $startParams = @{
        FilePath               = $VenvExe
        WorkingDirectory       = $ProjectRoot
        NoNewWindow            = $true
        RedirectStandardOutput = $StdoutTemp
        RedirectStandardError  = $StderrTemp
        PassThru               = $true
    }
    if ($args.Count -gt 0) {
        $formattedArgs = @($args | ForEach-Object { Format-WinArg -Value ([string]$_) })
        $startParams["ArgumentList"] = ($formattedArgs -join " ")
    }

    $proc = Start-Process @startParams
    # Zapisanie Handle gwarantuje poprawne wypelnienie ExitCode w Windows PowerShell 5.1.
    $null = $proc.Handle
    $proc.WaitForExit()
    $ExitCode = if ($null -eq $proc.ExitCode) { 1 } else { [int]$proc.ExitCode }

    $stdoutRaw = Read-LogFileTail -Path $StdoutTemp
    $stderrRaw = Read-LogFileTail -Path $StderrTemp

    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    if ($stderrRaw.Length -gt 0) {
        $safeStderr = Limit-LogText -Text (Protect-LogText -Text $stderrRaw)
        if ($safeStderr.Length -gt 0) {
            Write-SchedulerLog "$stamp | STDERR |$([Environment]::NewLine)$safeStderr"
        }
    }
    if ($ExitCode -ne 0 -and $stdoutRaw.Length -gt 0) {
        $safeStdout = Limit-LogText -Text (Protect-LogText -Text $stdoutRaw)
        if ($safeStdout.Length -gt 0) {
            Write-SchedulerLog "$stamp | STDOUT |$([Environment]::NewLine)$safeStdout"
        }
    }

    # Zachowujemy podglad na konsoli przy recznym uruchamianiu skryptu.
    try {
        if ($stdoutRaw.Length -gt 0) { [Console]::Out.Write($stdoutRaw) }
        if ($stderrRaw.Length -gt 0) { [Console]::Error.Write($stderrRaw) }
    } catch {
        # Brak aktywnej konsoli (np. uruchomienie w tle z Harmonogramu Zadan).
    }
} catch {
    $safeException = Protect-LogText -Text ([string]$_)
    Write-SchedulerLog "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') | EXCEPTION | $safeException"
    $ExitCode = 1
} finally {
    Pop-Location
    Remove-Item -LiteralPath $StdoutTemp, $StderrTemp -Force -ErrorAction SilentlyContinue
    Write-SchedulerLog "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') | END | exit_code=$ExitCode"
}

exit $ExitCode