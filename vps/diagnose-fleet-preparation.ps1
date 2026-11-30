param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')][string]$RouterId='main',
    [ValidateRange(1,65535)][int]$Port=22,
    [switch]$AllWaiting
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-fleet-diagnostic-'+[guid]::NewGuid().ToString('N')+'.py'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
$Utf8=New-Object System.Text.UTF8Encoding($false)
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'fleet-preparation-diagnostics.py')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,$Utf8)
    & scp -O -P $Port -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Read-only diagnostic upload failed.' }
    $Selection = if ($AllWaiting) { '--all-waiting' } else { '--router-id ' + $RouterId }
    $Remote='python3 -B /tmp/__NAME__ __SELECTION__; code=$?; rm -f /tmp/__NAME__; exit "$code"'
    & ssh -T -p $Port -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__SELECTION__',$Selection)
    if ($LASTEXITCODE -ne 0) { throw 'Read-only diagnostic did not finish; see the classified reason above.' }
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
