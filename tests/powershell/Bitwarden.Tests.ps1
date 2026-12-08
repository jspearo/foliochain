# Pester 5 tests for scripts/Set-AnthropicKey.ps1, scripts/Invoke-Foliochain.ps1 and scripts/Test-FoliochainBitwarden.ps1.
# They use a fake bw (fake_bw.py), a fake child (fake_child.py) and fictional values only: no Bitwarden, no network.
# Run alone: pwsh -NoProfile -Command "Invoke-Pester -Path tests/powershell"

BeforeAll {
    $script:Root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
    $script:SetKey = Join-Path $Root 'scripts/Set-AnthropicKey.ps1'
    $script:Launcher = Join-Path $Root 'scripts/Invoke-Foliochain.ps1'
    $script:SelfTest = Join-Path $Root 'scripts/Test-FoliochainBitwarden.ps1'
    $script:FakeBw = Join-Path $PSScriptRoot 'fake_bw.py'
    $script:FakeChild = Join-Path $PSScriptRoot 'fake_child.py'
    $script:Python = if ($env:FOLIOCHAIN_TEST_PYTHON) { $env:FOLIOCHAIN_TEST_PYTHON } else {
        (Get-Command python3, python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    }

    $script:ItemName = 'foliochain/ANTHROPIC_API_KEY'
    $script:FakeKey = 'sk-ant-fictional-0123456789-test-only'
    $script:FakeSession = 'fictional-bw-session-abcdef'
    $script:CallerSession = 'fictional-caller-session-987654'

    # Makes Start-FoliochainProcess (and the other helpers) exist so they can be mocked; the scripts dot-source
    # the same file, and Pester's mock takes precedence over their copy.
    . (Join-Path $Root 'scripts/Foliochain.Bitwarden.ps1')
    function Read-HiddenKey { }
    function Read-ItemChoice { param([int]$Count) }

    function Get-EnvSnapshot {
        $variables = [System.Environment]::GetEnvironmentVariables()
        ($variables.Keys | Sort-Object | ForEach-Object { "$_=$($variables[$_])" }) -join "`n"
    }

    function New-LoginItem {
        param([string]$Name = $ItemName, $Password = $FakeKey, [string]$Id = 'item-existing', [int]$Type = 1)
        @{
            id = $Id; type = $Type; name = $Name; revisionDate = '2026-11-01T10:00:00.000Z'
            login = @{ username = $null; password = $Password; uris = @() }
        }
    }

    function New-FakeShim {
        # A batch-file shim <Name>.cmd in $Dir that runs the Python script with the given leading arguments, like
        # the bw.cmd npm installs. On Linux it is an executable sh script with that name, which the cmd.exe emulation
        # below runs directly.
        param([string]$Dir, [string]$Name, [string[]]$Target)
        $path = Join-Path $Dir "$Name.cmd"
        if ($IsWindows) {
            $quoted = (@($Python) + $Target | ForEach-Object { "`"$_`"" }) -join ' '
            Set-Content -Path $path -Value "@$quoted %*" -Encoding ascii
        }
        else {
            $quoted = (@($Python) + $Target | ForEach-Object { "'$_'" }) -join ' '
            Set-Content -Path $path -Value "#!/bin/sh`nexec $quoted `"`$@`"" -Encoding ascii -NoNewline
            # Not chmod: PATH may already hold only the fake bw.
            [System.IO.File]::SetUnixFileMode($path, [System.IO.UnixFileMode]'UserRead, UserWrite, UserExecute')
        }
        $path
    }

    function ConvertFrom-CmdLine {
        # Splits the cmd.exe /d /v:off /s /c ""<path>" "<arg>" ..." line New-FoliochainStartInfo builds into what
        # cmd.exe runs. It accepts only that exact form, so a change in the quoting fails the tests.
        param([string]$CommandLine)
        $prefix = '/d /v:off /s /c "'
        $CommandLine | Should -BeLike "$prefix*`""
        $inner = $CommandLine.Substring($prefix.Length, $CommandLine.Length - $prefix.Length - 1)
        $tokens = @([regex]::Matches($inner, '"([^"%]*)"') | ForEach-Object { $_.Groups[1].Value })
        (($tokens | ForEach-Object { "`"$_`"" }) -join ' ') | Should -BeExactly $inner
        , $tokens
    }

    function New-FakeBw {
        # Creates a fake bw on a fresh PATH (which then holds nothing else) with the given scenario.
        param(
            [string]$Status = 'unlocked',
            [string]$Unlock = 'ok',
            [string[]]$Fail = @(),
            [string]$Readback = 'match',
            [object[]]$Items = @(),
            [string]$ListOutput = $null,
            [string]$Delete = 'ok',
            [switch]$Missing,
            [switch]$Shim
        )
        $dir = Join-Path $TestDrive ([guid]::NewGuid().ToString('n'))
        $null = New-Item -ItemType Directory -Path $dir
        $script:StatePath = Join-Path $dir 'state.json'
        $state = [ordered]@{
            status = $Status; unlock = $Unlock; session = $FakeSession; fail = @($Fail); readback = $Readback
            items = @($Items); list_output = $(if ($PSBoundParameters.ContainsKey('ListOutput')) { $ListOutput }); next_id = 0; calls = @()
            delete = $Delete
        }
        $state | ConvertTo-Json -Depth 10 | Set-Content -Path $StatePath -Encoding utf8NoBOM
        $script:ShimPath = $null
        if ($Shim) {
            # Only bw.cmd: on Windows it is what PATH lookup finds; on Linux the test mocks the lookup to return it.
            $script:ShimPath = New-FakeShim -Dir $dir -Name 'bw' -Target @($FakeBw, $StatePath)
        }
        elseif (-not $Missing) {
            if ($IsWindows) {
                Set-Content -Path (Join-Path $dir 'bw.cmd') -Value "@`"$Python`" `"$FakeBw`" `"$StatePath`" %*" -Encoding ascii
            }
            else {
                $wrapper = Join-Path $dir 'bw'
                Set-Content -Path $wrapper -Value "#!/bin/sh`nexec '$Python' '$FakeBw' '$StatePath' `"`$@`"" -Encoding ascii -NoNewline
                chmod +x $wrapper
            }
        }
        $env:PATH = $dir
    }

    function Get-BwState { Get-Content -Raw -Path $StatePath | ConvertFrom-Json -AsHashtable }
    function Get-BwCalls { @((Get-BwState).calls | ForEach-Object { $_.args -join ' ' }) }
    function Set-BwState {
        param([hashtable]$Changes)
        $state = Get-BwState
        foreach ($name in $Changes.Keys) { $state[$name] = $Changes[$name] }
        $state | ConvertTo-Json -Depth 10 | Set-Content -Path $StatePath -Encoding utf8NoBOM
    }

    function Invoke-Script {
        # Runs a script in this session (as Jano would with & or pwsh -File) and checks, through the process-start
        # seam, that the session's environment is unchanged before and after every process start.
        param([string]$Path, $Arguments = @())
        if ($null -eq $Arguments) { $Arguments = @() }
        $script:Before = Get-EnvSnapshot
        $script:EnvChangedDuringRun = 0
        $script:Started = [System.Collections.Generic.List[object]]::new()
        $output = & $Path @Arguments *>&1 | ForEach-Object { "$_" }
        [pscustomobject]@{
            ExitCode = $LASTEXITCODE
            Output = ($output -join "`n")
            EnvUnchangedAfter = ((Get-EnvSnapshot) -ceq $Before)
        }
    }

    function Assert-NoLeak {
        param($Result, [string[]]$Secrets = @($FakeKey, $FakeSession, $CallerSession))
        $Result.EnvUnchangedAfter | Should -BeTrue -Because 'the calling session environment must not change'
        $EnvChangedDuringRun | Should -Be 0 -Because 'the environment must not change while bw or the child runs'
        $argumentText = ($Started | ForEach-Object { "$($_.FileName) $($_.Arguments -join ' ') $($_.CommandLine)" }) -join "`n"
        if (Test-Path $StatePath) { $argumentText += "`n" + ((Get-BwCalls) -join "`n") }
        foreach ($secret in $Secrets) {
            $argumentText | Should -Not -BeLike "*$secret*" -Because 'secrets never go into process arguments'
            $Result.Output | Should -Not -BeLike "*$secret*" -Because 'secrets never appear in the output'
        }
    }

    function Read-ChildReport { Get-Content -Raw -Path $ChildReport | ConvertFrom-Json -AsHashtable }
}

Describe 'Bitwarden scripts' {
    BeforeEach {
        $script:SavedPath = $env:PATH
        $script:SavedSession = $env:BW_SESSION
        $script:SavedKey = $env:ANTHROPIC_API_KEY
        $env:ANTHROPIC_API_KEY = $null
        $env:BW_SESSION = $null
        $script:StatePath = Join-Path $TestDrive 'none.json'
        $script:ChildReport = Join-Path $TestDrive "child-$([guid]::NewGuid().ToString('n')).json"

        Mock Start-FoliochainProcess {
            $Started.Add([pscustomobject]@{
                    FileName = $StartInfo.FileName
                    Arguments = @($StartInfo.ArgumentList)
                    CommandLine = $StartInfo.Arguments
                    Session = $StartInfo.Environment['BW_SESSION']
                    Key = $StartInfo.Environment['ANTHROPIC_API_KEY']
                })
            if ((Get-EnvSnapshot) -cne $Before) { $script:EnvChangedDuringRun++ }
            $process = [System.Diagnostics.Process]::Start($StartInfo)
            if ((Get-EnvSnapshot) -cne $Before) { $script:EnvChangedDuringRun++ }
            $process
        }
        Mock Read-HiddenKey { $FakeKey }
        Mock Read-ItemChoice { throw 'unexpected selection prompt' }

        if (-not $IsWindows) {
            # Linux has no cmd.exe: run what the cmd.exe line names, with the start info's environment, stdin and
            # output redirection, so the batch-file path is checked end to end apart from cmd.exe itself.
            Mock Start-FoliochainProcess {
                $Started.Add([pscustomobject]@{
                        FileName = $StartInfo.FileName
                        Arguments = @($StartInfo.ArgumentList)
                        CommandLine = $StartInfo.Arguments
                        Session = $StartInfo.Environment['BW_SESSION']
                        Key = $StartInfo.Environment['ANTHROPIC_API_KEY']
                    })
                $StartInfo.ArgumentList.Count | Should -Be 0
                $tokens = ConvertFrom-CmdLine $StartInfo.Arguments
                $emulated = [System.Diagnostics.ProcessStartInfo]::new($tokens[0])
                foreach ($token in ($tokens | Select-Object -Skip 1)) { $emulated.ArgumentList.Add($token) }
                $emulated.Environment.Clear()
                foreach ($name in $StartInfo.Environment.Keys) { $emulated.Environment[$name] = $StartInfo.Environment[$name] }
                $emulated.UseShellExecute = $StartInfo.UseShellExecute
                $emulated.RedirectStandardInput = $StartInfo.RedirectStandardInput
                $emulated.RedirectStandardOutput = $StartInfo.RedirectStandardOutput
                $emulated.RedirectStandardError = $StartInfo.RedirectStandardError
                $emulated.StandardOutputEncoding = $StartInfo.StandardOutputEncoding
                if ((Get-EnvSnapshot) -cne $Before) { $script:EnvChangedDuringRun++ }
                $process = [System.Diagnostics.Process]::Start($emulated)
                if ((Get-EnvSnapshot) -cne $Before) { $script:EnvChangedDuringRun++ }
                $process
            } -ParameterFilter { $StartInfo.FileName -eq 'cmd.exe' }
        }
    }

    AfterEach {
        $env:PATH = $SavedPath
        $env:BW_SESSION = $SavedSession
        $env:ANTHROPIC_API_KEY = $SavedKey
    }

    Describe 'Prerequisites of <Name>' -ForEach @(
        @{ Name = 'Set-AnthropicKey.ps1'; Script = 'SetKey'; Arguments = @() }
        @{ Name = 'Invoke-Foliochain.ps1'; Script = 'Launcher'; Arguments = @('child-that-must-not-start') }
    ) {
        BeforeEach { $script:Target = Get-Variable -Name $Script -ValueOnly }

        It 'stops when bw is not on PATH' {
            New-FakeBw -Missing
            $result = Invoke-Script $Target $Arguments
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*not on PATH*'
            $Started.Count | Should -Be 0
            Assert-NoLeak $result
        }

        It 'stops when bw status fails' {
            New-FakeBw -Fail status
            $result = Invoke-Script $Target $Arguments
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*bw status failed*'
            Get-BwCalls | Should -Be @('status')
            Assert-NoLeak $result
        }

        It 'stops when bw status returns malformed output' {
            New-FakeBw -Status malformed
            $result = Invoke-Script $Target $Arguments
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*malformed*'
            $result.Output | Should -Not -BeLike '*this is not json*'
            Get-BwCalls | Should -Be @('status')
            Assert-NoLeak $result
        }

        It 'tells Jano to run bw login when unauthenticated' {
            New-FakeBw -Status unauthenticated
            $result = Invoke-Script $Target $Arguments
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*bw login*'
            Get-BwCalls | Should -Be @('status')
            Assert-NoLeak $result
        }

        It 'stops when the unlock <Unlock>s' -ForEach @(@{ Unlock = 'fail' }, @{ Unlock = 'empty' }) {
            New-FakeBw -Status locked -Unlock $Unlock
            $result = Invoke-Script $Target $Arguments
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*unlock failed*'
            Get-BwCalls | Should -Be @('status', 'unlock --raw')
            Assert-NoLeak $result
        }

        It 'unlocks a locked vault and gives the session to bw only through its environment' {
            New-FakeBw -Status locked -Items @(New-LoginItem)
            $arguments = if ($Script -eq 'Launcher') { @($Python, $FakeChild, $ChildReport, '0') } else { @() }
            $result = Invoke-Script $Target $arguments
            $result.ExitCode | Should -Be 0
            $calls = (Get-BwState).calls
            $calls[1].args -join ' ' | Should -Be 'unlock --raw'
            $calls[1].interactive | Should -BeTrue
            @($calls | Select-Object -Skip 2 | ForEach-Object { $_.session }) | Should -Not -Contain $null
            @($calls | Select-Object -Skip 2 | ForEach-Object { $_.session } | Select-Object -Unique) | Should -Be @($FakeSession)
            if ($Script -eq 'Launcher') { (Read-ChildReport).has_bw_session | Should -BeFalse }
            Assert-NoLeak $result
        }

        It 'uses the BW_SESSION the caller already has' {
            New-FakeBw -Status locked -Items @(New-LoginItem)
            $env:BW_SESSION = $FakeSession
            $arguments = if ($Script -eq 'Launcher') { @($Python, $FakeChild, $ChildReport, '0') } else { @() }
            $result = Invoke-Script $Target $arguments
            $result.ExitCode | Should -Be 0
            Get-BwCalls | Should -Not -Contain 'unlock --raw'
            $env:BW_SESSION | Should -Be $FakeSession
            if ($Script -eq 'Launcher') { (Read-ChildReport).has_bw_session | Should -BeFalse }
            Assert-NoLeak $result
        }
    }

    Describe 'Set-AnthropicKey.ps1' {
        It 'creates the item on the first run and updates it on a re-run without a duplicate' {
            New-FakeBw
            $first = Invoke-Script $SetKey
            $first.ExitCode | Should -Be 0
            $first.Output | Should -BeLike '*https://console.anthropic.com/settings/keys*'
            $first.Output | Should -BeLike "*'$ItemName' created*"
            Assert-NoLeak $first

            $state = Get-BwState
            $state.items.Count | Should -Be 1
            $state.items[0].type | Should -Be 1
            $state.items[0].name | Should -BeExactly $ItemName
            $state.items[0].login.password | Should -BeExactly $FakeKey
            Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName", 'create item', 'get item item-1')
            $state.calls[3].stdin | Should -Not -BeNullOrEmpty

            Mock Read-HiddenKey { "  $FakeKey-v2`n" }
            $second = Invoke-Script $SetKey
            $second.ExitCode | Should -Be 0
            $second.Output | Should -BeLike "*'$ItemName' updated*"
            Assert-NoLeak $second -Secrets @($FakeKey, "$FakeKey-v2", $FakeSession)

            $state = Get-BwState
            $state.items.Count | Should -Be 1
            $state.items[0].login.password | Should -BeExactly "$FakeKey-v2"
            @(Get-BwCalls | Select-Object -Skip 5) | Should -Be @('status', 'sync', "list items --search $ItemName", 'edit item item-1', 'get item item-1')
        }

        It 'prints the link before the prompt' {
            New-FakeBw
            Mock Read-HiddenKey { Write-Host 'PROMPT'; $FakeKey }
            $result = Invoke-Script $SetKey
            $result.Output.IndexOf('settings/keys') | Should -BeLessThan $result.Output.IndexOf('PROMPT')
        }

        It 'honours -ItemName' {
            New-FakeBw
            $result = Invoke-Script $SetKey @{ ItemName = 'foliochain/OTHER_KEY' }
            $result.ExitCode | Should -Be 0
            (Get-BwState).items[0].name | Should -BeExactly 'foliochain/OTHER_KEY'
        }

        It 'refuses -ItemName <Name> before starting bw, even with -RemoveDuplicates' -ForEach @(
            @{ Name = 'Gmail' }, @{ Name = 'other/KEY' }, @{ Name = 'Foliochain/KEY' }, @{ Name = 'foliochain/' }
        ) {
            $unrelated = New-LoginItem -Name $Name -Password 'fictional-unrelated' -Id 'unrelated'
            New-FakeBw -Items @($unrelated, (New-LoginItem -Name $Name -Password 'fictional-twin' -Id 'twin'))
            $result = Invoke-Script $SetKey @{ ItemName = $Name; RemoveDuplicates = $true }
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike "*'$Name' is not allowed*must start with 'foliochain/'*"
            Get-BwCalls | Should -BeNullOrEmpty
            $state = Get-BwState
            @($state.items).Count | Should -Be 2
            $state.items[0].login.password | Should -BeExactly 'fictional-unrelated'
            Assert-NoLeak $result
        }

        It 'rejects empty input <Label> before any write' -ForEach @(@{ Label = 'empty'; Value = '' }, @{ Label = 'whitespace'; Value = " `t " }) {
            New-FakeBw
            Mock Read-HiddenKey { $Value }
            $result = Invoke-Script $SetKey
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*No key entered*'
            Get-BwCalls | Should -Be @('status')
            Assert-NoLeak $result
        }

        It 'treats a fuzzy-only match as missing and creates the item' {
            $other = New-LoginItem -Name "$ItemName-old" -Password 'fictional-old-value' -Id 'item-old'
            New-FakeBw -Items @($other)
            $result = Invoke-Script $SetKey
            $result.ExitCode | Should -Be 0
            $result.Output | Should -BeLike '*created*'
            $state = Get-BwState
            $state.items.Count | Should -Be 2
            $state.items[0].login.password | Should -BeExactly 'fictional-old-value'
            Assert-NoLeak $result
        }

        It 'stops before any write when the item name is ambiguous' {
            New-FakeBw -Items @((New-LoginItem -Id 'a'), (New-LoginItem -Id 'b'))
            $result = Invoke-Script $SetKey
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*2 items named*'
            $result.Output | Should -BeLike '*Set-AnthropicKey.ps1 -RemoveDuplicates*'
            Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName")
            Assert-NoLeak $result
        }

        Context 'with -RemoveDuplicates' {
            BeforeEach {
                $script:Duplicates = @(
                    (New-LoginItem -Id 'a' -Password 'fictional-old-a'),
                    (New-LoginItem -Id 'b' -Password 'fictional-old-b'),
                    (New-LoginItem -Name "$ItemName-other" -Id 'c' -Password 'fictional-old-c')
                )
                $script:DuplicateSecrets = @($FakeKey, $FakeSession, 'fictional-old-a', 'fictional-old-b', 'fictional-old-c')
            }

            It 'lists the duplicates without their contents, keeps the chosen one with the key and trashes the rest' {
                New-FakeBw -Items $Duplicates
                Mock Read-ItemChoice { ' 2 ' }
                $result = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $result.ExitCode | Should -Be 0
                $result.Output | Should -BeLike "*2 items named '$ItemName'*"
                $result.Output | Should -BeLike '*`[1`] id a, last changed 2026-11-01 10:00 UTC, Login item*'
                $result.Output | Should -BeLike '*`[2`] id b, last changed 2026-11-01 10:00 UTC, Login item*'
                $result.Output | Should -BeLike "*'$ItemName' updated; the key was read back and matches. 1 duplicate item(s) moved to the trash.*"
                Should -Invoke Read-ItemChoice -Times 1 -Exactly -ParameterFilter { $Count -eq 2 }
                Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName", 'edit item b', 'get item b',
                    'delete item a', "list items --search $ItemName")
                $state = Get-BwState
                @($state.items | ForEach-Object id) | Should -Be @('b', 'c')
                $state.items[0].login.password | Should -BeExactly $FakeKey
                $state.items[1].login.password | Should -BeExactly 'fictional-old-c'
                @($state.trash | ForEach-Object id) | Should -Be @('a')
                Assert-NoLeak $result -Secrets $DuplicateSecrets
            }

            It 'changes nothing when the selection is <Label>' -ForEach @(
                @{ Label = 'cancelled'; Choice = '' }
                @{ Label = 'out of range'; Choice = '3' }
                @{ Label = 'not a number'; Choice = 'b' }
            ) {
                New-FakeBw -Items $Duplicates
                Mock Read-ItemChoice { $Choice }
                $result = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $result.ExitCode | Should -Not -Be 0
                $result.Output | Should -BeLike '*No item was selected; nothing was changed.*'
                Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName")
                Assert-NoLeak $result -Secrets $DuplicateSecrets
            }

            It 'stops before any write when the chosen item is not a Login item' {
                New-FakeBw -Items @((New-LoginItem -Id 'a'), (New-LoginItem -Id 'b' -Type 2))
                Mock Read-ItemChoice { '2' }
                $result = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $result.ExitCode | Should -Not -Be 0
                $result.Output | Should -BeLike '*`[2`] id b*not a Login item*'
                $result.Output | Should -BeLike "*'$ItemName' is not a Login item*"
                Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName")
                Assert-NoLeak $result
            }

            It 'keeps the key when moving a duplicate fails, and a re-run finishes the cleanup' {
                New-FakeBw -Items $Duplicates -Fail 'delete item'
                Mock Read-ItemChoice { '1' }
                $first = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $first.ExitCode | Should -Not -Be 0
                $first.Output | Should -BeLike '*bw failed to move a duplicate item to the trash*'
                (Get-BwState).items[0].login.password | Should -BeExactly $FakeKey
                Assert-NoLeak $first -Secrets $DuplicateSecrets

                Set-BwState @{ fail = @(); calls = @() }
                $second = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $second.ExitCode | Should -Be 0
                $second.Output | Should -BeLike '*1 duplicate item(s) moved to the trash*'
                @((Get-BwState).items | ForEach-Object id) | Should -Be @('a', 'c')
                Assert-NoLeak $second -Secrets $DuplicateSecrets

                # Once one item is left, the switch is a plain update: no prompt, nothing to trash.
                Set-BwState @{ calls = @() }
                $third = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $third.ExitCode | Should -Be 0
                $third.Output | Should -BeLike "*'$ItemName' updated; the key was read back and matches."
                Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName", 'edit item a', 'get item a')
                Should -Invoke Read-ItemChoice -Times 2 -Exactly
            }

            It 'creates the item when none exists' {
                New-FakeBw
                $result = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $result.ExitCode | Should -Be 0
                $result.Output | Should -BeLike "*'$ItemName' created*"
                (Get-BwState).items.Count | Should -Be 1
            }

            It 'fails when the duplicates are still there after the cleanup' {
                New-FakeBw -Items $Duplicates -Delete ignored
                Mock Read-ItemChoice { '2' }
                $result = Invoke-Script $SetKey @{ RemoveDuplicates = $true }
                $result.ExitCode | Should -Not -Be 0
                $result.Output | Should -BeLike "*still has 2 items named '$ItemName' after the cleanup*-RemoveDuplicates again*"
                $result.Output | Should -Not -BeLike '*moved to the trash*'
                Assert-NoLeak $result -Secrets $DuplicateSecrets
            }
        }

        It 'stops when bw <Fail> fails' -ForEach @(
            @{ Fail = 'sync'; Items = @(); Calls = 2 }
            @{ Fail = 'create item'; Items = @(); Calls = 4 }
            @{ Fail = 'edit item'; Items = @(@{ id = 'item-existing'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = 'fictional-old' } }); Calls = 4 }
            @{ Fail = 'get item'; Items = @(); Calls = 5 }
        ) {
            New-FakeBw -Fail $Fail -Items $Items
            $result = Invoke-Script $SetKey
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*bw failed*'
            $result.Output | Should -Not -BeLike '*created*'
            $result.Output | Should -Not -BeLike '*updated*'
            (Get-BwCalls).Count | Should -Be $Calls
            Assert-NoLeak $result
        }

        It 'stops when the readback does not match' {
            New-FakeBw -Readback mismatch
            $result = Invoke-Script $SetKey
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*does not match*'
            Assert-NoLeak $result -Secrets @($FakeKey, $FakeSession, 'fictional-other-value')
        }

        It 'exits non-zero with the environment unchanged when stopped while bw runs' {
            New-FakeBw
            Mock Start-FoliochainProcess { throw [System.Management.Automation.PipelineStoppedException]::new() } -ParameterFilter { $StartInfo.ArgumentList -contains 'sync' }
            $result = Invoke-Script $SetKey
            $result.ExitCode | Should -Not -Be 0
            Assert-NoLeak $result
        }
    }

    Describe 'Invoke-Foliochain.ps1' {
        It 'prints usage without a command and does not call bw' {
            New-FakeBw
            $result = Invoke-Script $Launcher
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*Usage:*'
            $Started.Count | Should -Be 0
            Get-BwCalls | Should -BeNullOrEmpty
        }

        It 'gives the child the key, no BW_SESSION and the arguments unchanged, and returns its exit code <Code>' -ForEach @(@{ Code = 0 }, @{ Code = 7 }) {
            New-FakeBw -Items @(New-LoginItem -Password "  $FakeKey`n")
            $env:BW_SESSION = $CallerSession
            $env:ANTHROPIC_API_KEY = 'fictional-caller-value'
            $passThrough = @('two words', '-I', '-ItemName', 'x', '--flag=a b', '')
            $result = Invoke-Script $Launcher (@($Python, $FakeChild, $ChildReport, "$Code") + $passThrough)
            $result.ExitCode | Should -Be $Code
            $report = Read-ChildReport
            $report.key | Should -BeExactly $FakeKey
            $report.has_bw_session | Should -BeFalse
            $report.args | Should -Be $passThrough
            $env:ANTHROPIC_API_KEY | Should -BeExactly 'fictional-caller-value'
            $env:BW_SESSION | Should -BeExactly $CallerSession
            # The caller's session is still what bw gets; only the child loses it.
            (Get-BwState).calls | ForEach-Object { $_.session | Should -BeExactly $CallerSession }
            Assert-NoLeak $result
        }

        It 'honours -ItemName before the command' {
            New-FakeBw -Items @(New-LoginItem -Name 'foliochain/OTHER_KEY')
            $result = Invoke-Script $Launcher @('-ItemName', 'foliochain/OTHER_KEY', $Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Be 0
            (Read-ChildReport).key | Should -BeExactly $FakeKey
        }

        It 'refuses an -ItemName outside foliochain/ before starting bw or the child' {
            New-FakeBw -Items @(New-LoginItem -Name 'Gmail' -Password 'fictional-unrelated')
            $result = Invoke-Script $Launcher @('-ItemName', 'Gmail', $Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike "*'Gmail' is not allowed*"
            Get-BwCalls | Should -BeNullOrEmpty
            Test-Path $ChildReport | Should -BeFalse
            Assert-NoLeak $result -Secrets @('fictional-unrelated')
        }

        It 'does not start the child when <Label>' -ForEach @(
            @{ Label = 'the item is missing'; Items = @(); Message = '*Set-AnthropicKey.ps1*' }
            @{ Label = 'only a fuzzy match exists'; Items = @(@{ id = 'x'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY-old'; login = @{ password = 'fictional-old' } }); Message = '*Set-AnthropicKey.ps1*' }
            @{ Label = 'the item name is ambiguous'; Items = @(@{ id = 'a'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = 'k1' } }, @{ id = 'b'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = 'k2' } }); Message = '*2 items named*-RemoveDuplicates*' }
            @{ Label = 'the stored key is empty'; Items = @(@{ id = 'a'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = '' } }); Message = '*empty password*' }
            @{ Label = 'the stored key is whitespace'; Items = @(@{ id = 'a'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = " `t`n" } }); Message = '*empty password*' }
            @{ Label = 'the stored key is null'; Items = @(@{ id = 'a'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = $null } }); Message = '*empty password*' }
            @{ Label = 'the item has no login'; Items = @(@{ id = 'a'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY' }); Message = '*malformed*' }
            @{ Label = 'the item is not a Login item'; Items = @(@{ id = 'a'; type = 2; name = 'foliochain/ANTHROPIC_API_KEY' }); Message = '*not a Login item*' }
        ) {
            New-FakeBw -Items $Items
            $result = Invoke-Script $Launcher @($Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike $Message
            Test-Path $ChildReport | Should -BeFalse
            @($Started | Where-Object FileName -EQ $Python).Count | Should -Be 0
            Assert-NoLeak $result -Secrets @($FakeKey, $FakeSession, 'fictional-old', 'k1', 'k2')
        }

        It 'does not start the child when bw list returns <Label>' -ForEach @(
            @{ Label = 'invalid JSON'; ListOutput = "{`"login`": {`"password`": `"$('sk-ant-fictional-0123456789-test-only')`"" }
            @{ Label = 'a JSON object'; ListOutput = '{"name": "foliochain/ANTHROPIC_API_KEY"}' }
            @{ Label = 'nothing'; ListOutput = '' }
            @{ Label = 'a non-object element'; ListOutput = '["foliochain/ANTHROPIC_API_KEY"]' }
        ) {
            New-FakeBw -ListOutput $ListOutput
            $result = Invoke-Script $Launcher @($Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*malformed*'
            Test-Path $ChildReport | Should -BeFalse
            Assert-NoLeak $result
        }

        It 'does not start the child when bw list fails' {
            New-FakeBw -Fail 'list items' -Items @(New-LoginItem)
            $result = Invoke-Script $Launcher @($Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*bw failed*'
            Test-Path $ChildReport | Should -BeFalse
            Assert-NoLeak $result
        }

        It 'exits non-zero when the command does not exist' {
            New-FakeBw -Items @(New-LoginItem)
            $result = Invoke-Script $Launcher @('foliochain-no-such-command', 'arg')
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*was not found*'
            Assert-NoLeak $result
        }

        It 'exits non-zero with the environment unchanged when the start <Label>' -ForEach @(
            @{ Label = 'is stopped (Ctrl+C)'; Failure = { throw [System.Management.Automation.PipelineStoppedException]::new() } }
            @{ Label = 'throws a terminating error'; Failure = { throw 'fictional start failure' } }
            @{ Label = 'cannot start the process'; Failure = { throw [System.ComponentModel.Win32Exception]::new(2) } }
        ) {
            New-FakeBw -Items @(New-LoginItem)
            $env:BW_SESSION = $CallerSession
            Mock Start-FoliochainProcess $Failure -ParameterFilter { $StartInfo.FileName -eq $Python }
            $result = Invoke-Script $Launcher @($Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Not -Be 0
            Test-Path $ChildReport | Should -BeFalse
            $env:BW_SESSION | Should -BeExactly $CallerSession
            $env:ANTHROPIC_API_KEY | Should -BeNullOrEmpty
            Assert-NoLeak $result
        }
    }
    Describe 'Test-FoliochainBitwarden.ps1 (self-test against the vault)' {
        BeforeAll { $script:SelfTestPrefix = 'sk-ant-fictional-selftest-' }

        It 'unlocks, stores, updates, runs the real launcher and removes the test item' {
            New-FakeBw -Status locked -Items @(New-LoginItem)
            $result = Invoke-Script $SelfTest
            $result.ExitCode | Should -Be 0
            $result.Output | Should -BeLike '*foliochain self-test passed: bw (*, vault unlocked by bw unlock --raw)*moved to the trash.'
            Assert-NoLeak $result -Secrets @($FakeKey, $FakeSession, $SelfTestPrefix)

            $state = Get-BwState
            @($state.items).Count | Should -Be 1 -Because 'the real key item is left alone'
            $state.items[0].login.password | Should -BeExactly $FakeKey
            @($state.trash).Count | Should -Be 1
            $state.trash[0].name | Should -BeLike 'foliochain/selftest-*'
            $state.trash[0].login.password | Should -BeLike "$SelfTestPrefix*"
            $calls = @($state.calls | ForEach-Object { $_.args -join ' ' })
            @($calls | Where-Object { $_ -eq 'unlock --raw' }).Count | Should -Be 1 -Because 'the launcher uses the session it is given'
            @($calls | Where-Object { $_ -like 'create item*' }).Count | Should -Be 1
            @($calls | Where-Object { $_ -like 'edit item*' }).Count | Should -Be 1
            @($calls | Where-Object { $_ -like 'delete item*' }).Count | Should -Be 1
            @($calls | Where-Object { $_ -like "*$ItemName*" }).Count | Should -Be 0 -Because 'the real key item is never read'
            @($state.calls | Select-Object -Skip 2 | ForEach-Object { $_.session } | Select-Object -Unique) | Should -Be @($FakeSession)

            $launcher = @($Started | Where-Object { $_.Arguments -contains $Launcher })
            $launcher.Count | Should -Be 1
            $launcher[0].Session | Should -BeExactly $FakeSession
            $launcher[0].Key | Should -BeNullOrEmpty
        }

        It 'fails and still removes the test item when the readback does not match' {
            New-FakeBw -Readback mismatch
            $result = Invoke-Script $SelfTest
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*does not match*'
            $result.Output | Should -Not -BeLike '*self-test passed*'
            $state = Get-BwState
            @($state.items).Count | Should -Be 0
            @($state.trash).Count | Should -Be 1
            @($Started | Where-Object { $_.Arguments -contains $Launcher }).Count | Should -Be 0
            Assert-NoLeak $result -Secrets @($FakeSession, $SelfTestPrefix)
        }

        It 'fails when the test item cannot be removed' {
            New-FakeBw -Delete ignored
            $result = Invoke-Script $SelfTest
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*could not remove its test item*'
            $result.Output | Should -Not -BeLike '*self-test passed*'
            Assert-NoLeak $result -Secrets @($FakeSession, $SelfTestPrefix)
        }

        It 'stops before any write when the vault is not logged in' {
            New-FakeBw -Status unauthenticated
            $result = Invoke-Script $SelfTest
            $result.ExitCode | Should -Not -Be 0
            $result.Output | Should -BeLike '*bw login*'
            Get-BwCalls | Should -Be @('status')
            Assert-NoLeak $result
        }
    }
    Describe 'Batch-file shims (npm bw.cmd)' {
        It 'picks <Expected> from <Paths> on Windows (PreferNative: <PreferNative>)' -ForEach @(
            @{ Paths = @('C:\npm\bw', 'C:\npm\bw.cmd', 'C:\tools\bw.exe'); PreferNative = $true; Expected = 'C:\tools\bw.exe' }
            @{ Paths = @('C:\npm\bw', 'C:\npm\bw.cmd', 'C:\tools\bw.exe'); PreferNative = $false; Expected = 'C:\npm\bw.cmd' }
            @{ Paths = @('C:\npm\bw', 'C:\npm\bw.CMD'); PreferNative = $true; Expected = 'C:\npm\bw.CMD' }
            @{ Paths = @('C:\npm\bw', 'C:\npm\bw.js'); PreferNative = $true; Expected = $null }
            @{ Paths = @(); PreferNative = $true; Expected = $null }
        ) {
            Select-FoliochainExecutable -Path $Paths -PreferNative:$PreferNative -Windows $true | Should -Be $Expected
        }

        It 'uses the first match outside Windows' {
            Select-FoliochainExecutable -Path @('/usr/bin/bw', '/opt/bw.cmd') -PreferNative -Windows $false | Should -Be '/usr/bin/bw'
        }

        It 'starts a native program with separate arguments' {
            $startInfo = New-FoliochainStartInfo -Path 'C:\tools\bw.exe' -Arguments @('list', 'a "b" & c%') -What 'bw list'
            $startInfo.FileName | Should -Be 'C:\tools\bw.exe'
            @($startInfo.ArgumentList) | Should -Be @('list', 'a "b" & c%')
        }

        It 'starts a batch file explicitly through cmd.exe with every argument quoted' {
            $path = 'C:\Users\Fictional User\AppData\Roaming\npm\bw.cmd'
            $startInfo = New-FoliochainStartInfo -Path $path -Arguments @('list', 'items', '--search', 'foliochain/ANTHROPIC_API_KEY', '', 'a b') -What 'bw list'
            $startInfo.FileName | Should -Be $(if ($env:ComSpec) { $env:ComSpec } else { 'cmd.exe' })
            $startInfo.ArgumentList.Count | Should -Be 0
            $startInfo.Arguments | Should -BeExactly ('/d /v:off /s /c ""C:\Users\Fictional User\AppData\Roaming\npm\bw.cmd" "list" "items" ' +
                '"--search" "foliochain/ANTHROPIC_API_KEY" "" "a b""')
        }

        It 'refuses to pass <Value> through a batch file' -ForEach @(
            @{ Value = 'R&D/KEY' }, @{ Value = '50%PATH%' }, @{ Value = 'a"b' }, @{ Value = 'a^b' }, @{ Value = 'a!b' }
            @{ Value = 'a|b' }, @{ Value = 'a<b>' }, @{ Value = '(x)' }, @{ Value = "a`nb" }, @{ Value = 'C:\dir\' }
        ) {
            { New-FoliochainStartInfo -Path 'C:\npm\bw.cmd' -Arguments @('list', $Value) -What 'bw list' } |
                Should -Throw '*bw list was not started*batch file*'
        }

        It 'refuses a batch file whose path cmd.exe would expand' {
            { New-FoliochainStartInfo -Path 'C:\100%\bw.cmd' -Arguments @('status') -What 'bw status' } | Should -Throw '*batch file*'
        }

        Context 'end to end' {
            BeforeEach {
                if (-not $IsWindows) {
                    Mock Get-Command { [pscustomobject]@{ Source = $ShimPath } } -ParameterFilter { $Name -contains 'bw' }
                }
            }

            It 'stores the key through bw.cmd: stdin, the unlock session and the exit codes get through' {
                New-FakeBw -Shim -Status locked
                $first = Invoke-Script $SetKey
                $first.ExitCode | Should -Be 0
                $first.Output | Should -BeLike "*'$ItemName' created*"
                Assert-NoLeak $first
                Mock Read-HiddenKey { "$FakeKey-v2" }
                $second = Invoke-Script $SetKey
                $second.ExitCode | Should -Be 0
                $second.Output | Should -BeLike "*'$ItemName' updated*"
                Assert-NoLeak $second -Secrets @($FakeKey, "$FakeKey-v2", $FakeSession)

                @($Started | Where-Object { $_.FileName -ne 'cmd.exe' -and -not $IsWindows }).Count | Should -Be 0
                $state = Get-BwState
                $state.items.Count | Should -Be 1
                $state.items[0].login.password | Should -BeExactly "$FakeKey-v2"
                $state.calls[1].args -join ' ' | Should -Be 'unlock --raw'
                $state.calls[1].interactive | Should -BeTrue
                @($state.calls | Where-Object { -not $_.interactive } | ForEach-Object { $_.args -join ' ' }) |
                    Should -Contain "list items --search $ItemName"
                ($state.calls | Where-Object { $_.args[0] -eq 'create' }).stdin | Should -Not -BeNullOrEmpty
                @($state.calls | Select-Object -Skip 2 | ForEach-Object { $_.session } | Select-Object -Unique) | Should -Be @($FakeSession)
            }

            It 'stops before listing when the item name cannot pass through bw.cmd' {
                New-FakeBw -Shim
                $result = Invoke-Script $SetKey @{ ItemName = 'foliochain/R&D' }
                $result.ExitCode | Should -Not -Be 0
                $result.Output | Should -BeLike '*bw list was not started*bw.cmd*batch file*'
                Get-BwCalls | Should -Be @('status', 'sync')
                Assert-NoLeak $result
            }

            It 'runs a child batch file with the key, without BW_SESSION and with its arguments and exit code' {
                New-FakeBw -Shim -Items @(New-LoginItem)
                $env:BW_SESSION = $CallerSession
                $child = New-FakeShim -Dir $TestDrive -Name 'child' -Target @($FakeChild, $ChildReport)
                $passThrough = @('two words', '-I', '--flag=a/b', '')
                $result = Invoke-Script $Launcher (@($child, '5') + $passThrough)
                $result.ExitCode | Should -Be 5
                $report = Read-ChildReport
                $report.key | Should -BeExactly $FakeKey
                $report.has_bw_session | Should -BeFalse
                $report.args | Should -Be $passThrough
                $env:BW_SESSION | Should -BeExactly $CallerSession
                Assert-NoLeak $result
            }

            It 'does not start a child batch file with arguments cmd.exe would interpret' {
                New-FakeBw -Shim -Items @(New-LoginItem)
                $child = New-FakeShim -Dir $TestDrive -Name 'child' -Target @($FakeChild, $ChildReport)
                $result = Invoke-Script $Launcher @($child, '0', '-c', 'print("x")')
                $result.ExitCode | Should -Not -Be 0
                $result.Output | Should -BeLike "*command '$child' was not started*batch file*"
                Test-Path $ChildReport | Should -BeFalse
                Assert-NoLeak $result
            }
        }
    }
}
