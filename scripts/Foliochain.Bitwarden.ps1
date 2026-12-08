# Shared helpers for Set-AnthropicKey.ps1 and Invoke-Foliochain.ps1. Dot-sourced, not run directly.
#
# Secret handling rules this file keeps:
# - The calling session's environment is never changed: no $env: writes. A BW_SESSION obtained by unlocking and
#   the API key go only into the environment block of the process being started (ProcessStartInfo.Environment).
# - Secrets never go into process arguments; item data reaches bw through stdin only.
# - bw output is captured, never printed, and never written to a file.
# - Error messages are fixed texts; they never include bw output or exception messages that could quote it.

$script:DefaultItemName = 'foliochain/ANTHROPIC_API_KEY'
$script:BwLoginItemType = 1

function New-FoliochainError {
    param([Parameter(Mandatory)][string]$Message)
    $exception = [System.Exception]::new($Message)
    $exception.Data['Foliochain'] = $true
    $exception
}

function Write-FoliochainError {
    # Prints only messages this code wrote itself; anything else could quote a bw response or a secret.
    param([Parameter(Mandatory)][System.Management.Automation.ErrorRecord]$ErrorRecord)
    $exception = $ErrorRecord.Exception
    if ($exception.Data['Foliochain']) {
        $text = $exception.Message
    }
    else {
        $text = "unexpected error ($($exception.GetType().FullName)); no details are shown because they could contain a secret."
    }
    Write-Error -Message "foliochain: $text" -ErrorAction Continue
}

function Test-FoliochainStop {
    param([Parameter(Mandatory)][System.Management.Automation.ErrorRecord]$ErrorRecord)
    $ErrorRecord.Exception -is [System.Management.Automation.PipelineStoppedException] -or
    $ErrorRecord.Exception -is [System.OperationCanceledException]
}

function Start-FoliochainProcess {
    # The one place that starts processes (bw and the launched command); tests replace it.
    param([Parameter(Mandatory)][System.Diagnostics.ProcessStartInfo]$StartInfo)
    [System.Diagnostics.Process]::Start($StartInfo)
}

function Wait-FoliochainProcess {
    # Polls so that PowerShell can stop the script (Ctrl+C) between waits.
    param([Parameter(Mandatory)][System.Diagnostics.Process]$Process)
    while (-not $Process.WaitForExit(200)) { }
    $Process.WaitForExit()
}

function Resolve-Bw {
    $command = Get-Command -Name 'bw' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) {
        throw (New-FoliochainError 'Bitwarden CLI (bw) is not on PATH. Install it (https://bitwarden.com/help/cli/) and run bw login once.')
    }
    $command.Source
}

function Invoke-Bw {
    # Runs bw with captured stdout/stderr (never printed). -StdIn sends data through stdin. -Interactive leaves
    # stdin and stderr on the console so that bw can prompt (bw unlock asks for the master password on stderr).
    param(
        [Parameter(Mandatory)][hashtable]$Bw,
        [Parameter(Mandatory)][string[]]$Arguments,
        [string]$StdIn,
        [switch]$Interactive
    )
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new($Bw.Path)
    foreach ($argument in $Arguments) { $startInfo.ArgumentList.Add($argument) }
    if (-not $Interactive) { $startInfo.ArgumentList.Add('--nointeractive') }
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = -not $Interactive
    $startInfo.RedirectStandardInput = -not $Interactive
    if ($Bw.Session) { $startInfo.Environment['BW_SESSION'] = $Bw.Session }

    $process = Start-FoliochainProcess -StartInfo $startInfo
    if (-not $process) { throw (New-FoliochainError "could not start bw $($Arguments[0]).") }
    try {
        $errorTask = if (-not $Interactive) { $process.StandardError.ReadToEndAsync() }
        $outputTask = $process.StandardOutput.ReadToEndAsync()
        if (-not $Interactive) {
            if ($PSBoundParameters.ContainsKey('StdIn')) { $process.StandardInput.Write($StdIn) }
            $process.StandardInput.Close()
        }
        Wait-FoliochainProcess -Process $process
        $output = $outputTask.GetAwaiter().GetResult()
        if ($errorTask) { $null = $errorTask.GetAwaiter().GetResult() }
        @{ ExitCode = $process.ExitCode; Output = $output }
    }
    finally {
        if (-not $process.HasExited) { $process.Kill($true) }
        $process.Dispose()
    }
}

function Invoke-BwChecked {
    # Like Invoke-Bw, but a non-zero exit stops the script with a message that names only the step.
    param(
        [Parameter(Mandatory)][hashtable]$Bw,
        [Parameter(Mandatory)][string[]]$Arguments,
        [Parameter(Mandatory)][string]$What,
        [string]$StdIn
    )
    $bwArgs = @{ Bw = $Bw; Arguments = $Arguments }
    if ($PSBoundParameters.ContainsKey('StdIn')) { $bwArgs.StdIn = $StdIn }
    $result = Invoke-Bw @bwArgs
    if ($result.ExitCode -ne 0) {
        throw (New-FoliochainError "bw failed to $What (exit code $($result.ExitCode)).")
    }
    $result.Output
}

function ConvertFrom-BwJson {
    param([AllowEmptyString()][string]$Text, [Parameter(Mandatory)][string]$What)
    try {
        if ([string]::IsNullOrWhiteSpace($Text)) { throw 'empty' }
        , ($Text | ConvertFrom-Json -AsHashtable -NoEnumerate -Depth 50)
    }
    catch {
        throw (New-FoliochainError "bw returned malformed output for $What.")
    }
}

function Initialize-Bitwarden {
    # Checks the prerequisites in order and unlocks the vault if needed. Returns @{ Path; Session } where Session
    # is set only when this script unlocked the vault (a caller's BW_SESSION is inherited by bw anyway).
    $bw = @{ Path = (Resolve-Bw); Session = $null }

    $status = Invoke-Bw -Bw $bw -Arguments @('status')
    if ($status.ExitCode -ne 0) { throw (New-FoliochainError "bw status failed (exit code $($status.ExitCode)).") }
    $parsed = ConvertFrom-BwJson -Text $status.Output -What 'bw status'
    $state = if ($parsed -is [System.Collections.IDictionary]) { $parsed['status'] }
    switch ($state) {
        'unlocked' { return $bw }
        'unauthenticated' { throw (New-FoliochainError 'Bitwarden CLI is not logged in. Run bw login once, then run this script again.') }
        'locked' { }
        default { throw (New-FoliochainError 'bw status returned an unknown vault status.') }
    }

    Write-Host 'Bitwarden vault is locked; bw will ask for your master password.'
    $unlock = Invoke-Bw -Bw $bw -Arguments @('unlock', '--raw') -Interactive
    $session = if ($unlock.Output) { $unlock.Output.Trim() }
    if ($unlock.ExitCode -ne 0 -or -not $session) {
        throw (New-FoliochainError 'Bitwarden unlock failed or was cancelled.')
    }
    $bw.Session = $session
    $bw
}

function Find-KeyItem {
    # Returns the one item whose name is exactly $ItemName, or $null. bw --search is fuzzy, so its results are
    # filtered here; more than one exact match is an error.
    param([Parameter(Mandatory)][hashtable]$Bw, [Parameter(Mandatory)][string]$ItemName)
    $output = Invoke-BwChecked -Bw $Bw -Arguments @('list', 'items', '--search', $ItemName) -What 'list items'
    $items = ConvertFrom-BwJson -Text $output -What 'bw list items'
    if ($items -isnot [System.Collections.IList]) { throw (New-FoliochainError 'bw returned malformed output for bw list items.') }
    $matched = @(foreach ($item in $items) {
            if ($item -isnot [System.Collections.IDictionary]) { throw (New-FoliochainError 'bw returned malformed output for bw list items.') }
            if ($item['name'] -is [string] -and $item['name'] -ceq $ItemName) { $item }
        })
    if ($matched.Count -gt 1) {
        throw (New-FoliochainError "Bitwarden has $($matched.Count) items named '$ItemName'. Delete the extra ones so that exactly one remains.")
    }
    if ($matched.Count -eq 0) { return $null }
    $item = $matched[0]
    if ($item['id'] -isnot [string] -or -not $item['id']) { throw (New-FoliochainError 'bw returned malformed output for bw list items.') }
    if ($item['type'] -ne $script:BwLoginItemType) {
        throw (New-FoliochainError "Bitwarden item '$ItemName' is not a Login item; the key must be in the password field of a Login item.")
    }
    $item
}

function Get-ItemPassword {
    # The password field of a Login item, or $null when the item has none. Malformed item data is an error.
    param([Parameter(Mandatory)]$Item, [Parameter(Mandatory)][string]$What)
    if ($Item -isnot [System.Collections.IDictionary]) { throw (New-FoliochainError "bw returned malformed output for $What.") }
    $login = $Item['login']
    if ($login -isnot [System.Collections.IDictionary]) { throw (New-FoliochainError "bw returned malformed output for $What.") }
    $password = $login['password']
    if ($null -ne $password -and $password -isnot [string]) { throw (New-FoliochainError "bw returned malformed output for $What.") }
    $password
}

function ConvertTo-BwPayload {
    # bw create/edit expect base64-encoded JSON; it is passed on stdin, never as an argument.
    param([Parameter(Mandatory)][System.Collections.IDictionary]$Item)
    $json = $Item | ConvertTo-Json -Depth 50 -Compress
    [System.Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($json))
}
