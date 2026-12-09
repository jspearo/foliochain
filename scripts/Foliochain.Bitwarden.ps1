# Shared helpers for Set-AnthropicKey.ps1, Invoke-Foliochain.ps1 and Test-FoliochainBitwarden.ps1.
# Dot-sourced, not run directly.
#
# Secret handling rules this file keeps:
# - The calling session's environment is never changed: no $env: writes. A BW_SESSION obtained by unlocking and
#   the API key go only into the environment block of the process being started (ProcessStartInfo.Environment).
# - Secrets never go into process arguments; item data reaches bw through stdin only.
# - bw output is captured and never written to a file. It is never printed, except the ids and revision dates of
#   duplicate items, which Select-ItemToKeep lists (Set-AnthropicKey.ps1 -RemoveDuplicates, task2/stack.ps1 repair)
#   so that Jano can choose the one to keep.
# - A batch file (.cmd/.bat, such as the bw.cmd that npm installs on Windows) is started explicitly through cmd.exe
#   and only with arguments that cmd.exe cannot reinterpret; see New-FoliochainStartInfo.
# - Error messages are fixed texts; they never include bw output or exception messages that could quote it.

$script:DefaultItemName = 'foliochain/ANTHROPIC_API_KEY'
$script:AnthropicKeyUrl = 'https://console.anthropic.com/settings/keys'
$script:ItemNamePrefix = 'foliochain/'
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

function Select-FoliochainExecutable {
    # Picks the program to start from the PATH matches of a command name, given in PATH order, or $null. On Windows
    # only .exe, .com, .cmd and .bat files can be started (npm also installs an extensionless sh script and a .ps1
    # next to bw.cmd), and with -PreferNative an .exe or .com wins over a batch file. Elsewhere the first match wins.
    param([AllowEmptyCollection()][string[]]$Path = @(), [switch]$PreferNative, [bool]$Windows = $IsWindows)
    if (-not $Windows) { return $Path | Select-Object -First 1 }
    $native = @($Path | Where-Object { [System.IO.Path]::GetExtension($_) -in '.exe', '.com' })
    if ($PreferNative -and $native.Count -gt 0) { return $native[0] }
    $Path | Where-Object { [System.IO.Path]::GetExtension($_) -in '.exe', '.com', '.cmd', '.bat' } | Select-Object -First 1
}

function Resolve-FoliochainCommand {
    # The path of the program to start for a command name (or path), or $null when there is none.
    param([Parameter(Mandatory)][string]$Name, [switch]$PreferNative)
    $paths = @(Get-Command -Name $Name -CommandType Application -All -ErrorAction SilentlyContinue | ForEach-Object Source)
    Select-FoliochainExecutable -Path $paths -PreferNative:$PreferNative
}

function New-FoliochainStartInfo {
    # A ProcessStartInfo that starts $Path with $Arguments as separate arguments.
    # A batch file (.cmd/.bat, e.g. npm's bw.cmd) is not a program: Windows runs it through cmd.exe, which expands
    # %VAR% (even inside quotes) and treats " & | < > ^ ( ) as syntax, so the usual argument quoting does not keep
    # argument boundaries and can run something else. A batch file is therefore started explicitly as
    # cmd.exe /d /v:off /s /c ""<path>" "<arg>" ...", which keeps stdin, the environment block and the exit code,
    # and only with a path and arguments that cmd.exe and the program behind the shim read back unchanged;
    # anything else stops before the start.
    param(
        [Parameter(Mandatory)][string]$Path,
        [AllowEmptyCollection()][AllowEmptyString()][string[]]$Arguments = @(),
        [Parameter(Mandatory)][string]$What
    )
    if ([System.IO.Path]::GetExtension($Path) -notin '.cmd', '.bat') {
        $startInfo = [System.Diagnostics.ProcessStartInfo]::new($Path)
        foreach ($argument in $Arguments) { $startInfo.ArgumentList.Add($argument) }
        return $startInfo
    }
    $unsafe = $Path -match '["%!^\p{Cc}]'
    foreach ($argument in $Arguments) {
        if ($argument -cnotmatch '^[A-Za-z0-9 _.,:/\\@+=~-]*$' -or $argument.EndsWith('\')) { $unsafe = $true }
    }
    if ($unsafe) {
        throw (New-FoliochainError ("$What was not started: '$([System.IO.Path]::GetFileName($Path))' is a batch file, which " +
                'runs through cmd.exe, and its path or arguments contain characters that cmd.exe would interpret. ' +
                'Use a native .exe, or arguments with only letters, digits, spaces and _ . , : / \ @ + = ~ - (not ending in \).'))
    }
    $line = (@($Path) + @($Arguments) | ForEach-Object { "`"$_`"" }) -join ' '
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new($(if ($env:ComSpec) { $env:ComSpec } else { 'cmd.exe' }))
    $startInfo.Arguments = "/d /v:off /s /c `"$line`""
    $startInfo
}

function Assert-FoliochainItemName {
    # Only items named foliochain/<something> may be read, written or trashed, so that a mistyped -ItemName cannot
    # overwrite the password of an unrelated vault item (or trash its namesakes). Case-sensitive, like the name match.
    param([AllowEmptyString()][string]$ItemName)
    if (-not $ItemName.StartsWith($script:ItemNamePrefix, [System.StringComparison]::Ordinal) -or
        $ItemName.Length -le $script:ItemNamePrefix.Length) {
        throw (New-FoliochainError ("Bitwarden item name '$ItemName' is not allowed; it must start with " +
                "'$($script:ItemNamePrefix)' so that no other vault item is touched. Nothing was changed."))
    }
}

function Resolve-Bw {
    $path = Resolve-FoliochainCommand -Name 'bw' -PreferNative
    if (-not $path) {
        throw (New-FoliochainError 'Bitwarden CLI (bw) is not on PATH. Install it (https://bitwarden.com/help/cli/) and run bw login once.')
    }
    $path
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
    $allArguments = @($Arguments) + @(if (-not $Interactive) { '--nointeractive' })
    $startInfo = New-FoliochainStartInfo -Path $Bw.Path -Arguments $allArguments -What "bw $($Arguments[0])"
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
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
    # is set only when this script unlocked the vault (a caller's BW_SESSION is inherited by bw anyway). -Command
    # names the command to run again in the messages (default: this script).
    param([string]$Command)
    $again = if ($Command) { "run $Command again" } else { 'run this script again' }
    $bw = @{ Path = (Resolve-Bw); Session = $null }

    $status = Invoke-Bw -Bw $bw -Arguments @('status')
    if ($status.ExitCode -ne 0) { throw (New-FoliochainError "bw status failed (exit code $($status.ExitCode)).") }
    $parsed = ConvertFrom-BwJson -Text $status.Output -What 'bw status'
    $state = if ($parsed -is [System.Collections.IDictionary]) { $parsed['status'] }
    switch ($state) {
        'unlocked' { return $bw }
        'unauthenticated' { throw (New-FoliochainError "Bitwarden CLI is not logged in. Run bw login once, then $again.") }
        'locked' { }
        default { throw (New-FoliochainError 'bw status returned an unknown vault status.') }
    }

    Write-Host 'Bitwarden vault is locked; bw will ask for your master password.'
    $unlock = Invoke-Bw -Bw $bw -Arguments @('unlock', '--raw') -Interactive
    $session = if ($unlock.Output) { $unlock.Output.Trim() }
    if ($unlock.ExitCode -ne 0 -or -not $session) {
        $retry = if ($Command) { " Nothing was started; $again." } else { '' }
        throw (New-FoliochainError "Bitwarden unlock failed or was cancelled.$retry")
    }
    $bw.Session = $session
    $bw
}

function Find-KeyItems {
    # Every item whose name is exactly $ItemName (bw --search is fuzzy, so its results are filtered here).
    param([Parameter(Mandatory)][hashtable]$Bw, [Parameter(Mandatory)][string]$ItemName)
    $output = Invoke-BwChecked -Bw $Bw -Arguments @('list', 'items', '--search', $ItemName) -What 'list items'
    $items = ConvertFrom-BwJson -Text $output -What 'bw list items'
    if ($items -isnot [System.Collections.IList]) { throw (New-FoliochainError 'bw returned malformed output for bw list items.') }
    , @(foreach ($item in $items) {
            if ($item -isnot [System.Collections.IDictionary]) { throw (New-FoliochainError 'bw returned malformed output for bw list items.') }
            if ($item['name'] -is [string] -and $item['name'] -ceq $ItemName) {
                # Ids are GUIDs; anything else is not a bw item (and could not be shown or passed on safely).
                if ($item['id'] -isnot [string] -or $item['id'] -cnotmatch '^[A-Za-z0-9-]+$') {
                    throw (New-FoliochainError 'bw returned malformed output for bw list items.')
                }
                $item
            }
        })
}

function Get-DuplicateMessage {
    param([Parameter(Mandatory)][int]$Count, [Parameter(Mandatory)][string]$ItemName)
    "Bitwarden has $Count items named '$ItemName'; nothing was changed. Run scripts/Set-AnthropicKey.ps1 " +
    '-RemoveDuplicates: it asks which item to keep, stores the key in it and moves the others to the trash.'
}

function Assert-LoginItem {
    param([Parameter(Mandatory)][System.Collections.IDictionary]$Item, [Parameter(Mandatory)][string]$ItemName)
    if ($Item['type'] -ne $script:BwLoginItemType) {
        throw (New-FoliochainError "Bitwarden item '$ItemName' is not a Login item; the key must be in the password field of a Login item.")
    }
}

function Find-KeyItem {
    # Returns the one item whose name is exactly $ItemName, or $null. More than one exact match is an error.
    param([Parameter(Mandatory)][hashtable]$Bw, [Parameter(Mandatory)][string]$ItemName)
    $matched = Find-KeyItems -Bw $Bw -ItemName $ItemName
    if ($matched.Count -gt 1) { throw (New-FoliochainError (Get-DuplicateMessage -Count $matched.Count -ItemName $ItemName)) }
    if ($matched.Count -eq 0) { return $null }
    Assert-LoginItem -Item $matched[0] -ItemName $ItemName
    $matched[0]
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
    param([Parameter(Mandatory)][object[]]$Items, [Parameter(Mandatory)][string]$ItemName)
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

function Save-KeyItem {
    # Stores $Key in the password field of $Existing (a Login item from bw list items) or, without it, of a new Login
    # item named $ItemName, then reads the item back and compares. Returns @{ Id; Action = 'created' | 'updated' }.
    # A new item takes the fields every item type shares (notes, custom fields, folder, organization, collections,
    # favorite, reprompt) from -CarryOver, e.g. an item of another type that it replaces.
    param(
        [Parameter(Mandatory)][hashtable]$Bw,
        [Parameter(Mandatory)][string]$ItemName,
        [Parameter(Mandatory)][string]$Key,
        [System.Collections.IDictionary]$Existing,
        [System.Collections.IDictionary]$CarryOver
    )
    Assert-FoliochainItemName $ItemName
    if ($Existing) {
        $null = Get-ItemPassword -Item $Existing -What 'bw list items'
        $Existing['login']['password'] = $Key
        $null = Invoke-BwChecked -Bw $Bw -Arguments @('edit', 'item', $Existing['id']) -StdIn (ConvertTo-BwPayload $Existing) -What 'update the item'
        $itemId = $Existing['id']
        $action = 'updated'
    }
    else {
        $newItem = [ordered]@{
            type = $script:BwLoginItemType
            name = $ItemName
            notes = $null
            favorite = $false
            fields = @()
            login = [ordered]@{ uris = @(); username = $null; password = $Key; totp = $null }
            reprompt = 0
            organizationId = $null
            collectionIds = $null
            folderId = $null
        }
        if ($CarryOver) {
            foreach ($field in 'notes', 'favorite', 'fields', 'reprompt', 'organizationId', 'collectionIds', 'folderId') {
                if ($CarryOver.Contains($field) -and $null -ne $CarryOver[$field]) { $newItem[$field] = $CarryOver[$field] }
            }
        }
        $created = Invoke-BwChecked -Bw $Bw -Arguments @('create', 'item') -StdIn (ConvertTo-BwPayload $newItem) -What 'create the item'
        $createdItem = ConvertFrom-BwJson -Text $created -What 'bw create item'
        $itemId = if ($createdItem -is [System.Collections.IDictionary]) { $createdItem['id'] }
        if ($itemId -isnot [string] -or -not $itemId) { throw (New-FoliochainError 'bw returned malformed output for bw create item.') }
        $action = 'created'
    }

    $readback = Invoke-BwChecked -Bw $Bw -Arguments @('get', 'item', $itemId) -What 'read the item back'
    $stored = Get-ItemPassword -Item (ConvertFrom-BwJson -Text $readback -What 'bw get item') -What 'bw get item'
    if ($stored -cne $Key) {
        throw (New-FoliochainError "The key read back from Bitwarden item '$ItemName' does not match the input. Run this script again.")
    }
    @{ Id = $itemId; Action = $action }
}

function Get-AnthropicKey {
    # The Claude API key (trimmed) from the password field of the Login item $ItemName, for a vault that
    # Initialize-Bitwarden opened. A missing item or an empty password stops with a message that names the one
    # command that fixes it. The key is returned only to the caller; it is never printed.
    param([Parameter(Mandatory)][hashtable]$Bw, [string]$ItemName = $script:DefaultItemName)
    Assert-FoliochainItemName $ItemName
    $store = "pwsh scripts/Set-AnthropicKey.ps1 (get a key at $($script:AnthropicKeyUrl))"
    $item = Find-KeyItem -Bw $Bw -ItemName $ItemName
    if (-not $item) {
        throw (New-FoliochainError "Bitwarden item '$ItemName' was not found. Store the key first: $store")
    }
    $key = Get-ItemPassword -Item $item -What 'bw list items'
    $key = if ($key) { $key.Trim() }
    if (-not $key) {
        throw (New-FoliochainError "Bitwarden item '$ItemName' has an empty password. Store the key again: $store")
    }
    $key
}
