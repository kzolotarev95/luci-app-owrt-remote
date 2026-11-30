param(
    [ValidateNotNullOrEmpty()][string]$Vps = 'root@13.143.167.219',
    [ValidateSet('Install','Rollback')][string]$Action = 'Install',
    [switch]$PrepareOnly,
    [switch]$SecurityMigration
)
$ErrorActionPreference = 'Stop'
if ($Action -eq 'Install' -and -not $PrepareOnly -and -not $SecurityMigration) {
    throw 'Review docs/SECURITY_AUDIT.md and coordinate individual router credentials/TLS first. The first installation requires -SecurityMigration.'
}
& (Join-Path $PSScriptRoot 'deploy-native-mobile-api.ps1') -Vps $Vps -Action $Action `
    -BackupName 'owrt-remote-backup-before-security-v125' -PrepareOnly:$PrepareOnly -SecurityMigration:$SecurityMigration
