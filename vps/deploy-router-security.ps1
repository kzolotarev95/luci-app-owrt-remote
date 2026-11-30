param(
    [string]$Router = 'root@192.168.2.1',
    [ValidateSet('Install','Rollback')][string]$Action = 'Install',
    [string]$ConfigFile,
    [string]$Vps,
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$')][string]$ServerName,
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$UploadName = 'owrt-router-security-' + [guid]::NewGuid().ToString('N')
$StageRoot = Join-Path ([System.IO.Path]::GetTempPath()) $UploadName
$Utf8 = [System.Text.UTF8Encoding]::new($false)
if ($Action -eq 'Install' -and -not $PrepareOnly -and -not $ConfigFile -and (-not $Vps -or -not $ServerName)) {
    throw 'Provide Vps and ServerName for automatic credential export, or a ConfigFile exported from the migrated Hub.'
}
$ExportTool = @'
import ast
import base64
import os
from pathlib import Path
import subprocess
import sys
source = Path('/opt/owrt-remote/owrt-remote-hub.py')
tree = ast.parse(source.read_bytes())
revision = next((ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign)
                 and any(isinstance(t,ast.Name) and t.id=='HUB_SECURITY_REVISION' for t in n.targets)), 0)
if revision < 1: raise SystemExit('Install the security Hub before exporting individual credentials')
env = dict(os.environ, OWRT_REMOTE_ALLOW_INSECURE_TRANSPORT='0',
           OWRT_REMOTE_REVERSE_TLS_SERVER_NAME=sys.argv[2], PYTHONWARNINGS='ignore::SyntaxWarning')
result = subprocess.run(['/opt/owrt-remote/owrt-remote-run.sh','print-openwrt-config',
                         '--id',sys.argv[1],'--hub-url','https://'+sys.argv[2]],
                        env=env,capture_output=True,check=True,timeout=40)
print(base64.b64encode(result.stdout).decode('ascii'))
'@
$RemoteScript = @'
#!/bin/sh
set -eu
umask 077
root=${OWRT_SECURITY_TEST_ROOT:-}
stage=__STAGE__
backup="$root/root/owrt-remote-backup-before-router-security-v125"
changed=0
locked=0
lock="$root/tmp/owrt-router-security-deploy.lock"
paths="$stage/paths"
service="$root/etc/init.d/owrt-remote"
snapshot() {
    folder=$1
    mkdir -p "$folder/files"
    while IFS= read -r path; do
        mkdir -p "$folder/files/$(dirname "$path")"
        if [ -f "$root/$path" ]; then cp -p "$root/$path" "$folder/files/$path"; else printf '%s\n' "$path" >>"$folder/absent"; fi
    done <"$paths"
    "$service" running >/dev/null 2>&1 && touch "$folder/running" || true
    "$service" enabled >/dev/null 2>&1 && touch "$folder/enabled" || true
    if [ -s "$root/usr/lib/owrt-remote/apply-config.sh" ] &&
       [ -s "$root/etc/owrt-remote/panel-update-public-key.pem" ] &&
       ! grep -Fq 'sh -e "$script"' "$root/www/cgi-bin/owrt-remote"; then touch "$folder/protected"; fi
    touch "$folder/complete"
}
restore() {
    folder=$1
    [ -f "$folder/complete" ] || return 1
    "$service" stop >/dev/null 2>&1 || true
    while IFS= read -r path; do
        if [ -f "$folder/absent" ] && grep -Fxq "$path" "$folder/absent"; then rm -f "$root/$path";
        else cp -p "$folder/files/$path" "$root/$path"; fi
    done <"$paths"
    if [ -f "$folder/enabled" ]; then "$service" enable; else "$service" disable; fi
    [ ! -f "$folder/running" ] || "$service" restart
}
cleanup() {
    rc=$?
    trap - EXIT INT TERM
    set +e
    if [ "$rc" != 0 ] && [ "$changed" = 1 ]; then
        echo 'Installation failed; restoring the files/configuration from immediately before this attempt.' >&2
        restore "$stage/previous" || { echo "Recovery files retained: $stage/previous" >&2; [ "$locked" = 0 ] || rmdir "$lock"; exit "$rc"; }
    fi
    [ "$locked" = 0 ] || rmdir "$lock"
    rm -rf "$stage"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$lock" || { echo 'Another security deployment is active' >&2; exit 1; }
locked=1
[ -s "$root/usr/sbin/owrt-remote" ] && [ -s "$service" ]
if [ '__ACTION__' = Rollback ]; then
    [ -f "$backup/protected" ] || { echo 'Refusing rollback to a legacy unprotected agent/CGI. Backup retained for recovery of data.' >&2; exit 1; }
    cp "$backup/paths" "$paths"
    snapshot "$stage/previous"
    changed=1
    restore "$backup"
    echo ROUTER_SECURITY_ROLLBACK_OK
    exit 0
fi
command -v openssl >/dev/null 2>&1 || {
    if command -v apk >/dev/null 2>&1; then apk update && apk add openssl-util;
    elif command -v opkg >/dev/null 2>&1; then opkg update && opkg install openssl-util;
    else echo 'openssl-util is required' >&2; exit 1; fi
}
openssl pkeyutl -verify -pubin -inkey "$stage/panel-update-public-key.pem" -rawin -in "$stage/manifest" -sigfile "$stage/manifest.sig" >/dev/null
tail -n +4 "$stage/manifest" | while read -r digest mode path; do
    case "$path" in ''|/*|*..*|*[!a-zA-Z0-9_./-]*) exit 1 ;; esac
    case "$mode" in 0644|0755) ;; *) exit 1 ;; esac
    [ "$(sha256sum "$stage/files/$path" | cut -d ' ' -f 1)" = "$digest" ] || { echo "Checksum mismatch: $path" >&2; exit 1; }
    case "$path" in *.sh|usr/sbin/owrt-remote|etc/init.d/owrt-remote|www/cgi-bin/owrt-remote) sh -n "$stage/files/$path" ;; esac
done
sh "$stage/files/usr/lib/owrt-remote/apply-config.sh" --check "$stage/config"
tail -n +4 "$stage/manifest" | awk '{print $3}' >"$paths"
printf '%s\n' etc/owrt-remote/panel-update-public-key.pem etc/config/owrtremote etc/xray/owrt-remote-client.json etc/owrt-remote/control/stopped >>"$paths"
snapshot "$stage/previous"
cp "$paths" "$stage/previous/paths"
if [ ! -f "$backup/complete" ]; then
    [ ! -e "$backup" ] || { echo 'Incomplete backup exists; no files changed' >&2; exit 1; }
    mkdir -p "$(dirname "$backup")"
    cp -pR "$stage/previous" "$backup"
elif [ -f "$stage/previous/protected" ]; then
    # Retain the latest protected working state on subsequent attempts.
    next="$backup.next"
    [ ! -e "$next" ] || { echo 'Backup staging exists; no files changed' >&2; exit 1; }
    cp -pR "$stage/previous" "$next"
    retained="$backup.retained-$(date +%s)-$$"
    [ ! -e "$retained" ] || exit 1
    mv "$backup" "$retained"
    mv "$next" "$backup"
fi
changed=1
"$service" stop
tail -n +4 "$stage/manifest" | while read -r digest mode path; do
    mkdir -p "$root/$(dirname "$path")"
    cp "$stage/files/$path" "$root/$path"
    chmod "$mode" "$root/$path"
done
mkdir -p "$root/etc/owrt-remote"
cp "$stage/panel-update-public-key.pem" "$root/etc/owrt-remote/panel-update-public-key.pem"
chmod 0644 "$root/etc/owrt-remote/panel-update-public-key.pem"
"$root/usr/sbin/owrt-remote" prepare-xray
sh "$root/usr/lib/owrt-remote/apply-config.sh" "$stage/config"
"$service" running
echo ROUTER_SECURITY_INSTALL_OK
echo "Backup: $backup"
'@
$RemoteScript = $RemoteScript.Replace('__STAGE__', '/tmp/' + $UploadName).Replace('__ACTION__', $Action)
try {
    [System.IO.Directory]::CreateDirectory($StageRoot) | Out-Null
    if ($env:OS -eq 'Windows_NT') {
        $Identity = (& whoami).Trim()
        & icacls $StageRoot /inheritance:r /grant:r "$($Identity):(OI)(CI)F" 'SYSTEM:(OI)(CI)F' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not protect the local configuration staging directory.' }
    }
    [System.IO.File]::WriteAllText((Join-Path $StageRoot 'run.sh'), $RemoteScript.Replace("`r`n", "`n"), $Utf8)
    if ($Action -eq 'Install') {
        & python (Join-Path $RepoRoot 'scripts/router-update-manifest.py') --check
        if ($LASTEXITCODE -ne 0) { throw 'Local signed router inventory validation failed.' }
        foreach ($Line in (Get-Content (Join-Path $RepoRoot 'router-update.manifest') | Select-Object -Skip 3)) {
            $Name = ($Line -split ' ')[2]
            $Source = Join-Path $RepoRoot ('files/' + $Name)
            $Destination = Join-Path $StageRoot ('files/' + $Name)
            [System.IO.Directory]::CreateDirectory((Split-Path -Parent $Destination)) | Out-Null
            if ($Name.EndsWith('.sig')) { [System.IO.File]::WriteAllBytes($Destination, [System.IO.File]::ReadAllBytes($Source)) }
            else { [System.IO.File]::WriteAllText($Destination, [System.IO.File]::ReadAllText($Source).Replace("`r`n", "`n"), $Utf8) }
        }
        Copy-Item -LiteralPath (Join-Path $RepoRoot 'router-update.manifest') -Destination (Join-Path $StageRoot 'manifest')
        Copy-Item -LiteralPath (Join-Path $RepoRoot 'router-update.manifest.sig') -Destination (Join-Path $StageRoot 'manifest.sig')
        Copy-Item -LiteralPath (Join-Path $RepoRoot 'files/etc/owrt-remote/panel-update-public-key.pem') -Destination $StageRoot
        if ($ConfigFile) { [System.IO.File]::WriteAllText((Join-Path $StageRoot 'config'), [System.IO.File]::ReadAllText($ConfigFile).Replace("`r`n", "`n"), $Utf8) }
        elseif (-not $PrepareOnly) {
            $RouterId = (& ssh -T -o ConnectTimeout=15 $Router 'uci -q get owrtremote.main.router_id' | Out-String).Trim()
            if ($LASTEXITCODE -ne 0 -or $RouterId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') { throw 'Could not determine the installed router ID. Router files were not changed.' }
            $Encoded = @($ExportTool | ssh -T -o ConnectTimeout=15 $Vps "python3 - '$RouterId' '$ServerName'")
            if ($LASTEXITCODE -ne 0) { throw 'Individual configuration export failed. Router files were not changed.' }
            $ConfigBytes = [Convert]::FromBase64String(($Encoded -join '').Trim())
            if ($ConfigBytes.Length -lt 100) { throw 'Individual configuration is incomplete. Router files were not changed.' }
            [System.IO.File]::WriteAllBytes((Join-Path $StageRoot 'config'), $ConfigBytes)
            Write-Host "Individual settings prepared for router: $RouterId"
        }
    }
    if ($PrepareOnly) { Write-Host "Prepared only: $StageRoot"; return }
    & ssh -T -o ConnectTimeout=15 $Router "umask 077; mkdir -m 700 /tmp/$UploadName"
    if ($LASTEXITCODE -ne 0) { throw 'Could not create a private upload directory. Router files were not changed.' }
    $UploadFiles = @(Get-ChildItem -LiteralPath $StageRoot | ForEach-Object { $_.FullName })
    & scp -O -r -- @UploadFiles "${Router}:/tmp/$UploadName/"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed. Router application files were not changed.' }
    & ssh -T -o ConnectTimeout=15 $Router "chmod 700 /tmp/$UploadName && sh /tmp/$UploadName/run.sh"
    if ($LASTEXITCODE -ne 0) { throw 'Router operation was not confirmed. See the diagnostic above.' }
}
finally {
    if (-not $PrepareOnly -and (Test-Path -LiteralPath $StageRoot)) {
        $Resolved = [System.IO.Path]::GetFullPath($StageRoot)
        $Expected = [System.IO.Path]::GetFullPath((Join-Path ([System.IO.Path]::GetTempPath()) $UploadName))
        if ($Resolved -ne $Expected) { throw 'Unsafe staging cleanup path' }
        Remove-Item -LiteralPath $Resolved -Recurse -Force
    }
}
