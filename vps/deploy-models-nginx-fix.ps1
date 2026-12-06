param(
    [ValidateNotNullOrEmpty()][string]$Vps = 'root@203.0.113.51',
    [ValidateSet('Install', 'Rollback')][string]$Action = 'Install',
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'deploy-logrotate-custom-fix.ps1') -Vps $Vps -Action $Action `
    -BackupName 'owrt-remote-backup-before-models-nginx-v125' -PrepareOnly:$PrepareOnly
