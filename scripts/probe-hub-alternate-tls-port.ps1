param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('root@132.243.19.232','132.243.19.232')]
    [string]$Vps,
    [switch]$Redirect
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-hub-alternate-tls-'+[guid]::NewGuid().ToString('N')+'.py'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
function Test-HubTlsPort([int]$Port) {
    $Connection=New-Object System.Net.Sockets.TcpClient
    $Tls=$null
    try {
        $Connect=$Connection.ConnectAsync('132.243.19.232',$Port)
        if (-not $Connect.Wait(4000)) { throw 'TCP timeout' }
        $Tls=New-Object System.Net.Security.SslStream($Connection.GetStream(),$false)
        $Handshake=$Tls.AuthenticateAsClientAsync('bronsvn.developer.li')
        if (-not $Handshake.Wait(6000)) { throw 'TLS timeout' }
        Write-Host "EXTERNAL_TLS_PORT=$Port; verified=true; protocol=$($Tls.SslProtocol)"
    }
    catch {
        Write-Host "EXTERNAL_TLS_PORT=$Port; verified=false; category=$($_.Exception.GetType().Name)"
    }
    finally {
        if ($null -ne $Tls) { $Tls.Dispose() }
        $Connection.Dispose()
    }
}
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'probe-hub-alternate-tls-port.py')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,(New-Object System.Text.UTF8Encoding($false)))
    Write-Host "VPS_TARGET=$Vps; temporary TLS port comparison"
    & scp -O -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Probe upload failed. VPS settings were not changed.' }
    $Remote='python3 -B /tmp/__NAME__ __MODE__; code=$?; rm -f -- /tmp/__NAME__; exit "$code"'
    $Mode=if ($Redirect) { '--redirect' } else { '' }
    $TestsStarted=$false
    & ssh -T -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__MODE__',$Mode) | ForEach-Object {
        $Line=[string]$_
        Write-Host $Line
        if (-not $TestsStarted -and $Line.StartsWith('ALTERNATE_TLS_PORT_READY=8445;')) {
            $TestsStarted=$true
            Test-HubTlsPort 443
            Test-HubTlsPort 8444
            Test-HubTlsPort 8445
        }
    }
    if ($LASTEXITCODE -ne 0) { throw 'Temporary port comparison did not start; see classified output above.' }
    if ($Redirect) { Write-Host 'Temporary forwarding of new 8444 connections is removed automatically within 2 minutes.' }
    Write-Host 'Temporary port 8445 closes automatically within 3 minutes. Router settings were not changed.'
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
