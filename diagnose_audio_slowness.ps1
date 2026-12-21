<#
.SYNOPSIS
    Finds which audio add-on makes Windows slow to change app volumes (Call Duck's fades).

.DESCRIPTION
    Measures how long Windows takes to set an app's volume (same value - nothing audible
    changes), then switches suspects off ONE AT A TIME and measures again:
      * Windows services from Waves / Realtek / Yealink / Nahimic / Dolby etc.: stopped,
        measured, started again automatically.
      * Tray apps in your session (Yealink USB Connect, Realtek's per-user helper): the script
        pauses and asks you to close them yourself, then to reopen them.
      * Optional (-IncludeAudioServiceRestart): restarts Windows Audio itself.
    Prints a table; the suspect whose removal makes the time collapse is the culprit.

    Run ELEVATED, NOT during a call, with Spotify (or anything that plays sound) open.
    While a vendor service is stopped its sound effects/EQ may switch off for a few seconds.
    Everything stopped is started again, including if you press Ctrl+C.

.EXAMPLE
    .\diagnose_audio_slowness.ps1 -WhatIf          # list what it would stop, change nothing
.EXAMPLE
    .\diagnose_audio_slowness.ps1                  # run it (A = yes to all)
.EXAMPLE
    .\diagnose_audio_slowness.ps1 -IncludeAudioServiceRestart
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [string]$Dir = $PSScriptRoot,
    [string]$Pattern = 'Waves|Rtk|Realtek|Yealink|Nahimic|Sonic|Dolby|Maxx|DTS|Conexant|SmartAudio|ICEsound',
    [switch]$IncludeAudioServiceRestart
)
$ErrorActionPreference = 'Stop'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Run this from an elevated PowerShell (stopping services needs admin).' }
$vpy = Join-Path $Dir '.venv\Scripts\python.exe'
$cd  = Join-Path $Dir 'call_duck.py'
if (-not (Test-Path $vpy) -or -not (Test-Path $cd)) { throw "Run from the Call Duck folder (needs .venv and call_duck.py in $Dir)." }

$results = [System.Collections.Generic.List[object]]::new()
function Measure-Step([string]$label) {
    if ($WhatIfPreference) { return }
    $file = Join-Path $Dir ("bench_" + [guid]::NewGuid().ToString('N') + ".json")
    $vals = @()
    try {
        foreach ($i in 1..2) {
            & $vpy $cd --bench-json $file
            if ($LASTEXITCODE) { throw "Benchmark failed ($LASTEXITCODE)" }
            $r = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
            if ($r.error) { throw $r.error }
            $vals += [pscustomobject]@{ Avg = $r.avg_ms; Max = $r.max_ms; N = $r.n }
        }
    } finally {
        Remove-Item -LiteralPath $file -ErrorAction SilentlyContinue
    }
    $best = $vals | Where-Object N -gt 0 | Sort-Object Avg | Select-Object -First 1
    if (-not $best) { Write-Warning "${label}: no app audio sessions to measure - open Spotify and retry"; return }
    $row = [pscustomobject]@{ Step = $label; 'Avg ms' = $best.Avg; 'Max ms' = $best.Max; Writes = $best.N }
    $results.Add($row)
    Write-Host ("  {0,-55} avg {1,5} ms   max {2,5} ms" -f $label, $best.Avg, $best.Max) -ForegroundColor $(if ($best.Avg -gt 150) { 'Yellow' } else { 'Green' })
}

# ---------------- find suspects ----------------
$svcProcIds = @{}
$services = Get-CimInstance Win32_Service | Where-Object {
    $_.State -eq 'Running' -and ($_.Name -match $Pattern -or $_.DisplayName -match $Pattern -or $_.PathName -match $Pattern)
}
foreach ($s in $services) { if ($s.ProcessId) { $svcProcIds[[int]$s.ProcessId] = $true } }
$trayApps = Get-Process | Where-Object { $_.Name -match $Pattern -and -not $svcProcIds.ContainsKey($_.Id) -and $_.SessionId -ne 0 } |
            Group-Object Name

Write-Host "`nSuspect services: $(@($services | ForEach-Object { "$($_.Name) ($($_.DisplayName))" }) -join '; ')"
Write-Host "Suspect tray apps: $(@($trayApps | ForEach-Object Name) -join ', ')"
Write-Host "`nNot during a call. Keep Spotify (or any audio app) open.`n" -ForegroundColor Cyan

$stopped = [System.Collections.Generic.List[string]]::new()
try {
    Write-Host '== Baseline'
    Measure-Step 'baseline (everything running)'
    if (-not $WhatIfPreference -and -not $results.Count) { throw 'No usable baseline.' }

    # ---------------- services, one at a time ----------------
    foreach ($s in $services) {
        $svc = Get-Service -Name $s.Name
        $deps = @($svc.DependentServices | Where-Object Status -eq 'Running' | ForEach-Object Name)
        if (-not $PSCmdlet.ShouldProcess("$($s.DisplayName) [$($s.Name)]$(if ($deps) { " + dependents $($deps -join ',')" })",
                'Stop temporarily, measure, start again')) { continue }
        Write-Host "`n== Without service $($s.DisplayName)"
        try {
            Stop-Service -Name $s.Name -Force
            $stopped.Add($s.Name); $deps | ForEach-Object { $stopped.Add($_) }
            Start-Sleep -Seconds 2
            Measure-Step "without service: $($s.DisplayName)"
        } catch {
            Write-Warning "Could not stop $($s.Name): $($_.Exception.Message)"
        } finally {
            foreach ($n in @($s.Name) + $deps) {
                try { Start-Service -Name $n -ErrorAction Stop; [void]$stopped.Remove($n) }
                catch { Write-Warning "Could not restart $n - start it from services.msc: $($_.Exception.Message)" }
            }
            Start-Sleep -Seconds 2
        }
    }

    # ---------------- tray apps: you close them, the script measures ----------------
    foreach ($g in $trayApps) {
        if (-not $PSCmdlet.ShouldProcess($g.Name, 'Ask you to close it, measure, ask you to reopen it')) { continue }
        Write-Host "`n== Without $($g.Name)"
        $path = ($g.Group | Select-Object -First 1).Path
        $ans = Read-Host "Close '$($g.Name)' now (tray icon > Exit, or Task Manager > End task), then press Enter (s = skip)"
        if ($ans -eq 's') { continue }
        if (Get-Process -Name $g.Name -ErrorAction SilentlyContinue | Where-Object SessionId -ne 0) {
            Write-Warning "$($g.Name) is still running - measuring anyway (the result won't mean much)"
        }
        Measure-Step "without app: $($g.Name)"
        Read-Host "Reopen '$($g.Name)' now$(if ($path) { " ($path)" }), then press Enter" | Out-Null
    }

    # ---------------- Windows Audio itself (optional) ----------------
    if ($IncludeAudioServiceRestart -and $PSCmdlet.ShouldProcess('Windows Audio (Audiosrv)', 'Restart (all sound cuts out for ~2 s)')) {
        Write-Host "`n== After restarting Windows Audio"
        Restart-Service -Name Audiosrv -Force
        Start-Sleep -Seconds 4
        Measure-Step 'after Windows Audio restart'
    }
}
finally {
    foreach ($n in @($stopped)) {
        try { Start-Service -Name $n -ErrorAction Stop; Write-Host "  restarted $n" }
        catch { Write-Warning "Could not restart $n - start it from services.msc" }
    }
}

# ---------------- verdict ----------------
Write-Host "`n== Results"
$results | Format-Table -AutoSize | Out-Host
$base = $results | Where-Object Step -like 'baseline*' | Select-Object -First 1
if ($base -and $base.'Avg ms' -gt 150) {
    $best = $results | Where-Object Step -notlike 'baseline*' | Sort-Object 'Avg ms' | Select-Object -First 1
    if ($best -and $best.'Avg ms' -lt [math]::Max(150, $base.'Avg ms' * 0.25)) {
        Write-Host "Culprit: $($best.Step -replace '^without (service|app): ', '') - setting a volume drops from $($base.'Avg ms') ms to $($best.'Avg ms') ms without it." -ForegroundColor Green
    } else {
        Write-Host 'No single suspect explains it. Try -IncludeAudioServiceRestart, or reboot and run --bench again.' -ForegroundColor Yellow
    }
} elseif ($base) {
    Write-Host 'Windows is setting volumes quickly right now - nothing to find (run this when it is slow).' -ForegroundColor Green
}
