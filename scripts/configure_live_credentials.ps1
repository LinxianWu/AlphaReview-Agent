<#
.SYNOPSIS
Safely write or update local live credentials in the project .env file.

.DESCRIPTION
Credentials are collected through hidden PowerShell prompts and are never
printed. Existing non-credential settings in .env are preserved. The file is
local-only and must not be committed, copied to chat, or attached to reports.
#>

[CmdletBinding()]
param(
    [switch]$IFindOnly,
    [switch]$EnableThinking,
    [switch]$DisableThinking
)

$ErrorActionPreference = 'Stop'

if ($EnableThinking -and $DisableThinking) {
    throw 'Use only one of -EnableThinking or -DisableThinking.'
}
if ($IFindOnly -and ($EnableThinking -or $DisableThinking)) {
    throw 'Thinking options cannot be combined with -IFindOnly.'
}

$projectRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $projectRoot '.env'

function ConvertFrom-SecureText {
    param([Parameter(Mandatory)][securestring]$Value)

    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function ConvertTo-DotEnvValue {
    param([Parameter(Mandatory)][string]$Value)

    if ($Value.Contains("`r") -or $Value.Contains("`n")) {
        throw 'Credential values cannot contain line breaks.'
    }
    # Quoting keeps #, spaces and shell-special characters from being treated
    # as dotenv comments or syntax. python-dotenv reads this form correctly.
    $escaped = $Value.Replace('\', '\\').Replace('"', '\"')
    return '"' + $escaped + '"'
}

function Set-DotEnvValue {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Value
    )

    if ($null -eq $script:dotEnvLines) {
        throw 'Internal error: dotenv lines have not been initialised.'
    }

    $pattern = '^\s*' + [regex]::Escape($Name) + '\s*='
    for ($index = 0; $index -lt $script:dotEnvLines.Count; $index++) {
        if ($script:dotEnvLines[$index] -match $pattern) {
            $script:dotEnvLines[$index] = "$Name=$Value"
            return
        }
    }
    [void]$script:dotEnvLines.Add("$Name=$Value")
}

$ifindUsername = Read-Host 'iFind username'
$ifindPassword = Read-Host 'iFind password' -AsSecureString
$deepseekApiKey = if ($IFindOnly) { $null } else { Read-Host 'DeepSeek API key' -AsSecureString }
$healthcheckCode = Read-Host 'iFind health-check code (Enter uses 000001.SH)'

if ([string]::IsNullOrWhiteSpace($ifindUsername)) {
    throw 'iFind username cannot be empty.'
}
if ([string]::IsNullOrWhiteSpace($healthcheckCode)) {
    $healthcheckCode = '000001.SH'
}

$plainIfindPassword = $null
$plainDeepseekApiKey = $null
try {
    $plainIfindPassword = ConvertFrom-SecureText $ifindPassword
    if (-not $IFindOnly) {
        $plainDeepseekApiKey = ConvertFrom-SecureText $deepseekApiKey
    }
    if ([string]::IsNullOrWhiteSpace($plainIfindPassword)) {
        throw 'Password cannot be empty.'
    }
    if (-not $IFindOnly -and [string]::IsNullOrWhiteSpace($plainDeepseekApiKey)) {
        throw 'API key cannot be empty.'
    }

    $script:dotEnvLines = [System.Collections.Generic.List[string]]::new()
    if (Test-Path -LiteralPath $envPath) {
        foreach ($line in Get-Content -LiteralPath $envPath -Encoding UTF8) {
            [void]$script:dotEnvLines.Add([string]$line)
        }
    }
    else {
        [void]$script:dotEnvLines.Add('# Local credentials. Keep this untracked and never share it.')
    }

    Set-DotEnvValue -Name 'MOCK_MODE' -Value 'false'
    Set-DotEnvValue -Name 'IFIND_USERNAME' -Value (ConvertTo-DotEnvValue $ifindUsername)
    Set-DotEnvValue -Name 'IFIND_PASSWORD' -Value (ConvertTo-DotEnvValue $plainIfindPassword)
    Set-DotEnvValue -Name 'IFIND_HEALTHCHECK_CODE' -Value $healthcheckCode.Trim()
    if (-not $IFindOnly) {
        Set-DotEnvValue -Name 'DEEPSEEK_API_KEY' -Value (ConvertTo-DotEnvValue $plainDeepseekApiKey)
    }
    if ($EnableThinking) {
        Set-DotEnvValue -Name 'DEEPSEEK_REPORT_THINKING' -Value 'true'
    }
    elseif ($DisableThinking) {
        Set-DotEnvValue -Name 'DEEPSEEK_REPORT_THINKING' -Value 'false'
    }

    [IO.File]::WriteAllLines($envPath, $script:dotEnvLines, [Text.UTF8Encoding]::new($false))
}
finally {
    $plainIfindPassword = $null
    $plainDeepseekApiKey = $null
}

if ($IFindOnly) {
    Write-Host 'Local .env iFind credentials updated. Existing DeepSeek settings were preserved.'
}
else {
    Write-Host 'Local .env updated. Credentials were not echoed. MOCK_MODE=false is set.'
}
if ($EnableThinking) {
    Write-Host 'DeepSeek thinking is enabled for the report request.'
}
elseif ($DisableThinking) {
    Write-Host 'DeepSeek thinking is disabled for the report request.'
}
