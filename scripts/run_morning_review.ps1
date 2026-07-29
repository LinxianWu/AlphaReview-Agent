<# Run the scheduled 07:30 review and retain a credential-free operational log. #>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$runner = Join-Path $PSScriptRoot 'run_morning_review.py'
$runtimeDir = Join-Path $projectRoot 'data\runtime'
$runStamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$logPath = Join-Path $runtimeDir ("morning-review-{0}.log" -f $runStamp)
$latestLogPath = Join-Path $runtimeDir 'morning_review_latest.log'
$statePath = Join-Path $runtimeDir 'morning_review_latest.json'
$exitCode = 1

try {
    New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null

    if (-not (Test-Path -LiteralPath $python)) {
        throw 'Python virtual environment was not found. Create .venv before scheduling the review.'
    }
    if (-not (Test-Path -LiteralPath $runner)) {
        throw 'Morning Python runner was not found.'
    }

    Push-Location -LiteralPath $projectRoot
    try {
        # The Python runner emits only redacted operational JSON.  Capture both
        # streams so Task Scheduler failures remain diagnosable after login.
        & $python $runner *> $logPath
        $exitCode = if ($null -eq $LASTEXITCODE) { 1 } else { [int]$LASTEXITCODE }
    }
    finally {
        Pop-Location
    }
}
catch {
    $message = "morning_review_wrapper_failed: {0}" -f $_.Exception.Message
    Add-Content -LiteralPath $logPath -Value $message -Encoding UTF8
    $exitCode = 1
}

Copy-Item -LiteralPath $logPath -Destination $latestLogPath -Force
[PSCustomObject]@{
    completed_at = (Get-Date).ToString('o')
    exit_code = $exitCode
    log_path = $logPath
} | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding UTF8

Write-Host ("Morning review finished with exit code {0}. Log: {1}" -f $exitCode, $logPath)
exit $exitCode
