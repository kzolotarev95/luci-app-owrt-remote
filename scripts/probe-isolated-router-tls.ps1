param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')][string]$RouterId='main',
    [switch]$Wan,
    [switch]$WithoutWanBinding,
    [switch]$FullServer
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
if ($WithoutWanBinding -and -not $Wan) { throw 'WithoutWanBinding requires Wan; live settings are never changed.' }
$Name='owrt-isolated-tls-'+[guid]::NewGuid().ToString('N')+'.py'
$File=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    $Content=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'probe-isolated-router-tls.py')).Replace("`r`n","`n")
    [IO.File]::WriteAllText($File,$Content,(New-Object System.Text.UTF8Encoding($false)))
    & scp -O -- $File "${Vps}:/tmp/$Name"
    if ($LASTEXITCODE -ne 0) { throw 'Probe upload failed. VPS was not changed.' }
    $Mode = if ($WithoutWanBinding) { '--wan --unbound' } elseif ($Wan) { '--wan' } else { '' }
    if ($FullServer) { $Mode += ' --full-server' }
    $Remote='python3 -B /tmp/__NAME__ --router-id __ID__ __MODE__; code=$?; rm -f /tmp/__NAME__; exit "$code"'
    & ssh -T -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__ID__',$RouterId).Replace('__MODE__',$Mode)
    if ($LASTEXITCODE -ne 0) { throw 'Isolated probe did not finish; production services were not switched.' }
}
finally { if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force } }
