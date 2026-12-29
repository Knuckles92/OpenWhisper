# OpenWhisper text filter: start a new paragraph after a pause.
#
# Settings > Automate > Hooks > text filter: Program, "Before AI cleanup",
# with "Send word timings" on. Program: powershell.exe (or pwsh.exe).
# Arguments, one per line:
#   -NoProfile
#   -File
#   C:\path\to\pause-paragraphs.ps1
# Optional, two more lines:  -MinPauseMs  then  500  (milliseconds)
# Optional, one more line:   -Log  writes the measured pauses, never the
# words, to %TEMP%\openwhisper-pauses.log so you can pick a threshold.
#
# Works on Windows PowerShell 5.1 and PowerShell 7. It only ever changes the
# whitespace at a pause; the words themselves stay as heard.
param(
    # Whole milliseconds, so no decimal separator. The range also catches
    # seconds typed by mistake ("0,7" would read as 7).
    [ValidateRange(100, 60000)]
    [int]$MinPauseMs = 700,
    # Apps that get paragraphs, separated by commas; "*" means every app.
    # A line break pasted into a terminal can run a command.
    [string]$Apps = "notepad.exe,notepad++.exe,winword.exe,obsidian.exe,signal.exe",
    [switch]$Log
)
$ErrorActionPreference = "Stop"

# Windows PowerShell reads pipes in the OEM code page, so use UTF-8 by hand.
$utf8 = New-Object System.Text.UTF8Encoding($false)
$reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
$request = $reader.ReadToEnd() | ConvertFrom-Json

function Write-Reply($reply) {
    $bytes = $utf8.GetBytes((ConvertTo-Json $reply -Compress))
    $stdout = [Console]::OpenStandardOutput()
    $stdout.Write($bytes, 0, $bytes.Length)
    $stdout.Flush()
}

$allowed = $Apps.Split(",") | ForEach-Object { $_.Trim().ToLowerInvariant() }
$app = if ($request.app) { ([string]$request.app.id).ToLowerInvariant() } else { "" }
# Words find pauses inside a segment too; segments are the coarser fallback.
$parts = if ($request.words) { @($request.words) } else { @($request.segments) }

$timed = if ($request.words) { "words" } else { "segments" }

function Write-Log($outcome) {
    if (-not $Log) { return }
    $line = "{0} | app {1} | {2} {3} | threshold {4} ms | {5}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"),
        $app, $parts.Count, $timed, $MinPauseMs, $outcome
    try {
        Add-Content -LiteralPath (Join-Path ([System.IO.Path]::GetTempPath()) "openwhisper-pauses.log") -Value $line
    } catch { }   # a log problem must not lose the paragraphs
}

if ($request.mode -ne "dictation" -or ($allowed -notcontains "*" -and $allowed -notcontains $app) -or
    $parts.Count -lt 2 -or $null -eq $parts[0]) {
    Write-Log "skipped: mode, app not in -Apps, or no timings"
    Write-Reply @{}
    return
}

$text = [string]$request.text
$result = New-Object System.Text.StringBuilder
$copied = 0      # characters of $text already in $result
$position = 0    # where the search for the next word starts
$previousEnd = $null
$pauses = @()    # every gap of 300 ms or more, for the log
$breaks = 0
foreach ($part in $parts) {
    $at = $text.IndexOf([string]$part.text, $position, [System.StringComparison]::Ordinal)
    if ($at -lt 0) {
        Write-Log "skipped: timings don't match the text"
        Write-Reply @{}   # the timings don't match the text: change nothing
        return
    }
    # The request's times are in seconds.
    $gap = if ($null -ne $previousEnd) { [int][Math]::Round(([double]$part.start_s - $previousEnd) * 1000) } else { 0 }
    if ($gap -ge 300) { $pauses += $gap }
    if ($null -ne $previousEnd -and $gap -ge $MinPauseMs) {
        $breaks++
        [void]$result.Append($text.Substring($copied, $at - $copied).TrimEnd()).Append("`n`n")
        $copied = $at
    }
    $position = $at + ([string]$part.text).Length
    $previousEnd = [double]$part.end_s
}

Write-Log ("breaks {0} | pauses (ms): {1}" -f $breaks, ($pauses -join " "))
if ($copied -eq 0) {
    Write-Reply @{}
} else {
    [void]$result.Append($text.Substring($copied))
    Write-Reply @{ text = $result.ToString() }
}
