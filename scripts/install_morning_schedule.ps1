<# Install or remove the current user's weekday 07:30 Beijing-time review task. #>
[CmdletBinding()]
param(
    [switch]$Remove
)

$taskName = 'MarketReview-Morning-0730'
$projectRoot = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot 'run_morning_review.ps1'

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host 'Removed scheduled task: MarketReview-Morning-0730'
    exit 0
}

if (-not (Test-Path -LiteralPath $runner)) {
    throw 'Morning runner script was not found.'
}

$powerShell = Join-Path $PSHOME 'powershell.exe'
$action = New-ScheduledTaskAction -Execute $powerShell -Argument ("-NoProfile -ExecutionPolicy Bypass -File `"{0}`"" -f $runner)
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At 7:30AM
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 10) `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$principal = New-ScheduledTaskPrincipal -UserId ("{0}\{1}" -f $env:USERDOMAIN, $env:USERNAME) -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Write-Host 'Installed scheduled task: MarketReview-Morning-0730 (weekdays at 07:30, only while you are signed in).'
Write-Host 'The task may wake a sleeping PC and retries up to 3 times at 10-minute intervals after a failure.'
Write-Host 'On China market holidays the runner exits as skipped and does not recreate an old report.'
Write-Host 'Each run writes a redacted log to data\runtime\morning-review-YYYYMMDD-HHMMSS.log.'

try {
    & wevtutil.exe sl Microsoft-Windows-TaskScheduler/Operational /e:true
    if ($LASTEXITCODE -ne 0) {
        throw "wevtutil exited with code $LASTEXITCODE"
    }
    Write-Host 'Windows Task Scheduler operational history is enabled.'
}
catch {
    Write-Warning 'Could not enable Windows Task Scheduler history. Run this installer once from an elevated PowerShell to enable it; run logs are still retained locally.'
}

# A failed optional history toggle must not make an otherwise valid task
# installation appear to fail to callers of this script.
exit 0
