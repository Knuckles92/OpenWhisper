# OpenWhisper text filter: start a new paragraph after a pause.
#
# Settings > Automate > Hooks > text filter: Program, "Before AI cleanup",
# with "Send word timings" on. Program: powershell.exe (or pwsh.exe).
# Arguments, one per line:
#   -NoProfile
#   -File
#   C:\path\to\pause-paragraphs.ps1
# Optional, two more lines:  -MinPauseSeconds  then  0.7
#
# Works on Windows PowerShell 5.1 and PowerShell 7. It only ever changes the
# whitespace at a pause; the words themselves stay as heard.
param(
    [double]$MinPauseSeconds = 1.0,
    # Apps that get paragraphs, separated by commas; "*" means every app.
    # A line break pasted into a terminal can run a command.
    [string]$Apps = "notepad.exe,notepad++.exe,winword.exe,obsidian.exe,code.exe"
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

if ($request.mode -ne "dictation" -or ($allowed -notcontains "*" -and $allowed -notcontains $app) -or
    $parts.Count -lt 2 -or $null -eq $parts[0]) {
    Write-Reply @{}
    return
}

$text = [string]$request.text
$result = New-Object System.Text.StringBuilder
$copied = 0      # characters of $text already in $result
$position = 0    # where the search for the next word starts
$previousEnd = $null
foreach ($part in $parts) {
    $at = $text.IndexOf([string]$part.text, $position, [System.StringComparison]::Ordinal)
    if ($at -lt 0) {
        Write-Reply @{}   # the timings don't match the text: change nothing
        return
    }
    if ($null -ne $previousEnd -and ([double]$part.start_s - $previousEnd) -ge $MinPauseSeconds) {
        [void]$result.Append($text.Substring($copied, $at - $copied).TrimEnd()).Append("`n`n")
        $copied = $at
    }
    $position = $at + ([string]$part.text).Length
    $previousEnd = [double]$part.end_s
}

if ($copied -eq 0) {
    Write-Reply @{}
} else {
    [void]$result.Append($text.Substring($copied))
    Write-Reply @{ text = $result.ToString() }
}
