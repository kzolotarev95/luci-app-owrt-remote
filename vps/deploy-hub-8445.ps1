param(
    [ValidatePattern('^(root@)?[0-9.]+$')][string]$Vps='root@13.143.167.219',
    [ValidateSet('Install','Rollback')][string]$Action='Install',
    [ValidatePattern('^/root/owrt-hub-8445-before-[0-9-]+-[a-f0-9]{8}$')][string]$Backup
)
$ErrorActionPreference='Stop'
$Address=$Vps.Replace('root@','')
$ParsedAddress=$null
if (-not [Net.IPAddress]::TryParse($Address,[ref]$ParsedAddress) -or $ParsedAddress.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork) {
    throw 'Specify the VPS IPv4 address.'
}
if ($Action -eq 'Rollback' -and -not $Backup) { throw 'Rollback requires the exact HUB_8445_BACKUP path.' }
$Vps='root@'+$Address
$TaskName='owrt-hub-8445-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $TaskName
[void](New-Item -ItemType Directory -Path $Stage)
$Source=Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts'
try {
    foreach ($Name in @('move-hub-tls-port.py','xray-router-port-policy.py')) {
        $Content=[IO.File]::ReadAllText((Join-Path $Source $Name)).Replace("`r`n","`n")
        [IO.File]::WriteAllText((Join-Path $Stage $Name),$Content,(New-Object System.Text.UTF8Encoding($false)))
    }
    & scp -O -r -- $Stage "${Vps}:/tmp/"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed; port transition was not started.' }
    $Remote='python3 -B /tmp/'+$TaskName+'/move-hub-tls-port.py '+$Action.ToLowerInvariant()+' --expected-ip '+$Address+' --port 8445'
    if ($Action -eq 'Rollback') { $Remote+=' --backup '+$Backup }
    $Remote+='; result=$?; rm -f /tmp/'+$TaskName+'/move-hub-tls-port.py /tmp/'+$TaskName+'/xray-router-port-policy.py; rmdir /tmp/'+$TaskName+' 2>/dev/null; exit "$result"'
    & ssh -T -o ConnectTimeout=10 $Vps $Remote
    if ($LASTEXITCODE -ne 0) { throw 'Port transition was not confirmed. Read HUB_8445_FAILED above.' }
    Write-Host 'Hub default port is 8445. With no active cards, Xray is unchanged; TLS tunnels are verified after a router is added.'
}
finally {
    $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $TaskName))
    if ([IO.Path]::GetFullPath($Stage) -ne $Expected) { throw 'Unexpected staging directory.' }
    Remove-Item -LiteralPath $Stage -Recurse -Force
}
