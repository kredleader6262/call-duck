<#
.SYNOPSIS
    Migrates Linkus Duck to Call Duck (or does a fresh Call Duck install).

.DESCRIPTION
    Run from the folder you extracted the Call Duck release into (default C:\call_duck),
    in an ELEVATED PowerShell. The tasks are registered for the person signed in at the
    desk (the console user), NOT for whoever the elevated shell runs as - so an admin
    account, an RMM shell or a SYSTEM shell all work. Override with -User 'DOMAIN\name'.
    Re-running is safe: it repairs tasks registered for the wrong account.

      1. Verifies the release files and Python interpreter
      2. Prepares and checks the Python environment
      3. Backs up the old tasks to XML
      4. Stops the old service and overlay and unregisters their tasks
      5. Carries over your service settings, overlay position/size/skin and any custom skins
      6. Registers and starts CallDuck / CallDuckOverlay

    The old folder is left in place (only linkus_duck.disabled is added) so you can roll back.
    If the old folder doesn't exist, migration steps are skipped (fresh install).

.EXAMPLE
    .\migrate_to_call_duck.ps1 -WhatIf          # show every change, make none
.EXAMPLE
    .\migrate_to_call_duck.ps1                  # prompts before each change (A = yes to all)

.NOTES
    Rollback:
      Stop-ScheduledTask CallDuck; Stop-ScheduledTask CallDuckOverlay
      Unregister-ScheduledTask CallDuck -Confirm:$false; Unregister-ScheduledTask CallDuckOverlay -Confirm:$false
      Remove-Item C:\linkusduck\linkus_duck.disabled
      Register-ScheduledTask -TaskName LinkusDuck        -Xml (Get-Content C:\linkusduck\task_backup_LinkusDuck.xml -Raw)
      Register-ScheduledTask -TaskName LinkusDuckOverlay -Xml (Get-Content C:\linkusduck\task_backup_LinkusDuckOverlay.xml -Raw)
      Start-ScheduledTask LinkusDuck; Start-ScheduledTask LinkusDuckOverlay
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [string]$OldDir = 'C:\linkusduck',
    [string]$NewDir = $PSScriptRoot,
    [string]$Python = 'C:\Program Files\Python313\python.exe',
    [string]$User   = ''          # default: the user signed in at the console
)

$ErrorActionPreference = 'Stop'
$OldTasks = 'LinkusDuck', 'LinkusDuckOverlay'
$NewSvcTask, $NewOvlTask = 'CallDuck', 'CallDuckOverlay'

function Step($msg) { Write-Host "`n== $msg" -ForegroundColor Cyan }
function Resolve-DeskUser {
    # 1. console session user  2. owner of a running explorer.exe (covers RDP sessions)
    $u = (Get-CimInstance Win32_ComputerSystem).UserName
    if (-not $u) {
        $ex = Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" | Select-Object -First 1
        if ($ex) {
            $o = Invoke-CimMethod -InputObject $ex -MethodName GetOwner
            if ($o.User) { $u = "$($o.Domain)\$($o.User)" }
        }
    }
    return $u
}
function Get-CallDuckProcess {
    # every python process running a Call Duck / Linkus Duck script, with its owner
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
        Where-Object { $_.CommandLine -match '(call_duck|linkus_duck|linkus_overlay)(_overlay)?\.py' } |
        ForEach-Object {
            $o = Invoke-CimMethod -InputObject $_ -MethodName GetOwner
            [pscustomobject]@{
                PID     = $_.ProcessId
                Session = $_.SessionId
                User    = "$($o.Domain)\$($o.User)"
                Script  = [regex]::Match($_.CommandLine, '\w+\.py').Value
            }
        }
}
function Test-NamedMutex($name) {
    $m = $null
    if ([System.Threading.Mutex]::TryOpenExisting($name, [ref]$m)) { $m.Dispose(); return $true }
    return $false
}

# ---------------- preflight ----------------
Step 'Preflight'
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Run this from an elevated PowerShell (Run as administrator).' }

if (-not $User) { $User = Resolve-DeskUser }
if (-not $User) { throw "Could not find who is signed in at this PC. Pass it explicitly: -User 'DOMAIN\name'" }
if ($User -match '^(NT AUTHORITY|NT SERVICE|Window Manager|Font Driver Host)\\' -or $User -match '\$$' -or
    $User -match '\\(SYSTEM|LOCAL SERVICE|NETWORK SERVICE)$') {
    throw "Refusing to register Call Duck for '$User' - it must run as the person using the PC. Pass -User 'DOMAIN\name'."
}
$shellUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
if ($shellUser -ne $User) { Write-Host "  (this elevated shell runs as $shellUser; tasks will run as $User)" -ForegroundColor DarkGray }

$NewDir = (Resolve-Path $NewDir).Path
foreach ($f in 'call_duck.py', 'call_duck_overlay.py', 'call_duck_skins.py', 'call_duck_share.py', 'call_duck_spotify.py', 'call_duck_viz.py', 'requirements.txt') {
    if (-not (Test-Path (Join-Path $NewDir $f))) { throw "Missing $f in $NewDir - extract the full release there first." }
}
if (-not (Test-Path $Python)) {
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) { $Python = (& py -3.13 -c "import sys; print(sys.executable)" 2>$null) }
    if (-not $Python -or -not (Test-Path $Python)) {
        throw 'Python 3.13 not found. Install it: winget install -e --id Python.Python.3.13 --scope machine'
    }
}
$ver = & $Python -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ($ver -ne '3.13') { Write-Warning "Using Python $ver at $Python (3.13 recommended; 3.15 crashes comtypes)." }
$migrating = Test-Path $OldDir
Write-Host "  New folder : $NewDir"
Write-Host "  Old folder : $(if ($migrating) { $OldDir } else { "$OldDir (not found - fresh install)" })"
Write-Host "  Python     : $Python ($ver)"
Write-Host "  Task user  : $User"

# ---------------- venv ----------------
Step 'Python environment'
$venv = Join-Path $NewDir '.venv'
$vpy, $vpyw = (Join-Path $venv 'Scripts\python.exe'), (Join-Path $venv 'Scripts\pythonw.exe')
if (-not (Test-Path $vpy)) {
    if ($PSCmdlet.ShouldProcess($venv, 'Create venv')) {
        & $Python -m venv $venv
        if ($LASTEXITCODE) { throw "venv creation failed ($LASTEXITCODE)" }
    } elseif (-not $WhatIfPreference) { throw 'An environment is required.' }
} else { Write-Host "  $venv exists - reusing" }
if ($PSCmdlet.ShouldProcess($venv, 'pip install -r requirements.txt')) {
    & $vpy -m pip install --disable-pip-version-check -q -U -r (Join-Path $NewDir 'requirements.txt')
    if ($LASTEXITCODE) { throw "pip install failed ($LASTEXITCODE)" }
}
if (-not $WhatIfPreference) {
    Push-Location -LiteralPath $NewDir
    try {
        & $vpy -B -c "import call_duck as c, call_duck_overlay, winrt.windows.media.control, numpy; c.reload_apps(); c.reload_settings(); assert not (c.apps_err or c.settings_err), c.apps_err or c.settings_err"
        if ($LASTEXITCODE) { throw 'Preflight failed. Existing tasks are unchanged.' }
    } finally { Pop-Location }
}

$backups = @{}
$startedBefore = @{}
$changedTasks = [System.Collections.Generic.HashSet[string]]::new()
foreach ($name in @($OldTasks) + @($NewSvcTask, $NewOvlTask)) {
    $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($existing) {
        $backups[$name] = Export-ScheduledTask -TaskName $name
        $startedBefore[$name] = $existing.State -eq 'Running'
    }
}
$oldFlag = Join-Path $OldDir 'linkus_duck.disabled'
$newFlag = Join-Path $NewDir 'call_duck.disabled'
$hadOldFlag = Test-Path $oldFlag
$hadNewFlag = Test-Path $newFlag
try {
# ---------------- backup old tasks ----------------
if ($migrating) {
    Step 'Back up old scheduled tasks'
    foreach ($t in $OldTasks) {
        $task = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
        if (-not $task) { Write-Host "  $t not registered - skipping"; continue }
        $out = Join-Path $OldDir "task_backup_$t.xml"
        if ($PSCmdlet.ShouldProcess($out, "Export task $t")) {
            Export-ScheduledTask -TaskName $t | Out-File -FilePath $out -Encoding unicode
            Write-Host "  $t -> $out"
        }
    }

    # ---------------- stop old service + overlay ----------------
    Step 'Stop Linkus Duck'
    if ($PSCmdlet.ShouldProcess($OldDir, 'Create linkus_duck.disabled (blocks the 1-minute relaunch)')) {
        if (-not $hadOldFlag) { New-Item -ItemType File -Path $oldFlag | Out-Null }
    }
    if (Test-NamedMutex 'Local\LinkusDuck') {
        if ($PSCmdlet.ShouldProcess('linkus_duck.py', 'Signal graceful stop (restores volume / resumes playback)')) {
            $evt = $null
            if ([System.Threading.EventWaitHandle]::TryOpenExisting('Local\LinkusDuckStop', [ref]$evt)) {
                [void]$evt.Set(); $evt.Dispose()
            }
            $deadline = (Get-Date).AddSeconds(12)
            while ((Test-NamedMutex 'Local\LinkusDuck') -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 300 }
            if (Test-NamedMutex 'Local\LinkusDuck') {
                Write-Warning 'Old service did not stop in time; ending its task. Check Spotify''s slider in the volume mixer afterwards.'
                Stop-ScheduledTask -TaskName 'LinkusDuck' -ErrorAction SilentlyContinue
            } else { Write-Host '  service stopped cleanly' }
        }
    } else { Write-Host '  service not running' }
    $ovl = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
           Where-Object { $_.CommandLine -match 'linkus_overlay\.py' }
    foreach ($p in $ovl) {
        if ($PSCmdlet.ShouldProcess("PID $($p.ProcessId)", 'Close old overlay')) { Stop-Process -Id $p.ProcessId -Force }
    }

    # ---------------- unregister old tasks ----------------
    Step 'Unregister old scheduled tasks'
    foreach ($t in $OldTasks) {
        if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
            if ($PSCmdlet.ShouldProcess($t, 'Unregister scheduled task')) {
                [void]$changedTasks.Add($t)
                Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
                Unregister-ScheduledTask -TaskName $t -Confirm:$false
                Write-Host "  $t removed"
            }
        }
    }
}

# ---------------- 5. carry over settings / skins ----------------
if ($migrating) {
    Step 'Carry over settings'
    $map = @{ 'linkus_duck_settings.json' = 'call_duck_settings.json'; 'linkus_overlay.json' = 'call_duck_overlay.json' }
    foreach ($k in $map.Keys) {
        $src, $dst = (Join-Path $OldDir $k), (Join-Path $NewDir $map[$k])
        if ((Test-Path $src) -and -not (Test-Path $dst)) {
            if ($PSCmdlet.ShouldProcess($dst, "Copy $k")) { Copy-Item $src $dst; Write-Host "  $k -> $($map[$k])" }
        }
    }
    $oldSkins = Join-Path $OldDir 'skins'
    if (Test-Path $oldSkins) {
        Get-ChildItem $oldSkins -Directory | Where-Object { -not (Test-Path (Join-Path $NewDir "skins\$($_.Name)")) } | ForEach-Object {
            if ($PSCmdlet.ShouldProcess($_.FullName, 'Copy custom skin')) {
                Copy-Item $_.FullName (Join-Path $NewDir 'skins') -Recurse; Write-Host "  custom skin $($_.Name)"
            }
        }
    }
}

# ---------------- 6. register + start ----------------
Step 'Clean up anything registered/running under the wrong account'
foreach ($n in $NewSvcTask, $NewOvlTask) {
    $existing = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if ($existing -and $PSCmdlet.ShouldProcess($n, "Stop + replace existing task (runs as '$($existing.Principal.UserId)')")) {
        [void]$changedTasks.Add($n)
        Stop-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $n -Confirm:$false
    }
}
# A copy running as SYSTEM / another account would hold the status + command ports and block yours.
foreach ($p in @(Get-CallDuckProcess | Where-Object { $_.Script -like 'call_duck*' -and $_.User -ne $User })) {
    if ($PSCmdlet.ShouldProcess("PID $($p.PID) $($p.Script) as $($p.User)", 'Stop wrong-account instance')) {
        Stop-Process -Id $p.PID -Force -ErrorAction SilentlyContinue
    }
}

# Files may have been created by the elevated shell / a wrong-account run: make sure the desk user
# can write logs, settings and state here. (Adds one Modify ACE for that user; removes nothing.)
if ($PSCmdlet.ShouldProcess($NewDir, "Grant $User Modify (inherited)")) {
    & icacls $NewDir /grant "${User}:(OI)(CI)M" /T /C /Q | Out-Null
    if ($LASTEXITCODE) { Write-Warning "icacls returned $LASTEXITCODE - check permissions on $NewDir" }
}

Step 'Register Call Duck scheduled tasks'
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$svcTrigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$svcTrigger.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)).Repetition
$svcSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
               -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$tasks = @(
    @{ Name = $NewSvcTask; Script = 'call_duck.py';         Trigger = $svcTrigger },
    @{ Name = $NewOvlTask; Script = 'call_duck_overlay.py'; Trigger = (New-ScheduledTaskTrigger -AtLogOn -User $User) }
)
foreach ($t in $tasks) {
    $action = New-ScheduledTaskAction -Execute $vpyw -Argument ('"{0}"' -f (Join-Path $NewDir $t.Script)) -WorkingDirectory $NewDir
    if ($PSCmdlet.ShouldProcess($t.Name, 'Register scheduled task')) {
        [void]$changedTasks.Add($t.Name)
        Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $t.Trigger -Principal $principal `
            -Settings $svcSettings -Force | Out-Null
        Write-Host "  $($t.Name) registered"
    }
}
if ($hadNewFlag -and $PSCmdlet.ShouldProcess($newFlag, 'Re-enable service')) {
    Remove-Item -LiteralPath $newFlag
}
if ($PSCmdlet.ShouldProcess('CallDuck + CallDuckOverlay', 'Start now')) {
    Start-ScheduledTask -TaskName $NewSvcTask
    Start-ScheduledTask -TaskName $NewOvlTask
    Start-Sleep -Seconds 6
    Step 'Verify'
    $procs = @(Get-CallDuckProcess | Where-Object Script -like 'call_duck*')
    $procs | Format-Table -AutoSize | Out-Host
    foreach ($want in 'call_duck.py', 'call_duck_overlay.py') {
        $hit = @($procs | Where-Object { $_.Script -eq $want -and $_.User -eq $User })
        if ($hit) { Write-Host "  $want running as $User (session $($hit[0].Session))" -ForegroundColor Green }
        else { throw "$want is not running as $User - check call_duck.log" }
    }
    $log = Join-Path $NewDir 'call_duck.log'
    if (Test-Path $log) { Get-Content $log -Tail 8 }
    Get-ScheduledTask -TaskName $NewSvcTask, $NewOvlTask |
        Select-Object TaskName, State, @{ n = 'RunsAs'; e = { $_.Principal.UserId } }, @{ n = 'Logon'; e = { $_.Principal.LogonType } } |
        Format-Table -AutoSize
}
} catch {
    $failure = $_
    if ($WhatIfPreference) { throw $failure }
    Write-Warning "Installation failed. Restoring scheduled tasks."
    if (-not $hadOldFlag -and (Test-Path $oldFlag)) { Remove-Item -LiteralPath $oldFlag -ErrorAction Continue }
    if ($hadNewFlag -and -not (Test-Path $newFlag)) { New-Item -ItemType File -Path $newFlag -ErrorAction Continue | Out-Null }
    foreach ($name in $changedTasks) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($backups.ContainsKey($name)) {
            Register-ScheduledTask -TaskName $name -Xml $backups[$name] -Force -ErrorAction Continue | Out-Null
        } else {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
        }
    }
    foreach ($name in $startedBefore.Keys) {
        if ($startedBefore[$name]) { Start-ScheduledTask -TaskName $name -ErrorAction Continue }
    }
    throw $failure
}
Write-Host "`nDone. When you're happy with Call Duck, you can delete $OldDir." -ForegroundColor Cyan
