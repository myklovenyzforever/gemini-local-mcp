$examplePublicUrl = 'https://mcp.example.com'
$initConfigCommand = '.\scripts\init-config.ps1 -PublicUrl https://mcp.yourdomain.com'

function Get-ProjectConfig([string]$Project) {
    $defaultsPath = Join-Path $Project 'config.example.json'
    $config = Get-Content -Raw -Encoding UTF8 -LiteralPath $defaultsPath | ConvertFrom-Json
    $configPath = Join-Path $Project 'config.json'
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        $overrides = Get-Content -Raw -Encoding UTF8 -LiteralPath $configPath | ConvertFrom-Json
        if ($overrides -isnot [pscustomobject]) {
            throw 'config.json must contain a JSON object.'
        }
        foreach ($property in $overrides.PSObject.Properties) {
            $config | Add-Member -NotePropertyName $property.Name -NotePropertyValue $property.Value -Force
        }
    }

    foreach ($name in 'mcp_port', 'identity_port', 'tunnel_metrics_port', 'monitor_port') {
        $port = $config.$name
        if (($port -isnot [int] -and $port -isnot [long]) -or $port -lt 1 -or $port -gt 65535) {
            throw "$name in config.json must be an integer between 1 and 65535."
        }
    }
    return $config
}

function Test-PublicOrigin([string]$Origin) {
    return $Origin -cmatch '^https://[a-z0-9-]+(?:\.[a-z0-9-]+)+$'
}

function Get-PublicOrigin($Config) {
    $origin = ([string]$Config.public_url).Trim()
    if (-not $origin -or $origin -eq $examplePublicUrl) {
        $origin = ([string]$env:GEMINI_MCP_PUBLIC_URL).Trim()
    }
    if (-not $origin -or $origin -eq $examplePublicUrl) {
        throw "Set your public HTTPS origin by running $initConfigCommand."
    }
    if (-not (Test-PublicOrigin $origin)) {
        throw 'Enter an HTTPS origin hostname without a path or port.'
    }
    return $origin
}

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($Path, $Content, $utf8)
}

function Get-NaturalSortKey([string]$Text) {
    return [regex]::Replace($Text, '\d+', {
        param($match)
        return $match.Value.PadLeft(20, '0')
    })
}

function Find-BundledExecutable([string]$Project, [string]$Pattern, [string]$RelativePath) {
    $bin = Join-Path $Project 'bin'
    if (-not (Test-Path -LiteralPath $bin -PathType Container)) { return $null }
    $installations = @(Get-ChildItem -LiteralPath $bin -Directory -Filter $Pattern -ErrorAction SilentlyContinue |
        Sort-Object -Property @{ Expression = { Get-NaturalSortKey $_.Name }; Descending = $true }, @{ Expression = 'Name'; Descending = $true })
    foreach ($installation in $installations) {
        $exe = Join-Path $installation.FullName $RelativePath
        if (Test-Path -LiteralPath $exe -PathType Leaf) {
            return Get-Item -LiteralPath $exe
        }
    }
    return $null
}
