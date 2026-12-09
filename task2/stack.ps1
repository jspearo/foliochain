#!/usr/bin/env pwsh
<#
.SYNOPSIS
Starts, stops or resets the task 2 runtime: Postgres with the fictional demo month, and LangFlow.

.DESCRIPTION
up (the default) takes the database passwords from Bitwarden (creating the items with random passwords on the first
run) and the Claude API key (stored with scripts/Set-AnthropicKey.ps1), starts the stack with docker compose
(LangFlow in a new container on every run), hands the API key and the read-only password to LangFlow over docker
exec stdin, sets the role passwords and waits until Postgres accepts the read-only login and LangFlow answers, sets
the LangFlow variables FOLIOCHAIN_MODEL (default claude-sonnet-5-5) and TASK2_READONLY_DATABASE_URL, checks that the
task 2 flow is loaded, then prints the URLs and the flow name. stop stops the containers and keeps the data; reset removes the
containers and volumes so that the next up loads the demo month again. stop and reset need no Bitwarden.
repair fixes the Bitwarden items that make up stop (duplicates, an item that is not a Login item, an item without
a usable password) and needs no Docker; it asks only which duplicate to keep, and changes nothing when the items are
fine.

Needs PowerShell 7 and Docker Desktop (not for repair); up and repair also need the Bitwarden CLI (bw), logged in once with bw login.
Passwords and the API key never appear in a process argument, the output or a file. See task2/README.md and
task2/langflow/README.md.

.PARAMETER Action
up, stop, reset or repair. Default: up.

.PARAMETER ReadyTimeoutSeconds
How long up waits for Postgres and LangFlow to become ready. Default: 300.

.EXAMPLE
pwsh task2/stack.ps1

.EXAMPLE
pwsh task2/stack.ps1 stop
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('up', 'stop', 'reset', 'repair')]
    [string]$Action = 'up',
    [ValidateRange(1, 3600)]
    [int]$ReadyTimeoutSeconds = 300
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
. (Join-Path $PSScriptRoot '../scripts/Foliochain.Bitwarden.ps1')
. (Join-Path $PSScriptRoot 'Foliochain.Stack.ps1')

$finished = $false
try {
    Assert-Pwsh7
    if ($Action -eq 'repair') {
        Invoke-StackRepair
        $finished = $true
        exit 0
    }
    $stack = @{
        Project = Get-StackProject
        ComposeFile = Join-Path $PSScriptRoot 'docker-compose.yml'
        FlowFile = Join-Path $PSScriptRoot 'langflow/flow.json'
        Docker = Resolve-Docker
    }
    switch ($Action) {
        'up' {
            $null = Resolve-Bw
            Invoke-StackUp -Stack $stack -ReadyTimeoutSeconds $ReadyTimeoutSeconds
        }
        'stop' { Invoke-StackStop -Stack $stack }
        'reset' { Invoke-StackReset -Stack $stack }
    }
    $finished = $true
    exit 0
}
catch {
    $finished = $true
    Write-FoliochainError $_
    exit 1
}
finally {
    # A stop (Ctrl+C) skips catch; without this, pwsh -File would exit 0.
    if (-not $finished) {
        [Console]::Error.WriteLine("foliochain: stopped; $Action may be incomplete. Run it again.")
        exit 130
    }
}
