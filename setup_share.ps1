<#
.SYNOPSIS
    Opens Call Duck's now-playing share to specific machines only.

.DESCRIPTION
    Run ELEVATED from the Call Duck folder. Three changes, each confirmed (-WhatIf to preview):

      1. call_duck_share.json  allow_ips = the addresses you pass (+ 127.0.0.1 for local tests).
                               Created first (with a fresh token) if it doesn't exist yet.
      2. Firewall              inbound TCP <port> allowed ONLY from those addresses
                               (rule "CallDuck-NowPlaying", Domain+Private profiles by default).
      3. File ACL              call_duck_share.json (holds the token) and, if you've linked
                               Spotify, call_duck_spotify.json: readable only by the desk user,
                               SYSTEM and Administrators.

    Then it lists any python.exe / pythonw.exe *program* firewall rules (read-only). Those come
    from the "Windows Defender Firewall has blocked some features" prompt, and matter:
      - an ALLOW rule for python with RemoteAddress Any lets EVERY host reach the port
        (Call Duck's own allow_ips still refuses them, but the firewall scoping is gone)
      - a BLOCK rule for python overrides the port rule, so the client can't connect
    It prints the command to remove them; it doesn't remove them itself.

    Sharing itself is still OFF until you tick overlay > Now-playing share > Sharing on.

.EXAMPLE
    .\setup_share.ps1 -RemoteAddress 192.0.2.42 -WhatIf
.EXAMPLE
    .\setup_share.ps1 -RemoteAddress 192.0.2.42, 192.0.2.43
.EXAMPLE
    .\setup_share.ps1 -Remove          # delete the firewall rule, restore the file's inherited ACL

.NOTES
    Rollback: .\setup_share.ps1 -Remove   (or: Remove-NetFirewallRule -Name CallDuck-NowPlaying;
              icacls C:\call_duck\call_duck_share.json /reset)
#>
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'Medium', DefaultParameterSetName = 'Add')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Add')]
    [string[]]$RemoteAddress,                      # Client host IP(s) or CIDR(s)
    [Parameter(ParameterSetName = 'Add')]
    [ValidateSet('Domain', 'Private', 'Public')]
    [string[]]$FirewallProfile = @('Domain', 'Private'),
    [string]$Dir  = $PSScriptRoot,
    [string]$User = '',                            # default: the user signed in at the console
    [Parameter(ParameterSetName = 'Remove')]
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$RuleName = 'CallDuck-NowPlaying'
$CfgPath  = Join-Path $Dir 'call_duck_share.json'
$Py       = Join-Path $Dir '.venv\Scripts\python.exe'
$Utf8     = New-Object System.Text.UTF8Encoding $false     # Python's json reader hates a BOM

function Step($msg) { Write-Host "`n== $msg" -ForegroundColor Cyan }
function Resolve-DeskUser {
    $u = (Get-CimInstance Win32_ComputerSystem).UserName
    if (-not $u) {
        $ex = Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" | Select-Object -First 1
        if ($ex) { $o = Invoke-CimMethod -InputObject $ex -MethodName GetOwner; if ($o.User) { $u = "$($o.Domain)\$($o.User)" } }
    }
    if (-not $u) { throw "Can't tell who is signed in at the desk; pass -User 'DOMAIN\name'." }
    $u
}

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run this from an elevated PowerShell.' }

# ---------------- remove ----------------
if ($Remove) {
    Step 'Firewall rule'
    if (Get-NetFirewallRule -Name $RuleName -ErrorAction SilentlyContinue) {
        if ($PSCmdlet.ShouldProcess($RuleName, 'Remove firewall rule')) { Remove-NetFirewallRule -Name $RuleName; 'removed' }
    } else { 'not present' }
    Step 'File ACL'
    if ((Test-Path $CfgPath) -and $PSCmdlet.ShouldProcess($CfgPath, 'Restore inherited ACL')) {
        icacls $CfgPath /reset | Out-Null; 'inherited ACL restored'
    }
    "`nTo also stop listening: overlay > Now-playing share > untick Sharing on."
    return
}

# ---------------- validate ----------------
$addrs = foreach ($a in $RemoteAddress) {
    $ip, $bits = $a.Trim() -split '/', 2
    $parsed = $null
    if (-not [System.Net.IPAddress]::TryParse($ip, [ref]$parsed) -or
        $parsed.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) { throw "Not an IPv4 address: '$a'" }
    $n = 32
    if ($bits) {
        $n = $bits -as [int]
        if ($null -eq $n -or $n -lt 0 -or $n -gt 32) { throw "Bad prefix length: '$a'" }
    }
    if ($ip -in '0.0.0.0', '255.255.255.255' -or $n -lt 16) { throw "'$a' is too broad - pass the client address(es)." }
    $a.Trim()
}
if (-not $User) { $User = Resolve-DeskUser }

# ---------------- 1. config ----------------
Step "Share config ($CfgPath)"
if (-not (Test-Path $CfgPath)) {
    if (-not (Test-Path $Py)) { throw "No venv at $Py - install/migrate Call Duck first." }
    if ($PSCmdlet.ShouldProcess($CfgPath, 'Create with a new token (call_duck.py --share-info)')) {
        & $Py (Join-Path $Dir 'call_duck.py') --share-info | Out-Null
        if (-not (Test-Path $CfgPath)) { throw 'call_duck.py --share-info did not create the config.' }
    }
}
$port = 47813
if (Test-Path $CfgPath) {
    $cfg = [IO.File]::ReadAllText($CfgPath) | ConvertFrom-Json
    if ($cfg.port) { $port = [int]$cfg.port }
    $allow = [string[]](@('127.0.0.1') + $addrs | Select-Object -Unique)
    "allow_ips: $(@($cfg.allow_ips) -join ', ')  ->  $($allow -join ', ')"
    if ($PSCmdlet.ShouldProcess($CfgPath, "Set allow_ips = $($allow -join ', ')")) {
        $cfg.allow_ips = $allow
        # WriteAllText truncates in place, so the ACL set below survives later edits
        [IO.File]::WriteAllText($CfgPath, ($cfg | ConvertTo-Json -Depth 5), $Utf8)
    }
}

# ---------------- 2. firewall ----------------
Step "Firewall: inbound TCP $port from $($addrs -join ', ') ($($FirewallProfile -join '+'))"
$existing = Get-NetFirewallRule -Name $RuleName -ErrorAction SilentlyContinue
if ($existing) {
    if ($PSCmdlet.ShouldProcess($RuleName, "Update rule: port $port, remote $($addrs -join ', ')")) {
        Set-NetFirewallRule -Name $RuleName -Enabled True -Action Allow -Direction Inbound -Profile $FirewallProfile `
            -Protocol TCP -LocalPort $port -RemoteAddress $addrs
        'updated'
    }
} elseif ($PSCmdlet.ShouldProcess($RuleName, "Create rule: port $port, remote $($addrs -join ', ')")) {
    New-NetFirewallRule -Name $RuleName -DisplayName 'Call Duck now-playing share' `
        -Description 'Read-only now-playing endpoint (call_duck_share.py). Remove: setup_share.ps1 -Remove' `
        -Direction Inbound -Action Allow -Protocol TCP -LocalPort $port -RemoteAddress $addrs -Profile $FirewallProfile | Out-Null
    'created'
}
$pub = Get-NetConnectionProfile | Where-Object NetworkCategory -eq 'Public'
if ($pub -and 'Public' -notin $FirewallProfile) {
    Write-Warning (("Active network(s) categorized Public: {0}. The rule doesn't cover Public, so the client can't connect " +
        "over them. Fix the category (domain/private) rather than adding -FirewallProfile Public.") -f (($pub.InterfaceAlias) -join ', '))
}

# ---------------- 3. ACL ----------------
foreach ($f in $CfgPath, (Join-Path $Dir 'call_duck_spotify.json')) {
    if (-not (Test-Path $f)) { continue }
    Step "Lock $f to $User, SYSTEM, Administrators"
    if ($PSCmdlet.ShouldProcess($f, "icacls: remove inheritance; $User Modify, SYSTEM/Admins Full")) {
        $out = icacls $f /inheritance:r /grant:r "${User}:(M)" '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' 2>&1
        if ($LASTEXITCODE) { throw "icacls failed: $out" }
        'done'
    }
}

# ---------------- 4. python program rules (read-only) ----------------
Step 'Existing python program rules (from the firewall prompt) - read-only check'
$pyRules = Get-NetFirewallApplicationFilter | Where-Object { $_.Program -match '\\pythonw?\.exe$' } |
    ForEach-Object { $_ | Get-NetFirewallRule } | Where-Object { $_.Direction -eq 'Inbound' -and $_.Enabled -eq 'True' }
if ($pyRules) {
    $pyRules | ForEach-Object {
        [pscustomobject]@{ Name = $_.Name; Action = $_.Action; Profile = $_.Profile
            Remote = ($_ | Get-NetFirewallAddressFilter).RemoteAddress -join ','
            Program = ($_ | Get-NetFirewallApplicationFilter).Program }
    } | Format-Table -AutoSize | Out-String -Width 200
    Write-Warning ('Block rules above prevent client connections; Allow rules with Remote=Any widen access past the port rule. ' +
        'Remove them (review first):  Get-NetFirewallRule -Name ''<Name>'' | Remove-NetFirewallRule')
} else { 'none' }

Step 'Next'
"1. Overlay > Now-playing share > Sharing on"
"2. Overlay > Now-playing share > Copy URL / Copy token  (send the token over a private channel)"
"3. Local test:  `$t = (Get-Content '$CfgPath' -Raw | ConvertFrom-Json).token; Invoke-RestMethod http://127.0.0.1:$port/now-playing -Headers @{Authorization = ""Bearer `$t""}"
"4. Remote test from the client host:  Test-NetConnection <this-pc> -Port $port   (TcpTestSucceeded = True)"
""
"If Windows shows a firewall prompt for Python when sharing turns on: press Cancel, re-run this"
"script, and delete the python BLOCK rules it lists (Cancel creates them; Allow would instead add"
"a rule open to every address)."
