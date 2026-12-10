[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)][ValidateSet('start', 'stop', 'status', 'restart', 'monitor', 'tray', 'doctor', 'logs', 'autostart')][string]$Action,
    [Parameter(Position = 1)][ValidateSet('all', 'identity', 'mcp', 'tunnel', 'status', 'install', 'uninstall')][string]$Service = 'all',
    [ValidateRange(1, 10000)][int]$Tail = 80,
    [switch]$Follow,
    [ValidateSet('status', 'install', 'uninstall')][string]$AutostartMode = 'status',
    [switch]$NoTray
)

$ErrorActionPreference = 'Stop'
$project = $PSScriptRoot
. (Join-Path $project 'scripts\settings.ps1')

if ($Action -eq 'autostart' -and $Service -in @('status', 'install', 'uninstall')) {
    if ($AutostartMode -ne 'status') { throw 'Specify the autostart mode either positionally or with -AutostartMode, not both.' }
    $AutostartMode = $Service
    $Service = 'all'
} elseif ($Service -in @('status', 'install', 'uninstall')) {
    throw "Service '$Service' is only valid with the autostart action."
}

$private = Join-Path $project '.private'
$bin = Join-Path $project 'bin'
$tunnelToken = Join-Path $private 'tunnel.token'
$mcpPython = Join-Path $project '.venv\Scripts\python.exe'
$mcpScript = Join-Path $project 'server.py'
$identityLauncher = Join-Path $project 'start-identity.ps1'
$trayScript = Join-Path $project 'tray_host.py'
$logHostScript = Join-Path $project 'service_logs.py'
$managePath = Join-Path $project 'manage.ps1'
$psExe = (Get-Process -Id $PID).Path
$curlExe = Join-Path $env:SystemRoot 'System32\curl.exe'
if (-not (Test-Path -LiteralPath $curlExe -PathType Leaf)) { $curlExe = 'curl.exe' }
$autostartTaskName = 'GeminiLocalMcpAutoStart'

$configLoadError = $null
try {
    $config = Get-ProjectConfig $project
} catch {
    if ($Action -in @('start', 'restart')) { throw }
    $configLoadError = $_.Exception.Message
    Write-Warning ("config.json 无法解析（{0}）；将按安装目录特征发现已运行进程，请先修复 config.json。" -f $configLoadError)
    $config = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $project 'config.example.json') | ConvertFrom-Json
}
$publicOrigin = $null
if ($Action -in @('start', 'restart') -and $Service -in @('mcp', 'identity', 'all')) {
    try { $publicOrigin = Get-PublicOrigin $config } catch { Write-Warning $_.Exception.Message }
}
$mcpPublicMatch = if ($publicOrigin) {
    '--public-url(?:=|\s+)"?{0}(?=["\s]|$)' -f [regex]::Escape($publicOrigin)
}

$identityPort = [int]$config.identity_port
$mcpPort = [int]$config.mcp_port
$metricsPort = [int]$config.tunnel_metrics_port
$monitorPort = [int]$config.monitor_port
$metricsAddress = "127.0.0.1:$metricsPort"
$monitorUrl = "http://127.0.0.1:$monitorPort"
$allServices = @(
    [pscustomobject]@{
        Name         = 'identity'
        Port         = $identityPort
        ProcessName  = 'java.exe'
        Exe          = $psExe
        Match        = '--http-port(?:=|\s+)"?{0}(?=["\s]|$)' -f $identityPort
        ProjectMatch = '(?:-File\s+"?{0}|{1}\\keycloak[^"\\]*\\bin\\kc\.bat)(?=["\s]|$)' -f [regex]::Escape($identityLauncher), [regex]::Escape($bin)
        Wrappers     = @('cmd.exe', 'powershell.exe', 'pwsh.exe', 'python.exe', 'pythonw.exe')
        Arguments    = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $identityLauncher
        Check        = "http://127.0.0.1:$identityPort/identity/realms/gemini/.well-known/openid-configuration"
        Http         = '200'
        Timeout      = 55
        Subsystem    = '身份服务'
        Repair       = '检查 Keycloak、Java 及 .private 中的身份配置，再运行 .\manage.ps1 start identity'
    },
    [pscustomobject]@{
        Name         = 'mcp'
        Port         = $mcpPort
        ProcessName  = 'python.exe'
        Exe          = $mcpPython
        Match        = $null
        ProjectMatch = [regex]::Escape($mcpScript) + '(?=["\s]|$)'
        Wrappers     = @('python.exe', 'cmd.exe')
        Arguments    = '-u "{0}" --public-url "{1}"' -f $mcpScript, $publicOrigin
        Check        = "http://127.0.0.1:$mcpPort/.well-known/oauth-authorization-server"
        Http         = '200'
        Timeout      = 20
        Subsystem    = '本地工作台'
        Repair       = '检查 .venv 和 MCP 日志，再运行 .\manage.ps1 start mcp'
    },
    [pscustomobject]@{
        Name         = 'tunnel'
        Port         = $metricsPort
        ProcessName  = 'cloudflared.exe'
        Exe          = Join-Path $bin 'cloudflared.exe'
        Match        = '--metrics(?:=|\s+)"?{0}(?=["\s]|$)' -f [regex]::Escape($metricsAddress)
        ProjectMatch = [regex]::Escape($tunnelToken) + '(?=["\s]|$)'
        Wrappers     = @('cmd.exe', 'python.exe', 'pythonw.exe')
        Arguments    = 'tunnel --no-autoupdate --edge-ip-version 4 --protocol http2 --metrics {0} run --token-file "{1}"' -f $metricsAddress, $tunnelToken
        Check        = "http://$metricsAddress/ready"
        Http         = '200'
        Timeout      = 40
        Subsystem    = '公网隧道'
        Repair       = '检查 cloudflared、tunnel.token 和网络，再运行 .\manage.ps1 restart tunnel'
    }
)
$services = @(foreach ($name in 'mcp', 'identity', 'tunnel') {
    if ($Service -in @('all', $name)) { $allServices | Where-Object Name -eq $name }
})

function Get-LocalHttpCode([string]$Url) {
    try {
        $code = & $curlExe -s -o NUL -w '%{http_code}' --max-time 2 --noproxy '*' $Url
        return ($code | Out-String).Trim()
    } catch {
        return '000'
    }
}

function Test-PortListening([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $connect = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $connect.AsyncWaitHandle.WaitOne(600)) { return $false }
        $client.EndConnect($connect)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Find-ServiceProcess($Svc) {
    $bound = @(Get-NetTCPConnection -LocalPort $Svc.Port -State Listen -ErrorAction SilentlyContinue)
    if (-not $bound.Count) {
        if (-not $configLoadError) { return $null }
        $fallbackProc = Get-CimInstance Win32_Process -Filter ("Name='{0}'" -f $Svc.ProcessName) -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -match $Svc.ProjectMatch } |
            Sort-Object CreationDate | Select-Object -First 1
        if (-not $fallbackProc) { return $null }
        $ownerPid = [int]$fallbackProc.ProcessId
        $child = $fallbackProc
        for ($hop = 0; $hop -lt 4 -and $child.ParentProcessId -and $Svc.Wrappers.Count; $hop++) {
            $parent = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $child.ParentProcessId) -ErrorAction SilentlyContinue
            if (-not $parent -or $parent.Name -notin $Svc.Wrappers -or $parent.CreationDate -gt $child.CreationDate) { break }
            if ($parent.CommandLine -match $Svc.ProjectMatch) { $ownerPid = [int]$parent.ProcessId }
            $child = $parent
        }
        return [pscustomobject]@{
            ProcessId   = [int]$fallbackProc.ProcessId
            OwnerPid    = $ownerPid
            CommandLine = $fallbackProc.CommandLine
        }
    }
    $listener = [pscustomobject]@{
        ProcessId   = if ($bound.Count -eq 1) { $bound[0].OwningProcess } else { $null }
        OwnerPid    = $null
        CommandLine = $null
    }
    if ($bound.Count -ne 1 -or $bound[0].LocalAddress -ne '127.0.0.1') { return $listener }
    $proc = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $listener.ProcessId) -ErrorAction SilentlyContinue
    if (-not $proc -or $proc.Name -ne $Svc.ProcessName -or ($Svc.Match -and $proc.CommandLine -notmatch $Svc.Match)) {
        return $listener
    }

    $ownerPid = if ($proc.CommandLine -match $Svc.ProjectMatch) { $proc.ProcessId }
    $child = $proc
    for ($hop = 0; $hop -lt 4 -and $child.ParentProcessId -and $Svc.Wrappers.Count; $hop++) {
        $parent = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $child.ParentProcessId) -ErrorAction SilentlyContinue
        if (-not $parent -or $parent.Name -notin $Svc.Wrappers -or $parent.CreationDate -gt $child.CreationDate) { break }
        if ($parent.CommandLine -match $Svc.ProjectMatch) { $ownerPid = $parent.ProcessId }
        $child = $parent
    }
    if ($ownerPid) {
        $listener.OwnerPid = $ownerPid
        $listener.CommandLine = $proc.CommandLine
    }
    return $listener
}

function Get-LogHost([string]$Name) {
    $pattern = '"{0}"\s+{1}\s' -f [regex]::Escape($logHostScript), [regex]::Escape($Name)
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match $pattern } | Sort-Object CreationDate | Select-Object -First 1
}

function Start-LoggedProcess([string]$Name, [string]$Exe, [string]$Arguments) {
    if (-not (Test-Path -LiteralPath $mcpPython -PathType Leaf)) { throw 'Python was not found in .venv\Scripts.' }
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) { throw "Missing executable for $Name." }
    Rotate-ServiceLog $Name
    $command = '"{0}" {1} "{2}" {3}' -f $logHostScript, $Name, $Exe, $Arguments
    Start-Process -FilePath $mcpPython -ArgumentList $command -WorkingDirectory $project -WindowStyle Hidden -PassThru
}

function Stop-ProcessTree([int]$ProcessId, [switch]$Force) {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $arguments = @('/PID', [string]$ProcessId, '/T')
        if ($Force) { $arguments += '/F' }
        & taskkill.exe @arguments 2>&1 | Out-Null
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Stop-ServiceCleanly($Svc) {
    $running = Find-ServiceProcess $Svc
    $logHost = Get-LogHost $Svc.Name
    if (-not $running.OwnerPid -and -not $logHost) { return }
    $ownerPid = if ($logHost) { [int]$logHost.ProcessId } else { [int]$running.OwnerPid }
    $listenerPid = if ($running.OwnerPid) { [int]$running.ProcessId } else { 0 }

    Stop-ProcessTree $ownerPid
    if ($listenerPid -and $listenerPid -ne $ownerPid -and (Get-Process -Id $listenerPid -ErrorAction SilentlyContinue)) {
        Stop-ProcessTree $listenerPid
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(3.5)
    while ([DateTime]::UtcNow -lt $deadline) {
        $ownerAlive = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
        $listenerAlive = if ($listenerPid) { Get-Process -Id $listenerPid -ErrorAction SilentlyContinue } else { $null }
        $portBusy = Test-PortListening $Svc.Port
        if (-not $ownerAlive -and -not $listenerAlive -and -not $portBusy) { return }
        Start-Sleep -Milliseconds 200
    }

    if (Get-Process -Id $ownerPid -ErrorAction SilentlyContinue) { Stop-ProcessTree $ownerPid -Force }
    if ($listenerPid -and $listenerPid -ne $ownerPid -and (Get-Process -Id $listenerPid -ErrorAction SilentlyContinue)) {
        Stop-ProcessTree $listenerPid -Force
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(2)
    while ([DateTime]::UtcNow -lt $deadline -and (Test-PortListening $Svc.Port)) {
        Start-Sleep -Milliseconds 200
    }
    if (Test-PortListening $Svc.Port) { throw "$($Svc.Name) on port $($Svc.Port) did not stop in time." }
}

function Rotate-ServiceLog([string]$Name) {
    $maxBytes = 5MB
    $keepBytes = 2MB
    foreach ($suffix in @('.log', '.error.log')) {
        $path = Join-Path $private ($Name + $suffix)
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        $item = Get-Item -LiteralPath $path
        if ($item.Length -eq 0) { continue }

        $oldest = $path + '.3'
        if (Test-Path -LiteralPath $oldest -PathType Leaf) { Remove-Item -LiteralPath $oldest -Force }
        $second = $path + '.2'
        if (Test-Path -LiteralPath $second -PathType Leaf) { Move-Item -LiteralPath $second -Destination $oldest -Force }
        $first = $path + '.1'
        if (Test-Path -LiteralPath $first -PathType Leaf) { Move-Item -LiteralPath $first -Destination $second -Force }

        if ($item.Length -gt $maxBytes) {
            $stream = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
            try {
                [void]$stream.Seek(-$keepBytes, [IO.SeekOrigin]::End)
                $buffer = New-Object byte[] $keepBytes
                $read = $stream.Read($buffer, 0, $buffer.Length)
                $tail = New-Object byte[] $read
                [Array]::Copy($buffer, 0, $tail, 0, $read)
                [IO.File]::WriteAllBytes($first, $tail)
                $stream.SetLength(0)
                $stream.Flush()
            } finally {
                $stream.Dispose()
            }
        } else {
            Move-Item -LiteralPath $path -Destination $first -Force
        }
    }
}

function Find-TrayWindow {
    $typeName = 'GeminiLocalMcpTrayNative'
    if (-not ($typeName -as [type])) {
        $source = @'
using System;
using System.Runtime.InteropServices;
public static class GeminiLocalMcpTrayNative {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern IntPtr FindWindowW(string lpClassName, string lpWindowName);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern bool PostMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
}
'@
        Add-Type -TypeDefinition $source -Language CSharp
    }
    return [GeminiLocalMcpTrayNative]::FindWindowW('GeminiLocalMcpTrayWnd', "Gemini Local MCP Tray - $project")
}

function Get-TrayProcesses {
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -in @('python.exe', 'pythonw.exe') -and $_.CommandLine -and
        $_.CommandLine.IndexOf($trayScript, [StringComparison]::OrdinalIgnoreCase) -ge 0
    })
}

function Test-TrayRunning {
    return (Find-TrayWindow) -ne [IntPtr]::Zero
}

function Stop-Tray {
    if (-not @(Get-TrayProcesses).Count) { return }
    if ((Test-Path -LiteralPath $mcpPython -PathType Leaf) -and (Test-Path -LiteralPath $trayScript -PathType Leaf)) {
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $mcpPython $trayScript --stop 2>$null | Out-Null
        } finally {
            $ErrorActionPreference = $prevEap
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(2.5)
        while ([DateTime]::UtcNow -lt $deadline) {
            if (-not @(Get-TrayProcesses).Count) { return }
            Start-Sleep -Milliseconds 150
        }
    }

    foreach ($candidate in (Get-TrayProcesses)) {
        Stop-ProcessTree ([int]$candidate.ProcessId)
        Start-Sleep -Milliseconds 700
        if (Get-Process -Id $candidate.ProcessId -ErrorAction SilentlyContinue) {
            Stop-ProcessTree ([int]$candidate.ProcessId) -Force
        }
    }
}

function Start-Tray {
    if (Test-TrayRunning) { return }
    if (-not (Test-Path -LiteralPath $trayScript -PathType Leaf)) { throw 'tray_host.py is missing.' }
    if (-not @(Get-TrayProcesses).Count) {
        $process = Start-LoggedProcess 'tray' $mcpPython ('-u "{0}"' -f $trayScript)
    }
    $delay = 150
    $deadline = [DateTime]::UtcNow.AddSeconds(8)
    do {
        if (Test-TrayRunning) { return }
        if ($process -and $process.HasExited) { break }
        Start-Sleep -Milliseconds $delay
        $delay = [Math]::Min(1000, $delay * 2)
    } while ([DateTime]::UtcNow -lt $deadline)
    throw '托盘窗口未就绪，请检查 .private\tray.error.log 并运行 .\manage.ps1 tray'
}

function Test-AutostartInstalled {
    if (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue) {
        return $null -ne (Get-ScheduledTask -TaskName $autostartTaskName -ErrorAction SilentlyContinue)
    }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & schtasks.exe /Query /TN $autostartTaskName 2>&1 | Out-Null
        return $LASTEXITCODE -eq 0
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Set-Autostart([string]$Mode) {
    $installed = Test-AutostartInstalled
    if ($Mode -eq 'status') {
        if ($installed) { Write-Output "${autostartTaskName}: installed" }
        else { Write-Output "${autostartTaskName}: not installed" }
        return
    }
    if ($Mode -eq 'uninstall') {
        if (-not $installed) { Write-Output "$autostartTaskName is already uninstalled."; return }
        if (Get-Command Unregister-ScheduledTask -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $autostartTaskName -Confirm:$false
        } else {
            $prevEap = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                & schtasks.exe /Delete /TN $autostartTaskName /F | Out-Null
                if ($LASTEXITCODE -ne 0) { throw "Failed to remove $autostartTaskName." }
            } finally {
                $ErrorActionPreference = $prevEap
            }
        }
        Write-Output "${autostartTaskName}: uninstalled"
        return
    }

    $userId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
    $taskArguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" start' -f $managePath
    if (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue) {
        $taskAction = New-ScheduledTaskAction -Execute $psExe -Argument $taskArguments -WorkingDirectory $project
        $taskTrigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
        $taskPrincipal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
        $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
        Register-ScheduledTask -TaskName $autostartTaskName -Action $taskAction -Trigger $taskTrigger -Principal $taskPrincipal -Settings $taskSettings -Force | Out-Null
    } else {
        $taskCommand = '"{0}" {1}' -f $psExe, $taskArguments
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & schtasks.exe /Create /TN $autostartTaskName /TR $taskCommand /SC ONLOGON /RL LIMITED /F | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Failed to register $autostartTaskName." }
        } finally {
            $ErrorActionPreference = $prevEap
        }
    }
    Write-Output "${autostartTaskName}: installed"
}

function Get-ServiceHealth($Svc) {
    $listener = Find-ServiceProcess $Svc
    $http = Get-LocalHttpCode $Svc.Check
    $hud = if ($Svc.Name -eq 'mcp') { Get-LocalHttpCode "$monitorUrl/api/health" }
    [pscustomobject]@{
        Listener = $listener
        Http = $http
        Hud = $hud
        Ready = $listener.OwnerPid -and $http -eq $Svc.Http -and ($Svc.Name -ne 'mcp' -or $hud -eq '200')
    }
}

function Show-Status {
    foreach ($svc in $services) {
        $health = Get-ServiceHealth $svc
        $status = if (-not $health.Listener) { 'Stopped' } elseif (-not $health.Listener.OwnerPid) { 'Port in use' }
                  elseif ($health.Http -ne $svc.Http) { "Not ready (HTTP $($health.Http))" } else { 'Ready' }
        [pscustomobject]@{
            Subsystem = $svc.Subsystem; Service = $svc.Name; Status = $status; Port = $svc.Port
            ProcessId = $health.Listener.ProcessId; Repair = if ($status -ne 'Ready') { $svc.Repair }
        }
        if ($svc.Name -eq 'mcp') {
            [pscustomobject]@{
                Subsystem = $svc.Subsystem; Service = 'HUD'; Status = "HTTP $($health.Hud)"; Port = $monitorPort
                ProcessId = $null; Repair = if ($health.Hud -ne '200') { '.\manage.ps1 restart mcp' }
            }
            $trayRunning = Test-TrayRunning
            [pscustomobject]@{
                Subsystem = $svc.Subsystem; Service = 'tray'; Status = if ($trayRunning) { 'Ready' } else { 'Stopped' }
                Port = $null; ProcessId = $null; Repair = if (-not $trayRunning -and -not $NoTray) { '.\manage.ps1 tray' }
            }
        }
    }
}

function Show-ServiceLogs {
    $selected = @(if ($Service -eq 'all') { $allServices } else { $allServices | Where-Object { $_.Name -eq $Service } })
    if ($Service -eq 'all') { $selected += [pscustomobject]@{ Name = 'tray' } }
    if ($Follow) {
        $paths = @()
        foreach ($svc in $selected) {
            foreach ($suffix in @('.log', '.error.log')) {
                $path = Join-Path $private ($svc.Name + $suffix)
                if (Test-Path -LiteralPath $path -PathType Leaf) { $paths += $path }
            }
        }
        if (-not $paths.Count) { Write-Output 'No service log files exist yet.'; return }
        Write-Output "Following service logs. Press Ctrl+C to stop."
        Get-Content -LiteralPath $paths -Tail $Tail -Wait
        return
    }

    foreach ($svc in $selected) {
        Write-Output ("===== {0} =====" -f $svc.Name.ToUpperInvariant())
        foreach ($suffix in @('.log', '.error.log')) {
            $path = Join-Path $private ($svc.Name + $suffix)
            Write-Output ("--- {0}{1} ---" -f $svc.Name, $suffix)
            if (Test-Path -LiteralPath $path -PathType Leaf) {
                Get-Content -LiteralPath $path -Tail $Tail
            } else {
                Write-Output '(no log file)'
            }
        }
    }
}

function Start-OneService($Svc) {
    $existing = Find-ServiceProcess $Svc
    if ($existing -and -not $existing.OwnerPid) { throw "Port $($Svc.Port) is held by a different process." }
    if ($existing -and $Svc.Name -eq 'mcp' -and $mcpPublicMatch -and $existing.CommandLine -match '--public-url(?:=|\s+)' -and
        $existing.CommandLine -notmatch $mcpPublicMatch) {
        throw 'The MCP service is using a different public URL. Use .\manage.ps1 restart mcp to apply the configured URL.'
    }
    $process = $null
    if (-not $existing -and -not (Get-LogHost $Svc.Name)) {
        if ($Svc.Name -in @('mcp', 'identity') -and -not $publicOrigin) { throw "Configure the OAuth origin with $initConfigCommand." }
        $process = Start-LoggedProcess $Svc.Name $Svc.Exe $Svc.Arguments
    }
    $deadline = [DateTime]::UtcNow.AddSeconds($Svc.Timeout)
    $delay = 350
    do {
        if ($process -and $process.HasExited) { throw "进程提前退出，见 .private\$($Svc.Name).error.log" }
        $health = Get-ServiceHealth $Svc
        if ($health.Ready) { return }
        Start-Sleep -Milliseconds $delay
        $delay = [Math]::Min(4000, $delay * 2)
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "就绪探测超时 (HTTP $($health.Http))"
}

function Start-SelectedServices {
    $failed = @()
    foreach ($svc in $services) {
        try {
            Start-OneService $svc
        } catch {
            $failed += $svc.Name
            Write-Warning "[$($svc.Subsystem)] $($svc.Name): $($_.Exception.Message)  $($svc.Repair)"
        }
        if ($svc.Name -eq 'mcp' -and -not $NoTray -and [Environment]::UserInteractive) {
            try { Start-Tray } catch {
                $failed += 'tray'
                Write-Warning "[本地工作台] $($_.Exception.Message)"
            }
        }
    }
    Show-Status
    if ($failed.Count) { throw ("未就绪的服务: " + ($failed -join ', ')) }
}

function Write-Check([string]$Level, [string]$Label, [string]$Detail, [string]$Fix) {
    $color = if ($Level -eq 'OK') { 'Green' } elseif ($Level -eq 'WARN') { 'Yellow' } else { 'Red' }
    $line = "[$Level] $Label"
    if ($Detail) { $line += " - $Detail" }
    Write-Host $line -ForegroundColor $color
    if ($Fix) { Write-Host ("      修复: {0}" -f $Fix) -ForegroundColor DarkGray }
    if ($Level -eq 'FAIL') { $script:doctorFailures++ }
    if ($Level -eq 'WARN') { $script:doctorWarnings++ }
}

function Test-PrivateDirectoryAcl([string]$Path) {
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
        if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
        $acl = Get-Acl -LiteralPath $Path -ErrorAction Stop
        $sid = [Security.Principal.SecurityIdentifier]
        $trusted = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-18', 'S-1-5-32-544')
        if ($acl.GetOwner($sid).Value -notin $trusted) { return $false }
        $raw = [Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
        if ($null -eq $raw.DiscretionaryAcl) { return $false }
        foreach ($rule in $acl.GetAccessRules($true, $true, $sid)) {
            if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin ($trusted + 'S-1-3-0' + 'S-1-3-4')) {
                return $false
            }
        }
        return $true
    } catch { return $false }
}

function Test-AutostartTarget([xml]$TaskXml) {
    $task = $TaskXml.Task
    $exec = @($task.Actions.Exec)
    if ($exec.Count -ne 1 -or $task.Actions.ChildNodes.Count -ne 1 -or $null -eq $task.Triggers.LogonTrigger -or
        $task.Settings.Enabled -eq 'false' -or $task.Triggers.LogonTrigger.Enabled -eq 'false') { return $false }
    if ([IO.Path]::GetFileName(([string]$exec[0].Command).Trim('"')) -notin @('powershell.exe', 'pwsh.exe')) { return $false }
    $cwd = ([string]$exec[0].WorkingDirectory).Trim('"').TrimEnd('\')
    if ($cwd -and $cwd -ne $project) { return $false }
    $target = [regex]::Escape($managePath)
    $flags = '(?:(?:-NoProfile|-NonInteractive|-NoLogo|-WindowStyle\s+Hidden|-ExecutionPolicy\s+Bypass)\s+)*'
    return ([string]$exec[0].Arguments).Trim() -match ('^' + $flags + '-File\s+(?:"' + $target + '"|' + $target + ')\s+(?:-Action\s+)?start(?:\s+(?:-Service\s+)?all)?$')
}

function Show-EffectiveScope {
    if (-not (Test-Path -LiteralPath $mcpPython -PathType Leaf)) {
        Write-Check 'WARN' '实际文件作用域' '需要安装项目虚拟环境后才能读取'
        return
    }
    try {
        $scopeJson = & $mcpPython -B $mcpScript --print-scope 2>$null
        if ($LASTEXITCODE -ne 0) { throw 'scope unavailable' }
        $scope = ($scopeJson | Out-String) | ConvertFrom-Json
        Write-Check 'OK' '实际默认根目录' $scope.default_root
        $level = if (@($scope.available_roots).Count -eq @($scope.roots).Count) { 'OK' } else { 'WARN' }
        Write-Check $level '生效根目录' ($scope.roots -join ', ')
        Write-Check $level '在线根目录' ($scope.available_roots -join ', ')
        Write-Check 'OK' '硬保护目录（含配置排除项）' ($scope.protected_paths -join ', ')
        Write-Check 'OK' '硬保护路径规则' ($scope.protected_patterns -join ', ')
    } catch {
        Write-Check 'FAIL' '实际文件作用域' '无法加载生效配置' '检查 file-scope.json，或运行 .\scripts\init-config.ps1 -ResetScope'
    }
}

function Invoke-Doctor {
    $script:doctorFailures = 0
    $script:doctorWarnings = 0
    Write-Output 'Gemini Local MCP Doctor'
    Write-Output '======================='

    if (-not (Test-Path -LiteralPath $mcpPython -PathType Leaf)) {
        Write-Check 'WARN' 'Python 虚拟环境' '.venv\Scripts\python.exe 不存在' 'python -m venv .venv; .\.venv\Scripts\python -m pip install -r requirements.txt'
    } else {
        $versionText = ''
        $versionOk = $false
        $importOk = $false
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $versionText = ((& $mcpPython -W ignore -c 'import sys; print(sys.version.split()[0])' 2>$null) | Out-String).Trim()
            if ($LASTEXITCODE -eq 0 -and $versionText) {
                $versionOk = [version]$versionText -ge [version]'3.12.0'
            }
            $importOutput = ((& $mcpPython -W ignore -c 'import fastmcp, cryptography, httpx2, send2trash, win32api; print(200)' 2>$null) | Out-String).Trim()
            $importOk = ($LASTEXITCODE -eq 0 -and $importOutput -match '(?m)^200$')
        } catch {} finally {
            $ErrorActionPreference = $prevEap
        }
        if ($versionOk) {
            Write-Check 'OK' 'Python 版本' $versionText
        } else {
            Write-Check 'FAIL' 'Python 版本' '需要 Python 3.12 或更高版本' '使用 Python 3.12+ 重新创建 .venv'
        }
        if ($importOk) { Write-Check 'OK' '核心 Python 包' '导入正常' }
        else { Write-Check 'FAIL' '核心 Python 包' '导入检查失败' '.\.venv\Scripts\python -m pip install -r requirements.txt' }
    }

    $javaPath = $null
    $bundledJava = Find-BundledExecutable $project 'jdk*' 'bin\java.exe'
    if ($bundledJava) {
        $javaPath = $bundledJava.FullName
    } elseif ($env:JAVA_HOME -and (Test-Path -LiteralPath (Join-Path $env:JAVA_HOME 'bin\java.exe') -PathType Leaf)) {
        $javaPath = Join-Path $env:JAVA_HOME 'bin\java.exe'
    } else {
        $javaCommand = Get-Command java.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($javaCommand) { $javaPath = $javaCommand.Source }
    }
    if (-not $javaPath) {
        Write-Check 'WARN' 'Java' '未找到 Java 21+' '将 JDK 21+ 放入 bin\jdk*，或设置 JAVA_HOME'
    } else {
        $javaVersionOk = $false
        $javaVerLabel = '版本满足要求'
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $javaText = ((& $javaPath -version 2>&1) | Out-String)
            $javaMatch = [regex]::Match($javaText, '(?:openjdk|java) version "?(\d+(?:\.[\d._+-]+)*)')
            if ($javaMatch.Success) {
                $majorMatch = [regex]::Match($javaMatch.Groups[1].Value, '^\d+')
                $javaVersionOk = $majorMatch.Success -and [int]$majorMatch.Value -ge 21
                $javaVerLabel = $javaMatch.Groups[1].Value
            }
        } catch {} finally {
            $ErrorActionPreference = $prevEap
        }
        if ($javaVersionOk) { Write-Check 'OK' 'Java' $javaVerLabel }
        else { Write-Check 'FAIL' 'Java' '需要 Java 21 或更高版本' '升级 JAVA_HOME 或 bin\jdk* 中的 JDK' }
    }

    $keycloak = Find-BundledExecutable $project 'keycloak*' 'bin\kc.bat'
    if ($keycloak) { Write-Check 'OK' 'Keycloak' '已找到内置发行包' }
    else { Write-Check 'WARN' 'Keycloak' 'bin\keycloak* 中未找到 kc.bat' '解压 Keycloak 发行包到 bin\keycloak*' }
    $importDir = if ($keycloak) { Join-Path $keycloak.Directory.Parent.FullName 'data\import' }
    foreach ($check in @(@('.private ACL', $private), @('Keycloak data\import ACL', $importDir))) {
        $level = if ($check[1] -and (Test-PrivateDirectoryAcl $check[1])) { 'OK' } else { 'WARN' }
        Write-Check $level $check[0]
    }

    $cloudflared = Join-Path $bin 'cloudflared.exe'
    if (Test-Path -LiteralPath $cloudflared -PathType Leaf) { Write-Check 'OK' 'cloudflared' '已找到 bin\cloudflared.exe' }
    else { Write-Check 'WARN' 'cloudflared' '未找到 bin\cloudflared.exe' '将 cloudflared.exe 放入 bin\' }

    $publicOriginValid = $false
    if ($configLoadError) {
        Write-Check 'FAIL' '配置文件' 'config.json 无法读取' '修复 config.json，或重新运行 scripts\init-config.ps1'
    } elseif (-not (Test-Path -LiteralPath (Join-Path $project 'config.json') -PathType Leaf)) {
        Write-Check 'WARN' '配置文件' 'config.json 尚未初始化' $initConfigCommand
    } else {
        $candidateOrigin = ([string]$config.public_url).Trim()
        $publicOriginValid = (Test-PublicOrigin $candidateOrigin) -and $candidateOrigin -ne $examplePublicUrl
        if ($publicOriginValid) { Write-Check 'OK' 'public_url' 'HTTPS origin 格式有效' }
        else { Write-Check 'WARN' 'public_url' '仍是示例值或格式无效' ($initConfigCommand + ' -BootstrapIdentity') }
    }

    $identityPath = Join-Path $private 'identity-client.json'
    $identity = $null
    if (Test-Path -LiteralPath $identityPath -PathType Leaf) {
        try {
            $identity = Get-Content -Raw -Encoding UTF8 -LiteralPath $identityPath | ConvertFrom-Json
            if ($identity -isnot [pscustomobject]) { throw 'invalid identity file' }
            if ($publicOriginValid) {
                if ([string]$identity.redirect_uri -eq "$($config.public_url.Trim())/auth/callback") {
                    Write-Check 'OK' '身份回调一致性' 'redirect_uri 与 public_url 一致'
                } else {
                    Write-Check 'FAIL' '身份回调一致性' 'redirect_uri 与 public_url 不一致' ($initConfigCommand + ' -PublicUrl <你的HTTPS域名>')
                }
            } else {
                Write-Check 'WARN' '身份回调一致性' 'public_url 无效，暂无法比对' ($initConfigCommand + ' -BootstrapIdentity')
            }
        } catch {
            Write-Check 'FAIL' '身份客户端文件' 'identity-client.json 无法读取' '.\scripts\init-config.ps1 -RotateIdentity'
        }
    } else {
        Write-Check 'WARN' '身份客户端文件' '.private\identity-client.json 不存在' ($initConfigCommand + ' -BootstrapIdentity')
    }

    $tokenItem = Get-Item -LiteralPath $tunnelToken -ErrorAction SilentlyContinue
    if ($tokenItem -and $tokenItem.Length -gt 0) {
        Write-Check 'OK' 'Tunnel 令牌' '.private\tunnel.token 存在且非空'
    } else {
        Write-Check 'WARN' 'Tunnel 令牌' '.private\tunnel.token 缺失或为空' '将 Cloudflare Tunnel 令牌保存到 .private\tunnel.token'
    }
    if (Test-Path -LiteralPath (Join-Path $private 'owner-login.txt') -PathType Leaf) {
        Write-Check 'OK' 'Owner 登录信息' '.private\owner-login.txt 存在'
    } else {
        Write-Check 'WARN' 'Owner 登录信息' '.private\owner-login.txt 不存在' ($initConfigCommand + ' -BootstrapIdentity')
    }

    Show-EffectiveScope

    foreach ($portCheck in @(
        [pscustomobject]@{ Label = 'Identity'; Port = $identityPort },
        [pscustomobject]@{ Label = 'MCP'; Port = $mcpPort },
        [pscustomobject]@{ Label = 'Tunnel metrics'; Port = $metricsPort },
        [pscustomobject]@{ Label = 'HUD'; Port = $monitorPort }
    )) {
        if (Test-PortListening $portCheck.Port) {
            Write-Check 'OK' ("端口 {0}" -f $portCheck.Port) ($portCheck.Label + ' 正在监听')
        } else {
            Write-Check 'WARN' ("端口 {0}" -f $portCheck.Port) ($portCheck.Label + ' 未监听') '.\manage.ps1 -Action start'
        }
    }
    if ((Get-LocalHttpCode "$monitorUrl/api/health") -eq '200') {
        Write-Check 'OK' 'HUD API' '/api/health 可访问'
    } else {
        Write-Check 'WARN' 'HUD API' '/api/health 不可访问' '.\manage.ps1 -Action restart mcp'
    }
    foreach ($svc in $allServices | Where-Object Name -ne 'mcp') {
        $code = Get-LocalHttpCode $svc.Check
        if ($code -eq $svc.Http) { Write-Check 'OK' $svc.Subsystem "HTTP $code" }
        else { Write-Check 'WARN' $svc.Subsystem "HTTP $code" $svc.Repair }
    }
    if (-not (Test-AutostartInstalled)) {
        Write-Check 'WARN' '登录自启' '未注册' '.\manage.ps1 autostart install'
    } else {
        try {
            $xml = & schtasks.exe /Query /TN $autostartTaskName /XML 2>$null
            if ($LASTEXITCODE -ne 0 -or -not (Test-AutostartTarget ([xml]($xml -join [Environment]::NewLine)))) { throw 'target mismatch' }
            Write-Check 'OK' '登录自启' '登录任务指向当前安装目录'
        } catch {
            Write-Check 'WARN' '登录自启' '任务动作、安装目录或登录触发器不匹配' '.\manage.ps1 autostart install'
        }
    }

    Write-Output ('总结: {0} 项失败，{1} 项警告。' -f $script:doctorFailures, $script:doctorWarnings)
}

function Open-Monitor {
    $url = "$monitorUrl/"
    $browsers = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
    )
    $browser = $browsers | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if ($browser) {
        Start-Process -FilePath $browser -ArgumentList @("--app=$url", '--window-size=1280,820') | Out-Null
    } else {
        Start-Process $url | Out-Null
    }
    Write-Output "Opened live monitor: $url"
}

switch ($Action) {
    'status' {
        Show-Status
    }
    'stop' {
        for ($index = $services.Count - 1; $index -ge 0; $index--) {
            Stop-ServiceCleanly $services[$index]
        }
        if ($Service -eq 'all') { Stop-Tray }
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
        Open-Monitor
    }
    'tray' {
        Start-Tray
        Write-Output 'Tray host started (or was already running).'
    }
    'doctor' {
        Invoke-Doctor
    }
    'logs' {
        Show-ServiceLogs
    }
    'autostart' {
        Set-Autostart $AutostartMode
    }
}
