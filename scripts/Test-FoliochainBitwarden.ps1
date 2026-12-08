#!/usr/bin/env pwsh
<#
.SYNOPSIS
Checks the Bitwarden scripts end to end against the real vault and the real bw, with a fictional key only.

.DESCRIPTION
Runs, with the bw on PATH (a native bw.exe, or npm's bw.cmd, which is started through cmd.exe):
1. the prerequisite checks, including bw unlock --raw when the vault is locked, whose session must work for
   every later bw call;
2. storing a fictional key in a new throw-away Login item named foliochain/selftest-<random>, then storing a second
   fictional key in it, each read back and compared, the same way Set-AnthropicKey.ps1 does;
3. scripts/Invoke-Foliochain.ps1 -ItemName <that item> with a child that checks that it got exactly the second key
   and no BW_SESSION, and exits 42, which the launcher must pass on;
4. moving the item to the Bitwarden trash and checking that no item with its name is left.

The real API key item is never read or changed, and no key is printed, passed as a process argument or written to a
file. The only prompt is bw's own master password prompt when the vault is locked. On success it prints one line
that starts with "foliochain self-test passed" and exits 0; otherwise it exits non-zero.

.EXAMPLE
pwsh scripts/Test-FoliochainBitwarden.ps1
#>

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
. (Join-Path $PSScriptRoot 'Foliochain.Bitwarden.ps1')

$ChildSuccessCode = 42

function New-FictionalKey { "sk-ant-fictional-selftest-$([guid]::NewGuid().ToString('n'))" }

function Get-KeyHash {
    param([Parameter(Mandatory)][string]$Key)
    [System.Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData([System.Text.Encoding]::UTF8.GetBytes($Key)))
}

function Invoke-LauncherCheck {
    # Runs the real launcher in a new pwsh with a child that checks the key by its SHA-256, so that not even the
    # fictional key is a process argument. A session from this script's unlock goes into the launcher's environment
    # block only, as a caller's BW_SESSION would; the launcher must remove it for the child.
    param([Parameter(Mandatory)][hashtable]$Bw, [Parameter(Mandatory)][string]$ItemName, [Parameter(Mandatory)][string]$Key)
    $pwsh = [System.Environment]::ProcessPath
    $check = "if (Test-Path env:BW_SESSION) { exit 12 }; " +
    "`$k = [string]`$env:ANTHROPIC_API_KEY; " +
    "`$h = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes(`$k))); " +
    "if (`$h -cne '$(Get-KeyHash $Key)') { exit 11 }; exit $ChildSuccessCode"
    $arguments = @('-NoProfile', '-NonInteractive', '-File', (Join-Path $PSScriptRoot 'Invoke-Foliochain.ps1'),
        '-ItemName', $ItemName, $pwsh, '-NoProfile', '-NonInteractive', '-Command', $check)
    $startInfo = New-FoliochainStartInfo -Path $pwsh -Arguments $arguments -What 'the launcher'
    $startInfo.UseShellExecute = $false
    $null = $startInfo.Environment.Remove('ANTHROPIC_API_KEY')
    if ($Bw.Session) { $startInfo.Environment['BW_SESSION'] = $Bw.Session }

    $process = Start-FoliochainProcess -StartInfo $startInfo
    if (-not $process) { throw (New-FoliochainError 'the launcher could not be started.') }
    try {
        Wait-FoliochainProcess -Process $process
        $exitCode = $process.ExitCode
    }
    finally {
        if (-not $process.HasExited) { $process.Kill($true) }
        $process.Dispose()
    }
    switch ($exitCode) {
        $ChildSuccessCode { return }
        11 { throw (New-FoliochainError 'the launcher started the child without the stored key.') }
        12 { throw (New-FoliochainError 'the launcher passed BW_SESSION on to the child.') }
        default { throw (New-FoliochainError "the launcher exited with $exitCode instead of the child's exit code $ChildSuccessCode.") }
    }
}

function Remove-TestItem {
    # Moves every item named $ItemName to the trash and checks that none is left. Returns $true on success; it never
    # throws, so that it can run in finally without hiding the original error.
    param([Parameter(Mandatory)][hashtable]$Bw, [Parameter(Mandatory)][string]$ItemName)
    try {
        foreach ($item in (Find-KeyItems -Bw $Bw -ItemName $ItemName)) {
            $null = Invoke-BwChecked -Bw $Bw -Arguments @('delete', 'item', $item['id']) -What 'move the test item to the trash'
        }
        (Find-KeyItems -Bw $Bw -ItemName $ItemName).Count -eq 0
    }
    catch {
        $false
    }
}

$itemName = "foliochain/selftest-$([guid]::NewGuid().ToString('n'))"
$finished = $false
try {
    $bw = Initialize-Bitwarden
    $bwName = [System.IO.Path]::GetFileName($bw.Path)
    $bwKind = if ([System.IO.Path]::GetExtension($bw.Path) -in '.cmd', '.bat') { "batch file $bwName through cmd.exe" } else { $bwName }
    $unlocked = if ($bw.Session) { 'unlocked by bw unlock --raw' } else { 'already unlocked' }

    $null = Invoke-BwChecked -Bw $bw -Arguments @('sync') -What 'sync the vault'
    if ((Find-KeyItems -Bw $bw -ItemName $itemName).Count -ne 0) {
        throw (New-FoliochainError "Bitwarden already has an item named '$itemName'; nothing was changed.")
    }

    $cleaned = $false
    try {
        $created = Save-KeyItem -Bw $bw -ItemName $itemName -Key (New-FictionalKey)
        if ($created.Action -ne 'created') { throw (New-FoliochainError 'the first store did not create the test item.') }

        $key = New-FictionalKey
        $updated = Save-KeyItem -Bw $bw -ItemName $itemName -Key $key -Existing (Find-KeyItem -Bw $bw -ItemName $itemName)
        if ($updated.Action -ne 'updated' -or $updated.Id -cne $created.Id) {
            throw (New-FoliochainError 'the second store did not update the test item.')
        }

        Invoke-LauncherCheck -Bw $bw -ItemName $itemName -Key $key
    }
    finally {
        $cleaned = Remove-TestItem -Bw $bw -ItemName $itemName
        if (-not $cleaned) {
            [Console]::Error.WriteLine("foliochain: the test item '$itemName' could not be moved to the trash; it holds only a fictional key.")
        }
    }
    if (-not $cleaned) { throw (New-FoliochainError 'the self-test could not remove its test item.') }

    Write-Host ("foliochain self-test passed: bw ($bwKind, vault $unlocked) stored, updated and read back a fictional key; " +
        "the launcher passed it to its child without BW_SESSION and returned the child's exit code; the test item was moved to the trash.")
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
        [Console]::Error.WriteLine('foliochain: stopped; the self-test did not finish.')
        exit 130
    }
}
