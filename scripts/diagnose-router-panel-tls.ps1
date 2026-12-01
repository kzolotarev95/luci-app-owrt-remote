param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Router='root@192.168.2.1',
    [ValidateRange(1,65535)][int]$Port=22
)
$ErrorActionPreference='Stop'
if (-not $Router.Contains('@')) { $Router='root@'+$Router }
$Source=Join-Path $PSScriptRoot 'diagnose-router-panel-tls.sh'
$Content=[IO.File]::ReadAllText($Source).Replace("`r`n","`n")
$PreviousEncoding=$OutputEncoding
try {
    $OutputEncoding=New-Object System.Text.UTF8Encoding($false)
    $Content | & ssh -T -p $Port -o ConnectTimeout=10 $Router "tr -d '\r' | sh"
    if ($LASTEXITCODE -ne 0) { throw 'Read-only router diagnostic did not finish; settings and services were not changed.' }
}
finally { $OutputEncoding=$PreviousEncoding }
