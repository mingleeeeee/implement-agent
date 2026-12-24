# Tests for scripts/pool-worker.ps1 with implement.ps1 faked.
# Run: powershell -NoProfile -ExecutionPolicy Bypass -File tests\pool.Tests.ps1   (also pwsh). Exits 1 on any failure.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $here '..\scripts\pool-worker.ps1')

$script:failed = 0
function Check([bool]$Cond, [string]$What) {
    if ($Cond) { Write-Host "ok   $What" } else { Write-Host "FAIL $What"; $script:failed++ }
}
# IA_TEST_TMP: a folder on a plain local disk. Some sandboxes give each process its own view of %TEMP%, which hides the race.
$base = if ($env:IA_TEST_TMP) { $env:IA_TEST_TMP } else { [IO.Path]::GetTempPath() }
$tmp = Join-Path $base "ia-pool-tests-$PID"
New-Item -ItemType Directory -Force $tmp | Out-Null
$utf8 = [Text.UTF8Encoding]::new($false)

$dirs = Get-PoolDirs $tmp
Check ((Test-Path $dirs.Pending) -and (Test-Path $dirs.Running) -and (Test-Path $dirs.Done) -and (Test-Path $dirs.Failed)) 'the pool folders are created'

[IO.File]::WriteAllText((Join-Path $dirs.Pending '20-b.md'), "# B`n", $utf8)
[IO.File]::WriteAllText((Join-Path $dirs.Pending '10-a.md'), "# A`n", $utf8)
[IO.File]::WriteAllText((Join-Path $dirs.Pending 'notes.txt'), "not a job", $utf8)
$j1 = Get-PoolJob $dirs 'w1'
$j2 = Get-PoolJob $dirs 'w2'
$j3 = Get-PoolJob $dirs 'w3'
Check ($j1.Name -eq '10-a.md' -and $j2.Name -eq '20-b.md' -and $null -eq $j3) 'jobs are taken in name order, each once, and only .md files'
Check ((Test-Path (Join-Path $dirs.Running '10-a.md')) -and -not (Test-Path (Join-Path $dirs.Pending '10-a.md'))) 'a taken job moves to running'

# Two workers racing for one job: only one gets it.
[IO.File]::WriteAllText((Join-Path $dirs.Pending '30-c.md'), "# C`n", $utf8)
$ps = (Get-Process -Id $PID).Path
$racer = Join-Path $tmp 'race.ps1'
@"
. '$((Join-Path $here '..\scripts\pool-worker.ps1'))'
`$d = Get-PoolDirs '$tmp'
`$j = Get-PoolJob `$d 'racer'
if (`$j) { 'got' } else { 'none' }
"@ | Set-Content -LiteralPath $racer -Encoding UTF8
$procs = 1..4 | ForEach-Object {
    $o = Join-Path $tmp "race-$_.out"
    Start-Process -PassThru -WindowStyle Hidden $ps @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $racer) -RedirectStandardOutput $o
}
$procs | ForEach-Object { $_.WaitForExit() }
$got = @(1..4 | ForEach-Object { (Get-Content -Raw (Join-Path $tmp "race-$_.out")).Trim() } | Where-Object { $_ -eq 'got' })
Check ($got.Count -eq 1) "four workers racing for one job: exactly one takes it ($($got.Count))"

# Job arguments
$a = Get-PoolJobArgs $j1.FullName $dirs.Running
Check ($a.Count -eq 2 -and $a[0] -eq '-TaskFile' -and $a[1] -eq $j1.FullName) 'a plain job is a new run on its task file'
$fu = Join-Path $dirs.Running '40-fu.md'
[IO.File]::WriteAllText($fu, "Continue-Run: 20261215-094016`n# PAR-01 follow-up`nFix the nit.`n", $utf8)
$a = Get-PoolJobArgs $fu $dirs.Running
Check ($a[0] -eq '-Continue' -and $a[1] -eq '20261215-094016' -and $a[2] -eq '-TaskFile') 'a Continue-Run job continues that run'
Check (([IO.File]::ReadAllText($a[3], [Text.Encoding]::UTF8)) -eq "# PAR-01 follow-up`nFix the nit.`n") 'the follow-up task is the file without its Continue-Run line'
Check ($a[3] -notlike '*.md') 'the generated follow-up task file is never taken as a job itself'
[IO.File]::WriteAllText($fu, "Continue-Run: 20261215-09401`n# bad id`n", $utf8)
$a = Get-PoolJobArgs $fu $dirs.Running
Check ($a[0] -eq '-TaskFile') 'a malformed Continue-Run line is not taken as a run id'

# Worker loop
$w = Join-Path $tmp 'w'
$wd = Get-PoolDirs $w
[IO.File]::WriteAllText((Join-Path $wd.Pending '1-ok.md'), "# ok`n", $utf8)
[IO.File]::WriteAllText((Join-Path $wd.Pending '2-bad.md'), "# bad`n", $utf8)
$script:seen = @()
$runner = { param($jobArgs) $script:seen += ,$jobArgs; if ($jobArgs[1] -like '*bad*') { return 1 } else { return 0 } }
Invoke-PoolWorker 'w9' $w $runner
Check ($script:seen.Count -eq 2) "the worker runs every pending job ($($script:seen.Count))"
Check ((Test-Path (Join-Path $wd.Done '1-ok.md')) -and (Test-Path (Join-Path $wd.Failed '2-bad.md'))) 'finished jobs go to done, failed ones to failed'
$log = Get-Content -Raw $wd.Log
Check ($log -match 'w9 took 1-ok.md' -and $log -match 'w9 finished 2-bad.md \(exit 1\)' -and $log -match 'w9 stop: no job left') 'the pool log says which worker took and finished what'

Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
if ($script:failed) { Write-Host "$script:failed check(s) FAILED"; exit 1 }
Write-Host 'all checks passed'
