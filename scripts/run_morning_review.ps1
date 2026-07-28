<# Run the scheduled 07:30 review without printing local credentials. #>
[CmdletBinding()]
param()

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$runner = Join-Path $PSScriptRoot 'run_morning_review.py'

if (-not (Test-Path -LiteralPath $python)) {
    throw 'Python virtual environment was not found. Create .venv before scheduling the review.'
}

Set-Location -LiteralPath $projectRoot
& $python $runner
exit $LASTEXITCODE
