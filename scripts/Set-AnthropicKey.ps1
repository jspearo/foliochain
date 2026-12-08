#!/usr/bin/env pwsh
<#
.SYNOPSIS
Stores the Claude API key in Bitwarden (Login item, password field) from a hidden prompt.

.DESCRIPTION
Creates the item on the first run and updates it on later runs, then reads it back to check it. The key is never
printed, passed as a process argument or written to a file, and the calling session's environment is not changed.
Needs the Bitwarden CLI (bw) logged in once with bw login; a locked vault is unlocked interactively.

.PARAMETER ItemName
Name of the Bitwarden item. Default: foliochain/ANTHROPIC_API_KEY.

.EXAMPLE
pwsh scripts/Set-AnthropicKey.ps1
#>
param(
    [ValidateNotNullOrEmpty()]
    [string]$ItemName = 'foliochain/ANTHROPIC_API_KEY'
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
    $bw = Initialize-Bitwarden

    Write-Host 'Get a Claude API key at https://console.anthropic.com/settings/keys'
    $key = Read-HiddenKey
    $key = if ($key) { $key.Trim() }
    if (-not $key) { throw (New-FoliochainError 'No key entered; nothing was stored.') }

    $null = Invoke-BwChecked -Bw $bw -Arguments @('sync') -What 'sync the vault'
    $existing = Find-KeyItem -Bw $bw -ItemName $ItemName

    if ($existing) {
        $null = Get-ItemPassword -Item $existing -What 'bw list items'
        $existing['login']['password'] = $key
        $null = Invoke-BwChecked -Bw $bw -Arguments @('edit', 'item', $existing['id']) -StdIn (ConvertTo-BwPayload $existing) -What 'update the item'
        $itemId = $existing['id']
        $action = 'updated'
    }
    else {
        $newItem = [ordered]@{
            type = $script:BwLoginItemType
            name = $ItemName
            notes = $null
            favorite = $false
            fields = @()
            login = [ordered]@{ uris = @(); username = $null; password = $key; totp = $null }
            reprompt = 0
            organizationId = $null
            collectionIds = $null
            folderId = $null
        }
        $created = Invoke-BwChecked -Bw $bw -Arguments @('create', 'item') -StdIn (ConvertTo-BwPayload $newItem) -What 'create the item'
        $createdItem = ConvertFrom-BwJson -Text $created -What 'bw create item'
        $itemId = if ($createdItem -is [System.Collections.IDictionary]) { $createdItem['id'] }
        if ($itemId -isnot [string] -or -not $itemId) { throw (New-FoliochainError 'bw returned malformed output for bw create item.') }
        $action = 'created'
    }

    $readback = Invoke-BwChecked -Bw $bw -Arguments @('get', 'item', $itemId) -What 'read the item back'
    $stored = Get-ItemPassword -Item (ConvertFrom-BwJson -Text $readback -What 'bw get item') -What 'bw get item'
    if ($stored -cne $key) {
        throw (New-FoliochainError "The key read back from Bitwarden item '$ItemName' does not match the input. Run this script again.")
    }

    Write-Host "Bitwarden item '$ItemName' $action; the key was read back and matches."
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
