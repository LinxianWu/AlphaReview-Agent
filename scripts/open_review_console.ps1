<# Start the local web console and open it in the default browser. #>
[CmdletBinding()]
param(
    [int]$Port = 8000,
    [switch]$Restart
)

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python virtual environment was not found. Create .venv before opening the console.'
}

$listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
if ($listener -and $Restart) {
    $ownerPid = [int]$listener[0].OwningProcess
    $owner = Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $ownerPid) -ErrorAction SilentlyContinue
    $expected = [regex]::Escape($projectRoot)
    if (-not $owner -or $owner.CommandLine -notmatch $expected -or $owner.CommandLine -notmatch 'market_review\.app\.main:app') {
        throw "Port $Port is occupied by a process that is not this review console. It was not stopped."
    }
    Stop-Process -Id $ownerPid -Force
    Start-Sleep -Seconds 1
    $listener = $null
}
if (-not $listener) {
    Start-Process -FilePath $python -ArgumentList @('-m', 'uvicorn', 'market_review.app.main:app', '--host', '127.0.0.1', '--port', $Port) -WorkingDirectory $projectRoot -WindowStyle Minimized
    Start-Sleep -Seconds 2
}

Start-Process ("http://127.0.0.1:{0}" -f $Port)
