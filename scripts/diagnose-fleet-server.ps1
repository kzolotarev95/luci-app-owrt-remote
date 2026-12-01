param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidateRange(1,65535)][int]$Port=22
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-fleet-server-diagnostic-'+[guid]::NewGuid().ToString('N')+'.py'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'fleet-server-diagnostics.py')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,(New-Object System.Text.UTF8Encoding($false)))
    & scp -O -P $Port -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Diagnostic upload failed. VPS was not changed.' }
    $Remote='python3 -B /tmp/__NAME__; code=$?; rm -f /tmp/__NAME__; exit "$code"'
    & ssh -T -p $Port -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name)
    if ($LASTEXITCODE -ne 0) { throw 'Read-only server diagnostic did not finish; see output above.' }
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
