# Windows PowerShell 5.1. ASCII source for compatibility with non-UTF8 system locales.
# Only this fixed helper requests elevation. Never run the Python interpreter as admin.
param(
    [Parameter(Mandatory)][ValidateSet('Check','Apply','Remove')][string]$Action,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{16}$')][string]$Owner,
    [string]$LocalIP, [string]$SpeakerIP, [string]$Program,
    [ValidateSet('Bridge','Songloft')][string]$Target = 'Bridge',
    [ValidateRange(0,65535)][int]$SongPort = 0,
    [ValidateSet(0,1)][int]$Music = 0
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = Join-Path $PSHOME 'Modules'
$group = "Open-XiaoAI Speaker $Owner"
$allowId = "OpenXiaoAI-$Owner-Speaker"
$guardId = "OpenXiaoAI-$Owner-Guard"
$ports = @('4399')
if ($Music) { $ports += '4400' }
$song = $Target -eq 'Songloft'
if ($song) {
    $allowId = "OpenXiaoAI-$Owner-Songloft"
    $ports = @([string]$SongPort)
    $group = "Open-XiaoAI Songloft $Owner"
    $ruleIds = @($allowId)
} else {
    $ruleIds = @($allowId,$guardId)
}

function Get-Rule($id, $store = 'ActiveStore') {
    # NOT_FOUND is normal on first install. Never treat access denied as absence.
    try { Get-NetFirewallRule -PolicyStore $store -Name $id -ErrorAction Stop }
    catch { if ($_.CategoryInfo.Category -ne 'ObjectNotFound') { throw } }
}
function Owned($rule) {
    return ($rule.Group -eq $group -and $rule.Description -eq $group -and $rule.Name -in $ruleIds)
}
function Confirm-Change($text) {
    Add-Type -AssemblyName System.Windows.Forms
    $answer = [System.Windows.Forms.MessageBox]::Show($text, 'Open-XiaoAI | Windows Firewall', 'YesNo', 'Warning', 'Button2')
    if ($answer -ne 'Yes') { exit 4 }
}
function Check-Rule($rule, $isGuard, $legacy) {
    $out = @{program=$false; ports=$false; scope=$false; active=$false}
    if (!$rule -or (!$legacy -and !(Owned $rule))) { return $out }
    $app = $rule | Get-NetFirewallApplicationFilter
    $port = $rule | Get-NetFirewallPortFilter
    $addr = $rule | Get-NetFirewallAddressFilter
    $iface = $rule | Get-NetFirewallInterfaceFilter
    $out.program = ($app.Program -eq $Program)
    $out.ports = ($port.Protocol -eq 'TCP' -and (($port.LocalPort | Sort-Object) -join ',') -eq ($ports -join ',') -and ($port.RemotePort -join ',') -eq 'Any')
    $out.active = ($rule.Enabled -eq 'True' -and $rule.Direction -eq 'Inbound' -and $rule.PrimaryStatus -eq 'OK' -and $rule.EnforcementStatus -contains 'Enforced')
    if ($isGuard) {
        $out.scope = ($rule.Action -eq 'Block' -and $rule.Profile -eq 'Any' -and ($addr.LocalAddress -join ',') -eq 'Any' -and ($iface.InterfaceAlias -join ',') -eq 'Any' -and (($addr.RemoteAddress | Sort-Object) -join ',') -eq (($others | Sort-Object) -join ','))
    } else {
        $out.scope = ($rule.Action -eq 'Allow' -and $rule.Profile -eq 'Private' -and $rule.EdgeTraversalPolicy -eq 'Block' -and ($addr.LocalAddress -join ',') -eq $LocalIP -and ($addr.RemoteAddress -join ',') -eq $SpeakerIP -and ($iface.InterfaceAlias -join ',') -eq $nic.InterfaceAlias)
    }
    return $out
}
function Address-Number([string]$text) {
    if ($text -notmatch '^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.)' -or ([ipaddress]$text).ToString() -cne $text) { throw 'Not a private IPv4' }
    $bytes = ([ipaddress]$text).GetAddressBytes()
    [array]::Reverse($bytes)
    return [long][BitConverter]::ToUInt32($bytes,0)
}
function Address-Text([long]$number) {
    $bytes = [BitConverter]::GetBytes([uint32]$number)
    [array]::Reverse($bytes)
    return ([ipaddress]::new($bytes)).ToString()
}

$allow = Get-Rule $allowId
$guard = if (!$song) { Get-Rule $guardId }
$collision = [bool](($allow -and !(Owned $allow)) -or ($guard -and !(Owned $guard)))
if ($Action -ne 'Check') {
    if ($collision) { exit 3 }
    $existing = @()
    foreach ($id in $ruleIds) {
        $item = Get-Rule $id 'PersistentStore'
        if ($item) {
            if (!(Owned $item)) { exit 3 }
            $existing += $item
        }
    }
}
if ($Action -eq 'Remove') {
    if ($existing.Count) {
        Confirm-Change "Remove only this installation's managed speaker rules?`n$group"
        foreach ($item in $existing) { $item | Remove-NetFirewallRule }
    }
    foreach ($id in $ruleIds) { if (Get-Rule $id) { exit 1 } }
    exit 0
}
$pc = Address-Number $LocalIP
$remote = Address-Number $SpeakerIP
$nic = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $LocalIP -AddressState Preferred)
if ($nic.Count -ne 1 -or $nic[0].PrefixLength -gt 30 -or $pc -eq $remote) { exit 2 }
$nic = $nic[0]
$size = [long]1 -shl (32 - $nic.PrefixLength)
$network = $pc - ($pc % $size)
if ($remote -le $network -or $remote -ge ($network + $size - 1)) { exit 2 }
if ([System.Management.Automation.WildcardPattern]::ContainsWildcardCharacters($nic.InterfaceAlias)) { exit 2 }
if ($song) {
    if ($SongPort -lt 1024 -or $SongPort -in @(4399,4400,8642,18000,18003,59420)) { exit 2 }
    if ($Program -notmatch '^[a-z]:\\[^*?\[\]\r\n]+\\songloft-windows-amd64\.exe$') { exit 2 }
} elseif ($Program -notmatch '^[a-z]:\\[^*?\[\]\r\n]+\\python\.exe$') { exit 2 }
if (!(Test-Path -LiteralPath $Program -PathType Leaf)) { exit 2 }
$profile = Get-NetFirewallProfile -Name Private -PolicyStore ActiveStore
$connection = Get-NetConnectionProfile -InterfaceIndex $nic.InterfaceIndex -ErrorAction SilentlyContinue
$private = ($connection.NetworkCategory -eq 'Private')
$policy = [bool]($private -and $profile.Enabled -eq 'True' -and $profile.DefaultInboundAction -eq 'Block' -and $profile.AllowInboundRules -ne 'False' -and $profile.AllowLocalFirewallRules -ne 'False')
$low = Address-Text ($remote - 1)
$high = Address-Text ($remote + 1)
$others = @("1.0.0.0-$low", "$high-126.255.255.255", '128.0.0.0-223.255.255.255')
if ($remote -gt 2147483647) { $others = @('1.0.0.0-126.255.255.255', "128.0.0.0-$low", "$high-223.255.255.255") }
if ($song) {
    # Older, independently administered allow rule. Never overwrite or remove it.
    $old = Get-Rule 'OpenXiaoAI-Songloft-58091-SpeakerOnly'
    if ($old -and $allow) { $collision = $true }
    if ($Action -eq 'Check') {
        if ($old -and !$allow) { $allow = $old }
        $a = Check-Rule $allow $false ([bool]$old)
        $ok = [bool]($policy -and !$collision -and !($a.Values -contains $false))
        @{ok=$ok;policy=$policy;legacy=[bool]$old;collision=$collision;allow=$a;managed=[bool]($allow -and (Owned $allow))} | ConvertTo-Json -Compress
        exit 0
    }
    if ($old -or (Get-Rule 'OpenXiaoAI-Songloft-58091-SpeakerOnly' 'PersistentStore')) { exit 3 }
    if (!$policy) { exit 2 }
    $listener = @(Get-NetTCPConnection -State Listen -LocalPort $SongPort)
    $pids = @($listener | Select-Object -ExpandProperty OwningProcess -Unique)
    if ($pids.Count -ne 1 -or (Get-Process -Id $pids[0]).Path -ne $Program) { exit 2 }
    if (!($listener | Where-Object { $_.LocalAddress -in @('::','0.0.0.0',$LocalIP) })) { exit 2 }
    Confirm-Change "Allow Songloft (including its web interface) on private adapter $($nic.InterfaceAlias)?`n$SpeakerIP -> $LocalIP TCP $SongPort`n$Program`nOnly this installation's Songloft rule will be replaced."
    foreach ($item in $existing) { $item | Remove-NetFirewallRule }
    New-NetFirewallRule -Name $allowId -DisplayName "$group - Speaker" -Group $group -Description $group -PolicyStore PersistentStore -Action Allow -Direction Inbound -Enabled True -Program $Program -Profile Private -Protocol TCP -LocalPort $SongPort -LocalAddress $LocalIP -RemoteAddress $SpeakerIP -InterfaceAlias $nic.InterfaceAlias -EdgeTraversalPolicy Block | Out-Null
    exit 0
}
$oldAllow = Get-Rule "OpenXiaoAI-Bridge-$SpeakerIP"
$oldGuard = Get-Rule 'OpenXiaoAI-Bridge-Other-IPv4'
$legacy = [bool]($oldAllow -or $oldGuard)
if ($Action -eq 'Check') {
    if ($legacy -and !$allow -and !$guard) { $allow = $oldAllow; $guard = $oldGuard }
    elseif ($legacy) { $collision = $true }
    $a = Check-Rule $allow $false $legacy
    $b = Check-Rule $guard $true $legacy
    $ok = [bool]($policy -and !$collision -and !($a.Values -contains $false) -and !($b.Values -contains $false))
    @{ok=$ok; policy=$policy; private=[bool]$private; legacy=$legacy; collision=$collision; allow=$a; guard=$b} | ConvertTo-Json -Compress
    exit 0
}
if (!$policy) { exit 2 }
if ($legacy) { exit 3 }
Confirm-Change "Allow this speaker only on the private adapter $($nic.InterfaceAlias)?`n$SpeakerIP -> $LocalIP TCP $($ports -join ', ')`n$Program`nBlock other remote IPv4 clients for this program and these ports."
# Remove allow first and install guard first: even a partial failure leaves inbound blocked by default.
foreach ($item in $existing) { $item | Remove-NetFirewallRule }
$common = @{Group=$group; Description=$group; Enabled='True'; Direction='Inbound'; Protocol='TCP'; LocalPort=$ports; Program=$Program; PolicyStore='PersistentStore'}
New-NetFirewallRule @common -Name $guardId -DisplayName "$group - Guard" -Action Block -Profile Any -RemoteAddress $others | Out-Null
New-NetFirewallRule @common -Name $allowId -DisplayName "$group - Speaker" -Action Allow -Profile Private -LocalAddress $LocalIP -RemoteAddress $SpeakerIP -InterfaceAlias $nic.InterfaceAlias -EdgeTraversalPolicy Block | Out-Null
exit 0
