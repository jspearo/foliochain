# Pester 5 tests for scripts/Set-AnthropicKey.ps1 and scripts/Invoke-Foliochain.ps1.
# They use a fake bw (fake_bw.py), a fake child (fake_child.py) and fictional values only: no Bitwarden, no network.
# Run alone: pwsh -NoProfile -Command "Invoke-Pester -Path tests/powershell"

BeforeAll {
    $script:Root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
    $script:SetKey = Join-Path $Root 'scripts/Set-AnthropicKey.ps1'
    $script:Launcher = Join-Path $Root 'scripts/Invoke-Foliochain.ps1'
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

    function Get-EnvSnapshot {
        $variables = [System.Environment]::GetEnvironmentVariables()
        ($variables.Keys | Sort-Object | ForEach-Object { "$_=$($variables[$_])" }) -join "`n"
    }

    function New-LoginItem {
        param([string]$Name = $ItemName, $Password = $FakeKey, [string]$Id = 'item-existing', [int]$Type = 1)
        @{ id = $Id; type = $Type; name = $Name; login = @{ username = $null; password = $Password; uris = @() } }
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
            [switch]$Missing
        )
        $dir = Join-Path $TestDrive ([guid]::NewGuid().ToString('n'))
        $null = New-Item -ItemType Directory -Path $dir
        $script:StatePath = Join-Path $dir 'state.json'
        $state = [ordered]@{
            status = $Status; unlock = $Unlock; session = $FakeSession; fail = @($Fail); readback = $Readback
            items = @($Items); list_output = $(if ($PSBoundParameters.ContainsKey('ListOutput')) { $ListOutput }); next_id = 0; calls = @()
        }
        $state | ConvertTo-Json -Depth 10 | Set-Content -Path $StatePath -Encoding utf8NoBOM
        if (-not $Missing) {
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
        $argumentText = ($Started | ForEach-Object { "$($_.FileName) $($_.Arguments -join ' ')" }) -join "`n"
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
                    Session = $StartInfo.Environment['BW_SESSION']
                    Key = $StartInfo.Environment['ANTHROPIC_API_KEY']
                })
            if ((Get-EnvSnapshot) -cne $Before) { $script:EnvChangedDuringRun++ }
            $process = [System.Diagnostics.Process]::Start($StartInfo)
            if ((Get-EnvSnapshot) -cne $Before) { $script:EnvChangedDuringRun++ }
            $process
        }
        Mock Read-HiddenKey { $FakeKey }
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
            $result = Invoke-Script $SetKey @{ ItemName = 'other/KEY' }
            $result.ExitCode | Should -Be 0
            (Get-BwState).items[0].name | Should -BeExactly 'other/KEY'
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
            Get-BwCalls | Should -Be @('status', 'sync', "list items --search $ItemName")
            Assert-NoLeak $result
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
            New-FakeBw -Items @(New-LoginItem -Name 'other/KEY')
            $result = Invoke-Script $Launcher @('-ItemName', 'other/KEY', $Python, $FakeChild, $ChildReport, '0')
            $result.ExitCode | Should -Be 0
            (Read-ChildReport).key | Should -BeExactly $FakeKey
        }

        It 'does not start the child when <Label>' -ForEach @(
            @{ Label = 'the item is missing'; Items = @(); Message = '*Set-AnthropicKey.ps1*' }
            @{ Label = 'only a fuzzy match exists'; Items = @(@{ id = 'x'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY-old'; login = @{ password = 'fictional-old' } }); Message = '*Set-AnthropicKey.ps1*' }
            @{ Label = 'the item name is ambiguous'; Items = @(@{ id = 'a'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = 'k1' } }, @{ id = 'b'; type = 1; name = 'foliochain/ANTHROPIC_API_KEY'; login = @{ password = 'k2' } }); Message = '*2 items named*' }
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
}
