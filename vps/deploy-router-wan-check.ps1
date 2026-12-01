param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Router='root@192.168.2.1',
    [ValidateSet('Install','Status','Rollback')][string]$Action='Install',
    [string]$SigningKey=(Join-Path $env:USERPROFILE '.codex\owrt-release-signing\hub-ed25519.pem'),
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
if (-not $Router.Contains('@')) { $Router='root@'+$Router }
$Name='owrt-wan-check-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    & python (Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts\prepare-router-wan-check.py') --key $SigningKey --output $Stage
    if ($LASTEXITCODE -ne 0) { throw 'Local patch preparation failed. Router was not changed.' }
    if ($PrepareOnly) { Write-Host "Prepared only: $Stage";return }
    & scp -O -r -- $Stage "${Router}:/tmp/"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed. Router was not changed.' }
    $Hash=(Get-FileHash -LiteralPath (Join-Path $Stage 'router-wan-check-patch.sh') -Algorithm SHA256).Hash.ToLowerInvariant()
    $Remote='digest=$(sha256sum /tmp/__NAME__/router-wan-check-patch.sh); if [ "${digest%% *}" = "__HASH__" ]; then openssl pkeyutl -verify -pubin -inkey /etc/owrt-remote/panel-update-public-key.pem -rawin -in /tmp/__NAME__/manifest -sigfile /tmp/__NAME__/manifest.sig >/dev/null 2>&1 && sh /tmp/__NAME__/router-wan-check-patch.sh __ACTION__ /tmp/__NAME__; code=$?; else code=1; fi; rm -rf /tmp/__NAME__; exit "$code"'
    & ssh -T -o ConnectTimeout=10 $Router $Remote.Replace('__NAME__',$Name).Replace('__HASH__',$Hash).Replace('__ACTION__',$Action.ToLowerInvariant())
    if ($LASTEXITCODE -ne 0) { throw "$Action did not finish. Use Status; keep the router backup." }
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ([IO.Path]::GetFullPath($Stage) -ne $Expected) { throw 'Unsafe staging cleanup path.' }
        Remove-Item -LiteralPath $Stage -Recurse -Force
    }
}
