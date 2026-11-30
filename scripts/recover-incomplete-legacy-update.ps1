param([string]$Vps = 'root@132.243.19.232')
$ErrorActionPreference = 'Stop'
if ($Vps -notmatch '^[A-Za-z0-9_.-]+@[A-Za-z0-9_.:-]+$') { throw 'Use an SSH address such as root@132.243.19.232' }
$TaskId = [Guid]::NewGuid().ToString('N')
$RemoteScript = "/tmp/owrt-recover-incomplete-$TaskId.py"
$LocalScript = Join-Path $env:TEMP "owrt-recover-incomplete-$TaskId.py"
try {
    $Source = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'recover-incomplete-legacy-update.py'))
    [IO.File]::WriteAllText($LocalScript, $Source.Replace("`r`n", "`n"), (New-Object Text.UTF8Encoding($false)))
    & scp -O $LocalScript "${Vps}:$RemoteScript"
    if ($LASTEXITCODE -ne 0) { throw 'Recovery upload failed; VPS was not changed.' }
    & ssh $Vps "python3 -B '$RemoteScript'; rc=`$?; rm -f '$RemoteScript'; exit `$rc"
    if ($LASTEXITCODE -ne 0) { throw 'Recovery stopped. See RECOVERY_STOPPED above; do not force replacement.' }
} finally {
    Remove-Item -LiteralPath $LocalScript -Force -ErrorAction SilentlyContinue
}
