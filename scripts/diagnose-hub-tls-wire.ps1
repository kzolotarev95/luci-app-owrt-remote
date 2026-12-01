param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('root@132.243.19.232','132.243.19.232')]
    [string]$Vps
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-hub-tls-wire-'+[guid]::NewGuid().ToString('N')+'.py'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'diagnose-hub-tls-wire.py')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,(New-Object System.Text.UTF8Encoding($false)))
    Write-Host "VPS_TARGET=$Vps; read-only TLS configuration and packet metadata"
    & scp -O -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Diagnostic upload failed. VPS settings were not changed.' }
    $Remote='python3 -B /tmp/__NAME__; code=$?; rm -f -- /tmp/__NAME__; exit "$code"'
    & ssh -T -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name)
    if ($LASTEXITCODE -ne 0) { throw 'Read-only TLS diagnostic did not finish; see classified output above.' }
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
