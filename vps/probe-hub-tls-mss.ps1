param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('root@132.243.19.232','132.243.19.232')]
    [string]$Vps
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-hub-mss-probe-'+[guid]::NewGuid().ToString('N')+'.sh'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'probe-hub-tls-mss.sh')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,(New-Object System.Text.UTF8Encoding($false)))
    Write-Host "VPS_TARGET=$Vps; temporary MSS test on Hub port 8444 only"
    & scp -O -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Probe upload failed. MSS rules were not changed.' }
    $Remote='sh /tmp/__NAME__; code=$?; rm -f -- /tmp/__NAME__; exit "$code"'
    & ssh -T -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name)
    if ($LASTEXITCODE -ne 0) { throw 'MSS probe did not start. Read the VPS output above; do not run the router comparison yet.' }
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
