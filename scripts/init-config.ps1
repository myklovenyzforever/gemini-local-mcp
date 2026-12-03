[CmdletBinding()]
param(
    [string]$PublicUrl = 'https://mcp.example.com',
    [switch]$AllDrives
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'settings.ps1')

$configPath = Join-Path $project 'config.json'
$scopePath = Join-Path $project 'file-scope.json'
$config = Get-ProjectConfig $project

if ($PSBoundParameters.ContainsKey('PublicUrl') -or -not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
    $PublicUrl = $PublicUrl.Trim()
    if (-not (Test-PublicOrigin $PublicUrl)) {
        throw 'Enter an HTTPS origin hostname without a path or port.'
    }
    $config.public_url = $PublicUrl
    $json = $config | ConvertTo-Json -Depth 10
    [IO.File]::WriteAllText($configPath, $json + [Environment]::NewLine)
    Write-Output 'Saved config.json.'
}

if ($AllDrives -or -not (Test-Path -LiteralPath $scopePath -PathType Leaf)) {
    $scopeTemplate = if ($AllDrives) { 'file-scope.all-drives.example.json' } else { 'file-scope.example.json' }
    Copy-Item -LiteralPath (Join-Path $project $scopeTemplate) -Destination $scopePath
    Write-Output "Created file-scope.json from $scopeTemplate."
}

$private = Join-Path $project '.private'
New-Item -ItemType Directory -Path $private -Force | Out-Null

if (-not $config.public_url -or $config.public_url -eq $examplePublicUrl) {
    Write-Output "Set your public HTTPS origin by running $initConfigCommand."
}
Write-Output 'Create .venv and install the dependencies from requirements.txt.'
Write-Output 'Place Keycloak under bin\keycloak* and provide Java in bin\jdk*, JAVA_HOME, or PATH.'
Write-Output 'Set up the gemini realm with the public /auth/callback URL and save the client credentials in .private\identity-client.json.'
Write-Output 'For the tunnel service, place cloudflared.exe in bin\ and save the token in .private\tunnel.token.'
Write-Output 'Run .\manage.ps1 -Action start when the services are configured.'
