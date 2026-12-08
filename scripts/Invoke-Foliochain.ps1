#!/usr/bin/env pwsh
<#
.SYNOPSIS
Runs a command with the Claude API key from Bitwarden in its environment, and only in its environment.

.DESCRIPTION
Usage: scripts/Invoke-Foliochain.ps1 [-ItemName <name>] <command> [args...]

Reads the key from the password field of the Bitwarden Login item (default foliochain/ANTHROPIC_API_KEY) and starts
<command> as a separate process whose environment is the caller's plus ANTHROPIC_API_KEY and minus BW_SESSION.
Arguments after <command> pass through unchanged; -ItemName is recognised only before <command> and must start with
foliochain/. The launcher exits
with the command's exit code. The calling session's environment is not changed, and the key is never printed,
passed as a process argument or written to a file.
A command that resolves to a batch file (.cmd/.bat) is started through cmd.exe and only with arguments that cmd.exe
cannot reinterpret (letters, digits, spaces and _ . , : / \ @ + = ~ -); otherwise nothing is started.

.EXAMPLE
pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task1

.EXAMPLE
pwsh scripts/Invoke-Foliochain.ps1 docker compose up
#>

# No param block on purpose: declared parameters would capture the command's own options by prefix (-I, -c, ...).
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
. (Join-Path $PSScriptRoot 'Foliochain.Bitwarden.ps1')

$itemName = $script:DefaultItemName
$commandLine = @($args)
if ($commandLine.Count -ge 2 -and $commandLine[0] -eq '-ItemName') {
    $itemName = [string]$commandLine[1]
    $commandLine = @($commandLine | Select-Object -Skip 2)
}
if ($commandLine.Count -eq 0 -or [string]::IsNullOrWhiteSpace($itemName) -or [string]::IsNullOrEmpty([string]$commandLine[0])) {
    Write-Error -Message @'
foliochain: no command given.
Usage: scripts/Invoke-Foliochain.ps1 [-ItemName <name>] <command> [args...]
Example: scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task1
'@ -ErrorAction Continue
    exit 2
}

function Start-WithKey {
    param([Parameter(Mandatory)][AllowEmptyString()][string[]]$CommandLine, [Parameter(Mandatory)][string]$Key)
    $path = Resolve-FoliochainCommand -Name $CommandLine[0]
    if (-not $path) { throw (New-FoliochainError "command '$($CommandLine[0])' was not found; nothing was started.") }

    $arguments = @($CommandLine | Select-Object -Skip 1 | ForEach-Object { [string]$_ })
    $startInfo = New-FoliochainStartInfo -Path $path -Arguments $arguments -What "command '$($CommandLine[0])'"
    $startInfo.UseShellExecute = $false
    $startInfo.Environment['ANTHROPIC_API_KEY'] = $Key
    $null = $startInfo.Environment.Remove('BW_SESSION')

    $process = $null
    try {
        try { $process = Start-FoliochainProcess -StartInfo $startInfo }
        catch [System.ComponentModel.Win32Exception] { throw (New-FoliochainError "command '$($CommandLine[0])' could not be started.") }
        if (-not $process) { throw (New-FoliochainError "command '$($CommandLine[0])' could not be started.") }
        Wait-FoliochainProcess -Process $process
        $process.ExitCode
    }
    finally {
        # After Ctrl+C the command got the signal too; give it time to shut down before it is killed.
        if ($process) {
            if (-not $process.HasExited -and -not $process.WaitForExit(10000)) { $process.Kill($true) }
            $process.Dispose()
        }
    }
}

$finished = $false
try {
    Assert-FoliochainItemName $itemName
    $bw = Initialize-Bitwarden
    $item = Find-KeyItem -Bw $bw -ItemName $itemName
    if (-not $item) {
        throw (New-FoliochainError "Bitwarden item '$itemName' was not found. Store the key first: scripts/Set-AnthropicKey.ps1")
    }
    $key = Get-ItemPassword -Item $item -What 'bw list items'
    $key = if ($key) { $key.Trim() }
    if (-not $key) {
        throw (New-FoliochainError "Bitwarden item '$itemName' has an empty password. Store the key again: scripts/Set-AnthropicKey.ps1")
    }

    $exitCode = Start-WithKey -CommandLine $commandLine -Key $key
    $finished = $true
    exit $exitCode
}
catch {
    $finished = $true
    Write-FoliochainError $_
    exit 1
}
finally {
    # A stop (Ctrl+C) skips catch; without this, pwsh -File would exit 0.
    if (-not $finished) {
        [Console]::Error.WriteLine('foliochain: stopped.')
        exit 130
    }
}
