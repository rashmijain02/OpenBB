#requires -Version 7.0
<#
.SYNOPSIS
  Installs (or removes / reports) the per-user "OpenBB LLM tunnel" task.

.DESCRIPTION
  The Docker host reaches LiteLLM (loopback-only on this PC) through a reverse
  ssh tunnel: <docker-host> 127.0.0.1:<RemotePort> -> this PC 127.0.0.1:<LocalPort>.
  This script registers a per-user Scheduled Task that runs run-llm-tunnel.ps1
  hidden at logon and every 5 minutes (never starting a second instance while
  one runs). No admin rights are needed. It never starts, stops or restarts
  LiteLLM. Log: %LOCALAPPDATA%\OpenBB\llm-tunnel.log
  The task runs a copy of the runner in %LOCALAPPDATA%\OpenBB\llm-tunnel\, so
  it keeps working after the checkout it was installed from is deleted.

.EXAMPLE
  pwsh -File install-llm-tunnel.ps1
  pwsh -File install-llm-tunnel.ps1 -Status
  pwsh -File install-llm-tunnel.ps1 -Uninstall
#>
[CmdletBinding(DefaultParameterSetName = 'Install')]
param(
    [Parameter(ParameterSetName = 'Install')][string]$SshHost = $(if ($env:OPENBB_DEPLOY_HOST) { $env:OPENBB_DEPLOY_HOST } else { 'openbb-host' }),
    [Parameter(ParameterSetName = 'Install')][int]$RemotePort = 14000,
    [Parameter(ParameterSetName = 'Install')][int]$LocalPort = 4000,
    [Parameter(ParameterSetName = 'Uninstall')][switch]$Uninstall,
    [Parameter(ParameterSetName = 'Status')][switch]$Status
)

$ErrorActionPreference = 'Stop'
$taskName = 'OpenBB LLM tunnel'
$logFile = Join-Path $env:LOCALAPPDATA 'OpenBB\llm-tunnel.log'
$forwardPattern = '-R 127\.0\.0\.1:\d+:127\.0\.0\.1:\d+'

function Get-TunnelTask {
    Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
}

# The task runs a per-user copy of the runner, never the checkout's file, so
# deleting the checkout or worktree it was installed from cannot break it (#1484).
function Get-StableRunnerDir {
    Join-Path $env:LOCALAPPDATA 'OpenBB\llm-tunnel'
}

function Install-TunnelRunner {
    param(
        [string]$Source = (Join-Path $PSScriptRoot 'run-llm-tunnel.ps1'),
        [string]$Destination = (Get-StableRunnerDir)
    )
    if (-not (Test-Path -LiteralPath $Source)) { throw "Missing $Source" }
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    $target = Join-Path $Destination 'run-llm-tunnel.ps1'
    Copy-Item -LiteralPath $Source -Destination $target -Force
    $target
}

function Get-TunnelArguments {
    param(
        [Parameter(Mandatory)][string]$Runner,
        [Parameter(Mandatory)][string]$SshHost,
        [Parameter(Mandatory)][int]$RemotePort,
        [Parameter(Mandatory)][int]$LocalPort
    )
    '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass ' +
        "-File `"$Runner`" -SshHost `"$SshHost`" -RemotePort $RemotePort -LocalPort $LocalPort"
}

# The tunnel's own ssh client, matched by its -R loopback forward (never LiteLLM).
function Get-TunnelSsh {
    Get-CimInstance Win32_Process -Filter "Name = 'ssh.exe'" |
        Where-Object { $_.CommandLine -match $forwardPattern }
}

# Dot-sourced (tests): load the functions only; never install or report.
if ($MyInvocation.InvocationName -eq '.') { return }

if ($Status) {
    $task = Get-TunnelTask
    if (-not $task) {
        Write-Host "Task '$taskName' is not installed."
        exit 1
    }
    $info = Get-ScheduledTaskInfo -TaskName $taskName
    Write-Host "Task '$taskName': state=$($task.State) lastRun=$($info.LastRunTime) lastResult=$($info.LastTaskResult)"
    $running = @(Get-TunnelSsh)
    if ($running.Count -gt 0) {
        Write-Host "Tunnel ssh process: running (PID $($running.ProcessId -join ','))"
    } else {
        Write-Host 'Tunnel ssh process: not running'
    }
    if (Test-Path $logFile) {
        Write-Host "Last log lines ($logFile):"
        Get-Content $logFile -Tail 5
    }
    exit 0
}

if ($Uninstall) {
    if (Get-TunnelTask) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        Write-Host "Removed task '$taskName'."
    } else {
        Write-Host "Task '$taskName' is not installed."
    }
    Get-TunnelSsh | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    $stable = Get-StableRunnerDir
    if (Test-Path -LiteralPath $stable) {
        try {
            Remove-Item -LiteralPath $stable -Recurse -Force
            Write-Host "Removed the runner copy in $stable."
        } catch {
            Write-Warning "Could not remove $stable; delete it by hand."
        }
    }
    exit 0
}

$runner = Install-TunnelRunner
$pwsh = (Get-Command pwsh.exe).Source
$arguments = Get-TunnelArguments -Runner $runner -SshHost $SshHost -RemotePort $RemotePort -LocalPort $LocalPort

$action = New-ScheduledTaskAction -Execute $pwsh -Argument $arguments
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($logon, $repeat) `
    -Settings $settings -Principal $principal -Force `
    -Description 'Reverse ssh tunnel exposing local LiteLLM to the OpenBB Docker host (loopback only).' |
    Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Installed task '$taskName' (host=$SshHost, remote 127.0.0.1:$RemotePort -> local 127.0.0.1:$LocalPort)."
Write-Host "Log: $logFile. Check with: pwsh -File `"$PSCommandPath`" -Status"
