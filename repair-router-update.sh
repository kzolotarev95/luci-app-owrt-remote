#!/bin/sh
# Recover the update worker using the public key already trusted on this router.
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run as root.' >&2; exit 1; }
umask 077
repo=kzolotarev95/luci-app-owrt-remote
worker=/usr/lib/owrt-remote/panel-update.sh
key=/etc/owrt-remote/panel-update-public-key.pem
work=$(mktemp -d)
staged=
trap 'rm -rf "$work"; [ -z "$staged" ] || rm -f "$staged"' EXIT
download() {
    curl -fsSL --proto '=https' --proto-redir '=https' --max-time 60 "$1" -o "$2"
}
download "https://api.github.com/repos/$repo/commits/main" "$work/head"
revision=$(jsonfilter -i "$work/head" -e '@.sha')
[ "${#revision}" -eq 40 ]
case "$revision" in *[!0-9a-f]*) exit 1 ;; esac
raw="https://raw.githubusercontent.com/$repo/$revision"
download "$raw/router-update.manifest" "$work/manifest"
download "$raw/router-update.manifest.sig" "$work/manifest.sig"
openssl pkeyutl -verify -pubin -inkey "$key" -rawin -in "$work/manifest" -sigfile "$work/manifest.sig"
path=usr/lib/owrt-remote/panel-update.sh
expected=$(awk -v path="$path" '$2 == "0644" && $3 == path { print $1 }' "$work/manifest")
[ "${#expected}" -eq 64 ]
download "$raw/files/$path" "$work/worker"
actual=$(sha256sum "$work/worker")
[ "${actual%% *}" = "$expected" ]
sh -n "$work/worker"
backup=$(mktemp /etc/owrt-remote/panel-update.repair.XXXXXX)
cp "$worker" "$backup"
staged=$(mktemp "${worker}.repair.XXXXXX")
cp "$work/worker" "$staged"
chmod 0644 "$staged"
mv -f "$staged" "$worker"
printf 'Backup saved at %s\n' "$backup"
printf 'Rollback: cp %s %s && chmod 0644 %s\n' "$backup" "$worker" "$worker"
sh /usr/lib/owrt-remote/upgrade.sh
