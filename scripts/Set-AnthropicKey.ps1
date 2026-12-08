#!/usr/bin/env pwsh
<#
.SYNOPSIS
Stores the Claude API key in Bitwarden (Login item, password field) from a hidden prompt.

.DESCRIPTION
Creates the item on the first run and updates it on later runs, then reads it back to check it. The key is never
printed, passed as a process argument or written to a file, and the calling session's environment is not changed.
Needs the Bitwarden CLI (bw) logged in once with bw login; a locked vault is unlocked interactively.

When more than one item has the name, the script stops before any write unless -RemoveDuplicates is given.

.PARAMETER ItemName
Name of the Bitwarden item. Default: foliochain/ANTHROPIC_API_KEY. It must start with foliochain/, so that no other
vault item can be overwritten or trashed; anything else stops before bw is started.

.PARAMETER RemoveDuplicates
When more than one item has the name: list them (id and last change only), ask which one to keep, store the key in
it and read it back, then move the others to the Bitwarden trash and check that exactly that one is left. With at
most one item it does the same as a run without the switch, so it is safe to run again after a partial failure.

.EXAMPLE
pwsh scripts/Set-AnthropicKey.ps1

.EXAMPLE
pwsh scripts/Set-AnthropicKey.ps1 -RemoveDuplicates
#>
param(
    [ValidateNotNullOrEmpty()]
    [string]$ItemName = 'foliochain/ANTHROPIC_API_KEY',
    [switch]$RemoveDuplicates
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
. (Join-Path $PSScriptRoot 'Foliochain.Bitwarden.ps1')

function Read-HiddenKey {
    $secure = Read-Host -Prompt 'Paste the Claude API key (input is hidden)' -AsSecureString
    [System.Net.NetworkCredential]::new('', $secure).Password
}

$finished = $false
try {
    Assert-FoliochainItemName $ItemName
    $bw = Initialize-Bitwarden

    Write-Host 'Get a Claude API key at https://console.anthropic.com/settings/keys'
    $key = Read-HiddenKey
    $key = if ($key) { $key.Trim() }
    if (-not $key) { throw (New-FoliochainError 'No key entered; nothing was stored.') }

    $null = Invoke-BwChecked -Bw $bw -Arguments @('sync') -What 'sync the vault'
    $duplicates = @()
    if ($RemoveDuplicates) {
        $matched = Find-KeyItems -Bw $bw -ItemName $ItemName
        $existing = if ($matched.Count -gt 1) { Select-ItemToKeep -Items $matched -ItemName $ItemName } elseif ($matched.Count -eq 1) { $matched[0] }
        if ($existing) {
            Assert-LoginItem -Item $existing -ItemName $ItemName
            $duplicates = @($matched | Where-Object { $_['id'] -cne $existing['id'] })
        }
    }
    else {
        $existing = Find-KeyItem -Bw $bw -ItemName $ItemName
    }

    $saved = Save-KeyItem -Bw $bw -ItemName $ItemName -Key $key -Existing $existing
    $itemId = $saved.Id

    # Duplicates go only after the kept item holds the key and was read back, so a failed cleanup never loses the
    # key; running with -RemoveDuplicates again finishes it.
    foreach ($duplicate in $duplicates) {
        $null = Invoke-BwChecked -Bw $bw -Arguments @('delete', 'item', $duplicate['id']) -What 'move a duplicate item to the trash'
    }
    if ($duplicates.Count -gt 0) {
        $left = Find-KeyItems -Bw $bw -ItemName $ItemName
        if ($left.Count -ne 1 -or $left[0]['id'] -cne $itemId) {
            throw (New-FoliochainError "Bitwarden still has $($left.Count) items named '$ItemName' after the cleanup. Run scripts/Set-AnthropicKey.ps1 -RemoveDuplicates again.")
        }
    }

    $removed = if ($duplicates.Count -gt 0) { " $($duplicates.Count) duplicate item(s) moved to the trash." }
    Write-Host "Bitwarden item '$ItemName' $($saved.Action); the key was read back and matches.$removed"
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
        [Console]::Error.WriteLine('foliochain: stopped; the key may not have been stored.')
        exit 130
    }
}
