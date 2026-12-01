param(
    [ValidatePattern('^(root@)?[A-Za-z0-9][A-Za-z0-9.-]*$')][string]$Vps='root@13.143.167.219',
    [ValidateSet('Install','Status','Rollback')][string]$Action='Install',
    [string]$SigningKey=(Join-Path $env:USERPROFILE '.codex\owrt-release-signing\hub-ed25519.pem'),
    [switch]$PrepareOnly
)
$ErrorActionPreference='Stop'
& (Join-Path $PSScriptRoot 'deploy-fleet-selection-fix.ps1') -Vps $Vps -Action $Action -Sequence 1250016 -SigningKey $SigningKey -PrepareOnly:$PrepareOnly
