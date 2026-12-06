$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'scripts\settings.ps1')
$config = Get-ProjectConfig $PSScriptRoot
$publicOrigin = Get-PublicOrigin $config

$keycloak = Find-BundledExecutable $PSScriptRoot 'keycloak*' 'bin\kc.bat'
if (-not $keycloak) {
    throw 'Keycloak was not found. Extract a Keycloak distribution under bin\keycloak*.'
}

$realmSource = Join-Path $PSScriptRoot '.private\gemini-realm.json'
if (Test-Path -LiteralPath $realmSource -PathType Leaf) {
    $keycloakRoot = $keycloak.Directory.Parent.FullName
    $importDirectory = Join-Path $keycloakRoot 'data\import'
    $realmTarget = Join-Path $importDirectory 'gemini-realm.json'
    $sourceItem = Get-Item -LiteralPath $realmSource
    $targetItem = Get-Item -LiteralPath $realmTarget -ErrorAction SilentlyContinue
    if (-not $targetItem -or $sourceItem.LastWriteTimeUtc -gt $targetItem.LastWriteTimeUtc) {
        New-Item -ItemType Directory -Path $importDirectory -Force | Out-Null
        Copy-Item -LiteralPath $realmSource -Destination $realmTarget -Force
    }
}

$bundledJava = Find-BundledExecutable $PSScriptRoot 'jdk*' 'bin\java.exe'
$javaHome = if ($bundledJava) {
    $bundledJava.Directory.Parent.FullName
} elseif ($env:JAVA_HOME -and (Test-Path -LiteralPath (Join-Path $env:JAVA_HOME 'bin\java.exe') -PathType Leaf)) {
    $env:JAVA_HOME
}
if (-not $javaHome -and -not (Get-Command java.exe -CommandType Application -ErrorAction SilentlyContinue)) {
    throw 'Java was not found. Install it under bin\jdk*, set JAVA_HOME, or add java.exe to PATH.'
}

$originalJavaHome = $env:JAVA_HOME
$env:JAVA_HOME = $javaHome
try {
    $arguments = @(
        'start', '--db=dev-file', '--cache=local', '--http-enabled=true', '--http-host=127.0.0.1',
        "--http-port=$($config.identity_port)", '--http-relative-path=/identity', "--hostname=$publicOrigin/identity",
        '--proxy-headers=xforwarded', '--proxy-trusted-addresses=127.0.0.1', '--import-realm'
    )
    & $keycloak.FullName @arguments
    if ($LASTEXITCODE -ne 0) { throw "The local identity server exited with code $LASTEXITCODE." }
}
finally {
    $env:JAVA_HOME = $originalJavaHome
}
