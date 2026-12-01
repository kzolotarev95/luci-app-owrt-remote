param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('root@132.243.19.232','132.243.19.232')][string]$Vps,
    [ValidateSet('Install','Rollback')][string]$Action='Install',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')][string]$RouterId='node-3',
    [ValidateRange(1024,65535)][int]$TlsPort=8445,
    [ValidatePattern('^/root/owrt-tls-port-before-[0-9-]+-[a-f0-9]{8}$')][string]$Backup
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
if ($Action -eq 'Rollback' -and -not $Backup) { throw 'Rollback requires the exact TLS_PORT_BACKUP path.' }
$Source=Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts'
$TaskDirectory=Join-Path ([IO.Path]::GetTempPath()) ('owrt-tls-port-'+[guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $TaskDirectory)
try {
    $Files=@('recover-hub-tls-port.py','xray-router-port-policy.py')
    foreach ($Name in $Files) {
        $Content=[IO.File]::ReadAllText((Join-Path $Source $Name)).Replace("`r`n","`n")
        [IO.File]::WriteAllText((Join-Path $TaskDirectory $Name),$Content,(New-Object System.Text.UTF8Encoding($false)))
    }
    & scp -O -- (Join-Path $TaskDirectory $Files[0]) (Join-Path $TaskDirectory $Files[1]) "${Vps}:/root/"
    if ($LASTEXITCODE -ne 0) { throw 'Recovery tool upload failed; no profile change was requested.' }
    if ($Action -eq 'Rollback') {
        $Command='python3 /root/recover-hub-tls-port.py rollback --backup '+$Backup
    }
    else {
        $Command='python3 /root/recover-hub-tls-port.py install --router-id '+$RouterId+' --port '+$TlsPort
    }
    & ssh -T -o ConnectTimeout=10 $Vps $Command
    if ($LASTEXITCODE -ne 0) { throw 'TLS port repair did not finish; read the classified VPS output above.' }
}
finally {
    foreach ($Name in @('recover-hub-tls-port.py','xray-router-port-policy.py')) {
        $LocalFile=Join-Path $TaskDirectory $Name
        if (Test-Path -LiteralPath $LocalFile) { Remove-Item -LiteralPath $LocalFile -Force }
    }
    if (Test-Path -LiteralPath $TaskDirectory) { Remove-Item -LiteralPath $TaskDirectory -Force }
}
