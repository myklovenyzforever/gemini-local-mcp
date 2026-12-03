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
