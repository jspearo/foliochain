# Helpers for task2/stack.ps1. Dot-sourced after scripts/Foliochain.Bitwarden.ps1, not run directly.
#
# Secret handling rules this file keeps (in addition to those of Foliochain.Bitwarden.ps1):
# - Role passwords never go into a process argument, a file or the output. Postgres receives each one only as a
#   SCRAM verifier (ALTER ROLE ... PASSWORD 'SCRAM-SHA-256$...') over docker exec stdin; the plaintext reaches the
#   container only for a login check, over stdin into the memory of one short-lived process.
# - docker never gets BW_SESSION, ANTHROPIC_API_KEY or PGPASSWORD: they are removed from the environment block of every
#   docker process, also when Jano's shell already has them.
# - docker output is captured and not printed, except the progress of docker compose up, which never sees a secret.
# - LangFlow gets the Claude API key and the read-only password only over docker exec stdin into the waiting
#   entrypoint wrapper (task2/langflow/entrypoint.sh handover), which exports them into the LangFlow process alone;
#   never through the compose file, the container environment or a docker argument or environment variable. The
#   Generic variables (model name, database URL without a password) go to LangFlow's API from inside the container
#   (task2/langflow/set_variables.py, also over stdin); nothing reads a variable value back.

$script:StackProjectDefault = 'foliochain'
$script:StackDatabase = 'foliochain'
$script:StackAdminRole = 'foliochain_admin'
$script:StackReaderRole = 'foliochain_reader'
$script:StackItems = [ordered]@{
    foliochain_admin = 'foliochain/task2-postgres-admin'
    foliochain_reader = 'foliochain/task2-postgres-reader'
}
$script:StackVolumeNames = @('postgres-data', 'langflow-data')
$script:StackProjectLabel = 'com.docker.compose.project'
$script:StackPasswordLength = 32
$script:StackRepairHint = 'Run: pwsh task2/stack.ps1 repair'
$script:StackUpCommand = 'pwsh task2/stack.ps1 up'
$script:StackDefaultModel = 'claude-sonnet-5-5'
# The Compose service name of Postgres is the host name LangFlow reaches it under (LANGFLOW_SSRF_ALLOWED_HOSTS).
$script:StackPostgresService = 'postgres'
$script:StackHandover = @('exec', '-T', 'langflow', 'sh', '/foliochain/langflow/entrypoint.sh', 'handover')
$script:StackSetVariables = @('exec', '-T', 'langflow', 'python', '/foliochain/langflow/set_variables.py')
$script:StackVariableStepSeconds = 120
# A readiness probe gets the time left until the deadline of -ReadyTimeoutSeconds, but at least this long, so that
# each probe can run once even close to the deadline.
$script:StackProbeMinSeconds = 5

# The password arrives on stdin and lives only in the memory of this one process inside the container.
$script:StackLoginScript = 'IFS= read -r PGPASSWORD && export PGPASSWORD && exec psql -X -w -q -t -A -h 127.0.0.1 ' +
'-p 5432 -U "$1" -d foliochain -c "SELECT current_user"'

function Get-PwshVersion { $PSVersionTable.PSVersion }

function Assert-Pwsh7 {
    $version = Get-PwshVersion
    if ($version.Major -lt 7) {
        throw (New-FoliochainError ("PowerShell 7 (pwsh) is required, this is PowerShell $version. Install it " +
                '(https://aka.ms/powershell) and run: pwsh task2/stack.ps1'))
    }
}

function Get-StackProject {
    # The fixed project name, or (tests only) FOLIOCHAIN_TASK2_PROJECT.
    $project = $env:FOLIOCHAIN_TASK2_PROJECT
    if (-not $project) { return $script:StackProjectDefault }
    if ($project -cnotmatch '^[a-z0-9][a-z0-9_-]{0,62}$') {
        throw (New-FoliochainError 'FOLIOCHAIN_TASK2_PROJECT must be a Compose project name (lowercase letters, digits, _ and -).')
    }
    $project
}

function Resolve-Docker {
    $path = Resolve-FoliochainCommand -Name 'docker' -PreferNative
    if (-not $path) {
        throw (New-FoliochainError 'Docker CLI (docker) is not on PATH. Install Docker Desktop (https://docs.docker.com/desktop/) and start it.')
    }
    $path
}

function Invoke-Docker {
    # Runs docker with stdin from -StdIn (or empty) and captured output, never printed. -Console lets the output go
    # to the console instead (only for docker compose up/pull progress, which never contains a secret). With
    # -Deadline, a docker process still running at the deadline (but at least StackProbeMinSeconds after its start)
    # is killed with its children, and the result has TimedOut and exit code -1.
    param(
        [Parameter(Mandatory)][hashtable]$Stack,
        [Parameter(Mandatory)][string[]]$Arguments,
        [AllowEmptyString()][string]$StdIn = '',
        [switch]$Console,
        [Nullable[datetime]]$Deadline
    )
    $startInfo = New-FoliochainStartInfo -Path $Stack.Docker -Arguments $Arguments -What "docker $($Arguments[0])"
    $startInfo.UseShellExecute = $false
    foreach ($name in 'BW_SESSION', 'ANTHROPIC_API_KEY', 'PGPASSWORD') { $null = $startInfo.Environment.Remove($name) }
    $startInfo.RedirectStandardInput = $true
    $startInfo.StandardInputEncoding = [System.Text.UTF8Encoding]::new($false)
    $startInfo.RedirectStandardOutput = -not $Console
    $startInfo.RedirectStandardError = -not $Console
    if (-not $Console) {
        $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    }

    $process = Start-FoliochainProcess -StartInfo $startInfo
    if (-not $process) { throw (New-FoliochainError "could not start docker $($Arguments[0]).") }
    try {
        $outputTask = if (-not $Console) { $process.StandardOutput.ReadToEndAsync() }
        $errorTask = if (-not $Console) { $process.StandardError.ReadToEndAsync() }
        try {
            $process.StandardInput.Write($StdIn)
            $process.StandardInput.Close()
        }
        catch [System.IO.IOException] {
            # docker exited before reading stdin (e.g. the container is not running); its exit code tells.
        }
        if ($null -ne $Deadline) {
            $limit = [math]::Max(($Deadline - [datetime]::UtcNow).TotalMilliseconds, $script:StackProbeMinSeconds * 1000)
            $clock = [System.Diagnostics.Stopwatch]::StartNew()
            while (-not $process.WaitForExit(200)) {
                if ($clock.ElapsedMilliseconds -ge $limit) { return @{ ExitCode = -1; Output = ''; TimedOut = $true } }  # killed below
            }
        }
        Wait-FoliochainProcess -Process $process
        $output = if ($outputTask) { $outputTask.GetAwaiter().GetResult() } else { '' }
        if ($errorTask) { $null = $errorTask.GetAwaiter().GetResult() }
        @{ ExitCode = $process.ExitCode; Output = $output }
    }
    finally {
        if (-not $process.HasExited) { $process.Kill($true) }
        $process.Dispose()
    }
}

function Invoke-Compose {
    param(
        [Parameter(Mandatory)][hashtable]$Stack,
        [Parameter(Mandatory)][string[]]$Arguments,
        [AllowEmptyString()][string]$StdIn = '',
        [switch]$Console,
        [Nullable[datetime]]$Deadline
    )
    $all = @('compose', '-p', $Stack.Project, '-f', $Stack.ComposeFile) + $Arguments
    Invoke-Docker -Stack $Stack -Arguments $all -StdIn $StdIn -Console:$Console -Deadline $Deadline
}

function Assert-DockerEngine {
    param([Parameter(Mandatory)][hashtable]$Stack)
    if ((Invoke-Docker -Stack $Stack -Arguments @('info', '--format', '{{.ServerVersion}}')).ExitCode -ne 0) {
        throw (New-FoliochainError 'The Docker engine is not running. Start Docker Desktop, wait until it says it is running, and run this again.')
    }
    if ((Invoke-Docker -Stack $Stack -Arguments @('compose', 'version')).ExitCode -ne 0) {
        throw (New-FoliochainError 'Docker Compose v2 (docker compose) is missing. Update Docker Desktop.')
    }
}

function Get-StackLines {
    param([Parameter(Mandatory)][hashtable]$Stack, [Parameter(Mandatory)][string[]]$Arguments, [Parameter(Mandatory)][string]$What)
    $result = Invoke-Docker -Stack $Stack -Arguments $Arguments
    if ($result.ExitCode -ne 0) { throw (New-FoliochainError "docker could not list the $What of project '$($Stack.Project)' (exit code $($result.ExitCode)).") }
    , @($result.Output -split '\r?\n' | Where-Object { $_ } | Sort-Object)
}

function Get-StackState {
    # Containers (all and running) and volumes that carry the project's Compose label; nothing of other projects.
    param([Parameter(Mandatory)][hashtable]$Stack)
    $filter = "label=$($script:StackProjectLabel)=$($Stack.Project)"
    @{
        Containers = Get-StackLines -Stack $Stack -Arguments @('ps', '-a', '--filter', $filter, '--format', '{{.Names}}') -What 'containers'
        Running = Get-StackLines -Stack $Stack -Arguments @('ps', '--filter', $filter, '--format', '{{.Names}}') -What 'running containers'
        Volumes = Get-StackLines -Stack $Stack -Arguments @('volume', 'ls', '-q', '--filter', $filter) -What 'volumes'
    }
}

function Get-StackVolumeNames {
    param([Parameter(Mandatory)][hashtable]$Stack)
    $script:StackVolumeNames | ForEach-Object { "$($Stack.Project)_$_" }
}

function New-StackPassword {
    # 32 characters from A-Z, a-z and 0-9 (about 190 bits), drawn with a cryptographic RNG.
    $alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
    -join (1..$script:StackPasswordLength | ForEach-Object {
            $alphabet[[System.Security.Cryptography.RandomNumberGenerator]::GetInt32($alphabet.Length)]
        })
}

function Test-StackPassword {
    # SCRAM needs the SASLprep form of a password; for printable ASCII that is the password itself.
    # \A and \z, not ^ and $: .NET's $ also matches before a final LF, which the login probe's read would strip.
    param([AllowNull()][AllowEmptyString()][string]$Password)
    [bool]$Password -and $Password -cmatch '\A[\x20-\x7E]+\z'
}

function ConvertTo-ScramVerifier {
    # SCRAM-SHA-256$<iterations>:<salt>$<StoredKey>:<ServerKey>, the format of pg_authid.rolpassword (RFC 5802/7677).
    param([Parameter(Mandatory)][string]$Password, [byte[]]$Salt, [int]$Iterations = 4096)
    if (-not $Salt) { $Salt = [System.Security.Cryptography.RandomNumberGenerator]::GetBytes(16) }
    $crypto = [System.Security.Cryptography.Rfc2898DeriveBytes]
    $salted = $crypto::Pbkdf2([System.Text.Encoding]::ASCII.GetBytes($Password), $Salt, $Iterations,
        [System.Security.Cryptography.HashAlgorithmName]::SHA256, 32)
    $hmac = [System.Security.Cryptography.HMACSHA256]::new($salted)
    try {
        $clientKey = $hmac.ComputeHash([System.Text.Encoding]::ASCII.GetBytes('Client Key'))
        $serverKey = $hmac.ComputeHash([System.Text.Encoding]::ASCII.GetBytes('Server Key'))
    }
    finally { $hmac.Dispose() }
    $storedKey = [System.Security.Cryptography.SHA256]::HashData($clientKey)
    $b64 = { param($bytes) [System.Convert]::ToBase64String($bytes) }
    'SCRAM-SHA-256${0}:{1}${2}:{3}' -f $Iterations, (& $b64 $Salt), (& $b64 $storedKey), (& $b64 $serverKey)
}

function Get-StackPasswords {
    # Syncs the vault, then decides every item's state from post-sync data only, and creates only items that are
    # definitely missing. Returns an ordered role -> password map. Any doubt stops before anything is created.
    param([Parameter(Mandatory)][hashtable]$Bw)
    $null = Invoke-BwChecked -Bw $Bw -Arguments @('sync') -What 'sync the vault; nothing was created and Docker was not touched'

    $passwords = [ordered]@{}
    foreach ($role in $script:StackItems.Keys) {
        $name = $script:StackItems[$role]
        Assert-FoliochainItemName $name
        $items = Find-KeyItems -Bw $Bw -ItemName $name
        if ($items.Count -gt 1) {
            throw (New-FoliochainError ("Bitwarden has $($items.Count) items named '$name'; nothing was changed. " +
                    $script:StackRepairHint))
        }
        if ($items.Count -eq 0) { $passwords[$role] = $null; continue }
        if ($items[0]['type'] -ne $script:BwLoginItemType) {
            throw (New-FoliochainError "Bitwarden item '$name' is not a Login item; nothing was changed. $($script:StackRepairHint)")
        }
        $password = Get-ItemPassword -Item $items[0] -What 'bw list items'
        if (-not $password) {
            throw (New-FoliochainError "Bitwarden item '$name' has no password; nothing was changed. $($script:StackRepairHint)")
        }
        if (-not (Test-StackPassword $password)) {
            throw (New-FoliochainError ("The password in Bitwarden item '$name' has characters other than printable ASCII; " +
                    "nothing was changed. $($script:StackRepairHint)"))
        }
        $passwords[$role] = $password
    }

    foreach ($role in @($passwords.Keys)) {
        if ($null -ne $passwords[$role]) { continue }
        $name = $script:StackItems[$role]
        $password = New-StackPassword
        $null = Save-KeyItem -Bw $Bw -ItemName $name -Key $password
        Write-Host "Created Bitwarden item '$name' with a new random password; it was read back and matches."
        $passwords[$role] = $password
    }
    $passwords
}

function Wait-StackCondition {
    # Polls $Test until it returns $true or the deadline passes; returns whether it succeeded.
    param([Parameter(Mandatory)][scriptblock]$Test, [Parameter(Mandatory)][datetime]$Deadline)
    while ($true) {
        if (& $Test) { return $true }
        if ([datetime]::UtcNow -ge $Deadline) { return $false }
        Start-Sleep -Milliseconds 500
    }
}

function Test-StackLogin {
    param(
        [Parameter(Mandatory)][hashtable]$Stack, [Parameter(Mandatory)][string]$Role, [Parameter(Mandatory)][string]$Password,
        [Parameter(Mandatory)][datetime]$Deadline
    )
    $login = @('exec', '-T', 'postgres', 'sh', '-c', $script:StackLoginScript, 'sh', $Role)
    $result = Invoke-Compose -Stack $Stack -Arguments $login -StdIn "$Password`n" -Deadline $Deadline
    $result.ExitCode -eq 0 -and $result.Output.Trim() -ceq $Role
}

function Test-FoliochainHttp {
    # True when the URL answers 200; any error (connection refused, timeout) is false.
    param([Parameter(Mandatory)][string]$Uri)
    try {
        $response = Invoke-WebRequest -Uri $Uri -TimeoutSec 5 -SkipHttpErrorCheck -UseBasicParsing -ErrorAction Stop
        $response.StatusCode -eq 200
    }
    catch { $false }
}

function Get-StackPort {
    # The host address of a published port (docker compose port), e.g. 127.0.0.1:7860, or $null.
    param(
        [Parameter(Mandatory)][hashtable]$Stack, [Parameter(Mandatory)][string]$Service, [Parameter(Mandatory)][int]$Port,
        [Nullable[datetime]]$Deadline
    )
    $result = Invoke-Compose -Stack $Stack -Arguments @('port', $Service, "$Port") -Deadline $Deadline
    $address = ($result.Output -split '\r?\n' | Where-Object { $_ } | Select-Object -First 1)
    if ($result.ExitCode -ne 0 -or $address -cnotmatch '^127\.0\.0\.1:\d+$') { return $null }
    $address
}

function Get-StackModel {
    # FOLIOCHAIN_MODEL from Jano's environment when it is set, else the default. Not a secret.
    $model = if ($env:FOLIOCHAIN_MODEL) { $env:FOLIOCHAIN_MODEL.Trim() } else { '' }
    if (-not $model) { return $script:StackDefaultModel }
    if ($model -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}\z') {
        throw (New-FoliochainError 'FOLIOCHAIN_MODEL must be a Claude model name (letters, digits and . _ : @ / -), e.g. claude-sonnet-5-5.')
    }
    $model
}

function Get-StackReaderUrl {
    # The read-only connection URL for LangFlow's SQL tool: role, service host, port and database, never a password
    # (LangFlow stores it as plain text; libpq takes the password from PGPASSWORD in the LangFlow process).
    param(
        [string]$Role = $script:StackReaderRole,
        [string]$Server = $script:StackPostgresService,
        [int]$Port = 5432,
        [string]$Database = $script:StackDatabase
    )
    foreach ($part in $Role, $Server, $Database) {
        if ($part -cnotmatch '\A[a-z0-9_-]+\z') { throw (New-FoliochainError 'The read-only database URL can only be built from plain names.') }
    }
    "postgresql://$Role@${Server}:$Port/$Database"
}

function Get-StackFlow {
    # Id and name of the flow that LangFlow loads from task2/langflow/ (not secrets).
    param([Parameter(Mandatory)][string]$Path)
    try { $flow = Get-Content -Raw -Path $Path -ErrorAction Stop | ConvertFrom-Json -AsHashtable -Depth 200 }
    catch { throw (New-FoliochainError "The flow file $Path is missing or not valid JSON.") }
    if ($flow['id'] -isnot [string] -or $flow['id'] -cnotmatch '\A[0-9a-f-]{36}\z' -or $flow['name'] -isnot [string]) {
        throw (New-FoliochainError "The flow file $Path has no valid id and name.")
    }
    @{ Id = $flow['id']; Name = $flow['name'] }
}

function Test-StackSecretLine {
    # A secret that the hand-over can carry: one line of printable ASCII without spaces.
    param([AllowNull()][AllowEmptyString()][string]$Value)
    [bool]$Value -and $Value -cmatch '\A[\x21-\x7E]+\z'
}

function Send-StackSecrets {
    # Hands the API key and the read-only password to the LangFlow entrypoint wrapper over docker exec stdin.
    param(
        [Parameter(Mandatory)][hashtable]$Stack, [Parameter(Mandatory)][string]$ApiKey, [Parameter(Mandatory)][string]$ReaderPassword,
        [Parameter(Mandatory)][datetime]$Deadline
    )
    $handover = "ANTHROPIC_API_KEY=$ApiKey`nPGPASSWORD=$ReaderPassword`n"
    $result = Invoke-Compose -Stack $Stack -Arguments $script:StackHandover -StdIn $handover -Deadline $Deadline
    if ($result['TimedOut']) { throw (New-FoliochainError 'Handing the API key and the read-only password to LangFlow did not finish in time.') }
    if ($result.ExitCode -ne 0) {
        throw (New-FoliochainError ("Handing the API key and the read-only password to LangFlow failed (exit code $($result.ExitCode)). " +
                "See: docker compose -p $($Stack.Project) logs langflow"))
    }
}

function Set-StackVariables {
    # Creates or updates the Generic variables FOLIOCHAIN_MODEL and TASK2_READONLY_DATABASE_URL through LangFlow's
    # API, from inside the container, and checks that the flow is loaded. Returns the step's report lines.
    param(
        [Parameter(Mandatory)][hashtable]$Stack, [Parameter(Mandatory)][string]$Model, [Parameter(Mandatory)][string]$Url,
        [Parameter(Mandatory)][string]$FlowId, [Parameter(Mandatory)][datetime]$Deadline
    )
    $values = [ordered]@{ FOLIOCHAIN_MODEL = $Model; TASK2_READONLY_DATABASE_URL = $Url } | ConvertTo-Json -Compress
    # Retried while LangFlow finishes starting up, but not longer than StackVariableStepSeconds.
    $stepDeadline = [datetime]::UtcNow.AddSeconds($script:StackVariableStepSeconds)
    if ($stepDeadline -gt $Deadline) { $stepDeadline = $Deadline }
    $last = @{ Result = $null }
    $done = Wait-StackCondition -Deadline $stepDeadline -Test {
        $last.Result = Invoke-Compose -Stack $Stack -Arguments ($script:StackSetVariables + @($FlowId)) -StdIn $values -Deadline $Deadline
        $last.Result.ExitCode -eq 0
    }
    if (-not $done) {
        throw (New-FoliochainError ("Setting the LangFlow variables FOLIOCHAIN_MODEL and TASK2_READONLY_DATABASE_URL, or finding the flow, " +
                "failed. See: docker compose -p $($Stack.Project) logs langflow"))
    }
    @($last.Result.Output -split '\r?\n' | Where-Object { $_ })
}

function Invoke-StackUp {
    param([Parameter(Mandatory)][hashtable]$Stack, [Parameter(Mandatory)][int]$ReadyTimeoutSeconds)
    # Everything that can fail without Docker comes first, so that a failure starts no container.
    $flow = Get-StackFlow -Path $Stack.FlowFile
    $model = Get-StackModel
    $url = Get-StackReaderUrl
    $bw = Initialize-Bitwarden -Command $script:StackUpCommand
    $passwords = Get-StackPasswords -Bw $bw
    $apiKey = Get-AnthropicKey -Bw $bw
    if (-not (Test-StackSecretLine $apiKey)) {
        throw (New-FoliochainError ("The Claude API key in Bitwarden item '$($script:DefaultItemName)' is not one line of printable " +
                'characters. Store it again: pwsh scripts/Set-AnthropicKey.ps1'))
    }
    $bw = $null  # the session is not needed any more

    Assert-DockerEngine -Stack $Stack
    Write-Host "Starting Postgres and LangFlow (Compose project '$($Stack.Project)'); the first run downloads the images ..."
    $up = Invoke-Compose -Stack $Stack -Arguments @('up', '-d', $script:StackPostgresService) -Console
    if ($up.ExitCode -eq 0) {
        # A new LangFlow container on every run: it waits for the secrets of this run, and the volume is kept.
        $up = Invoke-Compose -Stack $Stack -Arguments @('up', '-d', '--force-recreate', 'langflow') -Console
    }
    if ($up.ExitCode -ne 0) {
        throw (New-FoliochainError "docker compose up failed (exit code $($up.ExitCode)); see the Docker output above.")
    }

    $deadline = [datetime]::UtcNow.AddSeconds($ReadyTimeoutSeconds)
    $timeout = "within $ReadyTimeoutSeconds s (the limit of -ReadyTimeoutSeconds)"
    Send-StackSecrets -Stack $Stack -ApiKey $apiKey -ReaderPassword $passwords[$script:StackReaderRole] -Deadline $deadline
    $apiKey = $null
    # A fresh volume loads the seed on a server that listens only on its socket; TCP means the load is finished.
    $pgReady = Wait-StackCondition -Deadline $deadline -Test {
        (Invoke-Compose -Stack $Stack -Arguments @('exec', '-T', 'postgres', 'pg_isready', '-q', '-h', '127.0.0.1', '-p', '5432') -Deadline $deadline).ExitCode -eq 0
    }
    if (-not $pgReady) {
        throw (New-FoliochainError "Postgres did not become ready $timeout. See: docker compose -p $($Stack.Project) logs postgres")
    }

    $sql = (@($passwords.Keys | ForEach-Object { "ALTER ROLE $_ PASSWORD '$(ConvertTo-ScramVerifier -Password $passwords[$_])';" }) -join "`n") + "`n"
    $psql = @('exec', '-T', 'postgres', 'psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-U', $script:StackAdminRole, '-d', $script:StackDatabase)
    $set = Invoke-Compose -Stack $Stack -Arguments $psql -StdIn $sql -Deadline $deadline
    if ($set['TimedOut']) { throw (New-FoliochainError "Setting the role passwords in Postgres did not finish $timeout.") }
    if ($set.ExitCode -ne 0) { throw (New-FoliochainError 'Setting the role passwords in Postgres failed.') }
    $reader = $script:StackReaderRole
    if (-not (Wait-StackCondition -Deadline $deadline -Test { Test-StackLogin -Stack $Stack -Role $reader -Password $passwords[$reader] -Deadline $deadline })) {
        throw (New-FoliochainError "Postgres did not accept a login of $reader with its Bitwarden password $timeout.")
    }
    if (-not (Test-StackLogin -Stack $Stack -Role $script:StackAdminRole -Password $passwords[$script:StackAdminRole] -Deadline $deadline)) {
        throw (New-FoliochainError "Postgres did not accept a login of $($script:StackAdminRole) with its Bitwarden password.")
    }

    $published = @{ LangFlow = $null }  # the test block runs in its own scope; a hashtable carries the result out
    $langflowReady = Wait-StackCondition -Deadline $deadline -Test {
        if (-not $published.LangFlow) { $published.LangFlow = Get-StackPort -Stack $Stack -Service 'langflow' -Port 7860 -Deadline $deadline }
        $published.LangFlow -and (Test-FoliochainHttp -Uri "http://$($published.LangFlow)/health")
    }
    $langflow = $published.LangFlow
    if (-not $langflowReady) {
        throw (New-FoliochainError "LangFlow did not answer on its localhost port $timeout. See: docker compose -p $($Stack.Project) logs langflow")
    }
    $postgres = Get-StackPort -Stack $Stack -Service 'postgres' -Port 5432 -Deadline $deadline
    if (-not $postgres) { throw (New-FoliochainError 'docker compose port did not report the Postgres port.') }
    $report = Set-StackVariables -Stack $Stack -Model $model -Url $url -FlowId $flow.Id -Deadline $deadline
    foreach ($name in 'FOLIOCHAIN_MODEL', 'TASK2_READONLY_DATABASE_URL') {
        if (@($report | Where-Object { $_ -cin "created $name", "updated $name" }).Count -ne 1) {
            throw (New-FoliochainError "LangFlow did not confirm the variable $name.")
        }
    }

    Write-Host "foliochain task 2 is up (Compose project '$($Stack.Project)'):"
    Write-Host "  LangFlow  http://$langflow"
    Write-Host "  Flow      $($flow.Name) (model $model; open it and click Playground)"
    Write-Host "  Postgres  $postgres, database $($script:StackDatabase)"
    Write-Host "            read-only role $reader (password: Bitwarden item '$($script:StackItems[$reader])')"
    Write-Host "            admin role $($script:StackAdminRole) (password: Bitwarden item '$($script:StackItems[$script:StackAdminRole])')"
}

function Invoke-StackStop {
    param([Parameter(Mandatory)][hashtable]$Stack)
    Assert-DockerEngine -Stack $Stack
    $before = Get-StackState -Stack $Stack
    if ($before.Containers.Count -eq 0 -and $before.Volumes.Count -eq 0) {
        Write-Host "No foliochain stack exists (Compose project '$($Stack.Project)'); nothing to stop."
        return
    }
    $already = $before.Running.Count -eq 0
    if (-not $already) {
        $stop = Invoke-Compose -Stack $Stack -Arguments @('stop')
        if ($stop.ExitCode -ne 0) { throw (New-FoliochainError "docker compose stop failed (exit code $($stop.ExitCode)).") }
    }
    $after = Get-StackState -Stack $Stack
    if ($after.Running.Count -gt 0) {
        throw (New-FoliochainError "stop did not stop every container; still running: $($after.Running -join ', ').")
    }
    $missing = @(Get-StackVolumeNames -Stack $Stack | Where-Object { $_ -notin $after.Volumes })
    if ($missing.Count -gt 0) {
        throw (New-FoliochainError "No container is running, but the volume(s) $($missing -join ', ') do not exist; the data is not kept. Run up to load the demo month again.")
    }
    $kept = @(Get-StackVolumeNames -Stack $Stack) -join ' and '
    if ($already) { Write-Host "The foliochain stack is already stopped; volumes $kept are kept." }
    else { Write-Host "Stopped: no foliochain container is running; volumes $kept are kept. Start again with: pwsh task2/stack.ps1 up" }
}

function Invoke-StackReset {
    param([Parameter(Mandatory)][hashtable]$Stack)
    Assert-DockerEngine -Stack $Stack
    $before = Get-StackState -Stack $Stack
    if ($before.Containers.Count -eq 0 -and $before.Volumes.Count -eq 0) {
        Write-Host "Nothing to reset: Compose project '$($Stack.Project)' has no container and no volume."
        return
    }
    $down = Invoke-Compose -Stack $Stack -Arguments @('down', '--volumes', '--remove-orphans')
    if ($down.ExitCode -ne 0) { throw (New-FoliochainError "docker compose down failed (exit code $($down.ExitCode)).") }
    $after = Get-StackState -Stack $Stack
    if ($after.Containers.Count -gt 0) {
        throw (New-FoliochainError "reset left container(s): $($after.Containers -join ', ').")
    }
    if ($after.Volumes.Count -gt 0) {
        throw (New-FoliochainError "reset left volume(s): $($after.Volumes -join ', ').")
    }
    Write-Host ("Reset: every container and volume of Compose project '$($Stack.Project)' is removed; the Bitwarden items are kept. " +
        'The next pwsh task2/stack.ps1 up loads the demo month again.')
}

function Invoke-StackRepair {
    # Brings every item into a state that up accepts, without any manual vault edit and without Docker. Duplicates:
    # Jano picks the item to keep (the only decision left to a person); the others go to the Bitwarden trash, and only
    # after the kept item holds a usable password. An item that is not a Login item is replaced by a new Login item
    # with the same name, its shared fields (notes, custom fields, folder, collections) and a new random password; the
    # old item goes to the trash, where Bitwarden keeps it restorable. An item without a usable password gets a new
    # random one. The next up sets the roles to the new passwords. A healthy item is never written, so a second run
    # changes nothing.
    $bw = Initialize-Bitwarden
    $null = Invoke-BwChecked -Bw $bw -Arguments @('sync') -What 'sync the vault; nothing was changed'
    $changed = $false
    foreach ($name in $script:StackItems.Values) {
        Assert-FoliochainItemName $name
        $items = Find-KeyItems -Bw $bw -ItemName $name
        if ($items.Count -eq 0) {
            Write-Host "Bitwarden item '$name' does not exist; up creates it."
            continue
        }
        $keep = if ($items.Count -gt 1) { Select-ItemToKeep -Items $items -ItemName $name } else { $items[0] }
        $fixed = @()
        if ($keep['type'] -ne $script:BwLoginItemType) {
            $saved = Save-KeyItem -Bw $bw -ItemName $name -Key (New-StackPassword) -CarryOver $keep
            $keep = @{ id = $saved.Id }
            $fixed += ('it was not a Login item; a new Login item with its notes, custom fields, folder and collections ' +
                'and a new random password (read back and matches) replaces it')
        }
        elseif (-not (Test-StackPassword (Get-ItemPassword -Item $keep -What 'bw list items'))) {
            $null = Save-KeyItem -Bw $bw -ItemName $name -Key (New-StackPassword) -Existing $keep
            $fixed += 'it had no usable password and now has a new random one (read back and matches)'
        }
        # Everything but the kept item, including an item that a new Login item replaced.
        $trash = @($items | Where-Object { $_['id'] -cne $keep['id'] })
        foreach ($item in $trash) {
            $null = Invoke-BwChecked -Bw $bw -Arguments @('delete', 'item', $item['id']) -What 'move an item to the trash'
        }
        if ($trash.Count -gt 0) {
            $left = Find-KeyItems -Bw $bw -ItemName $name
            if ($left.Count -ne 1 -or $left[0]['id'] -cne $keep['id'] -or $left[0]['type'] -ne $script:BwLoginItemType) {
                throw (New-FoliochainError "Bitwarden still has $($left.Count) items named '$name' after the cleanup. $($script:StackRepairHint)")
            }
            $fixed += "$($trash.Count) item(s) moved to the Bitwarden trash"
        }
        if ($fixed.Count -eq 0) {
            Write-Host "Bitwarden item '$name' is fine; nothing to repair."
            continue
        }
        Write-Host "Repaired Bitwarden item '$name': $($fixed -join '; ')."
        $changed = $true
    }
    if ($changed) { Write-Host 'Run pwsh task2/stack.ps1 up: it sets the database roles to the Bitwarden passwords.' }
    else { Write-Host 'Nothing to repair; pwsh task2/stack.ps1 up can use the Bitwarden items as they are.' }
}
