[CmdletBinding()]
param(
    [string]$PublicUrl,
    [switch]$AllDrives,
    [switch]$BootstrapIdentity,
    [string]$OwnerUsername = 'owner',
    [switch]$ResetScope,
    [switch]$RotateIdentity,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'settings.ps1')

function New-RandomBase64Url([int]$ByteCount) {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] $ByteCount
        $rng.GetBytes($bytes)
        return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
    } finally {
        $rng.Dispose()
    }
}

function New-RandomUuid {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] 16
        $rng.GetBytes($bytes)
        $bytes[6] = [byte]((([int]$bytes[6] -band 0x0f) -bor 0x40))
        $bytes[8] = [byte]((([int]$bytes[8] -band 0x3f) -bor 0x80))
        return [Guid]::new([byte[]]$bytes).ToString('D')
    } finally {
        $rng.Dispose()
    }
}

$configPath = Join-Path $project 'config.json'
$scopePath = Join-Path $project 'file-scope.json'
$private = Join-Path $project '.private'
$identityPath = Join-Path $private 'identity-client.json'
$ownerLoginPath = Join-Path $private 'owner-login.txt'
$realmPath = Join-Path $private 'gemini-realm.json'
$templatePath = Join-Path $PSScriptRoot 'keycloak-realm-gemini.template.json'
$configExists = Test-Path -LiteralPath $configPath -PathType Leaf
$identityExists = Test-Path -LiteralPath $identityPath -PathType Leaf
$publicUrlSupplied = $PSBoundParameters.ContainsKey('PublicUrl')
$targeted = $ResetScope -or $RotateIdentity
$writeConfig = $publicUrlSupplied -and -not $targeted
$writeScope = $ResetScope -or (-not $targeted -and ($Force -or $AllDrives -or -not (Test-Path -LiteralPath $scopePath)))
$shouldBootstrapIdentity = $RotateIdentity -or (-not $targeted -and ($BootstrapIdentity -or $publicUrlSupplied))

function Reset-FileScope {
    if (Test-Path -LiteralPath $scopePath -PathType Leaf) {
        Copy-Item -LiteralPath $scopePath -Destination ($scopePath + '.bak') -Force
        Write-Output 'Backed up file-scope.json to file-scope.json.bak.'
    }
    $scopeTemplate = if ($AllDrives) { 'file-scope.all-drives.example.json' } else { 'file-scope.example.json' }
    Copy-Item -LiteralPath (Join-Path $project $scopeTemplate) -Destination $scopePath -Force
    Write-Output "Created file-scope.json from $scopeTemplate."
}

if ($Force) {
    $targets = @(
        if ($writeConfig) { 'config.json (public_url)' }
        if ($writeScope) { 'file-scope.json and file-scope.json.bak' }
        if ($shouldBootstrapIdentity) {
            '.private\identity-client.json, owner-login.txt, gemini-realm.json and bundled Keycloak data\import\gemini-realm.json (if installed)'
        }
    )
    Write-Output ("-Force overwrite scope: " + ($targets -join '; '))
}

if ($ResetScope -and -not $RotateIdentity) {
    Reset-FileScope
    return
}
$config = Get-ProjectConfig $project

if (-not $publicUrlSupplied) {
    if (-not $configExists) {
        Write-Warning 'config.json has not been initialized; no placeholder URL was written.'
        Write-Output "Run: $initConfigCommand -BootstrapIdentity"
        return
    }
    $PublicUrl = ([string]$config.public_url).Trim()
    if (-not (Test-PublicOrigin $PublicUrl)) {
        Write-Warning 'The existing public_url is not a valid HTTPS origin.'
        Write-Output "Run: $initConfigCommand -BootstrapIdentity"
        return
    }
    Write-Output 'Using the existing public_url from config.json.'
} else {
    $PublicUrl = $PublicUrl.Trim()
    while ($PublicUrl.EndsWith('/')) { $PublicUrl = $PublicUrl.Substring(0, $PublicUrl.Length - 1) }
    if (-not (Test-PublicOrigin $PublicUrl)) {
        throw 'Enter an HTTPS origin hostname without a path or port.'
    }
    if ($RotateIdentity -and $configExists -and $PublicUrl -ne $config.public_url) {
        throw 'Use the configured public URL for -RotateIdentity. To change the origin, run init-config.ps1 -PublicUrl first.'
    }
}

$OwnerUsername = $OwnerUsername.Trim()
if (-not $OwnerUsername -or $OwnerUsername.Length -gt 128 -or $OwnerUsername -match '[\r\n]') {
    throw 'OwnerUsername must be a non-empty single-line value of at most 128 characters.'
}

if ($writeConfig) {
    $config.public_url = $PublicUrl
    Write-Utf8NoBom $configPath (($config | ConvertTo-Json -Depth 20) + [Environment]::NewLine)
    Write-Output 'Saved config.json.'
}
if ($writeScope) { Reset-FileScope }

if (-not $shouldBootstrapIdentity) {
    Write-Output 'Identity files were left unchanged. Use -BootstrapIdentity to create or update them.'
    Write-Output 'For the tunnel service, place cloudflared.exe in bin\ and save the token in .private\tunnel.token.'
    Write-Output 'Run .\manage.ps1 -Action start when the services are configured.'
    return
}

$resetCredentials = $RotateIdentity -or $Force -or -not $identityExists
$existingClient = $null
if (-not $resetCredentials) {
    $existingClient = Get-Content -Raw -Encoding UTF8 -LiteralPath $identityPath | ConvertFrom-Json
    if ($existingClient -isnot [pscustomobject]) { throw 'identity-client.json must contain a JSON object.' }
}

$existingPassword = $null
if (Test-Path -LiteralPath $realmPath -PathType Leaf) {
    try {
        $existingRealm = Get-Content -Raw -Encoding UTF8 -LiteralPath $realmPath | ConvertFrom-Json
        $existingUser = @($existingRealm.users)[0]
        $existingCredential = @($existingUser.credentials)[0]
        $existingPassword = [string]$existingCredential.value
        if ($RotateIdentity -and -not $PSBoundParameters.ContainsKey('OwnerUsername') -and $existingUser.username) {
            $OwnerUsername = [string]$existingUser.username
        }
    } catch {
        if (-not $resetCredentials) { throw 'The existing realm file is invalid. Use -RotateIdentity to regenerate identity credentials.' }
    }
} elseif (Test-Path -LiteralPath $ownerLoginPath -PathType Leaf) {
    $loginText = Get-Content -Raw -Encoding UTF8 -LiteralPath $ownerLoginPath
    $passwordMatch = [regex]::Match($loginText, '(?m)^Password:\s*(.*?)\s*$')
    if ($passwordMatch.Success) { $existingPassword = $passwordMatch.Groups[1].Value }
}

$clientSecret = if ($resetCredentials) { New-RandomBase64Url 32 } else { [string]$existingClient.client_secret }
$ownerSubject = if ($resetCredentials) { New-RandomUuid } else { [string]$existingClient.owner_subject }
$ownerPassword = if ($resetCredentials) { New-RandomBase64Url 18 } else { $existingPassword }
if (-not $clientSecret -or -not $ownerSubject -or -not $ownerPassword) {
    throw 'The existing identity credentials are incomplete. Use -RotateIdentity to regenerate them.'
}

$identity = [pscustomobject]@{
    client_id     = 'gemini-mcp-gateway'
    client_secret = $clientSecret
    owner_subject = $ownerSubject
    redirect_uri  = "$PublicUrl/auth/callback"
}
$realm = Get-Content -Raw -Encoding UTF8 -LiteralPath $templatePath | ConvertFrom-Json
$client = @($realm.clients | Where-Object { $_.clientId -eq 'gemini-mcp-gateway' })[0]
$user = @($realm.users)[0]
$credential = @($user.credentials)[0]
if (-not $client -or -not $user -or -not $credential) { throw 'The Keycloak realm template is incomplete.' }
$client.secret = $clientSecret
$client.rootUrl = $PublicUrl
$client.baseUrl = $PublicUrl
$client.redirectUris = @("$PublicUrl/auth/callback")
$client.webOrigins = @($PublicUrl)
$user.id = $ownerSubject
$user.username = $OwnerUsername
$credential.value = $ownerPassword
$credential.temporary = $false

New-Item -ItemType Directory -Path $private -Force | Out-Null
$realmJson = ($realm | ConvertTo-Json -Depth 30) + [Environment]::NewLine
$files = [ordered]@{
    $identityPath = ($identity | ConvertTo-Json -Depth 10) + [Environment]::NewLine
    $ownerLoginPath = "Username: $OwnerUsername" + [Environment]::NewLine + "Password: $ownerPassword" + [Environment]::NewLine
    $realmPath = $realmJson
}
$keycloak = Find-BundledExecutable $project 'keycloak*' 'bin\kc.bat'
if ($keycloak) {
    $keycloakRoot = $keycloak.Directory.Parent.FullName
    $importDirectory = Join-Path $keycloakRoot 'data\import'
    New-Item -ItemType Directory -Path $importDirectory -Force | Out-Null
    $files[(Join-Path $importDirectory 'gemini-realm.json')] = $realmJson
}

# Stage the complete identity generation before replacing any live file.
$generation = [Guid]::NewGuid().ToString('N')
$installed = @()
try {
    foreach ($path in $files.Keys) {
        Write-Utf8NoBom "$path.$generation.tmp" $files[$path]
    }
    foreach ($path in $files.Keys) {
        if ([IO.File]::Exists($path)) {
            [IO.File]::Replace("$path.$generation.tmp", $path, "$path.$generation.bak")
        } else {
            [IO.File]::Move("$path.$generation.tmp", $path)
        }
        $installed += $path
    }
} catch {
    foreach ($path in $installed) {
        if ([IO.File]::Exists("$path.$generation.bak")) {
            Move-Item -LiteralPath "$path.$generation.bak" -Destination $path -Force
        } else {
            [IO.File]::Delete($path)
        }
    }
    throw
} finally {
    foreach ($path in $files.Keys) { [IO.File]::Delete("$path.$generation.tmp") }
}
foreach ($path in $installed) { [IO.File]::Delete("$path.$generation.bak") }

if ($resetCredentials) {
    Write-Output 'Created identity bootstrap files and generated new credentials.'
} else {
    Write-Output 'Updated identity redirect and realm files while preserving existing credentials.'
}
Write-Output 'Owner login details are stored only in .private\owner-login.txt.'
Write-Output 'For the tunnel service, place cloudflared.exe in bin\ and save the token in .private\tunnel.token.'
Write-Output 'Run .\manage.ps1 -Action start when the services are configured.'
