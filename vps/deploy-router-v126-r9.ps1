param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Router='root@192.168.2.1',
    [ValidateSet('Install','Status','Rollback')][string]$Action='Install',
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
$RepoRoot=Split-Path -Parent $PSScriptRoot
if (-not $Router.Contains('@')) { $Router='root@'+$Router }
$Bundle=Join-Path $RepoRoot '.local-hub\router-panel-v126-r9\router'
if (-not (Test-Path -LiteralPath (Join-Path $Bundle 'local.manifest.sig'))) { throw 'Reviewed signed v126-r9 router bundle is missing.' }
$Name='owrt-v126-router-'+[guid]::NewGuid().ToString('N')
$Stage=Join-Path ([IO.Path]::GetTempPath()) $Name
try {
    Copy-Item -LiteralPath $Bundle -Destination $Stage -Recurse
    if ($PrepareOnly) { Write-Host ('Prepared only: '+$Stage); return }
    & scp -O -r -- $Stage "${Router}:/tmp/"
    if ($LASTEXITCODE) { throw 'Upload failed; router files were not changed.' }
    $ManifestHash=(Get-FileHash -LiteralPath (Join-Path $Stage 'local.manifest') -Algorithm SHA256).Hash.ToLowerInvariant()
    $ScriptHash=(Get-FileHash -LiteralPath (Join-Path $Stage 'install.sh') -Algorithm SHA256).Hash.ToLowerInvariant()
    $Remote='cd /tmp/'+$Name+' && test -r /etc/openwrt_release && test "$(sha256sum local.manifest | cut -d " " -f1)" = "'+$ManifestHash+'" && openssl pkeyutl -verify -pubin -inkey /etc/owrt-remote/panel-update-public-key.pem -rawin -in local.manifest -sigfile local.manifest.sig >/dev/null && test "$(sha256sum install.sh | cut -d " " -f1)" = "'+$ScriptHash+'" && sh install.sh '+$Action.ToLowerInvariant()+' /tmp/'+$Name
    # Windows PowerShell 5.1 removes nested quotes from native arguments.
    # Transport the shell source as data; decode successfully before running it.
    $Encoded=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Remote))
    $Launch='/tmp/'+$Name+'/launch.sh'
    $SshCommand='printf %s '+$Encoded+' | base64 -d > '+$Launch+' && sh '+$Launch
    & ssh -T -o ConnectTimeout=10 $Router $SshCommand
    if ($LASTEXITCODE) { throw 'V126 router action was not confirmed. Read V126_ROUTER_FAILED above.' }
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $Stage)) {
        $Expected=[IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) $Name))
        if ([IO.Path]::GetFullPath($Stage) -ne $Expected) { throw 'Unexpected staging path.' }
        Remove-Item -LiteralPath $Stage -Recurse -Force
    }
}
