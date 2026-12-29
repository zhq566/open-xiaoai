# Run in a fresh Windows PowerShell process. All firewall/network calls are in-memory fakes.
$ErrorActionPreference = 'Stop'
$rules = @{}
$operations = [Collections.Generic.List[string]]::new()
$programPath = 'C:\Tools\Python\python.exe'
$ownerId = '0123456789abcdef'
$managedId = "OpenXiaoAI-$ownerId-Speaker"
$guardName = "OpenXiaoAI-$ownerId-Guard"
$source = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'speaker_firewall.ps1') -Raw
# Fail closed if the helper ever stops using these exact cmdlets. Never invoke the system firewall.
$source = $source.Replace('New-NetFirewallRule', 'New-FakeRule').Replace('Remove-NetFirewallRule', 'Remove-FakeRule')
$source = $source.Replace('function Confirm-Change(', 'function Unused-Confirmation(')
$source = $source.Replace('exit 0', 'return').Replace('exit 3', "throw 'collision'").Replace('exit 2', "throw 'policy'")
$source = $source.Replace('$env:PSModulePath = Join-Path $PSHOME ''Modules''', '')
if ($source -match '(?i)(New|Remove|Set|Disable|Enable)-NetFirewall') { throw 'Unexpected firewall operation' }
$helper = [scriptblock]::Create($source)
function Confirm-Change($text) { if (!$text) { throw 'Missing confirmation' } }
function Get-NetFirewallRule($PolicyStore,$Name,$ErrorAction) { if ($rules.ContainsKey($Name)) { $rules[$Name] } }
function Get-NetIPAddress($AddressFamily,$IPAddress,$AddressState) { [pscustomobject]@{InterfaceIndex=5; InterfaceAlias='Ethernet'; PrefixLength=24} }
function Get-NetConnectionProfile($InterfaceIndex,$ErrorAction) { [pscustomobject]@{NetworkCategory='Private'} }
function Get-NetFirewallProfile($Name,$PolicyStore) { [pscustomobject]@{Enabled='True'; DefaultInboundAction='Block'; AllowInboundRules='True'; AllowLocalFirewallRules='True'} }
function Test-Path($LiteralPath,$PathType) { $LiteralPath -eq $programPath }
function New-FakeRule($Name,$Group,$Description,$Enabled,$Direction,$Protocol,$LocalPort,$Program,$PolicyStore,$DisplayName,$Action,$Profile,$RemoteAddress,$LocalAddress='Any',$InterfaceAlias='Any',$EdgeTraversalPolicy) {
    if ($rules.ContainsKey($Name)) { throw 'Already exists' }
    $operations.Add("create:$Action")
    $rules[$Name] = [pscustomobject]@{Name=$Name;Group=$Group;Description=$Description;Enabled=$Enabled;Direction=$Direction;Profile=$Profile;Action=$Action;RemoteAddress=$RemoteAddress;LocalAddress=$LocalAddress;Program=$Program;Protocol=$Protocol;LocalPort=$LocalPort;RemotePort='Any';PrimaryStatus='OK';EnforcementStatus='Enforced';InterfaceAlias=$InterfaceAlias;EdgeTraversalPolicy=$EdgeTraversalPolicy}
}
function Remove-FakeRule { process { $operations.Add("remove:$($_.Action)"); $rules.Remove($_.Name) } }
function Get-NetFirewallPortFilter { process { $_ } }
function Get-NetFirewallApplicationFilter { process { $_ } }
function Get-NetFirewallAddressFilter { process { $_ } }
function Get-NetFirewallInterfaceFilter { process { $_ } }
function Verify($condition, $label) { if (!$condition) { throw "Failed: $label" } }
foreach ($subnet in @('10.1.1','172.16.10','192.168.1')) {
    $params = @{Owner=$ownerId;LocalIP="$subnet.10";SpeakerIP="$subnet.11";Program=$programPath;Music=1}
    $operations.Clear()
    $before = & $helper @params -Action Check | ConvertFrom-Json
    Verify (!$before.ok -and $before.policy -and !$rules.Count) 'empty rules'
    & $helper @params -Action Apply
    $after = & $helper @params -Action Check | ConvertFrom-Json
    Verify ($after.ok -and !$after.legacy -and $rules.Count -eq 2) 'apply pair'
    Verify (($rules[$guardName].RemoteAddress -join ',') -match "$subnet.10" -and ($rules[$guardName].RemoteAddress -join ',') -match "$subnet.12") 'remote IP complement'
    $rules[$managedId].Program = 'wrong.exe'
    $bad = & $helper @params -Action Check | ConvertFrom-Json
    Verify (!$bad.ok -and !$bad.allow.program) 'wrong executable'
    $params.Music = 0
    & $helper @params -Action Apply
    $after = & $helper @params -Action Check | ConvertFrom-Json
    Verify ($after.ok -and ($rules[$managedId].LocalPort -join ',') -eq '4399') 'repair and no music'
    $rules[$managedId].Description = 'Unrelated'
    try { & $helper -Owner $ownerId -Action Remove; throw 'Unexpected removal' } catch { if ($_.Exception.Message -ne 'collision') { throw } }
    Verify ($rules.Count -eq 2) 'foreign rule protected'
    $rules[$managedId].Description = $rules[$managedId].Group
    & $helper -Owner $ownerId -Action Remove
    Verify ($rules.Count -eq 0) 'remove managed pair'
    Verify (($operations -join ',') -eq 'create:Block,create:Allow,remove:Allow,remove:Block,create:Block,create:Allow,remove:Allow,remove:Block') 'safe order'
}
Write-Output 'PASS simulated firewall lifecycle on 3 private networks'
