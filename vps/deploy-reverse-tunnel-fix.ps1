param(
    [Parameter(Mandatory=$true)][ValidatePattern('^(root@)?[0-9.]+$')][string]$Vps,
    [ValidateSet('Install','Status','Rollback')][string]$Action='Install',
    [ValidatePattern('^/root/owrt-hub-v126-before-[0-9-]+-[a-f0-9]{8}$')][string]$Backup,
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
$RepoRoot=Split-Path -Parent $PSScriptRoot
$Address=$Vps.Replace('root@','')
$Ip=$null
if (-not [Net.IPAddress]::TryParse($Address,[ref]$Ip) -or $Ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork) { throw 'VPS IPv4 address required.' }
$Vps='root@'+$Address
if ($Action -eq 'Rollback' -and -not $Backup) { throw 'Use the exact V126_HUB_BACKUP path.' }
$Bundle=Join-Path $RepoRoot '.local-hub\reverse-tunnel-s1260016'
if ($Action -eq 'Install' -and -not (Test-Path -LiteralPath (Join-Path $Bundle 'hub-release.sig'))) {
    throw 'The reviewed signed local bundle is missing. Do not replace it with an unsigned component.'
}
$Name='owrt-hub-reverse-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $Name
[void](New-Item -ItemType Directory -Path $Stage)
try {
    $Source=Join-Path $RepoRoot 'scripts\install-hub-v126.py'
    [IO.File]::WriteAllText((Join-Path $Stage 'install.py'),[IO.File]::ReadAllText($Source).Replace("`r`n","`n"),(New-Object Text.UTF8Encoding($false)))
    if ($Action -eq 'Install') { Copy-Item -LiteralPath $Bundle -Destination (Join-Path $Stage 'bundle') -Recurse }
    if ($PrepareOnly) { Write-Host ('Prepared only: '+$Stage); return }
    & scp -O -r -- $Stage "${Vps}:/tmp/"
    if ($LASTEXITCODE) { throw 'Upload failed. Installation was not requested.' }
    $Remote='python3 -B /tmp/'+$Name+'/install.py '+$Action.ToLowerInvariant()+' --expected-ip '+$Address
    if ($Action -eq 'Install') { $Remote+=' --bundle /tmp/'+$Name+'/bundle' }
    if ($Action -eq 'Rollback') { $Remote+=' --backup '+$Backup }
    if ($Action -eq 'Install') {
        $Probe='systemd-run --quiet --wait --pipe --collect --property=RuntimeMaxSec=45 --property=CapabilityBoundingSet=CAP_NET_BIND_SERVICE --property=AmbientCapabilities=CAP_NET_BIND_SERVICE /usr/bin/python3 /tmp/'+$Name+'/install.py probe --expected-ip '+$Address
        $Remote+='; result=$?; if [ "$result" -eq 0 ]; then '+$Probe+'; result=$?; fi; exit "$result"'
    }
    $Encoded=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Remote))
    $Launch='/tmp/'+$Name+'/launch.sh'
    $SshCommand='printf %s '+$Encoded+' | base64 -d > '+$Launch+' && sh '+$Launch
    & ssh -T -o ConnectTimeout=10 $Vps $SshCommand
    if ($LASTEXITCODE) { throw 'V126 installation or runtime check was not confirmed. Use -Action Status before repeating.' }
    Write-Host ('REVERSE_TUNNEL_'+$Action.ToUpperInvariant()+'_OK')
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ([IO.Path]::GetFullPath($Stage) -ne $Expected) { throw 'Unexpected staging path.' }
        Remove-Item -LiteralPath $Stage -Recurse -Force
    }
}
