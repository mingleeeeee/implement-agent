<#
Runs implement-agent on this PC in Docker: Claude (Anthropic API key) implements a task, with unit tests, on a
new branch cut from staging; the runner re-checks the tests, pushes the branch and opens a PR against staging; the
local review agent (review-agent-local) reviews the PR (a normal PR, not a draft); when it passes that exact head commit (merge_ok) the
pass is reported. Otherwise Claude fixes the findings and the PR is reviewed again, up to
review.max_fix_rounds times; then it stops and leaves the PR for a human. implement-agent NEVER merges: a person
merges every PR. Every step is posted to Slack; every Claude run is a row in costs.csv.
Several runs go at the same time, up to config.json parallel.runs (each holds one slot lock, implement.lock,
implement-2.lock, ...); a run that finds every slot busy waits. Only parallel.verify of them run the full test suite at
once (verify-N.lock), so the machine's memory is not overcommitted.

  implement.ps1 -Task "Add a CSV export to the audit log page"
  implement.ps1 -TaskFile C:\path\task.md
  implement.ps1 -Issue 812                      # a GitHub issue of the target repo is the task
  implement.ps1 -Issue 812 -Task "Only the API part"

Each phase runs in its own container and gets only the secrets it needs:
  setup      IMPL_GITHUB_TOKEN (as GITHUB_TOKEN) + Slack webhook   clone staging, create impl-agent/<date>-<slug>
  implement  Anthropic API key + Slack webhook                  pip install, claude -p (Bash/Read/Edit/Write...)
  verify     NO secrets, --network none                             re-run the changed tests and the full suite
  publish    IMPL_GITHUB_TOKEN + Slack webhook                      commit, push the branch (never force), open/update PR
  gate       Slack webhook, review-agent ledger read-only           decide: review / ready / fix / stop
  (review)   review-agent-local\repo\scripts\local-run.ps1 -Pr N   the review agent's own containers and secrets
  fix        Anthropic API key + Slack webhook                  claude -p fixes failing tests / review findings
  ready      IMPL_GITHUB_TOKEN + Slack webhook                      reports the pass (only the reviewed head); never merges
Secrets are DPAPI files written by scripts\secret.ps1; a value is in this process's environment only while its
container starts (docker run -e NAME), so it never appears on a command line or in a log.

Runs are serialized (one at a time; a second run waits). Layout under -Root (default %USERPROFILE%\implement-agent-local):
  secrets\<NAME>.xml   runs\<run id>\ (request, state, pr.json, verify.json, claude.jsonl)   implement.log
  ledger\costs.csv     one row per Claude run (implement / fix_N): time, run, status, cost_usd, turns, model, PR
Local mode (no GitHub at all; for when there is no write token yet):
  implement.ps1 -Local -SourceRepo C:\path\to\your-repo -TaskFile C:\path\task.md
    The PC bundles refs/remotes/origin/staging of -SourceRepo (fetch it first); setup clones from that bundle with
    no token; implement -> verify -> (fix -> verify while tests fail) -> commit. The commit stays on the branch in
    the run's Docker volume, and runs\<id>\result.bundle / result.patch hold it. Nothing is pushed.
  implement.ps1 -Resume <run id>
    Later, with the write token: pushes that branch, opens the PR and runs the review loop as usual.
    Also for a run that stopped because publish failed after its tests: publishes again from its workspace, then goes on.
    Also for a run whose tests were cut off (Docker stopped): runs the tests again from its workspace, then publishes.
Continue a finished PR (more fix rounds, e.g. findings left on a merge_ok):
  implement.ps1 -Continue <run id>
Follow-up work on the same PR (merges the current staging first, then implement -> verify -> publish -> review):
  implement.ps1 -Continue <run id> -TaskFile C:\path\followup.md
    A fresh workspace on the run's PR branch at the reviewed head; then gate(post) -> fix -> verify -> publish ->
    review ..., counting the run's earlier fix rounds. Refuses if someone pushed after the review.
Works in Windows PowerShell 5.1 and PowerShell 7.
#>
param(
    [string]$Task = '',
    [string]$TaskFile = '',
    [int]$Issue = 0,
    [string]$Root = (Join-Path $env:USERPROFILE 'implement-agent-local'),
    [string]$ReviewAgentRoot = (Join-Path $env:USERPROFILE 'review-agent-local'),
    [switch]$KeepWorkspace,
    [switch]$Local,
    [string]$SourceRepo = '',
    [string]$Resume = '',
    [string]$Continue = '',
    [string]$FullSuite = '',
    [string]$Image = ''
)

$AgentDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$script:IaParallel = [pscustomobject]@{ Runs = 1; Verify = 1 }
$script:IaRunSlot = 0
$script:IaVerifyWaitSec = 14400
# Secret names on this PC -> the name the container sees.
$PhaseSecrets = @{
    'setup'     = @{ 'IMPL_GITHUB_TOKEN' = 'GITHUB_TOKEN'; 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
    'implement' = @{ 'AGENT_ANTHROPIC_API_KEY' = 'AGENT_ANTHROPIC_API_KEY'; 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
    'verify'    = @{}
    'publish'   = @{ 'IMPL_GITHUB_TOKEN' = 'GITHUB_TOKEN'; 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
    'gate'      = @{ 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
    'fix'       = @{ 'AGENT_ANTHROPIC_API_KEY' = 'AGENT_ANTHROPIC_API_KEY'; 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
    'ready'     = @{ 'IMPL_GITHUB_TOKEN' = 'GITHUB_TOKEN'; 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
    'commit'    = @{ 'SLACK_WEBHOOK_URL' = 'SLACK_WEBHOOK_URL' }
}
$PhaseLimits = @{
    'setup'     = @()
    'implement' = @('--memory', '8g', '--cpus', '4', '--pids-limit', '4096')
    'verify'    = @('--memory', '12g', '--cpus', '12', '--pids-limit', '4096', '--network', 'none')
    'publish'   = @()
    'gate'      = @()
    'fix'       = @('--memory', '8g', '--cpus', '4', '--pids-limit', '4096')
    'ready'     = @()
    'commit'    = @()  # network only to post to Slack; it gets no GitHub token
}

function Get-IaPaths([string]$Root, [string]$RunId) {
    [pscustomobject]@{
        Root = $Root; Secrets = (Join-Path $Root 'secrets'); Runs = (Join-Path $Root 'runs')
        Run = (Join-Path (Join-Path $Root 'runs') $RunId); Log = (Join-Path $Root 'implement.log')
        Ledger = (Join-Path $Root 'ledger')
        Lock = (Join-Path $Root 'implement.lock')
        Ids = (Join-Path (Join-Path $Root 'runs') '.ids')
    }
}

# Set to the run id once a run has one: with runs in parallel, every line of the shared log says which run wrote it.
$script:IaLogTag = ''
function Write-IaLog([string]$Path, [string]$Message) {
    $line = "$(Get-Date -Format s) $(if ($script:IaLogTag) { "[$script:IaLogTag] " })$Message"
    Write-Host $line
    # Another run may be appending at this moment (the file is opened exclusively for a few ms): retry, never fail the run.
    for ($i = 0; $i -lt 100; $i++) {
        try { [IO.File]::AppendAllText($Path, $line + "`n", [Text.UTF8Encoding]::new($false)); return }
        catch [IO.IOException] { Start-Sleep -Milliseconds (20 + (Get-Random -Maximum 40)) }
    }
}

# One argument quoted for a Windows command line (the rules CommandLineToArgvW reads back).
function ConvertTo-IaArg([string]$Arg) {
    if ($Arg -ne '' -and $Arg -notmatch '[\s"]') { return $Arg }
    $sb = [Text.StringBuilder]::new('"')
    $bs = 0
    foreach ($c in $Arg.ToCharArray()) {
        if ($c -eq '\') { $bs++; continue }
        if ($c -eq '"') { [void]$sb.Append('\' * (2 * $bs + 1)).Append('"') }
        else { [void]$sb.Append('\' * $bs).Append($c) }
        $bs = 0
    }
    [void]$sb.Append('\' * (2 * $bs)).Append('"')
    return $sb.ToString()
}

# Reads a stream line by line on a background task into a queue (PowerShell events do not fire while the
# script blocks, so the reading is done in .NET). Lines over 8000 chars are cut.
if (-not ('IaLinePump' -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Collections.Concurrent;
using System.Threading.Tasks;
public static class IaLinePump {
    public static Task Start(StreamReader reader, ConcurrentQueue<string> queue) {
        return Task.Factory.StartNew(() => {
            try {
                string line;
                while ((line = reader.ReadLine()) != null) {
                    queue.Enqueue(line.Length > 8000 ? line.Substring(0, 8000) + " (cut)" : line);
                }
            } catch (Exception ex) {
                queue.Enqueue("(output read failed: " + ex.GetType().Name + ")");
            }
        }, TaskCreationOptions.LongRunning);
    }
}
"@
}

# Runs a program with a time limit (the process tree is killed at the limit, Code 124). Output lines go to
# $OnLine as they arrive (so a long phase shows progress) and the last MaxLines are returned. @{ Code; Out }
# The child inherits this process's environment (that is how a secret reaches `docker run -e NAME`).
function Invoke-IaProcess([string]$Exe, [string[]]$ArgList, [int]$TimeoutSec, [scriptblock]$OnLine = $null, [int]$MaxLines = 400) {
    $psi = [Diagnostics.ProcessStartInfo]::new($Exe)
    $psi.Arguments = (@($ArgList) | ForEach-Object { ConvertTo-IaArg $_ }) -join ' '
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $psi.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
    $queue = [Collections.Concurrent.ConcurrentQueue[string]]::new()
    $p = [Diagnostics.Process]::new()
    $p.StartInfo = $psi
    $kept = [Collections.Generic.List[string]]::new()
    $drain = {
        $l = $null
        while ($queue.TryDequeue([ref]$l)) {
            if ($l -eq '') { continue }
            $kept.Add($l)
            if ($kept.Count -gt $MaxLines) { $kept.RemoveAt(0) }
            if ($OnLine) { & $OnLine $l }
        }
    }
    $pumps = @()
    try {
        [void]$p.Start()
        $pumps = @([IaLinePump]::Start($p.StandardOutput, $queue), [IaLinePump]::Start($p.StandardError, $queue))
        $deadline = (Get-Date).AddSeconds($TimeoutSec)
        $code = $null
        while ($null -eq $code) {
            if ($p.WaitForExit(500)) { $p.WaitForExit(); $code = $p.ExitCode }
            elseif ((Get-Date) -gt $deadline) {
                $prev = $ErrorActionPreference
                $ErrorActionPreference = 'Continue'
                try { & "$env:SystemRoot\System32\taskkill.exe" /T /F /PID $p.Id 2>&1 | Out-Null } catch { }
                finally { $ErrorActionPreference = $prev }
                try { $p.Kill() } catch { }
                [void]$p.WaitForExit(10000)
                $code = 124
            }
            & $drain
        }
        foreach ($t in $pumps) { [void]$t.Wait(10000) }
        & $drain
    } finally {
        $p.Dispose()
    }
    $out = @($kept)
    if ($code -eq 124) { $out += "(killed after ${TimeoutSec}s)" }
    return @{ Code = $code; Out = $out }
}

# Replaced by the tests.
function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300, [scriptblock]$OnLine = $null) {
    if (-not $script:DockerExe) {
        $cmd = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd) { return @{ Code = 127; Out = @('docker not found') } }
        $script:DockerExe = $cmd.Source
    }
    return Invoke-IaProcess $script:DockerExe $DockerArgs $TimeoutSec $OnLine
}

function Read-IaSecret([string]$Dir, [string]$Name) {
    $f = Join-Path $Dir "$Name.xml"
    if (-not (Test-Path -LiteralPath $f)) { return $null }
    $secure = Import-Clixml -LiteralPath $f
    return [Net.NetworkCredential]::new('', $secure).Password
}

# Replaced by the tests. Posts from the PC only when a container could not report for itself (killed, not started).
function Send-IaSlack([string]$Webhook, [string]$Text) {
    if (-not $Webhook -or -not $Webhook.StartsWith('https://hooks.slack.com/')) { return }
    try {
        $body = [Text.Encoding]::UTF8.GetBytes((@{ text = $Text } | ConvertTo-Json -Compress))
        Invoke-RestMethod -Method Post -Uri $Webhook -Body $body -ContentType 'application/json; charset=utf-8' -TimeoutSec 20 | Out-Null
    } catch { }
}

function Enter-IaLock([string]$Path) {
    try {
        return [IO.File]::Open($Path, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch [IO.IOException] {
        return $null
    }
}

# Slot N's lock file: run slots are implement.lock (slot 1, the name a single-run setup always used), implement-2.lock, ...;
# full-suite slots are verify-1.lock, verify-2.lock, ...
function Get-IaSlotPath([string]$Root, [string]$Kind, [int]$Index) {
    if ($Kind -eq 'run') { return (Join-Path $Root $(if ($Index -le 1) { 'implement.lock' } else { "implement-$Index.lock" })) }
    return (Join-Path $Root "$Kind-$Index.lock")
}

# The first free slot of Count, held until the returned handle is disposed (or the process ends, even if killed); $null if all are busy.
function Enter-IaSlot([string]$Root, [string]$Kind, [int]$Count) {
    for ($i = 1; $i -le [Math]::Max(1, $Count); $i++) {
        $h = Enter-IaLock (Get-IaSlotPath $Root $Kind $i)
        if ($h) { return [pscustomobject]@{ Handle = $h; Index = $i } }
    }
    return $null
}

# A place in the queue for a Kind slot: a file this process keeps open, named by the time it began to wait. It goes away
# with the process, even when that is killed.
function New-IaTicket([string]$Root, [string]$Kind) {
    $name = '{0}-wait-{1:D20}-{2}-{3}.ticket' -f $Kind, (Get-Date).ToUniversalTime().Ticks, $PID, ([guid]::NewGuid().ToString('N').Substring(0, 6))
    $h = New-Object IO.FileStream((Join-Path $Root $name), [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None, 64, [IO.FileOptions]::DeleteOnClose)
    return [pscustomobject]@{ Handle = $h; Name = $name }
}

# How many runs began to wait for a Kind slot before the ticket Name (a file nobody holds any more does not count).
function Get-IaWaitingBefore([string]$Root, [string]$Kind, [string]$Name) {
    $n = 0
    foreach ($f in @(Get-ChildItem -LiteralPath $Root -Filter "$Kind-wait-*.ticket" -File -ErrorAction SilentlyContinue)) {
        if ([string]::CompareOrdinal($f.Name, $Name) -ge 0) { continue }
        try {
            [IO.File]::Open($f.FullName, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite).Dispose()
            Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue
        } catch [IO.FileNotFoundException] { } catch { $n++ }
    }
    return $n
}

# Waits up to WaitSec for a free slot; $null when none came free. The run that has waited longest goes first. CountNow (optional)
# gives the number of slots again at every try, so a change of config.json reaches runs that already wait.
function Wait-IaSlot([string]$Root, [string]$Kind, [int]$Count, [int]$WaitSec, [string]$LogPath, [string]$What, [scriptblock]$CountNow = $null) {
    $ticket = New-IaTicket $Root $Kind
    try {
        $slot = $null
        if ((Get-IaWaitingBefore $Root $Kind $ticket.Name) -eq 0) { $slot = Enter-IaSlot $Root $Kind $Count }
        if ($slot) { return $slot }
        Write-IaLog $LogPath "$What waits: all $Count $Kind slot(s) are busy"
        $until = (Get-Date).AddSeconds($WaitSec)
        while (-not $slot -and (Get-Date) -lt $until) {
            Start-Sleep -Seconds ([Math]::Min(20, [Math]::Max(1, $WaitSec)))
            if ($CountNow) { try { $Count = [int](& $CountNow) } catch { } }
            if ((Get-IaWaitingBefore $Root $Kind $ticket.Name) -eq 0) { $slot = Enter-IaSlot $Root $Kind $Count }
        }
        return $slot
    } finally { $ticket.Handle.Dispose() }
}

# True when another run holds one of the run slots other than Mine (checked by trying the lock for an instant).
function Test-IaOtherRunBusy([string]$Root, [int]$Count, [int]$Mine) {
    for ($i = 1; $i -le [Math]::Max(1, $Count); $i++) {
        if ($i -eq $Mine) { continue }
        $h = Enter-IaLock (Get-IaSlotPath $Root 'run' $i)
        if (-not $h) { return $true }
        $h.Dispose()
    }
    return $false
}

# How many runs and full-suite runs may go at once (config.json "parallel"; 1 and 1 when it is missing).
function Get-IaParallel([string]$Dir) {
    $cfg = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $Dir 'config.json') | ConvertFrom-Json
    $runs = 1; $verify = 1
    if ($cfg.parallel) {
        if ([int]$cfg.parallel.runs -ge 1) { $runs = [int]$cfg.parallel.runs }
        if ([int]$cfg.parallel.verify -ge 1) { $verify = [int]$cfg.parallel.verify }
    }
    return [pscustomobject]@{ Runs = $runs; Verify = [Math]::Min($verify, $runs) }
}

# A new run id (yyyyMMdd-HHmmss) that no other run has: claimed by creating runs\.ids\<id> (fails if it exists), so two runs
# starting in the same second never share a name, a branch or a docker volume.
function New-IaUniqueRunId($Paths) {
    New-Item -ItemType Directory -Force $Paths.Ids | Out-Null
    for ($i = 0; $i -lt 120; $i++) {
        $id = New-IaRunId
        if (-not (Test-Path -LiteralPath (Join-Path $Paths.Runs $id))) {
            try {
                $f = [IO.File]::Open((Join-Path $Paths.Ids $id), [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
                $f.Dispose()
                return $id
            } catch [IO.IOException] { }
        }
        Start-Sleep -Milliseconds 1100
    }
    throw 'no free run id'
}

# The image tag is a hash of the files that go into it, so any edit builds a new image.
function Get-IaImageTag([string]$Dir) {
    $files = @('deploy\Dockerfile', 'deploy\target-requirements.txt', 'config.json') + @(Get-ChildItem -LiteralPath (Join-Path $Dir 'agent') -Filter *.py -File | ForEach-Object { "agent\$($_.Name)" }) +
        @(Get-ChildItem -LiteralPath (Join-Path $Dir 'prompts') -File | ForEach-Object { "prompts\$($_.Name)" })
    $sb = [Text.StringBuilder]::new()
    foreach ($f in ($files | Sort-Object)) {
        [void]$sb.Append($f).Append('=').Append((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $Dir $f)).Hash).Append(';')
    }
    $sha = [Security.Cryptography.SHA256]::Create()
    $hash = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($sb.ToString())) | ForEach-Object { $_.ToString('x2') })
    return "implement-agent:$($hash.Substring(0, 12))"
}

function Get-IaImage($Paths, [string]$Dir) {
    $tag = Get-IaImageTag $Dir
    if ((Invoke-Docker @('image', 'inspect', $tag, '--format', 'ok') 60).Code -ne 0) {
        Write-IaLog $Paths.Log "building $tag"
        $b = Invoke-Docker @('build', '-q', '-f', (Join-Path $Dir 'deploy\Dockerfile'), '-t', $tag, $Dir) 1800
        if ($b.Code -ne 0) { throw "docker build failed: $(($b.Out | Select-Object -Last 15) -join ' | ')" }
        # Another run may still need its older image for its next phase: clean up only when no other run is going.
        if ($script:IaRunSlot -and (Test-IaOtherRunBusy $Paths.Root $script:IaParallel.Runs $script:IaRunSlot)) {
            Write-IaLog $Paths.Log 'older implement-agent images kept: another run is going'
        } else {
            $old = Invoke-Docker @('image', 'ls', 'implement-agent', '--format', '{{.Repository}}:{{.Tag}}') 60
            foreach ($t in $old.Out) { if ($t -and $t -ne $tag) { Invoke-Docker @('rmi', $t) 120 | Out-Null } }
        }
    }
    return $tag
}

# The arguments of one phase's `docker run` (secrets by name only) and the variables to set while it starts.
function Get-IaPhaseArgs([string]$Phase, [string]$RunId, [string]$Volume, [string]$RunDir, [string]$Image, [hashtable]$Secrets,
                         [hashtable]$ExtraEnv = @{}, [string[]]$Mounts = @()) {
    $a = @('run', '--rm', '--name', "impl-agent-$RunId-$Phase", '--label', 'implement-agent=1',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges') + $PhaseLimits[$Phase] +
        @('-v', "${Volume}:/work/ws", '-v', "${RunDir}:/work/run")
    foreach ($m in $Mounts) { $a += @('-v', $m) }
    $vars = @{}
    foreach ($k in $ExtraEnv.Keys) { $vars[$k] = $ExtraEnv[$k]; $a += @('-e', $k) }
    foreach ($k in $PhaseSecrets[$Phase].Keys) {
        $inside = $PhaseSecrets[$Phase][$k]
        if ($Secrets[$k]) { $vars[$inside] = $Secrets[$k]; $a += @('-e', $inside) }
    }
    return @{ Args = ($a + @($Image, $Phase)); Vars = $vars }
}

function Invoke-IaPhase($Paths, [string]$Phase, [string]$RunId, [string]$Volume, [string]$Image, [hashtable]$Secrets, [int]$TimeoutSec,
                        [hashtable]$ExtraEnv = @{}, [string[]]$Mounts = @()) {
    $spec = Get-IaPhaseArgs $Phase $RunId $Volume $Paths.Run $Image $Secrets $ExtraEnv $Mounts
    $set = @()
    $log = $Paths.Log
    $onLine = { param($l) Write-IaLog $log "  [$Phase] $l" }.GetNewClosure()
    $testSlot = $null
    try {
        if ($Phase -eq 'verify' -and $ExtraEnv['VERIFY_PART'] -ne 'quick') {
            # The full suite is the heavy part: only parallel.verify runs do it at once.
            $testSlot = Wait-IaSlot $Paths.Root 'verify' $script:IaParallel.Verify $script:IaVerifyWaitSec $Paths.Log 'verify' { (Get-IaParallel $AgentDir).Verify }
            if (-not $testSlot) {
                Write-IaLog $Paths.Log 'verify gave up waiting for a test slot'
                Send-IaSlack $Secrets['SLACK_WEBHOOK_URL'] "*implement-agent* ``$RunId`` - :x: phase ``verify`` did not start: no free test slot (see implement.log on the PC)"
                return 1
            }
        }
        foreach ($k in $spec.Vars.Keys) { Set-Item -Path "env:$k" -Value $spec.Vars[$k]; $set += $k }
        if ($testSlot) { [IO.File]::WriteAllText((Join-Path $Paths.Run 'suite.started'), "$(Get-Date -Format s)") }
        Write-IaLog $Paths.Log "$Phase start$(if ($testSlot) { " (test slot $($testSlot.Index))" })"
        $r = Invoke-Docker $spec.Args $TimeoutSec $onLine
    } finally {
        foreach ($k in $set) { Remove-Item -Path "env:$k" -ErrorAction SilentlyContinue }
        if ($testSlot) { $testSlot.Handle.Dispose() }
    }
    if ($r.Code -eq 124) { Invoke-Docker @('rm', '-f', "impl-agent-$RunId-$Phase") 60 | Out-Null }
    Write-IaLog $Paths.Log "$Phase exit=$($r.Code)"
    # 0 = done, 1 = the phase reported its own failure to Slack; anything else means it could not.
    if ($r.Code -ne 0 -and $r.Code -ne 1) {
        $why = if ($r.Code -eq 124) { "was stopped after $([int]($TimeoutSec / 60)) min" } else { "exited with $($r.Code): $((@($r.Out) | Select-Object -Last 2) -join ' ')" }
        Send-IaSlack $Secrets['SLACK_WEBHOOK_URL'] "*implement-agent* ``$RunId`` - :x: phase ``$Phase`` $why (see implement.log on the PC)"
    }
    return $r.Code
}

function New-IaRunId { return (Get-Date -Format 'yyyyMMdd-HHmmss') }

function Get-IaTaskText([string]$Task, [string]$TaskFile) {
    $text = $Task
    if ($TaskFile) {
        if (-not (Test-Path -LiteralPath $TaskFile)) { throw "task file not found: $TaskFile" }
        $fileText = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $TaskFile).Path, [Text.Encoding]::UTF8)
        $text = if ($text) { "$fileText`n`n$text" } else { $fileText }
    }
    return $text.Trim()
}

# Replaced by the tests. Runs the local review agent on one PR; it posts its review to its own Slack channel and
# records the verdict in its ledger, which the gate phase reads.
function Invoke-IaReview($Paths, [string]$ReviewAgentRoot, [int]$Pr, [int]$TimeoutSec) {
    $script = Join-Path $ReviewAgentRoot 'repo\scripts\local-run.ps1'
    if (-not (Test-Path -LiteralPath $script)) {
        Write-IaLog $Paths.Log "review agent not found at $script"
        return 127
    }
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $log = $Paths.Log
    Write-IaLog $Paths.Log "review agent: PR #$Pr"
    $r = Invoke-IaProcess $ps @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $script, '-Pr', "$Pr", '-Root', $ReviewAgentRoot) $TimeoutSec { param($l) Write-IaLog $log "  [review] $l" }.GetNewClosure()
    Write-IaLog $Paths.Log "review agent exit=$($r.Code)"
    return $r.Code
}

# Replaced by the tests. The full suite of a run in a process of its own, so that it goes on while the review agent works:
# this script again with -FullSuite <run id>. Returns the process.
function Start-IaFullSuite($Paths, [string]$RunId, [string]$Image) {
    Remove-Item -LiteralPath (Join-Path $Paths.Run 'suite.started') -ErrorAction SilentlyContinue
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $AgentDir 'scripts\implement.ps1'), '-FullSuite', $RunId, '-Image', $Image, '-Root', $Paths.Root)
    return Start-Process -FilePath $ps -ArgumentList (($a | ForEach-Object { ConvertTo-IaArg $_ }) -join ' ') -WindowStyle Hidden -PassThru
}

# Replaced by the tests. Waits for that process; when it does not end in time it is stopped (the gate then finds no result).
function Wait-IaFullSuite($Paths, $Process, [int]$TimeoutSec) {
    if (-not $Process.WaitForExit($TimeoutSec * 1000)) {
        Write-IaLog $Paths.Log 'the full suite did not end in time'
        try { $Process.Kill() } catch { }
    }
}

# True when the full suite of this run has its test slot (Invoke-IaPhase writes the mark before the container starts).
function Test-IaSuiteStarted($Paths) { return (Test-Path -LiteralPath (Join-Path $Paths.Run 'suite.started')) }

# Replaced by the tests. Ends a full suite that still waits for a test slot: the change gets a fix first, and the fixed
# version gets its own full suite next to its review. One that got its slot in this moment loses its container too.
function Stop-IaFullSuite($Paths, $Process, [string]$RunId) {
    try { $Process.Kill(); $Process.WaitForExit(30000) | Out-Null } catch { }
    if (Test-IaSuiteStarted $Paths) { Invoke-Docker @('rm', '-f', "impl-agent-$RunId-verify") 120 | Out-Null }
}

# What the process of Start-IaFullSuite does: wait for a test slot, then the verify phase with only the full suite.
function Invoke-IaFullSuite([string]$Root, [string]$RunId, [string]$Image) {
    if ($RunId -notmatch '^[0-9]{8}-[0-9]{6}$' -or -not $Image) { throw 'give -FullSuite <run id> and -Image' }
    $paths = Get-IaPaths $Root $RunId
    $script:IaLogTag = $RunId
    $script:IaParallel = Get-IaParallel $AgentDir
    $cfg = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $AgentDir 'config.json') | ConvertFrom-Json
    $timeout = [int]$cfg.verify.changed_tests_timeout_seconds + [int]$cfg.verify.full_suite_timeout_seconds + 600
    $secrets = @{ 'SLACK_WEBHOOK_URL' = (Read-IaSecret $paths.Secrets 'SLACK_WEBHOOK_URL') }
    return Invoke-IaPhase $paths 'verify' $RunId "impl-agent-$RunId" $Image $secrets $timeout @{ VERIFY_PART = 'full' }
}

function Read-IaJson([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    try { return (Get-Content -Raw -Encoding utf8 -LiteralPath $Path | ConvertFrom-Json) } catch { return $null }
}

# Replaced by the tests. git on the PC, only used to bundle the source branch in local mode.
function Invoke-IaGit([string[]]$GitArgs, [int]$TimeoutSec = 600) {
    $cmd = Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) { return @{ Code = 127; Out = @('git not found') } }
    return Invoke-IaProcess $cmd.Source $GitArgs $TimeoutSec
}

# Local mode: a git bundle of refs/remotes/origin/<base> of the checkout on this PC, one file per commit, shared by
# runs. Uses only what the checkout already fetched: no network, no token.
function New-IaSourceBundle($Paths, [string]$SourceRepo, [string]$Base) {
    if (-not $SourceRepo -or -not (Test-Path -LiteralPath $SourceRepo)) { throw "local mode needs -SourceRepo (a checkout of the target repo): '$SourceRepo'" }
    $ref = "refs/remotes/origin/$Base"
    $r = Invoke-IaGit @('-C', $SourceRepo, 'rev-parse', '--verify', '--quiet', $ref) 60
    $sha = "$(@($r.Out) | Select-Object -First 1)".Trim()
    if ($r.Code -ne 0 -or $sha -notmatch '^[0-9a-f]{40}$') { throw "$ref not found in $SourceRepo (git fetch origin $Base first)" }
    $dir = Join-Path $Paths.Root 'source'
    New-Item -ItemType Directory -Force $dir | Out-Null
    $name = "$Base-$($sha.Substring(0, 12)).bundle"
    $file = Join-Path $dir $name
    if (-not (Test-Path -LiteralPath $file)) {
        $r = Invoke-IaGit @('-C', $SourceRepo, 'bundle', 'create', "$file.tmp", $ref) 1800
        if ($r.Code -ne 0) { Remove-Item -LiteralPath "$file.tmp" -ErrorAction SilentlyContinue; throw "git bundle create failed: $((@($r.Out) | Select-Object -Last 2) -join ' ')" }
        Move-Item -LiteralPath "$file.tmp" $file
    }
    return [pscustomobject]@{ Dir = $dir; Name = $name; Sha = $sha }
}

# Mode: full (GitHub from the start), local (no GitHub: ends with a local commit), resume (a finished local run:
# push it, open the PR, then the same review loop as full).
function Invoke-IaRun($Paths, [string]$RunId, [string]$TaskText, [int]$Issue, [string]$ReviewAgentRoot, [switch]$KeepWorkspace,
                      [string]$Mode = 'full', $Source = $null) {
    if ((Invoke-Docker @('info', '--format', '{{.ServerVersion}}') 60).Code -ne 0) { throw 'Docker is not running' }
    $secrets = @{}
    foreach ($k in @('AGENT_ANTHROPIC_API_KEY', 'IMPL_GITHUB_TOKEN', 'SLACK_WEBHOOK_URL')) { $secrets[$k] = Read-IaSecret $Paths.Secrets $k }
    $needed = @('AGENT_ANTHROPIC_API_KEY', 'IMPL_GITHUB_TOKEN')
    if ($Mode -eq 'local') { $needed = @('AGENT_ANTHROPIC_API_KEY'); $secrets.Remove('IMPL_GITHUB_TOKEN') }
    foreach ($k in $needed) {
        if (-not $secrets[$k]) { throw "secret $k is not set (run scripts\secret.ps1 -Name $k)" }
    }
    if (-not $secrets['SLACK_WEBHOOK_URL']) { Write-IaLog $Paths.Log 'warning: SLACK_WEBHOOK_URL is not set, no Slack posts' }

    $image = Get-IaImage $Paths $AgentDir
    $cfg = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $AgentDir 'config.json') | ConvertFrom-Json
    $volume = "impl-agent-$RunId"
    if ($Mode -eq 'resume') {
        $st = Read-IaJson (Join-Path $Paths.Run 'state.json')
        # local_done: a finished local run; verify_done: the tests ran, then publish failed (GitHub was down). Both start at publish.
        # implement_done / fix_N_done: Docker stopped while the tests ran. The work is in the volume: the tests run first.
        # implement_refused: the API refused Claude's call (e.g. the monthly limit). Claude works again, then the tests.
        if (-not $st -or [string]$st.phase -notmatch '^(local_done|verify_done|implement_done|fix_[0-9]+_done|implement_refused)$') { throw "run $RunId has nothing to publish (phase: $(if ($st) { $st.phase } else { 'none' }))" }
        if ((Invoke-Docker @('volume', 'inspect', $volume) 60).Code -ne 0) { throw "docker volume $volume is gone; nothing to resume" }
    } elseif ($Mode -eq 'continue') {
        $st = Read-IaJson (Join-Path $Paths.Run 'state.json')
        if (-not $st -or -not $st.pr_number) { throw "run $RunId has no PR to continue (phase: $(if ($st) { $st.phase } else { 'none' }))" }
        if ($TaskText) {
            $fu = [ordered]@{ task = $TaskText; at = (Get-Date).ToString('o') }
            [IO.File]::WriteAllText((Join-Path $Paths.Run 'followup.json'), ($fu | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
        }
        # Everything of a published run is on GitHub: start from a clean workspace.
        if ((Invoke-Docker @('volume', 'inspect', $volume) 60).Code -eq 0) { Invoke-Docker @('volume', 'rm', '-f', $volume) 120 | Out-Null }
        if ((Invoke-Docker @('volume', 'create', '--label', 'implement-agent=1', $volume) 60).Code -ne 0) { throw "docker volume create $volume failed" }
    } else {
        if ($Mode -eq 'local' -and -not $Source) { throw 'local mode needs the source bundle' }
        New-Item -ItemType Directory -Force $Paths.Run | Out-Null
        $req = [ordered]@{ run_id = $RunId; task = $TaskText; issue = $(if ($Issue) { $Issue } else { $null }) }
        [IO.File]::WriteAllText((Join-Path $Paths.Run 'request.json'), ($req | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
        if ((Invoke-Docker @('volume', 'create', '--label', 'implement-agent=1', $volume) 60).Code -ne 0) { throw "docker volume create $volume failed" }
    }
    $ledgerMount = "$(Join-Path $ReviewAgentRoot 'data\state'):/review/state:ro"
    New-Item -ItemType Directory -Force $Paths.Ledger | Out-Null
    $costMount = "$($Paths.Ledger):/work/ledger"
    $impTimeout = [int]$cfg.implement.timeout_seconds + 1800
    $verTimeout = [int]$cfg.verify.changed_tests_timeout_seconds + [int]$cfg.verify.full_suite_timeout_seconds + 600
    $phase = { param($name, $timeout, $envVars = @{}, $mounts = @()) Invoke-IaPhase $Paths $name $RunId $volume $image $secrets $timeout $envVars $mounts }
    $finished = $false
    $keep = $false
    try {
        if ($Mode -eq 'local') {
            $localEnv = @{ IMPL_LOCAL = '1'; IMPL_SOURCE_BUNDLE = "/work/src/$($Source.Name)" }
            if ((& $phase 'setup' 1800 $localEnv @("$($Source.Dir):/work/src:ro")) -ne 0) { return }
            # The volume holds the commit that -Resume pushes later: always kept.
            $keep = $true
            if ((& $phase 'implement' $impTimeout @{} @($costMount)) -eq 1) { Write-IaLog $Paths.Log 'implement phase failed (API refused or error): nothing committed; start a new -Local run once the API works'; return }
            & $phase 'verify' $verTimeout | Out-Null
            for ($i = 0; $i -lt [int]$cfg.review.max_fix_rounds; $i++) {
                $v = Read-IaJson (Join-Path $Paths.Run 'verify.json')
                if ($v -and $v.ok) { break }
                Write-IaLog $Paths.Log "tests do not pass yet: local fix round $($i + 1)"
                if ((& $phase 'fix' $impTimeout @{} @($costMount)) -ne 0) { Write-IaLog $Paths.Log 'fix phase failed: no more fix rounds'; break }
                & $phase 'verify' $verTimeout | Out-Null
            }
            & $phase 'commit' 900 @{ IMPL_LOCAL = '1' } | Out-Null
            return
        }
        # The changed and the related tests run first; the full suite goes next to the review (see Start-IaFullSuite).
        $quick = @{ VERIFY_PART = 'quick' }
        $fromPost = $false
        if ($Mode -eq 'continue' -and $TaskText) {
            # Follow-up: new work on the same PR, then the usual loop from gate(pre)
            if ((& $phase 'setup' 1800 @{ IMPL_CONTINUE = '1'; IMPL_FOLLOWUP = '1' }) -ne 0) { return }
            if ((& $phase 'implement' $impTimeout @{} @($costMount)) -eq 1) { Write-IaLog $Paths.Log 'follow-up implement phase failed (API refused or error): nothing published'; return }
            & $phase 'verify' $verTimeout $quick | Out-Null
            if ((& $phase 'publish' 1200) -ne 0) { return }
        } elseif ($Mode -eq 'continue') {
            if ((& $phase 'setup' 1800 @{ IMPL_CONTINUE = '1' }) -ne 0) { return }
            $fromPost = $true
        } else {
            if ($Mode -ne 'resume') {
                if ((& $phase 'setup' 1800) -ne 0) { return }
                if ((& $phase 'implement' $impTimeout @{} @($costMount)) -eq 1) { Write-IaLog $Paths.Log 'implement phase failed (API refused or error): nothing published'; return }
                & $phase 'verify' $verTimeout $quick | Out-Null
            } elseif ([string]$st.phase -eq 'implement_refused') {
                # The API refused Claude's call: the work was never finished, so it is done again before anything is published.
                if ((& $phase 'implement' $impTimeout @{} @($costMount)) -eq 1) { Write-IaLog $Paths.Log 'implement phase failed again: nothing published'; return }
                if ((& $phase 'verify' $verTimeout $quick) -ne 0) { Write-IaLog $Paths.Log 'verify did not finish: nothing published'; return }
            } elseif ([string]$st.phase -match '^(implement|fix_[0-9]+)_done$') {
                # Never publish work whose tests did not finish.
                if ((& $phase 'verify' $verTimeout $quick) -ne 0) { Write-IaLog $Paths.Log 'verify did not finish: nothing published'; return }
            }
            if ((& $phase 'publish' 1200) -ne 0) { return }
        }
        # gate -> (review agent) -> gate -> ready | fix -> verify -> publish -> gate ...; the gate counts the fix rounds,
        # this cap only guards against a loop if it misbehaved. Continue starts at gate(post) on the review already done.
        for ($i = 0; $i -le [int]$cfg.review.max_fix_rounds + 1; $i++) {
            if ($fromPost) {
                $fromPost = $false
                if ((& $phase 'gate' 300 @{ GATE_STAGE = 'post' } @($ledgerMount)) -ne 0) { return }
                $d = Read-IaJson (Join-Path $Paths.Run 'decision.json')
            } else {
                if ((& $phase 'gate' 300 @{ GATE_STAGE = 'pre' }) -ne 0) { return }
                $d = Read-IaJson (Join-Path $Paths.Run 'decision.json')
            }
            if ($d -and $d.action -eq 'review') {
                $suite = if ($d.full_suite) { Start-IaFullSuite $Paths $RunId $image } else { $null }
                Invoke-IaReview $Paths $ReviewAgentRoot ([int]$d.pr_number) ([int]$cfg.review.review_timeout_seconds) | Out-Null
                if ($suite -and -not (Test-IaSuiteStarted $Paths)) {
                    # Still waiting for a test slot: when the review already asks for a fix, testing this version is wasted time.
                    $peekFile = Join-Path $Paths.Run 'peek.json'
                    Remove-Item -LiteralPath $peekFile -ErrorAction SilentlyContinue
                    & $phase 'gate' 300 @{ GATE_STAGE = 'peek' } @($ledgerMount) | Out-Null
                    $next = Read-IaJson $peekFile
                    if ($next -and $next.action -eq 'fix' -and -not (Test-IaSuiteStarted $Paths)) {
                        Write-IaLog $Paths.Log 'the review asks for a fix and the full suite has not started: fix first'
                        Stop-IaFullSuite $Paths $suite $RunId
                        $suite = $null
                    }
                }
                if ($suite) { Wait-IaFullSuite $Paths $suite ($verTimeout + $script:IaVerifyWaitSec) }
                if ((& $phase 'gate' 300 @{ GATE_STAGE = 'post' } @($ledgerMount)) -ne 0) { return }
                $d = Read-IaJson (Join-Path $Paths.Run 'decision.json')
            }
            $action = if ($d) { [string]$d.action } else { 'stop' }
            Write-IaLog $Paths.Log "decision: $action ($(if ($d) { $d.reason }))"
            if ($action -eq 'ready') {
                $finished = (& $phase 'ready' 600) -eq 0
                return
            }
            if ($action -ne 'fix') { $finished = $true; return }
            # A failed fix phase changed nothing: verifying and publishing it would only start another round on stale feedback.
            if ((& $phase 'fix' $impTimeout @{} @($costMount)) -ne 0) {
                Write-IaLog $Paths.Log 'fix phase failed: the PR is left as it is (rerun with -Continue)'
                return
            }
            & $phase 'verify' $verTimeout $quick | Out-Null
            if ((& $phase 'publish' 1200) -ne 0) { return }
        }
    } finally {
        if ($finished -and -not $KeepWorkspace -and -not $keep) { Invoke-Docker @('volume', 'rm', '-f', $volume) 120 | Out-Null }
        else { Write-IaLog $Paths.Log "workspace kept: docker volume $volume (remove with: docker volume rm $volume)" }
    }
}

function Invoke-IaMain([string]$Root, [string]$Task, [string]$TaskFile, [int]$Issue, [string]$ReviewAgentRoot, [switch]$KeepWorkspace, [int]$WaitSec = 43200,
                       [switch]$Local, [string]$SourceRepo = '', [string]$Resume = '', [string]$Continue = '') {
    if ($Resume -and $Continue) { throw 'give -Resume or -Continue, not both' }
    $mode = if ($Resume) { 'resume' } elseif ($Continue) { 'continue' } elseif ($Local) { 'local' } else { 'full' }
    $text = ''
    $given = if ($Resume) { $Resume } else { $Continue }
    if ($mode -eq 'resume' -or $mode -eq 'continue') {
        if ($mode -eq 'resume' -and ($Local -or $Task -or $TaskFile -or $Issue)) { throw '-Resume takes no task and no -Local' }
        if ($mode -eq 'continue' -and ($Local -or $Issue)) { throw '-Continue takes no -Issue and no -Local (a follow-up task is -Task or -TaskFile)' }
        if ($given -notmatch '^[0-9]{8}-[0-9]{6}$') { throw "not a run id: $given" }
        if ($mode -eq 'continue') { $text = Get-IaTaskText $Task $TaskFile }
    } else {
        $text = Get-IaTaskText $Task $TaskFile
        if (-not $text -and -not $Issue) { throw 'give -Task, -TaskFile or -Issue' }
        if ($mode -eq 'local' -and $Issue) { throw 'local mode cannot read a GitHub issue: give -Task or -TaskFile' }
    }
    $paths = Get-IaPaths $Root 'pending'
    New-Item -ItemType Directory -Force $paths.Root, $paths.Runs | Out-Null
    $script:IaParallel = Get-IaParallel $AgentDir
    $what = if ($given) { "run $given" } else { 'a new run' }
    $slot = Wait-IaSlot $paths.Root 'run' $script:IaParallel.Runs $WaitSec $paths.Log $what { (Get-IaParallel $AgentDir).Runs }
    if (-not $slot) { Write-IaLog $paths.Log "$what gave up waiting"; return }
    $lock = $slot.Handle
    $script:IaRunSlot = $slot.Index
    $runId = if ($given) { $given } else { New-IaUniqueRunId $paths }
    $paths = Get-IaPaths $Root $runId
    $script:IaLogTag = $runId
    try {
        Write-IaLog $paths.Log "run slot $($slot.Index) of $($script:IaParallel.Runs)"

        Write-IaLog $paths.Log "run $runId start ($mode)$(if ($Issue) { " (issue #$Issue)" })"
        $source = $null
        if ($mode -eq 'local') {
            $cfg = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $AgentDir 'config.json') | ConvertFrom-Json
            $source = New-IaSourceBundle $paths $SourceRepo ([string]$cfg.base_branch)
            Write-IaLog $paths.Log "source: $($source.Name) ($($source.Sha))"
        }
        Invoke-IaRun $paths $runId $text $Issue $ReviewAgentRoot -KeepWorkspace:$KeepWorkspace -Mode $mode -Source $source
        $state = Join-Path $paths.Run 'state.json'
        if (Test-Path -LiteralPath $state) {
            $s = Get-Content -Raw -Encoding utf8 -LiteralPath $state | ConvertFrom-Json
            Write-IaLog $paths.Log "run $runId done: phase=$($s.phase) pr=$($s.pr_url)"
        }
    } catch {
        Write-IaLog $paths.Log "run $runId error: $_"
    } finally {
        $lock.Dispose()
        $script:IaLogTag = ''
        $script:IaRunSlot = 0
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    if ($FullSuite) { exit (Invoke-IaFullSuite $Root $FullSuite $Image) }
    Invoke-IaMain $Root $Task $TaskFile $Issue $ReviewAgentRoot -KeepWorkspace:$KeepWorkspace -Local:$Local -SourceRepo $SourceRepo -Resume $Resume -Continue $Continue
}
