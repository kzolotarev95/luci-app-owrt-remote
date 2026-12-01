#!/bin/sh
# Signed local agent/UI update; UCI, UUIDs, web key and Xray binary stay intact.
set -eu
umask 077
ROOT=${OWRT_V126_TEST_ROOT:-}
action=$1;stage=$2
lock="$ROOT/tmp/owrt-remote-panel-update/lock"
die() { printf 'V126_ROUTER_FAILED: %s\n' "$1" >&2; exit 1; }
digest() { sha256sum "$1" | awk '{print $1}'; }
safe() {
    local path parent
    path=$1
    while [ -n "$path" ] && [ "$path" != / ];do
        [ ! -L "$path" ] || die 'symlink in managed path'
        parent=${path%/*};[ "$parent" != "$path" ] || break;path=$parent
    done
}
safe "$stage";safe "$lock"
key="$ROOT/etc/owrt-remote/panel-update-public-key.pem"
safe "$key"
openssl pkeyutl -verify -pubin -inkey "$key" -rawin -in "$stage/local.manifest" -sigfile "$stage/local.manifest.sig" >/dev/null 2>&1 || die 'local installer signature failed'
actual=$(digest "$stage/install.sh")
grep -Fqx "$actual  install.sh" "$stage/local.manifest" || die 'local installer checksum differs'
actual=$(digest "$stage/router-update.manifest")
grep -Fqx "$actual  router-update.manifest" "$stage/local.manifest" || die 'router inventory checksum differs'
openssl pkeyutl -verify -pubin -inkey "$key" -rawin -in "$stage/router-update.manifest" -sigfile "$stage/router-update.manifest.sig" >/dev/null 2>&1 || die 'router inventory signature failed'
[ "$(sed -n '2p' "$stage/router-update.manifest")" = 'version 126' ] || die 'expected version 126'
candidate_release=$(sed -n '3s/^release //p' "$stage/router-update.manifest")
case "$candidate_release" in ''|0|*[!0-9]*) die 'invalid signed revision';; esac
backup="$ROOT/etc/owrt-remote/local-v126-r${candidate_release}-backup"
safe "$backup"
printf '%s\n' 'V126_ROUTER_STAGE=signature_verified'
tail -n +4 "$stage/router-update.manifest" >"$stage/inventory"
paths=$(awk '{print $3}' "$stage/inventory")
for path in $paths;do
    case "$path" in ''|/*|*..*|*[!A-Za-z0-9_./-]*) die 'unsafe inventory path';;esac
    safe "$ROOT/$path";safe "$stage/files/$path"
    actual=$(digest "$stage/files/$path")
    grep -Eq "^$actual (0644|0755) $path$" "$stage/inventory" || die 'payload checksum differs'
    case "$path" in *.sh|usr/sbin/*|etc/init.d/*|etc/hotplug.d/*|www/cgi-bin/*) sh -n "$stage/files/$path" || die 'shell syntax failed';;esac
done
mkdir -p "${lock%/*}"
mkdir "$lock" 2>/dev/null || die 'router updater is busy'
printf '%s\n' "$$" >"$lock/pid"
changed=0
service="$ROOT/etc/init.d/owrt-remote"
was_running=0
"$service" running >/dev/null 2>&1 && was_running=1 || true
cleanup() {
    code=$?
    trap - EXIT INT TERM HUP
    if [ "$code" != 0 ] && [ "$changed" = 1 ];then
        restore || { echo "Recovery incomplete; backup=$backup" >&2; }
    fi
    rm -f "$lock/pid";rmdir "$lock" 2>/dev/null || true
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
restore() {
    [ -s "$backup/snapshot.sha256" ] || return 1
    (cd "$backup/files";sha256sum -c ../snapshot.sha256 >/dev/null) || return 1
    for path in $paths;do
        if [ -f "$backup/files/$path.missing" ];then rm -f "$ROOT/$path"
        else cp -p "$backup/files/$path" "$ROOT/$path.v126-restore" && mv -f "$ROOT/$path.v126-restore" "$ROOT/$path" || return 1;fi
    done
    sync
    [ "$was_running" = 0 ] || "$service" restart
    rm -f "$backup/pending"
}
matches() {
    for path in $paths;do
        [ -f "$ROOT/$path" ] || return 1
        [ "$(digest "$ROOT/$path")" = "$(awk -v p="$path" '$3==p {print $1}' "$stage/inventory")" ] || return 1
    done
}
previous_matches() {
    [ -s "$backup/snapshot.sha256" ] || return 1
    for path in $paths;do
        if [ -f "$backup/files/$path.missing" ];then [ ! -e "$ROOT/$path" ] || return 1
        else
            [ -f "$ROOT/$path" ] || return 1
            [ "$(digest "$ROOT/$path")" = "$(awk -v p="$path" '$2==p {print $1}' "$backup/snapshot.sha256")" ] || return 1
        fi
    done
}
if [ -f "$backup/pending" ];then
    for path in $paths;do
        [ -f "$ROOT/$path" ] || continue
        now=$(digest "$ROOT/$path")
        old=$(awk -v p="$path" '$2==p {print $1}' "$backup/snapshot.sha256")
        new=$(awk -v p="$path" '$3==p {print $1}' "$stage/inventory")
        [ "$now" = "$old" ] || [ "$now" = "$new" ] || die 'later code edits during incomplete installation'
    done
    restore || die 'incomplete installation recovery failed'
fi
case "$action" in
    status)
        if matches;then echo V126_ROUTER_STATUS=installed;else echo V126_ROUTER_STATUS=not_installed;fi
        ;;
    rollback)
        [ -f "$backup/complete" ] || die 'complete local backup missing'
        matches || die 'later code edits detected; rollback refused'
        restore || die 'backup restoration failed'
        rm -f "$backup/complete"
        echo V126_ROUTER_ROLLED_BACK
        ;;
    install)
        if matches;then echo V126_ROUTER_ALREADY_INSTALLED;exit 0;fi
        if [ -d "$backup" ];then previous_matches || die 'existing backup differs from current code';fi
        if [ -s "$ROOT/usr/share/owrt-remote/panel-version" ];then
            read -r version revision <"$ROOT/usr/share/owrt-remote/panel-version"
            case "$version:$revision" in *[!0-9:]*|:*|*:) die 'invalid installed version';;esac
            [ "$version" -lt 126 ] || { [ "$version" = 126 ] && [ "$revision" -le "$candidate_release" ]; } || die 'newer router version installed'
        fi
        if [ -z "$ROOT" ];then
            [ "$(uci -q get owrtremote.main.transport_security || echo tls)" = tls ] || die 'apply the TLS config from Hub first'
            [ -z "$(uci -q changes owrtremote)" ] || die 'unsaved router settings'
        fi
        for marker in "$ROOT/etc/owrt-remote/bootstrap/ready.json" "$ROOT/etc/owrt-remote/bootstrap/clearing.json";do
            [ ! -e "$marker" ] || die 'old preparation is incomplete; current settings preserved'
        done
        journal="$ROOT/etc/owrt-remote/migration/state.json"
        if [ -e "$journal" ];then
            [ "$(jsonfilter -i "$journal" -e '@.phase')" = retired ] || die 'old transaction is incomplete; recovery files preserved'
        fi
        required=$(du -sk "$stage/files" | awk '{print $1}')
        available=$(df -Pk "$ROOT/etc" | awk 'END{print $4}')
        [ "$available" -ge $((required*2+1024)) ] || die 'insufficient flash for code and backup'
        printf '%s\n' 'V126_ROUTER_STAGE=backup'
        if [ ! -d "$backup" ];then
            mkdir -p "$backup/files";chmod 700 "$backup" "$backup/files"
            : >"$backup/snapshot.sha256"
            for path in $paths;do
                mkdir -p "$backup/files/${path%/*}" "${ROOT}/${path%/*}"
                if [ -f "$ROOT/$path" ];then
                    cp -p "$ROOT/$path" "$backup/files/$path"
                    printf '%s  %s\n' "$(digest "$ROOT/$path")" "$path" >>"$backup/snapshot.sha256"
                else : >"$backup/files/$path.missing";fi
            done
        fi
        printf '%s\n' "$was_running" >"$backup/running"
        cp "$stage/router-update.manifest" "$backup/installed.manifest"
        : >"$backup/pending";sync
        changed=1
        for path in $paths;do
            mode=$(awk -v p="$path" '$3==p {print $2}' "$stage/inventory")
            cp "$stage/files/$path" "$ROOT/$path.v126-new"
            chmod "$mode" "$ROOT/$path.v126-new"
            mv -f "$ROOT/$path.v126-new" "$ROOT/$path"
        done
        sync
        [ "$was_running" = 0 ] || "$service" restart
        if [ -z "$ROOT" ];then
            rm -f /tmp/luci-indexcache /tmp/luci-indexcache.*
            [ ! -x /etc/init.d/rpcd ] || /etc/init.d/rpcd reload
        fi
        matches || die 'installed files differ'
        : >"$backup/complete";rm -f "$backup/pending";sync
        changed=0
        printf 'V126_ROUTER_INSTALLED; profile_and_keys_preserved\nV126_ROUTER_BACKUP=%s\n' "$backup"
        ;;
    *) die 'unknown action';;
esac
