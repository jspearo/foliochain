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
Name of the Bitwarden item. Default: foliochain/ANTHROPIC_API_KEY.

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

function Read-ItemChoice {
    param([Parameter(Mandatory)][int]$Count)
    Read-Host -Prompt "Number of the item to keep (1-$Count; Enter cancels)"
}

function Format-RevisionDate {
    # bw gives an ISO date, which ConvertFrom-Json turns into a DateTime; anything else is not shown.
    param($Value)
    if ($Value -is [datetime]) { return $Value.ToUniversalTime().ToString('yyyy-MM-dd HH:mm') + ' UTC' }
    'unknown'
}

function Select-ItemToKeep {
    # Lists the duplicates by id and last change (never their contents) and returns the one Jano picks.
    param([Parameter(Mandatory)][object[]]$Items)
    Write-Host "Bitwarden has $($Items.Count) items named '$ItemName':"
    for ($i = 0; $i -lt $Items.Count; $i++) {
        $kind = if ($Items[$i]['type'] -eq $script:BwLoginItemType) { 'Login item' } else { 'not a Login item' }
        Write-Host "  [$($i + 1)] id $($Items[$i]['id']), last changed $(Format-RevisionDate $Items[$i]['revisionDate']), $kind"
    }
    $choice = [string](Read-ItemChoice -Count $Items.Count)
    $number = 0
    if (-not [int]::TryParse($choice.Trim(), [ref]$number) -or $number -lt 1 -or $number -gt $Items.Count) {
        throw (New-FoliochainError 'No item was selected; nothing was changed.')
    }
    $Items[$number - 1]
}

$finished = $false
try {
    $bw = Initialize-Bitwarden

    Write-Host 'Get a Claude API key at https://console.anthropic.com/settings/keys'
    $key = Read-HiddenKey
    $key = if ($key) { $key.Trim() }
    if (-not $key) { throw (New-FoliochainError 'No key entered; nothing was stored.') }

    $null = Invoke-BwChecked -Bw $bw -Arguments @('sync') -What 'sync the vault'
    $duplicates = @()
    if ($RemoveDuplicates) {
        $matched = Find-KeyItems -Bw $bw -ItemName $ItemName
        $existing = if ($matched.Count -gt 1) { Select-ItemToKeep -Items $matched } elseif ($matched.Count -eq 1) { $matched[0] }
        if ($existing) {
            Assert-LoginItem -Item $existing -ItemName $ItemName
            $duplicates = @($matched | Where-Object { $_['id'] -cne $existing['id'] })
        }
    }
    else {
        $existing = Find-KeyItem -Bw $bw -ItemName $ItemName
    }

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
    Write-Host "Bitwarden item '$ItemName' $action; the key was read back and matches.$removed"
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
