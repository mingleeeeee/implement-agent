# Tests for scripts/implement.ps1 and scripts/secret.ps1 with docker, the review agent and Slack faked.
# Run: powershell -NoProfile -ExecutionPolicy Bypass -File tests\implement.Tests.ps1   (also pwsh). Exits 1 on any failure.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $here '..\scripts\implement.ps1')
. (Join-Path $here '..\scripts\secret.ps1')

$script:failed = 0
function Check([bool]$Cond, [string]$What) {
    if ($Cond) { Write-Host "ok   $What" } else { Write-Host "FAIL $What"; $script:failed++ }
}
$psExe = (Get-Process -Id $PID).Path
$tmp = Join-Path ([IO.Path]::GetTempPath()) "ia-tests-$PID"
New-Item -ItemType Directory -Force $tmp | Out-Null

# --- process helper (real processes) -----------------------------------------------------------------------
$args1 = @('plain', 'with space', 'quo"te', 'trail\', 'C:\a b\c\', '', 'x\"y')
$echoScript = Join-Path $tmp 'echo.ps1'
'foreach ($a in $args) { "[" + $a + "]" }' | Set-Content -LiteralPath $echoScript
$seen = [Collections.Generic.List[string]]::new()
$echo = Invoke-IaProcess $psExe (@('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $echoScript) + $args1) 60 { param($l) $seen.Add($l) }.GetNewClosure()
Check (($echo.Out -join '|') -eq (($args1 | ForEach-Object { "[$_]" }) -join '|')) "arguments reach the program unchanged: $($echo.Out -join '|')"
Check ($seen.Count -eq $args1.Count) "each output line is handed to OnLine as it arrives ($($seen.Count))"
$slow = Invoke-IaProcess $psExe @('-NoProfile', '-Command', 'Start-Sleep 30') 2
Check ($slow.Code -eq 124 -and ($slow.Out -join ' ').Contains('killed after 2s')) 'a hung program is killed at its time limit'
$env:IA_TEST_VAR = 'inherited'
$inh = Invoke-IaProcess $psExe @('-NoProfile', '-Command', '$env:IA_TEST_VAR; [Console]::Error.WriteLine("err"); exit 3') 60
Remove-Item env:IA_TEST_VAR
Check ($inh.Code -eq 3 -and $inh.Out -contains 'inherited' -and $inh.Out -contains 'err') 'exit code, stderr and environment pass through'
$many = Invoke-IaProcess $psExe @('-NoProfile', '-Command', '1..1000 | ForEach-Object { "line $_" }') 60 $null 50
Check ($many.Out.Count -eq 50 -and $many.Out[-1] -eq 'line 1000') "only the last MaxLines are kept ($($many.Out.Count))"

# --- task text ---------------------------------------------------------------------------------------------
$tf = Join-Path $tmp 'task.md'
[IO.File]::WriteAllText($tf, "# Fix login`n日本語もOK`n", [Text.UTF8Encoding]::new($false))
Check ((Get-IaTaskText '' $tf) -eq "# Fix login`n日本語もOK") 'a task file is read as UTF-8'
Check ((Get-IaTaskText 'extra' $tf) -eq "# Fix login`n日本語もOK`n`n`nextra") 'task text is appended to the task file'
Check ((Get-IaTaskText '  only text ' '') -eq 'only text') 'task text alone is trimmed'
$threw = $false; try { Get-IaTaskText '' (Join-Path $tmp 'missing.md') } catch { $threw = $true }
Check $threw 'a missing task file is an error'

# --- phase arguments: secrets by name only, the right ones per phase ---------------------------------------
$sec = @{ AGENT_ANTHROPIC_API_KEY = 'sk-ant-SECRET'; IMPL_GITHUB_TOKEN = 'ghp_SECRET'; SLACK_WEBHOOK_URL = 'https://hooks.slack.com/SECRET' }
$setup = Get-IaPhaseArgs 'setup' 'r1' 'vol' 'C:\run' 'img:1' $sec
Check (-not (($setup.Args -join ' ') -match 'SECRET')) 'no secret value is on the docker command line'
Check (($setup.Args -join ' ') -match '-e GITHUB_TOKEN' -and $setup.Vars['GITHUB_TOKEN'] -eq 'ghp_SECRET' -and -not $setup.Vars.ContainsKey('AGENT_ANTHROPIC_API_KEY')) 'setup gets the GitHub token (as GITHUB_TOKEN), not the Anthropic key'
Check ($setup.Args[-1] -eq 'setup' -and $setup.Args[-2] -eq 'img:1' -and ($setup.Args -join ' ') -match '--cap-drop ALL') 'image and phase come last; capabilities are dropped'
$imp = Get-IaPhaseArgs 'implement' 'r1' 'vol' 'C:\run' 'img:1' $sec
Check ($imp.Vars.ContainsKey('AGENT_ANTHROPIC_API_KEY') -and -not $imp.Vars.ContainsKey('GITHUB_TOKEN')) 'implement gets the Anthropic key, not the GitHub token'
$ver = Get-IaPhaseArgs 'verify' 'r1' 'vol' 'C:\run' 'img:1' $sec
Check ($ver.Vars.Count -eq 0 -and ($ver.Args -join ' ') -match '--network none' -and -not (($ver.Args -join ' ') -match ' -e ')) 'verify gets no secrets and no network'
$gate = Get-IaPhaseArgs 'gate' 'r1' 'vol' 'C:\run' 'img:1' $sec @{ GATE_STAGE = 'post' } @('C:\ra\data\state:/review/state:ro')
Check ($gate.Vars['GATE_STAGE'] -eq 'post' -and -not $gate.Vars.ContainsKey('GITHUB_TOKEN') -and -not $gate.Vars.ContainsKey('AGENT_ANTHROPIC_API_KEY') -and ($gate.Args -join ' ') -match '/review/state:ro') 'gate gets the stage and the ledger read-only, no tokens'
$ready = Get-IaPhaseArgs 'ready' 'r1' 'vol' 'C:\run' 'img:1' $sec
Check ($ready.Vars.ContainsKey('GITHUB_TOKEN') -and -not $ready.Vars.ContainsKey('AGENT_ANTHROPIC_API_KEY')) 'ready gets the GitHub token only'
Check (-not $PhaseSecrets.ContainsKey('merge') -and -not $PhaseLimits.ContainsKey('merge')) 'there is no merge phase'

# --- image tag follows the files ---------------------------------------------------------------------------
$copy = Join-Path $tmp 'agentcopy'
foreach ($d in @('agent', 'prompts', 'deploy')) { New-Item -ItemType Directory -Force (Join-Path $copy $d) | Out-Null }
Copy-Item (Join-Path $AgentDir 'agent\*.py') (Join-Path $copy 'agent')
Copy-Item (Join-Path $AgentDir 'prompts\*') (Join-Path $copy 'prompts')
Copy-Item (Join-Path $AgentDir 'deploy\*') (Join-Path $copy 'deploy')
Copy-Item (Join-Path $AgentDir 'config.json') $copy
$t1 = Get-IaImageTag $copy
Add-Content -LiteralPath (Join-Path $copy 'prompts\implement.md') -Value 'changed'
$t2 = Get-IaImageTag $copy
Check ($t1 -match '^implement-agent:[0-9a-f]{12}$' -and $t1 -ne $t2 -and $t1 -eq (Get-IaImageTag $AgentDir)) "the image tag changes with any input file ($t1 -> $t2)"

# --- the run loop, with docker / review agent / Slack faked ------------------------------------------------
function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300, [scriptblock]$OnLine = $null) {
    $script:dockerCalls += , @($DockerArgs)
    if ($DockerArgs[0] -eq 'run') {
        $phase = $DockerArgs[-1]
        $script:phases += $phase
        $script:envSeen += , @($phase, $env:GITHUB_TOKEN, $env:AGENT_ANTHROPIC_API_KEY, $env:GATE_STAGE)
        $script:argsSeen += , @($phase, ($DockerArgs -join ' '))
        if ($OnLine) { & $OnLine "hello from $phase" }
        if ($phase -eq 'gate') {
            $d = $script:gateQueue[0]
            $script:gateQueue = @($script:gateQueue | Select-Object -Skip 1)
            [IO.File]::WriteAllText((Join-Path $script:runDir $(if ($env:GATE_STAGE -eq 'peek') { 'peek.json' } else { 'decision.json' })), ('{"action": "' + ($d -replace '\+suite$', '') + '", "reason": "r", "pr_number": 77, "full_suite": ' + "$($d -match '\+suite$')".ToLower() + '}'))
        }
        $code = 0
        if ($script:codes.ContainsKey($phase)) { $code = $script:codes[$phase] }
        return @{ Code = $code; Out = @("out of $phase") }
    }
    return @{ Code = 0; Out = @('ok') }
}
function Invoke-IaReview($Paths, [string]$ReviewAgentRoot, [int]$Pr, [int]$TimeoutSec) { $script:reviews += $Pr; return 0 }
function Send-IaSlack([string]$Webhook, [string]$Text) { $script:slack += $Text }

$root = Join-Path $tmp 'root'
New-Item -ItemType Directory -Force (Join-Path $root 'secrets') | Out-Null
foreach ($k in $sec.Keys) { ConvertTo-SecureString $sec[$k] -AsPlainText -Force | Export-Clixml -LiteralPath (Join-Path $root "secrets\$k.xml") }

function Start-Scenario([string[]]$Gates, [hashtable]$Codes = @{}) {
    $script:dockerCalls = @(); $script:phases = @(); $script:envSeen = @(); $script:argsSeen = @(); $script:reviews = @(); $script:slack = @()
    $script:gateQueue = $Gates; $script:codes = $Codes
    $id = "t$([Guid]::NewGuid().ToString('N').Substring(0, 8))"
    $p = Get-IaPaths $root $id
    New-Item -ItemType Directory -Force $p.Run | Out-Null
    $script:runDir = $p.Run
    Invoke-IaRun $p $id 'Add sub()' 0 'C:\review-agent-local'
    return $p
}
function Get-VolumeRemoved { return @($script:dockerCalls | Where-Object { $_[0] -eq 'volume' -and $_[1] -eq 'rm' }).Count -gt 0 }

# 1. tests pass, review passes -> ready (never merge)
$p = Start-Scenario @('review', 'ready')
Check (($script:phases -join ',') -eq 'setup,implement,verify,publish,gate,gate,ready') "pass: setup..publish, gate, review, gate, ready ($($script:phases -join ','))"
$withLedger = @($script:argsSeen | Where-Object { $_[1] -match '/work/ledger' } | ForEach-Object { $_[0] })
Check (($withLedger -join ',') -eq 'implement') "only Claude phases get the cost ledger mounted ($($withLedger -join ','))"
Check (Test-Path -LiteralPath (Join-Path $root 'ledger')) 'the ledger folder is created under the root'
Check (($script:reviews -join ',') -eq '77') 'the review agent is asked to review PR #77'
$stages = @($script:envSeen | Where-Object { $_[0] -eq 'gate' } | ForEach-Object { $_[3] })
Check (($stages -join ',') -eq 'pre,post') "gate runs pre then post ($($stages -join ','))"
$byPhase = @{}; foreach ($e in $script:envSeen) { $byPhase[$e[0]] = $e }
Check ($byPhase['setup'][1] -eq 'ghp_SECRET' -and -not $byPhase['implement'][1] -and -not $byPhase['verify'][1] -and -not $byPhase['verify'][2] -and $byPhase['implement'][2] -eq 'sk-ant-SECRET') 'each phase sees only its own secrets while its container starts'
Check (-not $env:GITHUB_TOKEN -and -not $env:AGENT_ANTHROPIC_API_KEY -and -not $env:GATE_STAGE) 'no secret or stage is left in this process environment'
Check (Get-VolumeRemoved) 'the workspace volume is removed after a run that reached ready'
$req = Get-Content -Raw -LiteralPath (Join-Path $p.Run 'request.json') | ConvertFrom-Json
Check ($req.task -eq 'Add sub()' -and -not ($req.PSObject.Properties.Name -contains 'base')) 'request.json carries the task and no base (staging is fixed)'
Check ((Get-Content -Raw -LiteralPath $p.Log).Contains('[setup] hello from setup')) 'phase output is written to implement.log as it arrives'

# 1b. the full suite starts next to the review and is waited for before the second gate; the first verify is the quick one
$script:order = @()
$realReview = ${function:Invoke-IaReview}; $realStart = ${function:Start-IaFullSuite}; $realWait = ${function:Wait-IaFullSuite}
function Start-IaFullSuite($Paths, [string]$RunId, [string]$Image) { $script:order += "suite:$RunId"; return 'proc' }
function Wait-IaFullSuite($Paths, $Process, [int]$TimeoutSec) { $script:order += "wait:$Process"; $script:waitPhases = $script:phases.Count }
function Invoke-IaReview($Paths, [string]$ReviewAgentRoot, [int]$Pr, [int]$TimeoutSec) { $script:order += 'review'; $script:reviews += $Pr; return 0 }
$p = Start-Scenario @('review+suite', 'ready', 'ready')
$id = Split-Path -Leaf $p.Run
Check (($script:order -join ',') -eq "suite:$id,review,wait:proc") "the full suite runs next to the review ($($script:order -join ','))"
Check ($script:waitPhases -eq 6 -and $script:phases[6] -eq 'gate') 'the gate after the review comes after the full suite has ended'
Check ((@($script:argsSeen | Where-Object { $_[0] -eq 'verify' })[0][1]) -match '-e VERIFY_PART') 'the verify before publishing is the quick part'
$script:order = @()
Start-Scenario @('review', 'ready') | Out-Null
Check (($script:order -join ',') -eq 'review') 'no second full suite when the gate does not ask for one'

# 1b-2. the review asks for a fix while the suite still waits for a slot: no waiting, the fix starts; the fixed version is tested
$realStop = ${function:Stop-IaFullSuite}
function Stop-IaFullSuite($Paths, $Process, [string]$RunId) { $script:order += "stop:$Process" }
$script:order = @()
$p = Start-Scenario @('review+suite', 'fix', 'fix', 'review+suite', 'ready', 'ready')
$id = Split-Path -Leaf $p.Run
Check (($script:order -join ',') -eq "suite:$id,review,stop:proc,suite:$id,review,wait:proc") "a waiting suite gives way to the fix ($($script:order -join ','))"
Check (($script:phases -join ',') -eq 'setup,implement,verify,publish,gate,gate,gate,fix,verify,publish,gate,gate,gate,ready') "the fix follows at once ($($script:phases -join ','))"
# a suite that has its slot is waited for, without a look at the review first
function Start-IaFullSuite($Paths, [string]$RunId, [string]$Image) { [IO.File]::WriteAllText((Join-Path $Paths.Run 'suite.started'), 'x'); $script:order += 'suite'; return 'proc' }
$script:order = @()
Start-Scenario @('review+suite', 'fix', 'review', 'ready') | Out-Null
Check (($script:order -join ',') -eq 'suite,review,wait:proc,review') "a running suite is waited for ($($script:order -join ','))"
Set-Item function:Stop-IaFullSuite $realStop
# the real one: ends the process, and the container when the suite had started
$sp = Get-IaPaths $root 'tstop'; New-Item -ItemType Directory -Force $sp.Run | Out-Null
$proc = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\ping.exe') -ArgumentList '-n 60 127.0.0.1' -WindowStyle Hidden -PassThru
$script:dockerCalls = @(); Stop-IaFullSuite $sp $proc 'tstop'
Check ($proc.HasExited -and $script:dockerCalls.Count -eq 0) 'a waiting suite process is ended, no container is touched'
[IO.File]::WriteAllText((Join-Path $sp.Run 'suite.started'), 'x')
Stop-IaFullSuite $sp $proc 'tstop'
Check (($script:dockerCalls[0] -join ' ') -eq 'rm -f impl-agent-tstop-verify') 'one that got its slot in this moment loses its container too'
Set-Item function:Invoke-IaReview $realReview; Set-Item function:Start-IaFullSuite $realStart; Set-Item function:Wait-IaFullSuite $realWait

# 1c. what that process runs: only the suite, with a test slot, in the same workspace
$fid = '20261216-000009'
New-Item -ItemType Directory -Force (Get-IaPaths $root $fid).Run | Out-Null
$script:argsSeen = @(); $script:phases = @(); $script:codes = @{}
$code = Invoke-IaFullSuite $root $fid 'img:1'
Check ($code -eq 0 -and ($script:phases -join ',') -eq 'verify' -and $script:argsSeen[0][1] -match "impl-agent-${fid}:/work/ws" -and $script:argsSeen[0][1] -match '--network none' -and $script:argsSeen[0][1] -match 'img:1 verify') 'the full suite process runs the verify phase on the run''s workspace'
Check (-not $env:VERIFY_PART) 'VERIFY_PART does not stay in this process'
Check (Test-IaSuiteStarted (Get-IaPaths $root $fid)) 'the suite leaves its mark once it has a test slot'
$threw = ''; try { Invoke-IaFullSuite $root 'x; y' 'img' } catch { $threw = "$_" }
Check ($threw -match 'FullSuite') 'a bad run id is refused'
$quickPaths = Get-IaPaths $root $fid
$held = Enter-IaLock (Get-IaSlotPath $root 'verify' 1)
$code = Invoke-IaPhase $quickPaths 'verify' $fid 'vol' 'img' @{} 60 @{ VERIFY_PART = 'quick' }
Check ($code -eq 0) 'the quick verify needs no test slot'
$held.Dispose()
$script:IaLogTag = ''

# 2. review finds issues -> fix -> review again -> ready
Start-Scenario @('review', 'fix', 'review', 'ready') | Out-Null
Check (($script:phases -join ',') -eq 'setup,implement,verify,publish,gate,gate,fix,verify,publish,gate,gate,ready') "findings: fix, verify, publish, review again, ready ($($script:phases -join ','))"
$withLedger = @($script:argsSeen | Where-Object { $_[1] -match '/work/ledger' } | ForEach-Object { $_[0] })
Check (($withLedger -join ',') -eq 'implement,fix') "the fix round also records its cost ($($withLedger -join ','))"
Check ($script:reviews.Count -eq 2) 'the PR is reviewed again after the fix'

# 3. tests fail -> fix without a review first
Start-Scenario @('fix', 'review', 'ready') | Out-Null
Check (($script:phases -join ',') -eq 'setup,implement,verify,publish,gate,fix,verify,publish,gate,gate,ready') "failing tests: fixed before any review ($($script:phases -join ','))"

# 4. stop (hold / out of rounds) -> not marked ready, workspace removed (nothing left to do)
Start-Scenario @('review', 'stop') | Out-Null
Check (-not ($script:phases -contains 'ready') -and (Get-VolumeRemoved)) 'stop: no pass reported, the PR is left for a human'

# 5. a gate that keeps saying fix is cut off by the loop cap
Start-Scenario @('fix', 'fix', 'fix', 'fix', 'fix', 'fix', 'fix', 'fix') | Out-Null
$fixes = @($script:phases | Where-Object { $_ -eq 'fix' }).Count
Check ($fixes -le 5 -and -not ($script:phases -contains 'ready')) "the loop is capped ($fixes fix phases)"

# 6. setup fails -> nothing else runs, workspace kept
Start-Scenario @() @{ setup = 1 } | Out-Null
Check (($script:phases -join ',') -eq 'setup' -and -not (Get-VolumeRemoved)) 'a failed setup stops the run and keeps the workspace'

# 7. a killed phase is reported to Slack from the PC; a phase that reported itself (exit 1) is not
Start-Scenario @('review', 'ready') @{ implement = 124 } | Out-Null
Check ($script:slack.Count -eq 1 -and $script:slack[0].Contains('phase `implement` was stopped')) "a killed phase is posted once from the PC: $($script:slack -join ' | ')"
Start-Scenario @('stop') @{ publish = 1 } | Out-Null
Check ($script:slack.Count -eq 0 -and -not ($script:phases -contains 'gate')) 'publish failure (exit 1) stops the loop without a second post'
# 7b. the API refused Claude's call (implement reports exit 1): nothing is tested or published, the workspace stays for -Resume
Start-Scenario @('review', 'ready') @{ implement = 1 } | Out-Null
Check (($script:phases -join ',') -eq 'setup,implement' -and -not (Get-VolumeRemoved) -and $script:slack.Count -eq 0) "a failed implement stops the run, keeps the workspace ($($script:phases -join ','))"

# 8. missing secrets
$noSecrets = Get-IaPaths (Join-Path $tmp 'empty') 'x'
$threw = ''
try { Invoke-IaRun $noSecrets 'x' 'task' 0 'C:\ra' } catch { $threw = "$_" }
Check ($threw -match 'AGENT_ANTHROPIC_API_KEY is not set') "missing secrets stop the run before any container ($threw)"

# 9. local mode: no GitHub token anywhere, the bundle mounted read-only into setup, ends with commit
$script:verifyOk = $true
function Start-LocalScenario([hashtable]$Codes = @{}, [bool[]]$VerifyResults = @($true)) {
    $script:dockerCalls = @(); $script:phases = @(); $script:envSeen = @(); $script:argsSeen = @(); $script:reviews = @(); $script:slack = @()
    $script:gateQueue = @(); $script:codes = $Codes
    $id = "t$([Guid]::NewGuid().ToString('N').Substring(0, 8))"
    $p = Get-IaPaths $root $id
    New-Item -ItemType Directory -Force $p.Run | Out-Null
    $script:runDir = $p.Run
    $script:verifyQueue = $VerifyResults
    $src = [pscustomobject]@{ Dir = 'C:\ia\source'; Name = 'staging-abc.bundle'; Sha = ('a' * 40) }
    Invoke-IaRun $p $id 'Add sub()' 0 'C:\review-agent-local' -Mode local -Source $src
    return $p
}
$realDocker = ${function:Invoke-Docker}
function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300, [scriptblock]$OnLine = $null) {
    if ($DockerArgs[0] -eq 'run' -and $DockerArgs[-1] -eq 'verify' -and $null -ne $script:verifyQueue) {
        $ok = if ($script:verifyQueue.Count) { $script:verifyQueue[0] } else { $true }
        $script:verifyQueue = @($script:verifyQueue | Select-Object -Skip 1)
        [IO.File]::WriteAllText((Join-Path $script:runDir 'verify.json'), ('{"ok": ' + "$ok".ToLower() + '}'))
    }
    if ($DockerArgs[0] -eq 'run' -and $DockerArgs[-1] -eq 'setup' -and $script:runDir) {
        $script:envSeen += , @('setup-local', $env:IMPL_LOCAL, $env:IMPL_SOURCE_BUNDLE)
    }
    return & $realDocker $DockerArgs $TimeoutSec $OnLine
}
$p = Start-LocalScenario
Check (($script:phases -join ',') -eq 'setup,implement,verify,commit') "local: setup, implement, verify, commit ($($script:phases -join ','))"
$tokens = @($script:envSeen | Where-Object { $_[0] -ne 'setup-local' -and $_[1] })
Check ($tokens.Count -eq 0) 'local: no phase sees a GitHub token'
$ls = @($script:envSeen | Where-Object { $_[0] -eq 'setup-local' })[0]
Check ($ls[1] -eq '1' -and $ls[2] -eq '/work/src/staging-abc.bundle') "local: setup gets IMPL_LOCAL and the bundle path ($($ls[1]) $($ls[2]))"
$setupArgs = @($script:argsSeen | Where-Object { $_[0] -eq 'setup' })[0][1]
Check ($setupArgs -match [regex]::Escape('C:\ia\source:/work/src:ro')) 'local: the bundle folder is mounted read-only into setup only'
Check (-not (@($script:argsSeen | Where-Object { $_[0] -ne 'setup' -and $_[1] -match '/work/src' }).Count)) 'local: no other phase mounts the source'
$commitArgs = @($script:argsSeen | Where-Object { $_[0] -eq 'commit' })[0][1]
Check (-not ($commitArgs -match '--network none')) 'local: commit can reach Slack (it had no network and every post failed)'
Check ($script:reviews.Count -eq 0 -and -not ($script:phases -contains 'publish')) 'local: no publish, no review'
Check (-not (Get-VolumeRemoved)) 'local: the workspace volume is kept for -Resume'
$p = Start-LocalScenario @{} @($false, $false, $true)
Check (($script:phases -join ',') -eq 'setup,implement,verify,fix,verify,fix,verify,commit') "local: failing tests get fix rounds, then commit ($($script:phases -join ','))"
$p = Start-LocalScenario @{} @($false, $false, $false, $false, $false)
$fixes = @($script:phases | Where-Object { $_ -eq 'fix' }).Count
Check ($fixes -eq 3 -and $script:phases[-1] -eq 'commit') "local: fix rounds are capped at max_fix_rounds and the work is still committed ($fixes)"
$p = Start-LocalScenario @{ fix = 1 } @($false, $false, $false)
Check (($script:phases -join ',') -eq 'setup,implement,verify,fix,commit') "local: a failed fix phase ends the fix rounds; the work is still committed ($($script:phases -join ','))"
$p = Start-LocalScenario @{ setup = 1 }
Check (($script:phases -join ',') -eq 'setup') 'local: a failed setup stops the run'
$p = Start-LocalScenario @{ implement = 1 }
Check (($script:phases -join ',') -eq 'setup,implement' -and -not (Get-VolumeRemoved)) "local: a refused implement commits nothing and keeps the workspace ($($script:phases -join ','))"
$rootNoGh = Join-Path $tmp 'rootnogh'
New-Item -ItemType Directory -Force (Join-Path $rootNoGh 'secrets') | Out-Null
ConvertTo-SecureString 'sk-ant-SECRET' -AsPlainText -Force | Export-Clixml -LiteralPath (Join-Path $rootNoGh 'secrets\AGENT_ANTHROPIC_API_KEY.xml')
$pn = Get-IaPaths $rootNoGh 'n1'
New-Item -ItemType Directory -Force $pn.Run | Out-Null
$script:runDir = $pn.Run; $script:phases = @(); $script:codes = @{}; $script:verifyQueue = @($true)
$threw = ''
try { Invoke-IaRun $pn 'n1' 'task' 0 'C:\ra' -Mode local -Source ([pscustomobject]@{ Dir = 'C:\s'; Name = 'b'; Sha = 'x' }) } catch { $threw = "$_" }
Check (-not $threw -and $script:phases[-1] -eq 'commit') "local mode runs without IMPL_GITHUB_TOKEN ($threw)"
$threw = ''
try { Invoke-IaRun $pn 'n2' 'task' 0 'C:\ra' } catch { $threw = "$_" }
Check ($threw -match 'IMPL_GITHUB_TOKEN is not set') "full mode still needs IMPL_GITHUB_TOKEN ($threw)"

# 10. -Resume: only a finished local run, then publish and the normal review loop
$script:verifyQueue = $null
$p = Start-LocalScenario
$rid = Split-Path -Leaf $p.Run
[IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), '{"phase": "local_done"}')
$script:dockerCalls = @(); $script:phases = @(); $script:envSeen = @(); $script:reviews = @(); $script:gateQueue = @('review', 'ready')
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode resume
Check (($script:phases -join ',') -eq 'publish,gate,gate,ready') "resume: publish, review, ready ($($script:phases -join ','))"
Check (@($script:dockerCalls | Where-Object { $_[0] -eq 'volume' -and $_[1] -eq 'create' }).Count -eq 0) 'resume: reuses the kept volume'
$pub = @($script:envSeen | Where-Object { $_[0] -eq 'publish' })[0]
Check ($pub[1] -eq 'ghp_SECRET') 'resume: publish gets the GitHub token'
[IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), '{"phase": "verify_done", "pr_number": 7}')
$script:phases = @(); $script:gateQueue = @('review', 'ready')
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode resume
Check (($script:phases -join ',') -eq 'publish,gate,gate,ready') "resume: a run whose publish failed after its tests goes on from publish ($($script:phases -join ','))"
[IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), '{"phase": "implement_refused", "pr_number": 7}')
$script:dockerCalls = @(); $script:phases = @(); $script:codes = @{}; $script:gateQueue = @('review', 'ready')
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode resume
Check (($script:phases -join ',') -eq 'implement,verify,publish,gate,gate,ready') "resume after a refused call: Claude works again before anything is published ($($script:phases -join ','))"
$script:phases = @(); $script:codes = @{ implement = 1 }; $script:gateQueue = @()
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode resume
Check (($script:phases -join ',') -eq 'implement') "resume refused again: nothing published ($($script:phases -join ','))"
$script:codes = @{}
foreach ($ph in @('implement_done', 'fix_1_done')) {
    [IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), ('{"phase": "' + $ph + '", "pr_number": 7}'))
    $script:dockerCalls = @(); $script:phases = @(); $script:gateQueue = @('review', 'ready')
    Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode resume
    Check (($script:phases -join ',') -eq 'verify,publish,gate,gate,ready') "resume: a run whose tests were cut off ($ph) runs them again before publish ($($script:phases -join ','))"
    Check (@($script:dockerCalls | Where-Object { $_[0] -eq 'volume' -and $_[1] -eq 'create' }).Count -eq 0) "resume: the kept volume is used ($ph)"
    $script:phases = @(); $script:codes = @{ verify = 125 }
    Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode resume
    Check (($script:phases -join ',') -eq 'verify') "resume: tests cut off again: nothing is published ($ph, $($script:phases -join ','))"
    $script:codes = @{}
}
[IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), '{"phase": "published"}')
$threw = ''
try { Invoke-IaRun $p $rid '' 0 'C:\ra' -Mode resume } catch { $threw = "$_" }
Check ($threw -match 'nothing to publish') "resume refuses a run that is already published ($threw)"
$threw = ''
try { Invoke-IaMain $root 'task' '' 0 'C:\ra' -Resume '20261214-101500' } catch { $threw = "$_" }
Check ($threw -match 'takes no task') "-Resume with a task is refused ($threw)"
$threw = ''
try { Invoke-IaMain $root '' '' 12 'C:\ra' -Local } catch { $threw = "$_" }
Check ($threw -match 'cannot read a GitHub issue') "-Local with -Issue is refused ($threw)"

# 10b. -Continue: a published run gets a fresh workspace on its PR branch and starts at gate(post)
[IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), '{"phase": "ready_for_human", "pr_number": 77}')
$script:dockerCalls = @(); $script:phases = @(); $script:envSeen = @(); $script:argsSeen = @(); $script:reviews = @(); $script:codes = @{}
$script:gateQueue = @('fix', 'review', 'ready')
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup,gate,fix,verify,publish,gate,gate,ready') "continue: setup, gate(post), fix, verify, publish, review, ready ($($script:phases -join ','))"
$stages = @($script:envSeen | Where-Object { $_[0] -eq 'gate' } | ForEach-Object { $_[3] })
Check (($stages -join ',') -eq 'post,pre,post') "continue: the first gate is post, on the review already done ($($stages -join ','))"
$firstGate = @($script:argsSeen | Where-Object { $_[0] -eq 'gate' })[0][1]
Check ($firstGate -match [regex]::Escape('data\state:/review/state:ro')) 'continue: the first gate reads the review ledger'
$setupArgs = @($script:argsSeen | Where-Object { $_[0] -eq 'setup' })[0][1]
Check ($setupArgs -match 'IMPL_CONTINUE' -and -not ($setupArgs -match 'IMPL_LOCAL')) 'continue: setup runs in continue mode'
Check (@($script:envSeen | Where-Object { $_[0] -eq 'setup' })[0][1] -eq 'ghp_SECRET') 'continue: setup gets the GitHub token to fetch the PR branch'
$vol = @($script:dockerCalls | Where-Object { $_[0] -eq 'volume' } | ForEach-Object { $_[1] })
Check (($vol -join ',') -match '^inspect,rm,create') "continue: an old workspace is replaced by a fresh one ($($vol -join ','))"
Check ($script:reviews.Count -eq 1) 'continue: the fixed head is reviewed again'
$script:dockerCalls = @(); $script:phases = @(); $script:gateQueue = @('ready')
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup,gate,ready') "continue: nothing left to fix goes straight to ready ($($script:phases -join ','))"
$script:dockerCalls = @(); $script:phases = @(); $script:gateQueue = @('fix'); $script:codes = @{ fix = 1 }
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup,gate,fix') "continue: a failed fix phase stops the run, with no verify or publish of a round that changed nothing ($($script:phases -join ','))"
$script:dockerCalls = @(); $script:phases = @(); $script:gateQueue = @(); $script:codes = @{ setup = 1 }
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup') 'continue: a refused setup (someone pushed) stops the run'
$script:codes = @{}
# 10c. -Continue with a task: a follow-up on the same PR (merge staging, implement, verify, publish, the usual loop)
Remove-Item -LiteralPath (Join-Path $p.Run 'followup.json') -ErrorAction SilentlyContinue
$script:dockerCalls = @(); $script:phases = @(); $script:envSeen = @(); $script:argsSeen = @(); $script:reviews = @()
$script:gateQueue = @('review', 'ready')
Invoke-IaRun $p $rid 'Add the hook tests' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup,implement,verify,publish,gate,gate,ready') "follow-up: setup, implement, verify, publish, review, ready ($($script:phases -join ','))"
$setupArgs = @($script:argsSeen | Where-Object { $_[0] -eq 'setup' })[0][1]
Check ($setupArgs -match 'IMPL_CONTINUE' -and $setupArgs -match 'IMPL_FOLLOWUP') 'follow-up: setup runs in continue and follow-up mode'
$fu = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $p.Run 'followup.json') | ConvertFrom-Json
Check ($fu.task -eq 'Add the hook tests') "follow-up: the task is written for setup ($($fu.task))"
$stages = @($script:envSeen | Where-Object { $_[0] -eq 'gate' } | ForEach-Object { $_[3] })
Check (($stages -join ',') -eq 'pre,post') "follow-up: the loop starts at gate(pre), like a new run ($($stages -join ','))"
$withLedger = @($script:argsSeen | Where-Object { $_[1] -match [regex]::Escape(':/work/ledger') } | ForEach-Object { $_[0] })
Check (($withLedger -join ',') -eq 'implement') "follow-up: the implement phase records its cost ($($withLedger -join ','))"
Check ($script:reviews.Count -eq 1) 'follow-up: the new head is reviewed'
$script:dockerCalls = @(); $script:phases = @(); $script:gateQueue = @('ready'); $script:codes = @{ implement = 1 }
Invoke-IaRun $p $rid 'Add the hook tests' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup,implement') "follow-up: a refused implement publishes nothing ($($script:phases -join ','))"
$script:codes = @{}
$script:dockerCalls = @(); $script:phases = @(); $script:gateQueue = @(); $script:codes = @{ setup = 1 }
Invoke-IaRun $p $rid 'Add the hook tests' 0 'C:\review-agent-local' -Mode continue
Check (($script:phases -join ',') -eq 'setup') 'follow-up: a refused setup (someone pushed) stops the run'
$script:codes = @{}
$script:dockerCalls = @(); $script:phases = @(); $script:argsSeen = @(); $script:gateQueue = @('ready')
Remove-Item -LiteralPath (Join-Path $p.Run 'followup.json') -ErrorAction SilentlyContinue
Invoke-IaRun $p $rid '' 0 'C:\review-agent-local' -Mode continue
$setupArgs = @($script:argsSeen | Where-Object { $_[0] -eq 'setup' })[0][1]
Check (-not ($setupArgs -match 'IMPL_FOLLOWUP') -and -not (Test-Path -LiteralPath (Join-Path $p.Run 'followup.json'))) 'continue without a task is not a follow-up'
[IO.File]::WriteAllText((Join-Path $p.Run 'state.json'), '{"phase": "local_done"}')
$threw = ''
try { Invoke-IaRun $p $rid '' 0 'C:\ra' -Mode continue } catch { $threw = "$_" }
Check ($threw -match 'no PR to continue') "continue refuses a run with no PR ($threw)"
$threw = ''
try { Invoke-IaMain $root 'task' '' 12 'C:\ra' -Continue '20261214-101500' } catch { $threw = "$_" }
Check ($threw -match '-Continue takes no -Issue') "-Continue with -Issue is refused ($threw)"
$threw = ''
try { Invoke-IaMain $root 'task' '' 0 'C:\ra' -Continue '20261214-101500' -Local } catch { $threw = "$_" }
Check ($threw -match '-Continue takes no -Issue and no -Local') "-Continue with -Local is refused ($threw)"
$threw = ''
try { Invoke-IaMain $root '' '' 0 'C:\ra' -Resume '20261214-101500' -Continue '20261214-101500' } catch { $threw = "$_" }
Check ($threw -match 'not both') "-Resume with -Continue is refused ($threw)"

# 11. source bundle on the PC (git faked)
function Invoke-IaGit([string[]]$GitArgs, [int]$TimeoutSec = 600) {
    $script:gitCalls += , @($GitArgs)
    if ($GitArgs -contains 'rev-parse') { return @{ Code = $script:revCode; Out = @($script:revOut) } }
    if ($GitArgs -contains 'bundle') { [IO.File]::WriteAllText($GitArgs[-2], 'bundle'); return @{ Code = 0; Out = @() } }
    return @{ Code = 0; Out = @() }
}
$srcRepo = Join-Path $tmp 'checkout'; New-Item -ItemType Directory -Force $srcRepo | Out-Null
$bp = Get-IaPaths (Join-Path $tmp 'bundleroot') 'b1'
$script:gitCalls = @(); $script:revCode = 0; $script:revOut = ('c' * 40)
$b = New-IaSourceBundle $bp $srcRepo 'staging'
Check ($b.Name -eq 'staging-cccccccccccc.bundle' -and (Test-Path -LiteralPath (Join-Path $b.Dir $b.Name))) "the bundle is named after the staging commit ($($b.Name))"
Check (($script:gitCalls[1] -join ' ') -match 'bundle create .* refs/remotes/origin/staging$') 'only refs/remotes/origin/staging goes into the bundle'
$script:gitCalls = @()
$b2 = New-IaSourceBundle $bp $srcRepo 'staging'
Check ($script:gitCalls.Count -eq 1 -and $b2.Name -eq $b.Name) 'an existing bundle for the same commit is reused'
$script:revCode = 1; $script:revOut = ''
$threw = ''; try { New-IaSourceBundle $bp $srcRepo 'staging' | Out-Null } catch { $threw = "$_" }
Check ($threw -match 'git fetch origin staging first') "a checkout without origin/staging is refused ($threw)"
$threw = ''; try { New-IaSourceBundle $bp (Join-Path $tmp 'nope') 'staging' | Out-Null } catch { $threw = "$_" }
Check ($threw -match 'needs -SourceRepo') "local mode needs -SourceRepo ($threw)"

# --- parallel runs ------------------------------------------------------------------------------------------
$pr = Join-Path $tmp 'par'
New-Item -ItemType Directory -Force $pr | Out-Null
Check ((Get-IaSlotPath $pr 'run' 1) -eq (Join-Path $pr 'implement.lock') -and (Get-IaSlotPath $pr 'run' 3) -eq (Join-Path $pr 'implement-3.lock')) 'run slot 1 keeps the old lock name, the others are numbered'
$s1 = Enter-IaSlot $pr 'run' 2
$s2 = Enter-IaSlot $pr 'run' 2
$s3 = Enter-IaSlot $pr 'run' 2
Check ($s1.Index -eq 1 -and $s2.Index -eq 2 -and $null -eq $s3) 'two run slots: two runs get one each and a third finds none'
Check (Test-IaOtherRunBusy $pr 2 2) 'a run sees that another run holds a slot'
$s1.Handle.Dispose()
Check (-not (Test-IaOtherRunBusy $pr 2 2)) 'and sees it free once that run ends'
$s1b = Enter-IaSlot $pr 'run' 2
Check ($s1b.Index -eq 1) 'a freed slot is taken by the next run'
$wlog = Join-Path $pr 'wait.log'
$none = Wait-IaSlot $pr 'run' 2 1 $wlog 'a new run'
Check ($null -eq $none -and ((Get-Content -Raw $wlog) -match 'a new run waits: all 2 run slot\(s\) are busy')) 'a run waits for a slot and gives up after WaitSec'
$s1b.Handle.Dispose(); $s2.Handle.Dispose()
# first come, first served: an older waiting run keeps a free slot from a newer one, until it is gone
$old = New-IaTicket $pr 'run'
Check ((Get-IaWaitingBefore $pr 'run' $old.Name) -eq 0) 'nobody waits before the oldest ticket (the runs above left none)'
$late = Wait-IaSlot $pr 'run' 2 1 $wlog 'a later run'
Check ($null -eq $late) 'a free slot is left to the run that has waited longer'
$old.Handle.Dispose()
$late = Wait-IaSlot $pr 'run' 2 1 $wlog 'a later run'
Check ($late.Index -eq 1) 'once the older run stops waiting, the next one gets the slot'
Set-Content -LiteralPath (Join-Path $pr 'run-wait-00000000000000000001-1-dead00.ticket') -Value ''
Check ((Get-IaWaitingBefore $pr 'run' 'run-wait-9') -eq 0 -and @(Get-ChildItem $pr -Filter 'run-wait-*').Count -eq 0) 'a ticket left by a dead process does not block the queue'
$more = Wait-IaSlot $pr 'run' 1 2 $wlog 'a waiting run' { 2 }
Check ($more.Index -eq 2) 'a run that already waits sees a raised number of slots'
$more.Handle.Dispose(); $late.Handle.Dispose()
# both real queues read config.json again while they wait (12/17: runs queued before a raise kept the old limit and blocked the newer ones)
$srcText = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot '..\scripts\implement.ps1')
Check ($srcText.Contains('$WaitSec $paths.Log $what { (Get-IaParallel $AgentDir).Runs }')) 'a run that waits for a run slot reads parallel.runs again'
$held = Enter-IaLock (Get-IaSlotPath $pr 'run' 1)
$single = Enter-IaSlot $pr 'run' 1
Check ($null -eq $single) 'with one slot a run still waits for the run holding implement.lock'
$held.Dispose()

$cdir = Join-Path $tmp 'cfgdir'
New-Item -ItemType Directory -Force $cdir | Out-Null
[IO.File]::WriteAllText((Join-Path $cdir 'config.json'), '{"parallel": {"runs": 4, "verify": 2}}')
$pp = Get-IaParallel $cdir
Check ($pp.Runs -eq 4 -and $pp.Verify -eq 2) 'parallel.runs and parallel.verify are read from config.json'
[IO.File]::WriteAllText((Join-Path $cdir 'config.json'), '{"parallel": {"runs": 2, "verify": 5}}')
Check ((Get-IaParallel $cdir).Verify -eq 2) 'test slots never exceed run slots'
[IO.File]::WriteAllText((Join-Path $cdir 'config.json'), '{"slack": {}}')
$pp = Get-IaParallel $cdir
Check ($pp.Runs -eq 1 -and $pp.Verify -eq 1) 'without "parallel" one run at a time, as before'
$real = Get-IaParallel $AgentDir
Check ($real.Runs -ge 2 -and $real.Verify -ge 1 -and $real.Verify -le $real.Runs) "this agent's config allows parallel runs ($($real.Runs) runs, $($real.Verify) test slots)"
Check ($real.Runs -eq 2 -and $real.Verify -eq 1) 'on a 32 GB PC (Docker has 15 GB) at most two runs and one full suite go at once'

$ip = Get-IaPaths $pr 'pending'
$id1 = New-IaUniqueRunId $ip
$id2 = New-IaUniqueRunId $ip
Check ($id1 -match '^[0-9]{8}-[0-9]{6}$' -and $id2 -match '^[0-9]{8}-[0-9]{6}$' -and $id1 -ne $id2) "two runs starting together get different run ids ($id1, $id2)"
$taken = New-IaRunId
New-Item -ItemType Directory -Force (Join-Path $ip.Runs $taken) | Out-Null
$id3 = New-IaUniqueRunId $ip
Check ($id3 -ne $taken -and $id3 -ne $id2) "an id whose run folder exists is not reused ($taken -> $id3)"

$plog = Join-Path $pr 'shared.log'
[IO.File]::WriteAllText($plog, '')
$holder = Start-Process -PassThru -WindowStyle Hidden $psExe @('-NoProfile', '-Command', "`$f = [IO.File]::Open('$plog', 'Open', 'ReadWrite', 'None'); Start-Sleep -Milliseconds 1500; `$f.Dispose()")
Start-Sleep -Milliseconds 700
$script:IaLogTag = '20261215-000001'
Write-IaLog $plog 'written while another run held the log'
$script:IaLogTag = ''
$holder.WaitForExit()
Check ((Get-Content -Raw $plog) -match '\[20261215-000001\] written while another run held the log') 'a log line waits for another run''s write and says which run wrote it'

function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300, [scriptblock]$OnLine = $null) {
    $probe = Enter-IaLock (Get-IaSlotPath $script:parRoot 'verify' 1)
    $script:verifySlotHeld = -not $probe
    if ($probe) { $probe.Dispose() }
    return @{ Code = 0; Out = @() }
}
$script:parRoot = $pr
$pPaths = Get-IaPaths $pr '20261215-000002'
New-Item -ItemType Directory -Force $pPaths.Run | Out-Null
$script:IaParallel = [pscustomobject]@{ Runs = 2; Verify = 1 }
$code = Invoke-IaPhase $pPaths 'verify' '20261215-000002' 'vol' 'img' @{} 60
$after = Enter-IaLock (Get-IaSlotPath $pr 'verify' 1)
Check ($code -eq 0 -and $script:verifySlotHeld -and $after) 'the full suite runs while holding a test slot, released afterwards'
$after.Dispose()
$script:verifySlotHeld = $false
$code = Invoke-IaPhase $pPaths 'implement' '20261215-000002' 'vol' 'img' @{} 60
Check ($code -eq 0 -and -not $script:verifySlotHeld) 'other phases take no test slot'
$after = Enter-IaLock (Get-IaSlotPath $pr 'verify' 1)
$script:IaVerifyWaitSec = 1
$realDir = $AgentDir; $AgentDir = Join-Path $pr 'cfg1'
New-Item -ItemType Directory -Force $AgentDir | Out-Null
Set-Content -LiteralPath (Join-Path $AgentDir 'config.json') -Value '{"parallel": {"runs": 2, "verify": 1}}'
$code = Invoke-IaPhase $pPaths 'verify' '20261215-000002' 'vol' 'img' @{} 60
Check ($code -eq 1 -and ((Get-Content -Raw $pPaths.Log) -match 'verify gave up waiting for a test slot')) 'verify waits for a busy test slot and gives up after its limit'
$AgentDir = $realDir
$after.Dispose()
$script:IaVerifyWaitSec = 14400
$script:IaParallel = [pscustomobject]@{ Runs = 1; Verify = 1 }
Check (($PhaseLimits['verify'] -join ' ') -match '--memory 12g --cpus 12') 'the full suite container gets 12 cpus and is capped at 12g; about 9g is used, so one fits in the 15 GB Docker has on a 32 GB PC'

# --- secret.ps1 --------------------------------------------------------------------------------------------
$ra = Join-Path $tmp 'ra'
New-Item -ItemType Directory -Force (Join-Path $ra 'secrets') | Out-Null
ConvertTo-SecureString 'ghp_from_review' -AsPlainText -Force | Export-Clixml -LiteralPath (Join-Path $ra 'secrets\TARGET_REPO_TOKEN.xml')
$ia = Join-Path $tmp 'ia'
$msg = Invoke-IaSecret 'IMPL_GITHUB_TOKEN' $ia $ra -CopyFromReviewAgent
Check (-not (Read-IaSecret (Join-Path $ia 'secrets') 'IMPL_GITHUB_TOKEN') -and $msg -match 'read-only') "the read-only review-agent GitHub token is never copied ($msg)"
$msg = Invoke-IaSecret 'AGENT_ANTHROPIC_API_KEY' $ia $ra -CopyFromReviewAgent
Check ($msg -match '^Not found' -and -not (Test-Path (Join-Path $ia 'secrets\AGENT_ANTHROPIC_API_KEY.xml'))) 'copying a secret review-agent does not have changes nothing'
ConvertTo-SecureString 'sk-from-review' -AsPlainText -Force | Export-Clixml -LiteralPath (Join-Path $ra 'secrets\AGENT_ANTHROPIC_API_KEY.xml')
$msg = Invoke-IaSecret 'AGENT_ANTHROPIC_API_KEY' $ia $ra -CopyFromReviewAgent
Check ((Read-IaSecret (Join-Path $ia 'secrets') 'AGENT_ANTHROPIC_API_KEY') -eq 'sk-from-review') "the API key is copied from review-agent ($msg)"
Invoke-IaSecret 'AGENT_ANTHROPIC_API_KEY' $ia $ra -Remove | Out-Null
Check (-not (Read-IaSecret (Join-Path $ia 'secrets') 'AGENT_ANTHROPIC_API_KEY')) '-Remove deletes the stored secret'

Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
if ($script:failed) { Write-Host "$script:failed check(s) FAILED"; exit 1 }
Write-Host 'all checks passed'
