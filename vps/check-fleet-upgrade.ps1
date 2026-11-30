param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps = 'root@13.143.167.219',
    [ValidateRange(1,65535)][int]$Port = 22,
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
if (-not $Vps.Contains('@')) { $Vps = 'root@' + $Vps }
$Name = 'owrt-fleet-preflight-' + [guid]::NewGuid().ToString('N')
$Stage = Join-Path ([IO.Path]::GetTempPath()) $Name
$Utf8 = New-Object System.Text.UTF8Encoding($false)
try {
    [IO.Directory]::CreateDirectory($Stage) | Out-Null
    foreach ($File in @('fleet-preflight.py','hub_legacy_bridge.py','hub_fleet_driver.py')) {
        $Content = [IO.File]::ReadAllText((Join-Path $PSScriptRoot $File)).Replace("`r`n","`n")
        [IO.File]::WriteAllText((Join-Path $Stage $File),$Content,$Utf8)
    }
    if ($PrepareOnly) { Write-Host "Read-only preflight prepared: $Stage"; return }
    & scp -O -P $Port -r -- $Stage "${Vps}:/tmp/"
    if ($LASTEXITCODE -ne 0) { throw 'Read-only check upload failed. Hub was not changed.' }
    $Remote = 'python3 -B /tmp/__NAME__/fleet-preflight.py; code=$?; rm -f /tmp/__NAME__/fleet-preflight.py /tmp/__NAME__/hub_legacy_bridge.py /tmp/__NAME__/hub_fleet_driver.py; rmdir /tmp/__NAME__; exit "$code"'
    & ssh -T -p $Port -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name)
    if ($LASTEXITCODE -ne 0) { throw 'Read-only fleet preflight did not pass. Hub and routers were not updated.' }
    Write-Host 'Read-only check completed. No installation or restart was performed.'
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Resolved=[IO.Path]::GetFullPath($Stage)
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ($Resolved -ne $Expected -or (Split-Path -Leaf $Resolved) -ne $Name) { throw 'Unsafe staging cleanup path.' }
        Remove-Item -LiteralPath $Resolved -Recurse -Force
    }
}
