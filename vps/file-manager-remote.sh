#!/bin/sh
# Ephemeral OpenWrt/BusyBox helper, delivered over the existing SSH connection.
set -eu
export PATH="/usr/bin:/usr/sbin:/bin:/sbin:${PATH:-}"
export LC_ALL=C
umask 077
fm_fail() { printf 'OWRTFM1\nERROR\t%s\n' "$1"; exit 0; }
fm_b64() { printf '%s' "$1" | base64 | tr -d '\n'; }
fm_stat() { stat -c '%d:%i:%s:%Y:%Z:%a:%f' -- "$1" 2>/dev/null; }
fm_sha() { sha256sum -- "$1" | cut -d ' ' -f1; }
fm_kind() {
    if [ -L "$1" ]; then printf link
    elif [ -d "$1" ]; then printf directory
    elif [ -f "$1" ]; then printf file
    else printf other; fi
}
fm_header() { printf 'OWRTFM1\nOK\nPATH\t'; fm_b64 "$path"; printf '\n'; }
fm_expected() {
    if [ "$expected" = missing ]; then
        [ ! -e "$path" ] && [ ! -L "$path" ] || fm_fail exists
    elif [ "${expected#sha256:}" != "$expected" ]; then
        [ -f "$path" ] && [ ! -L "$path" ] || fm_fail changed
        [ "$(fm_sha "$path")" = "${expected#sha256:}" ] || fm_fail changed
    else
        [ -e "$path" ] || [ -L "$path" ] || fm_fail missing
        [ "stat:$(fm_stat "$path")" = "$expected" ] || fm_fail changed
    fi
}
fm_missing() {
    for fm_tool in stat base64 sha256sum head readlink mktemp; do
        if ! command -v "$fm_tool" >/dev/null 2>&1; then
            printf '%s\n' "$fm_tool"
        elif [ "$fm_tool" = stat ] && ! stat -c '%s %a' / >/dev/null 2>&1; then
            printf '%s\n' "$fm_tool"
        elif [ "$fm_tool" = base64 ] && ! printf dGVzdA== | base64 -d >/dev/null 2>&1; then
            printf '%s\n' "$fm_tool"
        fi
    done
}
fm_need=$(fm_missing)
if [ -n "$fm_need" ] && [ "${prepare:-0}" = 1 ]; then
    command -v timeout >/dev/null 2>&1 || fm_fail dependency_timeout
    set --
    for fm_tool in $fm_need; do
        case "$fm_tool" in
            stat|base64|sha256sum|head|readlink|mktemp) set -- "$@" "coreutils-$fm_tool" ;;
            *) fm_fail unsupported ;;
        esac
    done
    if command -v apk >/dev/null 2>&1; then
        timeout 40 apk update >/dev/null 2>&1 || fm_fail dependency_index
        timeout 65 apk add "$@" >/dev/null 2>&1 || fm_fail dependency_install
    elif command -v opkg >/dev/null 2>&1; then
        timeout 40 opkg update >/dev/null 2>&1 || fm_fail dependency_index
        timeout 65 opkg install "$@" >/dev/null 2>&1 || fm_fail dependency_install
    else fm_fail dependency_manager; fi
    hash -r
    fm_need=$(fm_missing)
fi
if [ -n "$fm_need" ]; then
    fm_fail "missing:$(printf '%s' "$fm_need" | tr '\n' ',')"
fi
stat -c '%s %a' / >/dev/null 2>&1 || fm_fail dependency_stat
printf test | base64 >/dev/null 2>&1 || fm_fail dependency_base64
case "$path" in /*) ;; *) fm_fail path;; esac
case "$path" in /) parent=/; name='' ;; *) parent=${path%/*}; parent=${parent:-/}; name=${path##*/};; esac
parent=$(CDPATH= cd -P -- "$parent" 2>/dev/null && pwd -P) || fm_fail missing
path=${parent%/}/$name
case "$op" in
    list)
        [ -d "$path" ] || fm_fail not_directory
        path=$(CDPATH= cd -P -- "$path" 2>/dev/null && pwd -P) || fm_fail permission
        fm_header
        count=0
        for file in "$path"/.[!.]* "$path"/..?* "$path"/*; do
            [ -e "$file" ] || [ -L "$file" ] || continue
            if [ "$count" -ge 3000 ]; then printf 'TRUNCATED\t1\n'; break; fi
            count=$((count+1))
            values=$(stat -c '%s %Y %a' -- "$file" 2>/dev/null) || continue
            printf 'ENTRY\t%s\t%s\t%s\t' "$(fm_kind "$file")" "$values" "$(fm_stat "$file")"
            fm_b64 "${file##*/}"; printf '\n'
        done
        space=$(df -Pk "$path" 2>/dev/null | tail -n 1 | awk '{print $2 " " $3 " " $4}')
        printf 'SPACE\t%s\n' "$space"
        ;;
    info)
        [ -e "$path" ] || [ -L "$path" ] || fm_fail missing
        fm_header
        printf 'INFO\t%s\t%s\t%s\n' "$(fm_kind "$path")" "$(stat -c '%s %Y %a' -- "$path")" "$(fm_stat "$path")"
        if [ -L "$path" ]; then
            resolved=$(readlink -f -- "$path" 2>/dev/null) || fm_fail missing
            printf 'TARGET\t%s\t' "$(fm_kind "$resolved")"; fm_b64 "$resolved"; printf '\n'
        fi
        ;;
    read|download)
        path=$(readlink -f -- "$path" 2>/dev/null) || fm_fail missing
        [ -f "$path" ] || fm_fail not_file
        size=$(stat -c '%s' -- "$path")
        [ "$size" -le "$limit" ] || fm_fail too_large
        hash=$(fm_sha "$path") || fm_fail permission
        fm_header
        printf 'DATA\t%s\t%s\n' "$size" "$hash"
        head -c "$limit" -- "$path" || exit 1
        ;;
    mkdir)
        fm_expected
        case "$path" in /proc/*|/sys/*|/dev/*) fm_fail protected;; esac
        mkdir -- "$path" 2>/dev/null || fm_fail permission
        fm_header
        ;;
    write|upload)
        case "$path" in /|/proc/*|/sys/*|/dev/*) fm_fail protected;; esac
        fm_expected
        [ ! -L "$path" ] || fm_fail symlink
        if [ -e "$path" ]; then [ -f "$path" ] || fm_fail not_file; fi
        available=$(df -Pk "$parent" | tail -n 1 | awk '{print $4}')
        case "$available" in ''|*[!0-9]*) fm_fail space;; esac
        [ "$available" -ge $(((payload_size+1023)/1024+64)) ] || fm_fail space
        mode=600; owner=''
        if [ -f "$path" ]; then mode=$(stat -c '%a' -- "$path"); owner=$(stat -c '%u:%g' -- "$path"); fi
        temporary=$(mktemp "$parent/.owrt-hub-file.XXXXXX") || fm_fail permission
        fm_cleanup() { [ -z "$temporary" ] || rm -f -- "$temporary"; }
        trap fm_cleanup EXIT
        trap 'exit 1' HUP INT TERM
        base64 -d >"$temporary" <<'OWRT_FM_PAYLOAD'
__FILE_PAYLOAD__
OWRT_FM_PAYLOAD
        [ "$(stat -c '%s' -- "$temporary")" = "$payload_size" ] || fm_fail payload
        [ "$(fm_sha "$temporary")" = "$payload_sha" ] || fm_fail payload
        [ -z "$owner" ] || chown "$owner" "$temporary" || fm_fail permission
        chmod "$mode" "$temporary" || fm_fail permission
        fm_expected
        if [ "$expected" = missing ]; then
            # Atomic no-clobber creation: an external writer cannot be replaced.
            ln -- "$temporary" "$path" 2>/dev/null || fm_fail exists
            rm -f -- "$temporary"
        else
            mv -f -- "$temporary" "$path" || fm_fail permission
        fi
        temporary=''
        fm_header
        printf 'SAVED\t%s\t%s\n' "$payload_size" "$payload_sha"
        ;;
    delete)
        case "$path" in /|/etc|/usr|/bin|/sbin|/lib|/lib64|/root|/tmp|/var|/run|/overlay|/rom|/proc|/sys|/dev|/proc/*|/sys/*|/dev/*) fm_fail protected;; esac
        fm_expected
        if [ -d "$path" ] && [ ! -L "$path" ]; then
            [ "$recursive" = 1 ] || fm_fail recursive
            rm -rf -- "$path" || fm_fail permission
        else rm -f -- "$path" || fm_fail permission; fi
        fm_header
        ;;
    *) fm_fail operation;;
esac
