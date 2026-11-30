param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps = 'root@13.143.167.219',
    [ValidateRange(1,65535)][int]$Port = 22,
    [ValidateSet('Install','Status','Rollback')][string]$Action = 'Status',
    [string]$SigningKey = (Join-Path $env:USERPROFILE '.codex\owrt-release-signing\hub-ed25519.pem'),
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Repo=Split-Path -Parent $PSScriptRoot
$Name='owrt-fleet-control-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    & python -W ignore::SyntaxWarning (Join-Path $Repo 'scripts\prepare-fleet-control.py') --key $SigningKey --output $Stage
    if ($LASTEXITCODE -ne 0) { throw 'Signed control bundle preparation failed. VPS was not changed.' }
    if ($PrepareOnly) { Write-Host "Prepared only: $Stage"; return }
    & scp -O -P $Port -r -- $Stage "${Vps}:/tmp/"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed. Existing Hub was not updated.' }
    $Remote='python3 -B /tmp/__NAME__/hub_fleet_local.py __ACTION__; code=$?; rm -rf /tmp/__NAME__; exit "$code"'
    & ssh -T -p $Port -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__ACTION__',$Action.ToLowerInvariant())
    if ($LASTEXITCODE -ne 0) { throw "$Action was not confirmed. Review the output and the existing panel update status." }
    if ($Action -eq 'Install') { Write-Host 'Control job started in systemd. Use -Action Status to check its result; no router is prepared before the Hub installation succeeds.' }
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Resolved=[IO.Path]::GetFullPath($Stage)
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ($Resolved -ne $Expected -or (Split-Path -Leaf $Resolved) -ne $Name) { throw 'Unsafe control staging cleanup path.' }
        Remove-Item -LiteralPath $Resolved -Recurse -Force
    }
}
