Describe "OpenBB LLM tunnel installer (#1484)" {
    BeforeAll {
        $RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
        $Installer = Join-Path $RepoRoot "deploy\docker\windows\install-llm-tunnel.ps1"
        # Belt and braces: every live task/process command throws if reached.
        foreach ($live in "Register-ScheduledTask", "Start-ScheduledTask", "Stop-ScheduledTask",
            "Unregister-ScheduledTask", "Get-ScheduledTask", "Get-ScheduledTaskInfo",
            "Get-CimInstance", "Stop-Process") {
            Mock $live { throw "live command reached in a test" }
        }
        # Dot-sourcing an installer without the guard would register a real task.
        $guard = "if (`$MyInvocation.InvocationName -eq '.') { return }"
        if (-not (Select-String -LiteralPath $Installer -SimpleMatch $guard -Quiet)) {
            throw "install-llm-tunnel.ps1 has no dot-source guard; refusing to load it"
        }
        . $Installer
    }

    It "copies the runner to a stable per-user folder and returns the copy" {
        $source = Join-Path $TestDrive "checkout\run-llm-tunnel.ps1"
        New-Item -ItemType Directory -Force -Path (Split-Path $source) | Out-Null
        Set-Content -LiteralPath $source -Value "# runner v1"
        $destination = Join-Path $TestDrive "LocalAppData\OpenBB\llm-tunnel"

        $copy = Install-TunnelRunner -Source $source -Destination $destination

        $copy | Should Be (Join-Path $destination "run-llm-tunnel.ps1")
        (Get-Content -LiteralPath $copy -Raw).Trim() | Should Be "# runner v1"
    }

    It "keeps working after the source checkout is deleted and refreshes on reinstall" {
        $source = Join-Path $TestDrive "worktree\run-llm-tunnel.ps1"
        New-Item -ItemType Directory -Force -Path (Split-Path $source) | Out-Null
        Set-Content -LiteralPath $source -Value "# runner v1"
        $destination = Join-Path $TestDrive "stable"
        $copy = Install-TunnelRunner -Source $source -Destination $destination

        Set-Content -LiteralPath $source -Value "# runner v2"
        Install-TunnelRunner -Source $source -Destination $destination | Out-Null
        Remove-Item -LiteralPath (Split-Path $source) -Recurse -Force

        Test-Path -LiteralPath $copy | Should Be $true
        (Get-Content -LiteralPath $copy -Raw).Trim() | Should Be "# runner v2"
    }

    It "refuses a missing runner" {
        { Install-TunnelRunner -Source (Join-Path $TestDrive "missing.ps1") -Destination (Join-Path $TestDrive "x") } |
            Should Throw "Missing"
    }

    It "registers the stable copy, never the checkout path" {
        $stable = Join-Path $TestDrive "stable\run-llm-tunnel.ps1"

        $arguments = Get-TunnelArguments -Runner $stable -SshHost "docker-host.example" -RemotePort 14000 -LocalPort 4000

        $arguments | Should Match ([regex]::Escape("-File `"$stable`""))
        $arguments | Should Not Match ([regex]::Escape((Split-Path -Parent $Installer)))
        $arguments | Should Match "-RemotePort 14000 -LocalPort 4000"
    }

    It "defaults the stable folder to LOCALAPPDATA\OpenBB\llm-tunnel" {
        Get-StableRunnerDir | Should Be (Join-Path $env:LOCALAPPDATA "OpenBB\llm-tunnel")
    }
}
