param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidateRange(1,65535)][int]$Port=22,
    [switch]$OnlyFailed,
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._,-]{0,639}$')][string]$RouterIds=''
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-fleet-trial-diagnostic-'+[guid]::NewGuid().ToString('N')+'.py'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'fleet-trial-diagnostics.py')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,(New-Object System.Text.UTF8Encoding($false)))
    & scp -O -P $Port -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Read-only diagnostic upload failed.' }
    $Selection = if ($RouterIds) { '--router-ids ' + $RouterIds } elseif ($OnlyFailed) { '--only-failed' } else { '' }
    $Remote='python3 -B /tmp/__NAME__ __SELECTION__; code=$?; rm -f /tmp/__NAME__; exit "$code"'
    & ssh -T -p $Port -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__SELECTION__',$Selection)
    if ($LASTEXITCODE -ne 0) { throw 'Read-only diagnostic did not finish. See classified output above.' }
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
