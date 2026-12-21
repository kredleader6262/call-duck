<#
.SYNOPSIS
    Automatically finds which program makes Windows slow to change app volumes (Call Duck's ducking).

.DESCRIPTION
    Theory being tested: some program subscribes to volume-change notifications inside Windows
    Audio and never unsubscribes, so every volume change gets slower the longer Windows runs.
    A program's subscriptions disappear the moment it exits, so switching the culprit off makes
    volume changes fast again immediately.

    One command, elevated. For each suspect on the list it switches the suspect off, measures,
    switches it back on, and at the end names the culprit.
      * Suspects are matched by process name only (see -Suspects); a built-in protected list
        (Windows Audio, Explorer, svchost, system processes, VPN clients...) is never touched.
      * A suspect that is a service is stopped/started. A helper process is ended; if it doesn't
        come back by itself within 10 s it's restored by restarting the single service that owns
        it, or relaunched in your session.
      * Measurements run as the person signed in at the desk (Windows only shows a user their own
        audio sessions) via a temporary on-demand task, CallDuckBench-<id>, removed at the end. Each
        sets every app's volume to the value it already has - nothing audible changes.
      * Windows Audio itself is never stopped or restarted by this script.

    Run it when call_duck.log reports slow volume changes, not during a
    call, with Spotify (or anything with sound) open.

.PARAMETER Suspects
    Extra suspects: name = process-name patterns. Example:
    -Suspects @{ 'Teams' = @('ms-teams') }

.EXAMPLE
    .\find_audio_slowdown.ps1 -WhatIf      # list every step, change nothing
.EXAMPLE
    .\find_audio_slowdown.ps1              # A = yes to all
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [string]$Dir = $PSScriptRoot,
    [string]$User = '',
    [hashtable]$Suspects = @{},
    [int]$SettleSeconds = 4
)
$ErrorActionPreference = 'Stop'

# ---------------- setup ----------------
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Run this from an elevated PowerShell.' }
$vpyw = Join-Path $Dir '.venv\Scripts\pythonw.exe'
$cdpy = Join-Path $Dir 'call_duck.py'
if (-not (Test-Path $vpyw) -or -not (Test-Path $cdpy)) { throw "Run from the Call Duck folder ($Dir needs .venv and call_duck.py)." }
if (-not (Select-String -Path $cdpy -Pattern '--bench-json' -SimpleMatch -Quiet)) { throw 'call_duck.py is too old for this test - copy in the latest version.' }
if (-not $User) {
    $User = (Get-CimInstance Win32_ComputerSystem).UserName
    if (-not $User) {
        $ex = Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" | Select-Object -First 1
        if ($ex) { $o = Invoke-CimMethod -InputObject $ex -MethodName GetOwner; $User = "$($o.Domain)\$($o.User)" }
    }
}
if (-not $User) { throw "Couldn't tell who is signed in at the desk. Pass -User 'DOMAIN\name'." }

# Never touched, whatever a pattern says.
$Protected = 'svchost', 'audiodg', 'explorer', 'sihost', 'csrss', 'wininit', 'winlogon', 'lsass', 'services',
             'smss', 'dwm', 'System', 'Registry', 'RuntimeBroker', 'ShellExperienceHost', 'StartMenuExperienceHost',
             'taskhostw', 'fontdrvhost', 'MsMpEng', 'SentinelAgent', 'SentinelServiceHost', 'NetExtender', 'SWGVC', 'mmc', 'powershell', 'pwsh'
$ProtectedServices = 'Audiosrv', 'AudioEndpointBuilder', 'RpcSs', 'DcomLaunch', 'RpcEptMapper', 'LSM', 'BrokerInfrastructure', 'Schedule', 'Winmgmt'

# Suspects: name = process-name patterns (wildcards ok). Call Duck is handled specially.
$list = [ordered]@{
    'Dell TechHub / SupportAssist'  = @('Dell.TechHub*', 'SupportAssist*')
    'Intel IPF / Dell Optimizer'    = @('ipf_helper', 'ipf_uf', 'ipfsvc', 'DellOptimizer*', 'Dell.Optimizer*')
    'Waves MaxxAudio'               = @('WavesSvc64', 'WavesSysSvc64', 'WavesAudioService')
    'Realtek audio service'         = @('RtkAudUService64')
    'Yealink USB Connect'           = @('Yealink USB Connect')
    'Call Duck (this app)'          = @('<callduck>')
}
foreach ($k in $Suspects.Keys) { $list[$k] = @($Suspects[$k]) }

$runId = [guid]::NewGuid().ToString('N')
$resultFile = Join-Path $Dir "bench_$runId.json"
$benchTask, $launchTask = "CallDuckBench-$runId", "CallDuckRelaunch-$runId"
$created = [System.Collections.Generic.List[string]]::new()
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 3) -MultipleInstances IgnoreNew `
                -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$rows = [System.Collections.Generic.List[object]]::new()

function Invoke-Bench([string]$label) {
    Remove-Item $resultFile -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName $benchTask
    $deadline = (Get-Date).AddSeconds(120)
    while (-not (Test-Path $resultFile) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 300 }
    if (-not (Test-Path $resultFile)) { Write-Warning "${label}: measurement didn't finish in 2 min"; return $null }
    $r = Get-Content $resultFile -Raw | ConvertFrom-Json
    if ($r.error) { Write-Warning "${label}: measurement failed: $($r.error)"; return $null }
    if (-not $r.n) { Write-Warning "${label}: no app sound sessions visible to $($r.user) - is Spotify open?"; return $null }
    $row = [pscustomobject]@{ Step = $label; 'Avg ms' = [int]$r.avg_ms; 'Max ms' = [int]$r.max_ms }
    $rows.Add($row)
    Write-Host ("  {0,-46} avg {1,5} ms   max {2,5} ms" -f $label, $row.'Avg ms', $row.'Max ms') `
        -ForegroundColor $(if ($row.'Avg ms' -gt 300) { 'Yellow' } else { 'Green' })
    return $row
}

function Start-AsDeskUser([string]$exe, [string]$argLine) {
    $a = if ($argLine) { New-ScheduledTaskAction -Execute $exe -Argument $argLine } else { New-ScheduledTaskAction -Execute $exe }
    Register-ScheduledTask -TaskName $launchTask -Action $a -Principal $principal -Settings $taskSettings | Out-Null
    $created.Add($launchTask)
    Start-ScheduledTask -TaskName $launchTask
    Start-Sleep -Seconds 2
    Unregister-ScheduledTask -TaskName $launchTask -Confirm:$false
    [void]$created.Remove($launchTask)
}

$allSvc = @(Get-CimInstance Win32_Service)
$allProc = @(Get-CimInstance Win32_Process)
function Get-OwningService($proc) {
    # the single, non-protected service whose host process launched this one (walks up to 4 parents)
    $cur, $depth = $proc, 0
    while ($cur -and $depth -lt 4) {
        $hosted = @($allSvc | Where-Object { $_.ProcessId -eq $cur.ProcessId -and $_.State -eq 'Running' })
        if ($hosted.Count -eq 1 -and $hosted[0].Name -notin $ProtectedServices) { return $hosted[0].Name }
        if ($hosted.Count -gt 1) { return $null }       # shared svchost: never restart those
        $cur = $allProc | Where-Object ProcessId -eq $cur.ParentProcessId | Select-Object -First 1
        $depth++
    }
    return $null
}

function Resolve-Suspect([string[]]$patterns) {
    # -> list of @{ Proc; Service (if this process IS a service); Owner (service to restart it); Exe; Args; Session }
    foreach ($p in $allProc) {
        $base = [IO.Path]::GetFileNameWithoutExtension($p.Name)
        if ($Protected | Where-Object { $base -like "$_*" }) { continue }
        if (-not ($patterns | Where-Object { $base -like $_ })) { continue }
        $svc = @($allSvc | Where-Object { $_.ProcessId -eq $p.ProcessId -and $_.State -eq 'Running' })
        if ($svc.Count -gt 1 -or ($svc | Where-Object Name -in $ProtectedServices)) { continue }
        $argLine = ''
        if ($p.ExecutablePath -and $p.CommandLine) {
            $fn = [IO.Path]::GetFileName($p.ExecutablePath)
            $i = $p.CommandLine.IndexOf($fn, [StringComparison]::OrdinalIgnoreCase)
            if ($i -ge 0) { $argLine = $p.CommandLine.Substring($i + $fn.Length).TrimStart('"', ' ') }
        }
        [pscustomobject]@{
            Id = $p.ProcessId; Name = $base; Exe = $p.ExecutablePath; Args = $argLine; Session = $p.SessionId
            Service = if ($svc) { $svc[0].Name } else { $null }
            Owner = if (-not $svc) { Get-OwningService $p } else { $null }
        }
    }
}

function Restore-Suspect($items) {
    $items = @($items | Where-Object { $_ })
    foreach ($i in $items | Where-Object Service) { Start-Service -Name $i.Service -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 3
    foreach ($i in $items | Where-Object { -not $_.Service }) {
        $back = $false
        foreach ($t in 1..10) {
            if (Get-CimInstance Win32_Process -Filter "Name='$($i.Name).exe'" -ErrorAction SilentlyContinue) { $back = $true; break }
            Start-Sleep -Seconds 1
        }
        if ($back) { continue }
        if ($i.Owner) { Restart-Service -Name $i.Owner -Force -ErrorAction SilentlyContinue; Write-Host "  restarted service $($i.Owner) to bring back $($i.Name)" }
        elseif ($i.Session -ne 0 -and $i.Exe) { Start-AsDeskUser $i.Exe $i.Args; Write-Host "  relaunched $($i.Name) in your session" }
        else { Write-Warning "$($i.Name) didn't come back by itself - it will at next sign-in/reboot" }
    }
}

Write-Host "Measuring as: $User   (this shell: $([Security.Principal.WindowsIdentity]::GetCurrent().Name))"
Write-Host "Not during a call. Spotify (or anything with sound) open.`n" -ForegroundColor Cyan

$pending = $null
try {
    if ($PSCmdlet.ShouldProcess($benchTask, "Register temporary on-demand task (runs as $User)")) {
        $act = New-ScheduledTaskAction -Execute $vpyw -Argument ('"{0}" --bench-json "{1}"' -f $cdpy, $resultFile) -WorkingDirectory $Dir
        Register-ScheduledTask -TaskName $benchTask -Action $act -Principal $principal -Settings $taskSettings | Out-Null
        $created.Add($benchTask)
    } else {
        foreach ($k in $list.Keys) {
            $found = if ($list[$k] -contains '<callduck>') { 'CallDuck task' } else { (@(Resolve-Suspect $list[$k]) | ForEach-Object { "$($_.Name)$(if ($_.Service) { " [service $($_.Service)]" } elseif ($_.Owner) { " [owned by $($_.Owner)]" })" }) -join ', ' }
            Write-Host ("  {0,-30} {1}" -f $k, $(if ($found) { $found } else { 'not running' }))
        }
        return
    }

    Write-Host '== Baseline (everything on)'
    $base = Invoke-Bench 'baseline: everything on'
    if (-not $base) { throw 'No baseline measurement - fix the warning above and run again.' }
    if ($base.'Avg ms' -lt 100) {
        Write-Host "`nWindows is changing volumes quickly right now ($($base.'Avg ms') ms) - nothing to find yet." -ForegroundColor Green
        Write-Host "Run this again when call_duck.log shows slow volume changes." -ForegroundColor Green
        return
    }

    foreach ($name in $list.Keys) {
        $isCallDuck = $list[$name] -contains '<callduck>'
        $items = @(if (-not $isCallDuck) { Resolve-Suspect $list[$name] })   # @() outside: never $null
        if (-not $isCallDuck -and -not $items) { Write-Host "`n== $name - not running, skipped"; continue }
        if (-not $PSCmdlet.ShouldProcess($name, 'Switch off, measure, switch back on')) { continue }
        Write-Host "`n== Without $name"
        $pending = @{ Items = $items; CallDuck = $isCallDuck }
        if ($isCallDuck) {
            Stop-ScheduledTask -TaskName 'CallDuck' -ErrorAction SilentlyContinue
            Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
                Where-Object { $_.CommandLine -match 'call_duck\.py' -and $_.CommandLine -notmatch '--bench' } |
                ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        }
        foreach ($i in $items | Where-Object Service) { Stop-Service -Name $i.Service -Force -ErrorAction Continue }
        foreach ($i in $items | Where-Object { -not $_.Service }) { Stop-Process -Id $i.Id -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds $SettleSeconds
        [void](Invoke-Bench "without $name")
        Restore-Suspect $items
        if ($isCallDuck) { Start-ScheduledTask -TaskName 'CallDuck' -ErrorAction SilentlyContinue }
        $pending = $null
        $allSvc = @(Get-CimInstance Win32_Service); $allProc = @(Get-CimInstance Win32_Process)
    }
}
finally {
    if ($pending) {
        Restore-Suspect $pending.Items
        if ($pending.CallDuck) { Start-ScheduledTask -TaskName 'CallDuck' -ErrorAction SilentlyContinue }
    }
    foreach ($t in $created) {
        if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $t -Confirm:$false }
    }
    if ($created.Contains($benchTask)) { Remove-Item -LiteralPath $resultFile -ErrorAction SilentlyContinue }
}

# ---------------- verdict ----------------
if ($rows.Count -gt 1) {
    Write-Host "`n== Results"
    $rows | Format-Table -AutoSize | Out-Host
    $base = $rows[0]
    $best = $rows | Select-Object -Skip 1 | Sort-Object 'Avg ms' | Select-Object -First 1
    # a real culprit makes it collapse, not wobble: at least 60% faster and 100+ ms saved
    if ($best.'Avg ms' -le $base.'Avg ms' * 0.4 -and ($base.'Avg ms' - $best.'Avg ms') -ge 100) {
        Write-Host "Culprit: $($best.Step -replace '^without ', '') - volume changes drop from $($base.'Avg ms') ms to $($best.'Avg ms') ms without it." -ForegroundColor Green
    } else {
        Write-Host 'No single program explained the slowdown in this run.' -ForegroundColor Yellow
    }
}
