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
$pythonw = Join-Path $project '.venv\Scripts\pythonw.exe'
$mcpScript = Join-Path $project 'server.py'
$identityLauncher = Join-Path $project 'start-identity.ps1'
$trayScript = Join-Path $project 'tray_host.py'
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
    $config = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $project 'config.example.json') | ConvertFrom-Json
}
$publicOrigin = if ($Action -in @('start', 'restart')) { Get-PublicOrigin $config } else { $null }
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
        Wrappers     = @('cmd.exe', 'powershell.exe', 'pwsh.exe')
        Arguments    = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $identityLauncher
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
        Port         = $metricsPort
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
    if (-not $bound.Count) { return $null }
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
    if (-not $running -or -not $running.OwnerPid) { return }
    $ownerPid = [int]$running.OwnerPid
    $listenerPid = if ($running.ProcessId) { [int]$running.ProcessId } else { 0 }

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
    $maxBytes = 10MB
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
    public static extern IntPtr FindWindowW(string lpClassName, IntPtr lpWindowName);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern bool PostMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
}
'@
        Add-Type -TypeDefinition $source -Language CSharp
    }
    return [GeminiLocalMcpTrayNative]::FindWindowW('GeminiLocalMcpTrayWnd', [IntPtr]::Zero)
}

function Get-TrayProcesses {
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -in @('python.exe', 'pythonw.exe') -and $_.CommandLine -and
        $_.CommandLine.IndexOf($trayScript, [StringComparison]::OrdinalIgnoreCase) -ge 0
    })
}

function Test-TrayRunning {
    if ((Find-TrayWindow) -ne [IntPtr]::Zero) { return $true }
    return (Get-TrayProcesses).Count -gt 0
}

function Stop-Tray {
    if (-not (Test-TrayRunning)) { return }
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
            if (-not (Test-TrayRunning)) { return }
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
    if (-not (Test-Path -LiteralPath $trayScript -PathType Leaf)) { return }
    if (Test-TrayRunning) { return }
    $trayPython = if (Test-Path -LiteralPath $pythonw -PathType Leaf) { $pythonw } else { $mcpPython }
    if (-not (Test-Path -LiteralPath $trayPython -PathType Leaf)) {
        throw 'Python was not found in .venv\Scripts.'
    }
    Start-Process -FilePath $trayPython -ArgumentList ('"{0}"' -f $trayScript) -WorkingDirectory $project -WindowStyle Hidden | Out-Null
    Start-Sleep -Milliseconds 250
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

function Show-Status {
    $rows = @()
    foreach ($svc in $services) {
        $listener = Find-ServiceProcess $svc
        $detail = if (-not $listener) { 'Stopped' } elseif ($listener.OwnerPid) { 'Running' } else { 'Port in use' }
        if ($listener -and $listener.OwnerPid -and $svc.Name -eq 'mcp') {
            if ((Get-LocalHttpCode "$monitorUrl/api/state") -eq '200') {
                $detail = "Running (HUD :$monitorPort)"
            }
        }
        if ($listener -and $listener.OwnerPid -and $svc.Name -eq 'tunnel') {
            try {
                $readyJson = (& $curlExe -s --max-time 2 --noproxy '*' $svc.Check) | ConvertFrom-Json
                if ($null -ne $readyJson.readyConnections) { $detail = "Running ($($readyJson.readyConnections) conns)" }
            } catch {}
        }
        $rows += [pscustomobject]@{
            Service   = $svc.Name
            Port      = $svc.Port
            ProcessId = if ($listener) { $listener.ProcessId } else { $null }
            Status    = $detail
        }
    }
    $trayRunning = Test-TrayRunning
    $rows += [pscustomobject]@{
        Service   = 'tray'
        Port      = $null
        ProcessId = $null
        Status    = if ($trayRunning) { 'Running' } else { 'Stopped' }
    }
    $rows
}

function Show-ServiceLogs {
    $selected = @(if ($Service -eq 'all') { $allServices } else { $allServices | Where-Object { $_.Name -eq $Service } })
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
                Rotate-ServiceLog $svc.Name
                if (-not (Test-Path -LiteralPath $svc.Exe -PathType Leaf)) {
                    throw "Could not find $($svc.Exe)."
                }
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
                if ($listener -and $listener.OwnerPid) { $ready = $true; break }
                Start-Sleep -Milliseconds 350
            } while ([DateTime]::UtcNow -lt $deadline)
            if (-not $ready) {
                throw "$($svc.Name) did not become ready (last HTTP=$lastCode). See logs in .private."
            }
        }
    } catch {
        for ($index = $launched.Count - 1; $index -ge 0; $index--) {
            try {
                if (-not $launched[$index].HasExited) { Stop-ProcessTree $launched[$index].Id -Force }
            } catch {
                Write-Warning $_.Exception.Message
            }
        }
        throw
    }

    if (-not $NoTray -and [Environment]::UserInteractive -and (Test-Path -LiteralPath $trayScript -PathType Leaf)) {
        Start-Tray
    }
    Show-Status
}

function Write-Check([string]$Level, [string]$Label, [string]$Detail, [string]$Fix) {
    $color = if ($Level -eq 'OK') { 'Green' } elseif ($Level -eq 'WARN') { 'Yellow' } else { 'Red' }
    Write-Host ("[{0}] {1} - {2}" -f $Level, $Label, $Detail) -ForegroundColor $color
    if ($Fix) { Write-Host ("      修复: {0}" -f $Fix) -ForegroundColor DarkGray }
    if ($Level -eq 'FAIL') { $script:doctorFailures++ }
    if ($Level -eq 'WARN') { $script:doctorWarnings++ }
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
        $publicOriginValid = Test-PublicOrigin $candidateOrigin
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
            Write-Check 'FAIL' '身份客户端文件' 'identity-client.json 无法读取' ($initConfigCommand + ' -BootstrapIdentity -Force')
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

    $scopePath = Join-Path $project 'file-scope.json'
    if (-not (Test-Path -LiteralPath $scopePath -PathType Leaf)) {
        Write-Check 'WARN' '文件作用域' 'file-scope.json 不存在' '.\scripts\init-config.ps1 -PublicUrl <你的HTTPS域名>'
    } else {
        try {
            $scope = Get-Content -Raw -Encoding UTF8 -LiteralPath $scopePath | ConvertFrom-Json
            $roots = @()
            if ($scope.mode -eq 'all_drives') {
                $roots = @($scope.default_root)
            } elseif ($scope.roots) {
                foreach ($root in @($scope.roots)) {
                    if ($root -is [string]) { $roots += $root }
                    elseif ($root.path) { $roots += [string]$root.path }
                }
            } elseif ($scope.default_root) {
                $roots = @($scope.default_root)
            }
            if (-not $roots.Count) {
                Write-Check 'WARN' '文件作用域' '未配置可检查的根目录' '.\scripts\init-config.ps1 -PublicUrl <你的HTTPS域名> -Force'
            } else {
                $online = 0
                foreach ($root in $roots) {
                    $expanded = [Environment]::ExpandEnvironmentVariables([string]$root)
                    if ($expanded -and (Test-Path -LiteralPath $expanded -PathType Container)) { $online++ }
                }
                if ($online -eq $roots.Count) { Write-Check 'OK' '文件作用域' '配置的根目录当前在线' }
                else { Write-Check 'WARN' '文件作用域' '至少一个配置根目录当前离线' '检查 file-scope.json 中的根目录或重新初始化' }
            }
        } catch {
            Write-Check 'FAIL' '文件作用域' 'file-scope.json 无法读取' '重新运行 scripts\init-config.ps1 -Force'
        }
    }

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
    if ((Get-LocalHttpCode "$monitorUrl/api/state") -eq '200') {
        Write-Check 'OK' 'HUD API' '/api/state 可访问'
    } else {
        Write-Check 'WARN' 'HUD API' '/api/state 不可访问' '.\manage.ps1 -Action restart mcp'
    }
    if (Test-AutostartInstalled) { Write-Check 'OK' '开机自启' "$autostartTaskName 已注册" }
    else { Write-Check 'WARN' '开机自启' "$autostartTaskName 未注册" '.\manage.ps1 -Action autostart install' }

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
