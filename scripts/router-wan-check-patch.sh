#!/bin/sh
# Local, signed code-only patch. Never restart services or restore router UCI.
set -eu
umask 077
ROOT=${OWRT_PATCH_ROOT:-}
action=$1;stage=$2
backup="$ROOT/etc/owrt-remote/local-wan-check-r12"
lock="$ROOT/tmp/owrt-remote-panel-update/lock"
paths='usr/lib/owrt-remote/wan.sh
usr/sbin/owrt-remote
www/cgi-bin/owrt-remote
usr/share/owrt-remote/panel-version'
die() { printf 'WAN_CHECK_PATCH_STOPPED: %s\n' "$1" >&2;exit 1; }
digest() { sha256sum "$1" | awk '{print $1}'; }
safe() {
    local parent rest
    rest=$1
    while [ -n "$rest" ] && [ "$rest" != / ];do
        [ ! -L "$rest" ] || die 'symlink in managed path'
        parent=${rest%/*}
        [ "$parent" != "$rest" ] || break
        rest=$parent
    done
}
safe "$stage";safe "$backup";safe "$lock"
[ -d "$stage" ] || die 'staging directory missing'
key="$ROOT/etc/owrt-remote/panel-update-public-key.pem"
safe "$key"
openssl pkeyutl -verify -pubin -inkey "$key" -rawin -in "$stage/manifest" -sigfile "$stage/manifest.sig" >/dev/null 2>&1 || die 'signature did not verify'
[ "$(head -n 1 "$stage/manifest")" = 'OWRT_WAN_CHECK_PATCH 1250012' ] || die 'unexpected patch version'
tail -n +2 "$stage/manifest" >"$stage/inventory"
[ "$(wc -l <"$stage/inventory")" = 5 ] || die 'unexpected inventory length'
for name in $paths router-wan-check-patch.sh;do
    safe "$stage/$name"
    actual=$(digest "$stage/$name")
    grep -Fqx "$actual  $name" "$stage/inventory" || die 'patch checksum mismatch'
    case "$name" in *panel-version) [ "$(cat "$stage/$name")" = '125 12' ] || die 'unexpected panel version';;
        *) sh -n "$stage/$name" || die 'invalid shell source';;esac
done
mkdir -p "${lock%/*}"
mkdir "$lock" 2>/dev/null || die 'panel updater is busy; retry after it finishes'
printf '%s\n' "$$" >"$lock/pid"
trap 'rm -f "$lock/pid";rmdir "$lock" 2>/dev/null || true' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
restore() {
    [ -f "$backup/snapshot.sha256" ] || die 'backup not found'
    (cd "$backup/files";sha256sum -c ../snapshot.sha256 >/dev/null) || die 'backup checksum mismatch'
    for name in $paths;do
        safe "$ROOT/$name";safe "$backup/files/$name"
        old=$(awk -v name="$name" '$2==name {print $1}' "$backup/snapshot.sha256")
        now=$(digest "$ROOT/$name")
        new=$(awk -v name="$name" '$2==name {print $1}' "$stage/inventory")
        [ "$now" = "$old" ] || [ "$now" = "$new" ] || die 'later code changes found; rollback refused'
    done
    for name in $paths;do
        cp -p "$backup/files/$name" "$ROOT/$name.wan-check-restore"
        mv -f "$ROOT/$name.wan-check-restore" "$ROOT/$name"
    done
    sync
    rm -f "$backup/pending"
}
case "$action" in
    status)
        if [ -f "$backup/pending" ];then printf 'WAN_CHECK_PATCH_STATUS=incomplete\n'
        elif [ -f "$backup/complete" ];then
            matches=1
            for name in $paths;do
                safe "$ROOT/$name"
                [ "$(digest "$ROOT/$name")  $name" = "$(grep -F "  $name" "$stage/inventory")" ] || matches=0
            done
            printf 'WAN_CHECK_PATCH_STATUS=installed; code_matches=%s\n' "$matches"
        else printf 'WAN_CHECK_PATCH_STATUS=not_installed\n';fi
        ;;
    rollback)
        restore
        rm -f "$backup/complete"
        printf 'WAN_CHECK_PATCH_ROLLBACK_OK; settings_and_services_unchanged\n'
        ;;
    install)
        if [ -f "$backup/pending" ];then restore;fi
        if [ -f "$backup/complete" ];then
            for name in $paths;do
                safe "$ROOT/$name"
                [ "$(digest "$ROOT/$name")  $name" = "$(grep -F "  $name" "$stage/inventory")" ] || die 'different patch already installed'
            done
            printf 'WAN_CHECK_PATCH_ALREADY_INSTALLED\n';exit 0
        fi
        [ ! -d "$backup" ] || die 'previous snapshot exists; keep it and review Status'
        # Require the existing signed v125 family and never lower its revision.
        read -r version revision <"$ROOT/usr/share/owrt-remote/panel-version"
        [ "$version" = 125 ] || die 'this patch targets v125 only'
        case "$revision" in ''|*[!0-9]*) die 'invalid installed revision';;esac
        [ "$revision" -le 12 ] || die 'newer router code installed'
        for name in $paths;do
            safe "$ROOT/$name";[ -f "$ROOT/$name" ] || die 'installed component missing'
            safe "$ROOT/$name.wan-check-new";safe "$ROOT/$name.wan-check-restore"
        done
        mkdir -p "$backup/files";chmod 700 "$backup" "$backup/files"
        for name in $paths;do
            mkdir -p "$backup/files/${name%/*}"
            cp -p "$ROOT/$name" "$backup/files/$name"
            printf '%s  %s\n' "$(digest "$ROOT/$name")" "$name" >>"$backup/snapshot.sha256"
        done
        cp "$stage/manifest" "$backup/patch.manifest"
        printf '1\n' >"$backup/pending";sync
        trap 'code=$?;if [ "$code" != 0 ];then restore;fi;rm -f "$lock/pid";rmdir "$lock" 2>/dev/null || true;exit "$code"' EXIT
        for name in $paths;do
            cp "$stage/$name" "$ROOT/$name.wan-check-new"
            case "$name" in usr/sbin/*|www/cgi-bin/*) chmod 755 "$ROOT/$name.wan-check-new";;*) chmod 644 "$ROOT/$name.wan-check-new";;esac
            mv -f "$ROOT/$name.wan-check-new" "$ROOT/$name"
        done
        sync;printf '1\n' >"$backup/complete";rm -f "$backup/pending";sync
        printf 'WAN_CHECK_PATCH_INSTALL_OK; settings_and_services_unchanged\nBackup: %s\n' "$backup"
        ;;
    *) die 'unknown action';;
esac
