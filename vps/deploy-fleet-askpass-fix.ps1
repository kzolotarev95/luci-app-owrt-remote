param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidateSet('Install','Rollback')][string]$Action='Install',
    [string]$SigningKey=(Join-Path $env:USERPROFILE '.codex\owrt-release-signing\hub-ed25519.pem'),
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
if (-not $Vps.Contains('@')) { $Vps='root@'+$Vps }
$Name='owrt-fleet-askpass-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    & python (Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts\prepare-fleet-askpass-fix.py') --key $SigningKey --output $Stage
    if ($LASTEXITCODE -ne 0) { throw 'Signed repair preparation failed.' }
    if ($PrepareOnly) { Write-Host "Prepared only: $Stage";return }
    & scp -O -r -- $Stage "${Vps}:/tmp/"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed. VPS was not changed.' }
    $Hash=(Get-FileHash -LiteralPath (Join-Path $Stage 'fleet-askpass-repair.py') -Algorithm SHA256).Hash.ToLowerInvariant()
    $Remote='digest=$(sha256sum /tmp/__NAME__/fleet-askpass-repair.py); if [ "${digest%% *}" = "__HASH__" ]; then openssl pkeyutl -verify -pubin -inkey /opt/owrt-remote/update-public-key.pem -rawin -in /tmp/__NAME__/manifest.json -sigfile /tmp/__NAME__/manifest.sig >/dev/null && python3 -B /tmp/__NAME__/fleet-askpass-repair.py __ACTION__ /tmp/__NAME__; code=$?; else code=1; fi; rm -rf /tmp/__NAME__; exit "$code"'
    & ssh -T -o ConnectTimeout=10 $Vps $Remote.Replace('__NAME__',$Name).Replace('__ACTION__',$Action.ToLowerInvariant()).Replace('__HASH__',$Hash)
    if ($LASTEXITCODE -ne 0) { throw 'Repair was not confirmed; see output above.' }
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ([IO.Path]::GetFullPath($Stage) -ne $Expected) { throw 'Unsafe staging path' }
        Remove-Item -LiteralPath $Stage -Recurse -Force
    }
}
