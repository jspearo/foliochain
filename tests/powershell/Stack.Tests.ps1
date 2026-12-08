# Pester 5 tests for task2/stack.ps1. They use a fake bw (fake_bw.py), a fake docker (fake_docker.py) and
# fictional values only: no Bitwarden, no Docker, no network. The fakes are sh wrappers, so the suite runs on Linux
# and macOS (CI runs it on ubuntu-latest); on Windows it is skipped.
# Run alone: pwsh -NoProfile -Command "Invoke-Pester -Path tests/powershell/Stack.Tests.ps1"

BeforeAll {
    $script:Root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
    $script:StackScript = Join-Path $Root 'task2/stack.ps1'
    $script:FakeBw = Join-Path $PSScriptRoot 'fake_bw.py'
    $script:FakeDocker = Join-Path $PSScriptRoot 'fake_docker.py'
    $script:Python = if ($env:FOLIOCHAIN_TEST_PYTHON) { $env:FOLIOCHAIN_TEST_PYTHON } else {
        (Get-Command python3, python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    }

    $script:AdminItem = 'foliochain/task2-postgres-admin'
    $script:ReaderItem = 'foliochain/task2-postgres-reader'
    $script:AdminPassword = 'fictionalAdminPassword0123456789'
    $script:ReaderPassword = 'fictionalReaderPassword012345678'
    $script:OldPassword = 'fictionalOldPassword0123456789ab'
    $script:FakeSession = 'fictional-bw-session-stack-4242'

    # The helpers must exist so that Pester can mock them; the script dot-sources its own copy, and Pester's mock
    # takes precedence over it.
    . (Join-Path $Root 'scripts/Foliochain.Bitwarden.ps1')
    . (Join-Path $Root 'task2/Foliochain.Stack.ps1')

    function New-LoginItem {
        param([string]$Name, $Password, [string]$Id = "item-$([guid]::NewGuid().ToString('n').Substring(0, 8))", [int]$Type = 1)
        @{ id = $Id; type = $Type; name = $Name; login = @{ username = $null; password = $Password; uris = @() } }
    }

    function New-Wrapper {
        param([string]$Dir, [string]$Name, [string]$Target, [string]$StatePath)
        $wrapper = Join-Path $Dir $Name
        Set-Content -Path $wrapper -Value "#!/bin/sh`nexec '$Python' '$Target' '$StatePath' `"`$@`"" -Encoding ascii -NoNewline
        [System.IO.File]::SetUnixFileMode($wrapper, [System.IO.UnixFileMode]'UserRead, UserWrite, UserExecute')
    }

    function New-Fakes {
        # A fresh PATH with only a fake bw and a fake docker, each with its scenario.
        param(
            [string]$Status = 'unlocked',
            [string]$Unlock = 'ok',
            [string[]]$Fail = @(),
            [string]$Readback = 'match',
            [object[]]$Items = @((New-LoginItem $AdminItem $AdminPassword), (New-LoginItem $ReaderItem $ReaderPassword)),
            $StaleItems = $null,
            [string]$Engine = 'running',
            [string]$Up = 'ok',
            [bool]$PgReady = $true,
            [string]$Login = 'ok',
            [string]$Psql = 'ok',
            [string]$Hang = '',
            [string]$Stop = 'ok',
            [string]$Down = 'ok',
            [object[]]$Containers = @(),
            [object[]]$Volumes = @(),
            [switch]$NoBw,
            [switch]$NoDocker
        )
        $dir = Join-Path $TestDrive ([guid]::NewGuid().ToString('n'))
        $null = New-Item -ItemType Directory -Path $dir
        $script:BwState = Join-Path $dir 'bw-state.json'
        $script:DockerState = Join-Path $dir 'docker-state.json'
        [ordered]@{
            status = $Status; unlock = $Unlock; session = $FakeSession; fail = @($Fail); readback = $Readback
            items = @($Items); stale_items = $StaleItems; list_output = $null; next_id = 0; calls = @(); delete = 'ok'
        } | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM
        [ordered]@{
            engine = $Engine; compose = 'ok'; up = $Up; pg_ready = $PgReady; login = $Login; psql = $Psql; hang = $Hang
            stop = $Stop; down = $Down; containers = @($Containers); volumes = @($Volumes); verifiers = @{}
            ports = @{ langflow = '127.0.0.1:7860'; postgres = '127.0.0.1:5432' }; calls = @()
        } | ConvertTo-Json -Depth 10 | Set-Content -Path $DockerState -Encoding utf8NoBOM
        if (-not $NoBw) { New-Wrapper -Dir $dir -Name 'bw' -Target $FakeBw -StatePath $BwState }
        if (-not $NoDocker) { New-Wrapper -Dir $dir -Name 'docker' -Target $FakeDocker -StatePath $DockerState }
        $env:PATH = $dir
    }

    function New-Container { param([string]$Name, [string]$Project = 'foliochain', [bool]$Running = $true) @{ name = $Name; project = $Project; running = $Running } }
    function New-Volume { param([string]$Name, [string]$Project = 'foliochain') @{ name = $Name; project = $Project } }
    function Get-RunningStack {
        param([bool]$Running = $true)
        @{
            Containers = @((New-Container 'foliochain-postgres-1' -Running $Running), (New-Container 'foliochain-langflow-1' -Running $Running))
            Volumes = @((New-Volume 'foliochain_postgres-data'), (New-Volume 'foliochain_langflow-data'))
        }
    }

    function Get-State { param([string]$Path) if (Test-Path $Path) { Get-Content -Raw -Path $Path | ConvertFrom-Json -AsHashtable } else { @{ calls = @() } } }
    function Get-BwCalls { @((Get-State $BwState).calls) }
    function Get-DockerCalls { @((Get-State $DockerState).calls) }
    function Get-BwCommands { @(Get-BwCalls | ForEach-Object { $_.args -join ' ' }) }
    function Get-DockerCommands { @(Get-DockerCalls | ForEach-Object { $_.args -join ' ' }) }

    function Invoke-Stack {
        param([string[]]$Arguments = @(), [int]$Timeout = 0)
        $script:Started = [System.Collections.Generic.List[object]]::new()
        $named = @{}
        if ($Timeout) { $named.ReadyTimeoutSeconds = $Timeout }
        $output = & $StackScript @Arguments @named *>&1 | ForEach-Object { "$_" }
        $script:Result = [pscustomobject]@{ ExitCode = $LASTEXITCODE; Output = ($output -join "`n") }
        $Result
    }

    function Test-Scram {
        # Whether a verifier matches a password, computed by Python independently of stack.ps1.
        param([string]$Verifier, [string]$Password)
        $code = 'import sys; sys.path.insert(0, sys.argv[1]); import fake_docker; ' +
        'print(fake_docker.scram_matches(sys.argv[2], sys.stdin.read().rstrip(chr(10))))'
        ($Password | & $Python -c $code $PSScriptRoot $Verifier) -eq 'True'
    }

    function Assert-NoLeak {
        # No password and no session value in any recorded argument, in the output, or in the SQL sent to psql.
        $state = Get-State $BwState
        $secrets = @($AdminPassword, $ReaderPassword, $OldPassword, $FakeSession) +
        @($state.items | ForEach-Object { $_.login.password } | Where-Object { $_ })
        $arguments = (@($Started | ForEach-Object { "$($_.FileName) $($_.Arguments -join ' ') $($_.CommandLine)" }) +
            (Get-BwCommands) + (Get-DockerCommands)) -join "`n"
        $psqlInput = (@(Get-DockerCalls | Where-Object { $_.args -contains 'psql' -and $_.args -notcontains 'sh' } |
                ForEach-Object { $_.stdin })) -join "`n"
        foreach ($secret in $secrets) {
            $arguments.Contains($secret) | Should -BeFalse -Because 'secrets never go into process arguments'
            $Result.Output.Contains($secret) | Should -BeFalse -Because 'secrets never appear in the output'
            $psqlInput.Contains($secret) | Should -BeFalse -Because 'Postgres receives only SCRAM verifiers'
        }
        foreach ($call in Get-DockerCalls) { $call.bw_session | Should -BeFalse -Because 'docker never gets BW_SESSION' }
        foreach ($start in $Started) {
            if ($start.FileName -like '*docker*') { $start.Session | Should -BeNullOrEmpty }
        }
    }
}

Describe 'task2/stack.ps1' -Skip:$IsWindows {
    BeforeEach {
        $script:SavedPath = $env:PATH
        $script:SavedSession = $env:BW_SESSION
        $script:SavedProject = $env:FOLIOCHAIN_TASK2_PROJECT
        $env:BW_SESSION = $null
        $env:FOLIOCHAIN_TASK2_PROJECT = $null
        $script:BwState = Join-Path $TestDrive 'none-bw.json'
        $script:DockerState = Join-Path $TestDrive 'none-docker.json'
        $script:Started = [System.Collections.Generic.List[object]]::new()
        $script:Result = [pscustomobject]@{ ExitCode = 0; Output = '' }
        $script:HttpReady = $true

        Mock Start-FoliochainProcess {
            $Started.Add([pscustomobject]@{
                    FileName = $StartInfo.FileName
                    Arguments = @($StartInfo.ArgumentList)
                    CommandLine = $StartInfo.Arguments
                    Session = $StartInfo.Environment['BW_SESSION']
                })
            [System.Diagnostics.Process]::Start($StartInfo)
        }
        Mock Test-FoliochainHttp { $HttpReady }
    }

    AfterEach {
        Assert-NoLeak
        $env:PATH = $SavedPath
        $env:BW_SESSION = $SavedSession
        $env:FOLIOCHAIN_TASK2_PROJECT = $SavedProject
    }

    Context 'prerequisites' {
        It 'requires PowerShell 7 and starts nothing without it' {
            Mock Get-PwshVersion { [version]'5.1' }
            New-Fakes
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'PowerShell 7 \(pwsh\) is required'
            $Started.Count | Should -Be 0
        }

        It 'names a missing docker for <_>' -ForEach @('up', 'stop', 'reset') {
            New-Fakes -NoDocker
            $r = Invoke-Stack @($_)
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'Docker CLI \(docker\) is not on PATH'
            Get-BwCalls | Should -HaveCount 0
        }

        It 'names a missing bw for up before any Docker or Bitwarden call' {
            New-Fakes -NoBw
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'Bitwarden CLI \(bw\) is not on PATH'
            Get-DockerCalls | Should -HaveCount 0
        }

        It 'names a stopped Docker engine for <_>' -ForEach @('up', 'stop', 'reset') {
            New-Fakes -Engine 'stopped'
            $r = Invoke-Stack @($_)
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'The Docker engine is not running'
        }

        It 'tells Jano to run bw login when bw is not logged in' {
            New-Fakes -Status 'unauthenticated'
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'Run bw login once'
            Get-DockerCalls | Should -HaveCount 0
        }

        It 'rejects an invalid test-only project name' {
            New-Fakes
            $env:FOLIOCHAIN_TASK2_PROJECT = 'Not A Name'
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'FOLIOCHAIN_TASK2_PROJECT must be'
            Get-DockerCalls | Should -HaveCount 0
        }
    }

    Context 'up: Bitwarden' {
        It 'unlocks a locked vault and passes the session to bw only through the environment' {
            New-Fakes -Status 'locked'
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            $calls = Get-BwCalls
            $unlock = @($calls | Where-Object { $_.args[0] -eq 'unlock' })
            $unlock | Should -HaveCount 1
            $unlock[0].interactive | Should -BeTrue
            foreach ($call in ($calls | Where-Object { $_.args[0] -notin 'status', 'unlock' })) {
                $call.session | Should -Be $FakeSession
            }
            $env:BW_SESSION | Should -BeNullOrEmpty
        }

        It 'stops when bw sync fails: no item is created and Docker is not called' {
            New-Fakes -Fail @('sync') -Items @()
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'bw failed to sync the vault'
            Get-BwCommands | Should -Not -Contain 'create item'
            @(Get-BwCommands | Where-Object { $_ -like 'list*' }) | Should -HaveCount 0
            Get-DockerCalls | Should -HaveCount 0
        }

        It 'decides from post-sync data when the local cache is stale' {
            $stale = @((New-LoginItem $ReaderItem $OldPassword -Id 'item-reader'))
            $current = @((New-LoginItem $AdminItem $AdminPassword), (New-LoginItem $ReaderItem $ReaderPassword -Id 'item-reader'))
            New-Fakes -StaleItems $stale -Items $current
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            (Get-BwCommands)[0..1] | Should -Be @('status', 'sync')
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' }) | Should -HaveCount 0
            (Get-State $BwState).items | Should -HaveCount 2
            $verifiers = (Get-State $DockerState).verifiers
            Test-Scram $verifiers['foliochain_reader'] $ReaderPassword | Should -BeTrue
            Test-Scram $verifiers['foliochain_admin'] $AdminPassword | Should -BeTrue
        }

        It 'reuses both existing items and never overwrites them' {
            New-Fakes
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' -or $_ -like 'delete*' }) | Should -HaveCount 0
            $verifiers = (Get-State $DockerState).verifiers
            Test-Scram $verifiers['foliochain_admin'] $AdminPassword | Should -BeTrue
            Test-Scram $verifiers['foliochain_reader'] $ReaderPassword | Should -BeTrue
            Test-Scram $verifiers['foliochain_reader'] $AdminPassword | Should -BeFalse
        }

        It 'creates missing items with strong passwords and checks them before Docker is used' {
            New-Fakes -Items @()
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            @(Get-BwCommands | Where-Object { $_ -eq 'create item' }) | Should -HaveCount 2
            @(Get-BwCommands | Where-Object { $_ -like 'get item *' }) | Should -HaveCount 2
            $items = (Get-State $BwState).items
            ($items | ForEach-Object name | Sort-Object) | Should -Be @($AdminItem, $ReaderItem)
            foreach ($item in $items) { $item.login.password | Should -MatchExactly '^[A-Za-z0-9]{32}$' }
            $items[0].login.password | Should -Not -Be $items[1].login.password
            $r.Output | Should -Match "Created Bitwarden item '$([regex]::Escape($AdminItem))'"

            $files = @($Started | ForEach-Object { [System.IO.Path]::GetFileName($_.FileName) })
            $lastBw = [array]::LastIndexOf($files, 'bw')
            $firstDocker = [array]::IndexOf($files, 'docker')
            $firstDocker | Should -BeGreaterThan $lastBw -Because 'the items are stored and read back before Docker is used'

            $verifiers = (Get-State $DockerState).verifiers
            $byName = @{}; foreach ($item in $items) { $byName[$item.name] = $item.login.password }
            Test-Scram $verifiers['foliochain_admin'] $byName[$AdminItem] | Should -BeTrue
            Test-Scram $verifiers['foliochain_reader'] $byName[$ReaderItem] | Should -BeTrue
        }

        It 'creates only the missing item on a partial first run' {
            New-Fakes -Items @((New-LoginItem $AdminItem $AdminPassword))
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            $created = @((Get-BwCalls) | Where-Object { $_.args[0] -eq 'create' })
            $created | Should -HaveCount 1
            $payload = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($created[0].stdin)) | ConvertFrom-Json
            $payload.name | Should -Be $ReaderItem
            ((Get-State $BwState).items | Where-Object { $_.name -eq $AdminItem }).login.password | Should -Be $AdminPassword
        }

        It 'stops on <Case> without creating or replacing anything and without Docker' -ForEach @(
            # Discovery data: plain hashtables (the helpers do not exist yet when Pester discovers the tests).
            @{ Case = 'duplicate items'; Pattern = 'items named .*Run: pwsh task2/stack.ps1 repair'; Fakes = @{ Items = @(
                        @{ id = 'item-a'; type = 1; name = 'foliochain/task2-postgres-admin'; login = @{ password = 'fictionalAdminPassword0123456789' } }
                        @{ id = 'item-b'; type = 1; name = 'foliochain/task2-postgres-admin'; login = @{ password = 'fictionalOldPassword0123456789ab' } }) }
            }
            @{ Case = 'an item without a password'; Pattern = 'has no password; nothing was changed\. Run: pwsh task2/stack.ps1 repair'; Fakes = @{ Items = @(
                        @{ id = 'item-a'; type = 1; name = 'foliochain/task2-postgres-reader'; login = @{ password = $null } }) }
            }
            @{ Case = 'a failed lookup'; Pattern = 'bw failed to list items'; Fakes = @{ Fail = @('list items'); Items = @() } }
            @{ Case = 'a locked vault that does not unlock'; Pattern = 'unlock failed'; Fakes = @{ Status = 'locked'; Unlock = 'fail'; Items = @() } }
            @{ Case = 'an item that is not a Login item'; Pattern = 'is not a Login item; nothing was changed\. Run: pwsh task2/stack.ps1 repair'; Fakes = @{ Items = @(
                        @{ id = 'item-a'; type = 2; name = 'foliochain/task2-postgres-admin'; login = @{ password = 'x' } }) }
            }
            @{ Case = 'a password that is not printable ASCII'; Pattern = 'printable ASCII; nothing was changed\. Run: pwsh task2/stack.ps1 repair'; Fakes = @{ Items = @(
                        @{ id = 'item-a'; type = 1; name = 'foliochain/task2-postgres-admin'; login = @{ password = "fictional`npassword" } }) }
            }
            @{ Case = 'a password ending in a line feed'; Pattern = 'printable ASCII; nothing was changed\. Run: pwsh task2/stack.ps1 repair'; Fakes = @{ Items = @(
                        @{ id = 'item-a'; type = 1; name = 'foliochain/task2-postgres-admin'; login = @{ password = "fictionalAdminPassword0123456789`n" } }) }
            }
            @{ Case = 'malformed list output'; Pattern = 'malformed output'; Fakes = @{ Items = @() }; ListOutput = 'not json' }
        ) {
            $fakes = $Fakes
            New-Fakes @fakes
            if ($_.ContainsKey('ListOutput')) {
                $state = Get-State $BwState; $state.list_output = $_.ListOutput
                $state | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM
            }
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match $Pattern
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' -or $_ -like 'delete*' }) | Should -HaveCount 0
            Get-DockerCalls | Should -HaveCount 0
        }

        It 'stops before Docker when a created item does not read back' {
            New-Fakes -Items @() -Readback 'mismatch'
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'does not match'
            Get-DockerCalls | Should -HaveCount 0
        }
    }

    Context 'up: Docker' {
        It 'starts the stack, sets SCRAM verifiers over stdin and prints the URLs' {
            New-Fakes
            $r = Invoke-Stack @()
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match ([regex]::Escape('LangFlow  http://127.0.0.1:7860'))
            $r.Output | Should -Match ([regex]::Escape('Postgres  127.0.0.1:5432, database foliochain'))
            $r.Output | Should -Match ([regex]::Escape("read-only role foliochain_reader (password: Bitwarden item '$ReaderItem')"))
            $commands = Get-DockerCommands
            $commands | Should -Contain "compose -p foliochain -f $(Join-Path $Root 'task2/docker-compose.yml') up -d"
            $psql = @(Get-DockerCalls | Where-Object { $_.args -contains 'psql' -and $_.args -notcontains 'sh' })
            $psql | Should -HaveCount 1
            $psql[0].stdin | Should -Match "^ALTER ROLE foliochain_admin PASSWORD 'SCRAM-SHA-256\`$4096:[^']+';\nALTER ROLE foliochain_reader PASSWORD 'SCRAM-SHA-256\`$4096:[^']+';\n$"
            Should -Invoke Test-FoliochainHttp -ParameterFilter { $Uri -eq 'http://127.0.0.1:7860/health' }
        }

        It 'updates the role passwords on an existing volume' {
            $stack = Get-RunningStack -Running $false
            New-Fakes -Containers $stack.Containers -Volumes $stack.Volumes
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            Test-Scram (Get-State $DockerState).verifiers['foliochain_reader'] $ReaderPassword | Should -BeTrue
        }

        It 'uses the test-only project name' {
            New-Fakes
            $env:FOLIOCHAIN_TASK2_PROJECT = 'foliochain-test-1'
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 0
            @(Get-DockerCommands | Where-Object { $_ -like 'compose *' -and $_ -ne 'compose version' }) |
                ForEach-Object { $_ | Should -BeLike 'compose -p foliochain-test-1 -f *' }
        }

        It 'reports a failing docker compose up' {
            New-Fakes -Up 'fail'
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'docker compose up failed'
        }

        It 'times out when Postgres does not become ready' {
            New-Fakes -PgReady $false
            $r = Invoke-Stack @('up') -Timeout 1
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'Postgres did not become ready within 1 s'
        }

        It 'kills a <Probe> probe that hangs and stops at the deadline' -TestCases @(
            @{ Probe = 'pg_isready'; Pattern = 'Postgres did not become ready within 1 s' }
            @{ Probe = 'psql'; Pattern = 'Setting the role passwords in Postgres did not finish within 1 s' }
            @{ Probe = 'sh'; Pattern = 'did not accept a login of foliochain_reader with its Bitwarden password within 1 s' }
        ) {
            New-Fakes -Hang $Probe
            $clock = [System.Diagnostics.Stopwatch]::StartNew()
            $r = Invoke-Stack @('up') -Timeout 1
            $clock.Elapsed.TotalSeconds | Should -BeLessThan 30 -Because 'the hung probe is killed after at most 5 s'
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match $Pattern
            $hung = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
                    try { $_.CommandLine -like "*$DockerState*" } catch { $false }
                })
            $hung | Should -BeNullOrEmpty -Because 'the timed-out docker process is killed'
        }

        It 'fails when Postgres does not accept the read-only login' {
            New-Fakes -Login 'fail'
            $r = Invoke-Stack @('up') -Timeout 1
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'did not accept a login of foliochain_reader'
        }

        It 'fails when setting the passwords fails' {
            New-Fakes -Psql 'fail'
            $r = Invoke-Stack @('up')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'Setting the role passwords in Postgres failed'
        }

        It 'times out when LangFlow does not answer' {
            New-Fakes
            $script:HttpReady = $false
            $r = Invoke-Stack @('up') -Timeout 1
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'LangFlow did not answer on its localhost port within 1 s'
        }
    }

    Context 'stop' {
        It 'stops the containers, keeps the volumes and checks both' {
            $stack = Get-RunningStack
            New-Fakes -NoBw -Containers $stack.Containers -Volumes $stack.Volumes
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Stopped: no foliochain container is running; volumes foliochain_postgres-data and foliochain_langflow-data are kept'
            (Get-State $DockerState).containers | ForEach-Object { $_.running | Should -BeFalse }
            (Get-State $DockerState).volumes | Should -HaveCount 2
        }

        It 'fails when docker compose stop fails' {
            $stack = Get-RunningStack
            New-Fakes -NoBw -Containers $stack.Containers -Volumes $stack.Volumes -Stop 'fail'
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'docker compose stop failed'
            $r.Output | Should -Not -Match 'Stopped:'
        }

        It 'fails and names the container that is still running' {
            $stack = Get-RunningStack
            New-Fakes -NoBw -Containers $stack.Containers -Volumes $stack.Volumes -Stop 'leave-running'
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'still running: foliochain-langflow-1, foliochain-postgres-1'
        }

        It 'fails and names a missing volume' {
            $stack = Get-RunningStack
            New-Fakes -NoBw -Containers $stack.Containers -Volumes @($stack.Volumes[0])
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'foliochain_langflow-data do not exist'
        }

        It 'succeeds again on a stopped stack and says so' {
            $stack = Get-RunningStack -Running $false
            New-Fakes -NoBw -Containers $stack.Containers -Volumes $stack.Volumes
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'already stopped'
            Get-DockerCommands | Where-Object { $_ -like 'compose*stop' } | Should -HaveCount 0
        }

        It 'succeeds with no stack and says so' {
            New-Fakes -NoBw -Containers @((New-Container 'other-db-1' -Project 'other'))
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'No foliochain stack exists'
            (Get-State $DockerState).containers[0].running | Should -BeTrue
        }

        It 'never calls bw, even when it is installed' {
            $stack = Get-RunningStack
            New-Fakes -Containers $stack.Containers -Volumes $stack.Volumes
            $r = Invoke-Stack @('stop')
            $r.ExitCode | Should -Be 0
            Get-BwCalls | Should -HaveCount 0
        }
    }

    Context 'reset' {
        It 'removes only this project''s containers and volumes and keeps the Bitwarden items' {
            $stack = Get-RunningStack
            $containers = $stack.Containers + @((New-Container 'other-db-1' -Project 'other'))
            $volumes = $stack.Volumes + @((New-Volume 'other_data' -Project 'other'))
            New-Fakes -Containers $containers -Volumes $volumes
            $r = Invoke-Stack @('reset')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'the Bitwarden items are kept\. The next pwsh task2/stack.ps1 up loads the demo month again'
            $state = Get-State $DockerState
            ($state.containers | ForEach-Object name) | Should -Be @('other-db-1')
            ($state.volumes | ForEach-Object name) | Should -Be @('other_data')
            Get-DockerCommands | Should -Contain "compose -p foliochain -f $(Join-Path $Root 'task2/docker-compose.yml') down --volumes --remove-orphans"
            Get-BwCalls | Should -HaveCount 0
        }

        It 'fails when docker compose down fails' {
            $stack = Get-RunningStack
            New-Fakes -NoBw -Containers $stack.Containers -Volumes $stack.Volumes -Down 'fail'
            $r = Invoke-Stack @('reset')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'docker compose down failed'
            $r.Output | Should -Not -Match 'Reset:'
        }

        It 'fails and names the volume left behind' {
            $stack = Get-RunningStack
            New-Fakes -NoBw -Containers $stack.Containers -Volumes $stack.Volumes -Down 'leave-volume'
            $r = Invoke-Stack @('reset')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'reset left volume\(s\): foliochain_langflow-data, foliochain_postgres-data'
        }

        It 'succeeds again when nothing is left and says so' {
            New-Fakes -NoBw -Volumes @((New-Volume 'other_data' -Project 'other'))
            $r = Invoke-Stack @('reset')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match 'Nothing to reset'
            (Get-State $DockerState).volumes | Should -HaveCount 1
        }
    }

    Context 'repair' {
        It 'keeps the chosen duplicate, trashes the others without Docker, and up then uses the kept password' {
            New-Fakes -NoDocker -Items @(
                (New-LoginItem $AdminItem $AdminPassword -Id 'item-a'),
                (New-LoginItem $AdminItem $OldPassword -Id 'item-b'),
                (New-LoginItem $ReaderItem $ReaderPassword -Id 'item-r'))
            Mock Read-ItemChoice { '2' }
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match "Bitwarden has 2 items named '$([regex]::Escape($AdminItem))'"
            $r.Output | Should -Match '\[1\] id item-a, last changed unknown, Login item'
            $r.Output | Should -Match "Repaired Bitwarden item '$([regex]::Escape($AdminItem))': 1 item\(s\) moved to the Bitwarden trash"
            $r.Output | Should -Match "Bitwarden item '$([regex]::Escape($ReaderItem))' is fine"
            $r.Output | Should -Match 'Run pwsh task2/stack.ps1 up'
            Should -Invoke Read-ItemChoice -Times 1 -Exactly -ParameterFilter { $Count -eq 2 }
            Get-BwCommands | Should -Contain 'delete item item-a'
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' }) | Should -HaveCount 0
            ((Get-State $BwState).items | ForEach-Object id) | Should -Be @('item-b', 'item-r')
            Assert-NoLeak

            # A fresh docker fake, with the repaired vault copied over the new bw fake's default items.
            $repairedVault = $script:BwState
            New-Fakes
            Copy-Item -Path $repairedVault -Destination $script:BwState -Force -ErrorAction Stop
            $up = Invoke-Stack @('up')
            $up.ExitCode | Should -Be 0
            Get-BwCommands | Should -Not -Contain 'create item'
            Test-Scram (Get-State $DockerState).verifiers['foliochain_admin'] $OldPassword | Should -BeTrue
        }

        It 'stores a new random password in an item with <Case>, and up sets the role to it' -ForEach @(
            @{ Case = 'no password'; Password = $null }
            @{ Case = 'a password that is not printable ASCII'; Password = "fictional`npassword" }
            @{ Case = 'a password ending in a line feed'; Password = "fictionalReaderPassword012345678`n" }
        ) {
            New-Fakes -Items @((New-LoginItem $AdminItem $AdminPassword), (New-LoginItem $ReaderItem $Password -Id 'item-r'))
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match "Repaired Bitwarden item '$([regex]::Escape($ReaderItem))': it had no usable password and now has a new random one"
            @(Get-BwCommands | Where-Object { $_ -like 'edit*' -or $_ -like 'get*' }) | Should -Be @('edit item item-r', 'get item item-r')
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'delete*' }) | Should -HaveCount 0
            Get-DockerCalls | Should -HaveCount 0
            $items = (Get-State $BwState).items
            $new = ($items | Where-Object { $_.name -eq $ReaderItem }).login.password
            $new | Should -MatchExactly '^[A-Za-z0-9]{32}$'
            ($items | Where-Object { $_.name -eq $AdminItem }).login.password | Should -Be $AdminPassword

            $up = Invoke-Stack @('up')
            $up.ExitCode | Should -Be 0
            Test-Scram (Get-State $DockerState).verifiers['foliochain_reader'] $new | Should -BeTrue
        }

        It 'replaces an item that is not a Login item, keeps its shared fields, and up then uses the new password' {
            $note = @{ id = 'item-n'; type = 2; name = $AdminItem; notes = 'fictional note'; favorite = $true
                folderId = 'folder-1'; reprompt = 0; secureNote = @{ type = 0 }
                fields = @(@{ name = 'fictional-field'; value = 'fictional-value'; type = 0 }) }
            New-Fakes -Items @($note, (New-LoginItem $ReaderItem $ReaderPassword -Id 'item-r'))
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match ("Repaired Bitwarden item '$([regex]::Escape($AdminItem))': it was not a Login item; " +
                'a new Login item .* replaces it; 1 item\(s\) moved to the Bitwarden trash')
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' -or $_ -like 'delete*' }) |
                Should -Be @('create item', 'delete item item-n')
            Get-DockerCalls | Should -HaveCount 0
            $state = Get-State $BwState
            $state.trash.id | Should -Be 'item-n'
            $admin = @($state.items | Where-Object { $_.name -eq $AdminItem })
            $admin | Should -HaveCount 1
            $admin[0].type | Should -Be 1
            $admin[0].id | Should -Not -Be 'item-n'
            $admin[0].login.password | Should -MatchExactly '^[A-Za-z0-9]{32}$'
            $admin[0].notes | Should -Be 'fictional note'
            $admin[0].favorite | Should -BeTrue
            $admin[0].folderId | Should -Be 'folder-1'
            $admin[0].fields[0].name | Should -Be 'fictional-field'
            $admin[0].fields[0].value | Should -Be 'fictional-value'
            $admin[0].Contains('secureNote') | Should -BeFalse
            Assert-NoLeak

            $state.calls = @()
            $state | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM
            $again = Invoke-Stack @('repair')
            $again.ExitCode | Should -Be 0
            $again.Output | Should -Match 'Nothing to repair'
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' -or $_ -like 'delete*' }) | Should -HaveCount 0
            Assert-NoLeak

            $up = Invoke-Stack @('up')
            $up.ExitCode | Should -Be 0
            Get-BwCommands | Should -Not -Contain 'create item'
            Test-Scram (Get-State $DockerState).verifiers['foliochain_admin'] $admin[0].login.password | Should -BeTrue
        }

        It 'replaces a chosen duplicate that is not a Login item and trashes every other item of that name' {
            New-Fakes -Items @(
                (New-LoginItem $AdminItem $OldPassword -Id 'item-a'),
                @{ id = 'item-n'; type = 2; name = $AdminItem; notes = 'fictional note'; secureNote = @{ type = 0 } },
                (New-LoginItem $ReaderItem $ReaderPassword -Id 'item-r'))
            Mock Read-ItemChoice { '2' }
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 0
            $r.Output | Should -Match '\[2\] id item-n, last changed unknown, not a Login item'
            $r.Output | Should -Match 'it was not a Login item; .* replaces it; 2 item\(s\) moved to the Bitwarden trash'
            $state = Get-State $BwState
            @($state.trash.id | Sort-Object) | Should -Be @('item-a', 'item-n')
            $admin = @($state.items | Where-Object { $_.name -eq $AdminItem })
            $admin | Should -HaveCount 1
            $admin[0].type | Should -Be 1
            $admin[0].notes | Should -Be 'fictional note'
            $admin[0].login.password | Should -MatchExactly '^[A-Za-z0-9]{32}$'
        }

        It 'keeps the item that is not a Login item when the new Login item does not read back' {
            New-Fakes -Readback 'mismatch' -Items @(@{ id = 'item-n'; type = 2; name = $AdminItem; notes = 'fictional note' })
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'does not match'
            @(Get-BwCommands | Where-Object { $_ -like 'delete*' }) | Should -HaveCount 0
            (Get-State $BwState).items.id | Should -Contain 'item-n'
        }

        It 'finishes replacing an item that is not a Login item on a re-run after the trash step failed' {
            New-Fakes -Fail @('delete item') -Items @(@{ id = 'item-n'; type = 2; name = $AdminItem; notes = 'fictional note' })
            $first = Invoke-Stack @('repair')
            $first.ExitCode | Should -Be 1
            $first.Output | Should -Match 'bw failed to move an item to the trash'
            $created = @((Get-State $BwState).items | Where-Object { $_.type -eq 1 -and $_.name -eq $AdminItem })
            $created | Should -HaveCount 1

            $state = Get-State $BwState; $state.fail = @()
            $state | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM
            Mock Read-ItemChoice { '2' }  # [1] the old item, [2] the new Login item
            $second = Invoke-Stack @('repair')
            $second.ExitCode | Should -Be 0
            $second.Output | Should -Match "Repaired Bitwarden item '$([regex]::Escape($AdminItem))': 1 item\(s\) moved"
            $left = @((Get-State $BwState).items | Where-Object { $_.name -eq $AdminItem })
            $left | Should -HaveCount 1
            $left[0].id | Should -Be $created[0].id
            $left[0].login.password | Should -Be $created[0].login.password
        }

        It 'changes nothing on healthy or missing items, and a second run after a repair changes nothing' {
            New-Fakes -Items @((New-LoginItem $AdminItem $null -Id 'item-a'))
            $first = Invoke-Stack @('repair')
            $first.ExitCode | Should -Be 0
            $first.Output | Should -Match "Bitwarden item '$([regex]::Escape($ReaderItem))' does not exist; up creates it"
            $state = Get-State $BwState; $state.calls = @()
            $state | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM

            $second = Invoke-Stack @('repair')
            $second.ExitCode | Should -Be 0
            $second.Output | Should -Match "Bitwarden item '$([regex]::Escape($AdminItem))' is fine; nothing to repair"
            $second.Output | Should -Match 'Nothing to repair'
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' -or $_ -like 'delete*' }) | Should -HaveCount 0
            Get-DockerCalls | Should -HaveCount 0
        }

        It 'changes nothing when the duplicate selection is cancelled' {
            New-Fakes -Items @((New-LoginItem $AdminItem $AdminPassword -Id 'item-a'), (New-LoginItem $AdminItem $OldPassword -Id 'item-b'))
            Mock Read-ItemChoice { '' }
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'No item was selected; nothing was changed'
            @(Get-BwCommands | Where-Object { $_ -like 'create*' -or $_ -like 'edit*' -or $_ -like 'delete*' }) | Should -HaveCount 0
        }

        It 'stops without changes when bw sync fails' {
            New-Fakes -Fail @('sync') -Items @((New-LoginItem $AdminItem $null))
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match 'bw failed to sync the vault; nothing was changed'
            @(Get-BwCommands | Where-Object { $_ -like 'list*' -or $_ -like 'edit*' }) | Should -HaveCount 0
        }

        It 'keeps the chosen item when trashing a duplicate fails, and a re-run finishes the cleanup' {
            New-Fakes -Fail @('delete item') -Items @(
                (New-LoginItem $AdminItem $null -Id 'item-a'), (New-LoginItem $AdminItem $OldPassword -Id 'item-b'),
                (New-LoginItem $ReaderItem $ReaderPassword))
            Mock Read-ItemChoice { '1' }
            $first = Invoke-Stack @('repair')
            $first.ExitCode | Should -Be 1
            $first.Output | Should -Match 'bw failed to move an item to the trash'
            $kept = ((Get-State $BwState).items | Where-Object { $_.id -eq 'item-a' }).login.password
            $kept | Should -MatchExactly '^[A-Za-z0-9]{32}$'

            $state = Get-State $BwState; $state.fail = @()
            $state | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM
            $second = Invoke-Stack @('repair')
            $second.ExitCode | Should -Be 0
            $second.Output | Should -Match "Repaired Bitwarden item '$([regex]::Escape($AdminItem))': 1 item\(s\) moved"
            ((Get-State $BwState).items | Where-Object { $_.name -eq $AdminItem }).login.password | Should -Be $kept
        }

        It 'fails when the duplicates are still there after the cleanup' {
            New-Fakes -Items @((New-LoginItem $AdminItem $AdminPassword -Id 'item-a'), (New-LoginItem $AdminItem $OldPassword -Id 'item-b'))
            $state = Get-State $BwState; $state.delete = 'ignored'
            $state | ConvertTo-Json -Depth 10 | Set-Content -Path $BwState -Encoding utf8NoBOM
            Mock Read-ItemChoice { '1' }
            $r = Invoke-Stack @('repair')
            $r.ExitCode | Should -Be 1
            $r.Output | Should -Match "still has 2 items named '$([regex]::Escape($AdminItem))' after the cleanup\. Run: pwsh task2/stack.ps1 repair"
        }
    }
}

Describe 'ConvertTo-ScramVerifier' {
    It 'matches a verifier that Postgres computed for the same password and salt' {
        # Computed by Postgres 15 (CREATE ROLE ... PASSWORD 'fictional-vector-password') and read from pg_authid.
        $expected = 'SCRAM-SHA-256$4096:j3l2uNDD/ogp9zCYJRykPg==$60tvcxv4Mvb0ynA8pB5UXBoB6WD9DAZarj0Yaezyd3M=:7SxxRfkNtyIvOQCRSNLQJWt4o9/kAuGsEc2UuvoSq4s='
        $salt = [System.Convert]::FromBase64String('j3l2uNDD/ogp9zCYJRykPg==')
        ConvertTo-ScramVerifier -Password 'fictional-vector-password' -Salt $salt | Should -BeExactly $expected
    }

    It 'uses a fresh random salt each time' {
        $one = ConvertTo-ScramVerifier -Password 'fictional-password'
        $two = ConvertTo-ScramVerifier -Password 'fictional-password'
        $one | Should -Not -Be $two
        $one | Should -Match '^SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}:[A-Za-z0-9+/=]{44}$'
    }
}
