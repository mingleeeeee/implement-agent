<#
One worker of the implement-agent job pool. Start as many workers as config.json parallel.runs; each takes the next job
from <Root>\pool\pending (by file name order), runs implement.ps1 on it, and moves it to done\ (or failed\). A job is
claimed by renaming it into running\, so two workers never take the same job. The worker stops when pending\ is empty.

A job file is a task file (Markdown). A follow-up on a run that already has a PR starts with the line
  Continue-Run: <run id>
and the rest of the file is the follow-up task (implement.ps1 -Continue <run id> -TaskFile ...).

  pool-worker.ps1 -Name w1
#>
param(
    [string]$Name = 'w1',
    [string]$Root = (Join-Path $env:USERPROFILE 'implement-agent-local')
)

$Implement = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) 'implement.ps1'

function Get-PoolDirs([string]$Root) {
    $pool = Join-Path $Root 'pool'
    $d = [pscustomobject]@{
        Pending = (Join-Path $pool 'pending'); Running = (Join-Path $pool 'running')
        Done = (Join-Path $pool 'done'); Failed = (Join-Path $pool 'failed'); Log = (Join-Path $pool 'pool.log')
    }
    foreach ($p in $d.Pending, $d.Running, $d.Done, $d.Failed) { New-Item -ItemType Directory -Force $p | Out-Null }
    return $d
}

function Write-PoolLog([string]$Path, [string]$Message) {
    $line = "$(Get-Date -Format s) $Message"
    Write-Host $line
    for ($i = 0; $i -lt 100; $i++) {
        try { [IO.File]::AppendAllText($Path, $line + "`n", [Text.UTF8Encoding]::new($false)); return }
        catch [IO.IOException] { Start-Sleep -Milliseconds (20 + (Get-Random -Maximum 40)) }
    }
}

# Takes the first pending job by renaming it into running\ (a rename fails if another worker took it first). $null when none is left.
function Get-PoolJob($Dirs, [string]$Worker) {
    foreach ($f in @(Get-ChildItem -LiteralPath $Dirs.Pending -Filter *.md -File | Sort-Object Name)) {
        $to = Join-Path $Dirs.Running $f.Name
        try {
            [IO.File]::Move($f.FullName, $to)
            return (Get-Item -LiteralPath $to)
        } catch { }  # another worker renamed it first (FileNotFound, sharing violation, ...): not ours
    }
    return $null
}

# The implement.ps1 arguments for a job file: a new run, or -Continue <run id> with the rest of the file as the follow-up task.
function Get-PoolJobArgs([string]$JobPath, [string]$WorkDir) {
    $text = [IO.File]::ReadAllText($JobPath, [Text.Encoding]::UTF8)
    $lines = $text -split "`r?`n"
    if ($lines[0] -match '^Continue-Run:\s*([0-9]{8}-[0-9]{6})\s*$') {
        $run = $Matches[1]
        $rest = ($lines | Select-Object -Skip 1) -join "`n"
        $task = Join-Path $WorkDir ([IO.Path]::GetFileNameWithoutExtension($JobPath) + '.followup.txt')  # not .md: never taken as a job
        [IO.File]::WriteAllText($task, $rest.Trim() + "`n", [Text.UTF8Encoding]::new($false))
        return @('-Continue', $run, '-TaskFile', $task)
    }
    return @('-TaskFile', $JobPath)
}

function Invoke-PoolWorker([string]$Name, [string]$Root, [scriptblock]$Runner) {
    $dirs = Get-PoolDirs $Root
    Write-PoolLog $dirs.Log "$Name start"
    while ($true) {
        $job = Get-PoolJob $dirs $Name
        if (-not $job) { break }
        $jobArgs = Get-PoolJobArgs $job.FullName $dirs.Running
        Write-PoolLog $dirs.Log "$Name took $($job.Name) ($($jobArgs[0..1] -join ' '))"
        $code = & $Runner $jobArgs
        $to = if ($code -eq 0) { $dirs.Done } else { $dirs.Failed }
        Move-Item -LiteralPath $job.FullName -Destination (Join-Path $to $job.Name) -Force
        Write-PoolLog $dirs.Log "$Name finished $($job.Name) (exit $code)"
    }
    Write-PoolLog $dirs.Log "$Name stop: no job left"
}

if ($MyInvocation.InvocationName -ne '.') {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $runner = {
        param($jobArgs)
        & $ps -NoProfile -ExecutionPolicy Bypass -File $Implement @jobArgs | Out-Null
        return $LASTEXITCODE
    }.GetNewClosure()
    Invoke-PoolWorker $Name $Root $runner
}
