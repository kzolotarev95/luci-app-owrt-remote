param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidateSet('Install','Status','Rollback')][string]$Action='Install',
    [ValidateRange(1250006,2147483647)][int]$Sequence=1250006,
    [string]$SigningKey=(Join-Path $env:USERPROFILE '.codex\owrt-release-signing\hub-ed25519.pem'),
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-fleet-selection-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    & python -W ignore::SyntaxWarning (Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts\prepare-fleet-selection-fix.py') --key $SigningKey --output $Stage --sequence $Sequence
    if ($LASTEXITCODE -ne 0) { throw 'Signed selection fix preparation failed. VPS was not changed.' }
    if ($PrepareOnly) { Write-Host "Prepared only: $Stage";return }
    & scp -O -r -- $Stage "${Vps}:/tmp/"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed. VPS was not changed.' }
    $Hash=(Get-FileHash -LiteralPath (Join-Path $Stage 'fleet-selection-refresh.py') -Algorithm SHA256).Hash.ToLowerInvariant()
    $Remote='digest=$(sha256sum /tmp/__NAME__/fleet-selection-refresh.py); if [ "${digest%% *}" = "__HASH__" ]; then openssl pkeyutl -verify -pubin -inkey /opt/owrt-remote/update-public-key.pem -rawin -in /tmp/__NAME__/manifest.json -sigfile /tmp/__NAME__/manifest.sig >/dev/null && python3 -B /tmp/__NAME__/fleet-selection-refresh.py __ACTION__ /tmp/__NAME__; code=$?; else code=1; fi; rm -rf /tmp/__NAME__; exit "$code"'
    & ssh -T -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__ACTION__',$Action.ToLowerInvariant()).Replace('__HASH__',$Hash)
    if ($LASTEXITCODE -ne 0) { throw "$Action was not confirmed. Review the output; use Status or Rollback for an incomplete refresh." }
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ([IO.Path]::GetFullPath($Stage) -ne $Expected) { throw 'Unsafe staging cleanup path.' }
        Remove-Item -LiteralPath $Stage -Recurse -Force
    }
}
