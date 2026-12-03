param(
    [Parameter(Mandatory)][ValidateSet('start', 'stop', 'status', 'restart', 'monitor')][string]$Action,
    [ValidateSet('all', 'identity', 'mcp', 'tunnel')][string]$Service = 'all'
)

$ErrorActionPreference = 'Stop'
$project = $PSScriptRoot
. (Join-Path $project 'scripts\settings.ps1')
$config = Get-ProjectConfig $project
$publicOrigin = if ($Action -in 'start', 'restart') { Get-PublicOrigin $config }
$mcpPublicMatch = if ($publicOrigin) {
    '--public-url(?:=|\s+)"?{0}(?=["\s]|$)' -f [regex]::Escape($publicOrigin)
}

$private = Join-Path $project '.private'
$bin = Join-Path $project 'bin'
$tunnelToken = Join-Path $private 'tunnel.token'
$mcpPython = Join-Path $project '.venv\Scripts\python.exe'
$mcpScript = Join-Path $project 'server.py'
$identityLauncher = Join-Path $project 'start-identity.ps1'
$psExe = (Get-Process -Id $PID).Path
$curlExe = Join-Path $env:SystemRoot 'System32\curl.exe'
if (-not (Test-Path -LiteralPath $curlExe)) { $curlExe = 'curl.exe' }

$identityPort = $config.identity_port
$mcpPort = $config.mcp_port
$metricsAddress = "127.0.0.1:$($config.tunnel_metrics_port)"
$monitorUrl = "http://127.0.0.1:$($config.monitor_port)"
$allServices = @(
    [pscustomobject]@{
        Name         = 'identity'
        Port         = $identityPort
        ProcessName  = 'java.exe'
        Exe          = $psExe
        Match        = '--http-port(?:=|\s+)"?{0}(?=["\s]|$)' -f $identityPort
        ProjectMatch = '(?:-File\s+"?{0}|{1}\\keycloak[^"\\]*\\bin\\kc\.bat)(?=["\s]|$)' -f [regex]::Escape($identityLauncher), [regex]::Escape($bin)
        Wrappers     = @('cmd.exe', 'powershell.exe', 'pwsh.exe')
        Arguments    = '-NoProfile -File "{0}"' -f $identityLauncher
        Check        = "http://127.0.0.1:$identityPort/identity/realms/gemini/.well-known/openid-configuration"
        Http         = '200'
        Timeout      = 55
    },
    [pscustomobject]@{
        Name         = 'mcp'
        Port         = $mcpPort
        ProcessName  = 'python.exe'
        Exe          = $mcpPython
        Match        = $null
        ProjectMatch = [regex]::Escape($mcpScript) + '(?=["\s]|$)'
        Wrappers     = @('python.exe', 'cmd.exe')
        Arguments    = '"{0}" --public-url "{1}"' -f $mcpScript, $publicOrigin
        Check        = "http://127.0.0.1:$mcpPort/.well-known/oauth-authorization-server"
        Http         = '200'
        Timeout      = 20
    },
    [pscustomobject]@{
        Name         = 'tunnel'
        Port         = $config.tunnel_metrics_port
        ProcessName  = 'cloudflared.exe'
        Exe          = Join-Path $bin 'cloudflared.exe'
        Match        = '--metrics(?:=|\s+)"?{0}(?=["\s]|$)' -f [regex]::Escape($metricsAddress)
        ProjectMatch = [regex]::Escape($tunnelToken) + '(?=["\s]|$)'
        Wrappers     = @('cmd.exe')
        Arguments    = 'tunnel --no-autoupdate --edge-ip-version 4 --protocol http2 --metrics {0} run --token-file "{1}"' -f $metricsAddress, $tunnelToken
        Check        = "http://$metricsAddress/ready"
        Http         = '200'
        Timeout      = 40
    }
)

$services = @(if ($Service -eq 'all') { $allServices } else { $allServices | Where-Object { $_.Name -eq $Service } })

function Get-LocalHttpCode([string]$Url) {
    try {
        $code = & $curlExe -s -o NUL -w '%{http_code}' --max-time 2 --noproxy '*' $Url
        return ($code | Out-String).Trim()
    } catch {
        return '000'
    }
}

function Find-ServiceProcess($Svc) {
    $bound = @(Get-NetTCPConnection -LocalPort $Svc.Port -State Listen -ErrorAction SilentlyContinue)
    if (-not $bound.Count) { return $null }
    $listener = [pscustomobject]@{
        ProcessId   = if ($bound.Count -eq 1) { $bound[0].OwningProcess } else { $null }
        OwnerPid    = $null
        CommandLine = $null
    }
    if ($bound.Count -ne 1 -or $bound[0].LocalAddress -ne '127.0.0.1') {
        return $listener
    }
    $proc = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $listener.ProcessId) -ErrorAction SilentlyContinue
    if (-not $proc -or $proc.Name -ne $Svc.ProcessName -or ($Svc.Match -and $proc.CommandLine -notmatch $Svc.Match)) {
        return $listener
    }

    # Match this checkout's launcher, including the wrappers used by Keycloak and venv.
    $ownerPid = if ($proc.CommandLine -match $Svc.ProjectMatch) { $proc.ProcessId }
    $child = $proc
    for ($hop = 0; $hop -lt 3 -and $child.ParentProcessId -and $Svc.Wrappers.Count; $hop++) {
        $parent = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $child.ParentProcessId) -ErrorAction SilentlyContinue
        if (-not $parent -or $parent.Name -notin $Svc.Wrappers -or $parent.CreationDate -gt $child.CreationDate) {
            break
        }
        if ($parent.CommandLine -match $Svc.ProjectMatch) {
            $ownerPid = $parent.ProcessId
        }
        $child = $parent
    }
    if ($ownerPid) {
        $listener.OwnerPid = $ownerPid
        $listener.CommandLine = $proc.CommandLine
    }
    return $listener
}

function Stop-ProcessTree([int]$ProcessId) {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & taskkill.exe /PID $ProcessId /T /F 2>&1 | Out-Null
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Stop-ServiceCleanly($Svc) {
    $running = Find-ServiceProcess $Svc
    if (-not $running -or -not $running.OwnerPid) { return }

    Stop-ProcessTree $running.OwnerPid
    if ($running.OwnerPid -ne $running.ProcessId -and (Get-Process -Id $running.ProcessId -ErrorAction SilentlyContinue)) {
        Stop-ProcessTree $running.ProcessId
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(8)
    while ([DateTime]::UtcNow -lt $deadline) {
        $left = @(Get-NetTCPConnection -LocalPort $Svc.Port -State Listen -ErrorAction SilentlyContinue)
        if ($left.Count -eq 0) { return }
        Start-Sleep -Milliseconds 250
    }
    throw "$($Svc.Name) on port $($Svc.Port) did not stop in time."
}

function Show-Status {
    foreach ($svc in $services) {
        $listener = Find-ServiceProcess $svc
        $detail = if (-not $listener) { 'Stopped' } elseif ($listener.OwnerPid) { 'Running' } else { 'Port in use' }
        if ($listener -and $listener.OwnerPid -and $svc.Name -eq 'mcp') {
            if ((Get-LocalHttpCode "$monitorUrl/api/state") -eq '200') {
                $detail = "Running (HUD :$($config.monitor_port))"
            }
        }
        if ($listener -and $listener.OwnerPid -and $svc.Name -eq 'tunnel') {
            try {
                $readyJson = (& $curlExe -s --max-time 2 --noproxy '*' $svc.Check) | ConvertFrom-Json
                if ($null -ne $readyJson.readyConnections) {
                    $detail = "Running ($($readyJson.readyConnections) conns)"
                }
            } catch {}
        }
        [pscustomobject]@{
            Service   = $svc.Name
            Port      = $svc.Port
            ProcessId = if ($listener) { $listener.ProcessId } else { $null }
            Status    = $detail
        }
    }
}

function Start-SelectedServices {
    New-Item -ItemType Directory -Path $private -Force | Out-Null
    $launched = @()
    try {
        foreach ($svc in $services) {
            $existing = Find-ServiceProcess $svc
            if ($existing -and -not $existing.OwnerPid) {
                throw "Port $($svc.Port) is held by a different process."
            }
            if ($existing -and $svc.Name -eq 'mcp' -and $existing.CommandLine -match '--public-url(?:=|\s+)' -and
                $existing.CommandLine -notmatch $mcpPublicMatch) {
                throw 'The MCP service is using a different public URL. Use -Action restart to apply the configured URL.'
            }
            $process = $null
            if (-not $existing) {
                if (-not (Test-Path -LiteralPath $svc.Exe -PathType Leaf)) {
                    throw "Could not find $($svc.Exe)."
                }
                # Redirect in the detached shell so the service cannot hold the caller's output pipes open.
                $arguments = '/d /s /v:off /c ""{0}" {1} > ".private\{2}.log" 2> ".private\{2}.error.log" < NUL"' -f $svc.Exe, $svc.Arguments, $svc.Name
                $process = Start-Process -FilePath $env:ComSpec -ArgumentList $arguments -WorkingDirectory $project -WindowStyle Hidden -PassThru
                $launched += $process
            }
            $deadline = [DateTime]::UtcNow.AddSeconds($svc.Timeout)
            $lastCode = '000'
            $ready = $false
            do {
                if ($process -and $process.HasExited) {
                    throw "$($svc.Name) exited before it became ready. See logs in .private."
                }
                $lastCode = Get-LocalHttpCode $svc.Check
                $listener = if ($lastCode -eq $svc.Http) { Find-ServiceProcess $svc }
                if ($listener -and $listener.OwnerPid) {
                    $ready = $true
                    break
                }
                Start-Sleep -Milliseconds 350
            } while ([DateTime]::UtcNow -lt $deadline)
            if (-not $ready) {
                throw "$($svc.Name) did not become ready (last HTTP=$lastCode). See logs in .private."
            }
        }
    } catch {
        for ($index = $launched.Count - 1; $index -ge 0; $index--) {
            try {
                if (-not $launched[$index].HasExited) {
                    Stop-ProcessTree $launched[$index].Id
                }
            } catch {
                Write-Warning $_.Exception.Message
            }
        }
        throw
    }
    Show-Status
}

switch ($Action) {
    'status' {
        Show-Status
    }
    'stop' {
        for ($index = $services.Count - 1; $index -ge 0; $index--) {
            Stop-ServiceCleanly $services[$index]
        }
        Show-Status
    }
    'start' {
        Start-SelectedServices
    }
    'restart' {
        for ($index = $services.Count - 1; $index -ge 0; $index--) {
            Stop-ServiceCleanly $services[$index]
        }
        Start-SelectedServices
    }
    'monitor' {
        $url = "$monitorUrl/"
        $browsers = @(
            "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
            "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
        )
        $browser = $browsers | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
        if ($browser) {
            Start-Process -FilePath $browser -ArgumentList @("--app=$url", '--window-size=460,640') | Out-Null
        } else {
            Start-Process $url | Out-Null
        }
        Write-Output "Opened live monitor: $url"
    }
}
