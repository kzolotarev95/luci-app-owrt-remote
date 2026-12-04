#!/bin/sh
# Signed manual migration for routers still on the v125 16-path updater
# (v125 / v125-r2 / v125-r3). Their panel-update.sh does NOT verify the
# manifest signature and knows only 16 paths, so it cannot accept the 25-path
# signed manifest from main. This script performs the one-time transition:
#
#   1. verifies the SIGNED manifest with the release public key (trust anchor
#      embedded below, never fetched from the network);
#   2. verifies the SHA-256 of every file BEFORE replacing anything;
#   3. installs the release key and all 25 files;
#   4. leaves the previous files backed up and restores them on failure.
#
# After this script the router is a normal 25-path, signature-verifying
# installation and updates through the standard panel flow.
#
# Usage (on the router, as root):
#   OWRT_PANEL_ROOT=/ sh upgrade-agent.sh
# For a chroot/VM test:
#   OWRT_PANEL_ROOT=/tmp/root sh upgrade-agent.sh

set -eu
umask 077

ROOT="${OWRT_PANEL_ROOT:-/}"

# ---------------------------------------------------------------------------
# Trust anchor. This is the Ed25519 public key the release channel signs
# router-update.manifest with (base64 body:
# MrBj2CihCoPqFMEHoxmLDXUdvKkhwW2hB4lJN/hyhF0=). Verify this fingerprint out of
# band against the developer README before trusting the migration.
# ---------------------------------------------------------------------------
RELEASE_KEY='-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAMrBj2CihCoPqFMEHoxmLDXUdvKkhwW2hB4lJN/hyhF0=
-----END PUBLIC KEY-----'

# ---------------------------------------------------------------------------
# Pinned release commit. NEVER point this at a moving branch: the signature and
# the file hashes are only meaningful for one fixed tree.
# ---------------------------------------------------------------------------
PIN='43bf34af2901addce2a16023fa83287f55d160e5'
REPO='kzolotarev95/luci-app-owrt-remote'
RAW="https://raw.githubusercontent.com/$REPO/$PIN"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/owrt-v125-migrate.XXXXXX")"
BACKUP="$ROOT/etc/owrt-remote/v125-migration-backup"

log() { printf '[owrt-v125] %s\n' "$1" >&2; }
# die must NOT delete $WORK: the EXIT trap restores the snapshot (if armed) and
# only then removes the working directory.
die() { log "ERROR: $1"; exit 1; }

cleanup() {
    # Remove any half-written staging files so a partial install never survives.
    if [ -f "$WORK/rollback-armed" ]; then
        while IFS= read -r path; do
            [ -n "$path" ] || continue
            rm -f "$ROOT/$path.new"
        done <"$BACKUP/paths"
    fi
    # Restore the snapshot only if a rollback was armed and the snapshot completed.
    if [ -f "$WORK/rollback-armed" ] && [ -f "$BACKUP/complete" ]; then
        log 'Rolling back to previous files…'
        if ( cd "$BACKUP" && sha256sum -c SHA256SUMS >"$WORK/rollback-verify.log" 2>&1 ); then
            while IFS= read -r path; do
                [ -n "$path" ] || continue
                if [ -f "$BACKUP/$path.missing" ]; then
                    rm -f "$ROOT/$path"
                elif [ -f "$BACKUP/$path" ]; then
                    cp -p "$BACKUP/$path" "$ROOT/$path"
                fi
            done <"$BACKUP/paths"
            log 'Previous files restored.'
        else
            # A damaged snapshot must never be copied back into the live tree.
            log 'ERROR: backup checksum failed; rollback ABORTED to avoid restoring corrupt files.'
            if [ -s "$WORK/rollback-verify.log" ]; then
                cp "$WORK/rollback-verify.log" "$BACKUP/rollback-failed.log" 2>/dev/null || true
                log "Integrity report kept at $BACKUP/rollback-failed.log for manual recovery."
            fi
        fi
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

command -v openssl >/dev/null 2>&1 || die 'openssl-util is required to verify the update signature.'
command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || die 'curl or wget is required.'

fetch() { # url -> stdout
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$1" || return 1
    else
        wget -qO- "$1" || return 1
    fi
}

# Local installed version guard: this one-time migration applies ONLY to the
# early v125 16-path updater (panel-version `125 1`, `125 2`, `125 3`). Every
# other version — v125-r9 and >=126 (already on the signed flow), or anything
# unknown — is left unchanged and the script exits before any download.
if [ -s "$ROOT/usr/share/owrt-remote/panel-version" ]; then
    read -r iv ir <"$ROOT/usr/share/owrt-remote/panel-version"
else
    iv=0; ir=0
fi
case "$iv" in ''|*[!0-9]*) iv=0 ;; esac
case "$ir" in ''|*[!0-9]*) ir=0 ;; esac
case "$iv:$ir" in
    125:1|125:2|125:3)
        ;; # the only versions this migration is allowed to change
    *)
        log "Installed version v$iv-r$ir is not the early v125 set (125 1/2/3); leaving the router unchanged."
        rm -rf "$WORK"; exit 0
        ;;
esac

log "Fetching signed manifest from pinned commit $PIN …"
fetch "$RAW/router-update.manifest" >"$WORK/manifest" || die 'Could not fetch router-update.manifest.'
fetch "$RAW/router-update.manifest.sig" >"$WORK/manifest.sig" || die 'Could not fetch router-update.manifest.sig.'

# --- Verify the manifest signature with the embedded trust anchor ----------
printf '%s\n' "$RELEASE_KEY" >"$WORK/key.pem"
if ! openssl pkeyutl -verify -pubin -inkey "$WORK/key.pem" -rawin \
        -in "$WORK/manifest" -sigfile "$WORK/manifest.sig" >/dev/null 2>&1; then
    die 'Manifest signature verification FAILED; the update was not applied.'
fi
log 'Manifest signature verified.'

# --- Parse and validate the manifest structure -----------------------------
[ "$(sed -n '1p' "$WORK/manifest")" = 'OWRT_ROUTER_UPDATE 1' ] || die 'Unsupported manifest header.'
remote_v=$(sed -n '2s/^version //p' "$WORK/manifest")
remote_r=$(sed -n '3s/^release //p' "$WORK/manifest")
case "$remote_v:$remote_r" in *[!0-9:]*|:*|*:) die 'Malformed manifest version.' ;; esac
[ "$remote_v" -gt "$iv" ] || die "Remote version v$remote_v is not newer than installed v$iv."
sed '1,3d' "$WORK/manifest" >"$WORK/inventory"
count=0
while read -r digest mode path extra; do
    [ -z "$extra" ] && [ "${#digest}" = 64 ] || die "Malformed manifest line: $path"
    case "$digest" in *[!0-9a-f]*) die "Bad digest for $path" ;; esac
    case "$mode" in 0644|0755) ;; *) die "Bad mode for $path" ;; esac
    printf '%s\n' "$path" >>"$WORK/paths"
    count=$((count+1))
done <"$WORK/inventory"
[ "$count" -ge 1 ] || die 'Manifest contains no files.'
log "Manifest OK: version $remote_v release $remote_r, $count files."

# --- Verify every file hash BEFORE touching the filesystem -----------------
log 'Verifying file hashes against the signed manifest…'
while read -r digest mode path; do
    fetch "$RAW/files/$path" >"$WORK/file" || die "Could not fetch files/$path."
    actual=$(sha256sum "$WORK/file"); actual=${actual%% *}
    [ "$actual" = "$digest" ] || die "SHA-256 mismatch for $path; update refused."
    mkdir -p "$WORK/files/$(dirname "$path")"
    mv "$WORK/file" "$WORK/files/$path"
done <"$WORK/inventory"
log 'All file hashes verified.'

# --- Snapshot every destination, including files absent before migration ---
mkdir -p "$ROOT/etc/owrt-remote"
mkdir "$BACKUP" || die "Backup already exists or could not be created: $BACKUP"
KEY_PATH=etc/owrt-remote/panel-update-public-key.pem
{ awk '{print $3}' "$WORK/inventory"; printf '%s\n' "$KEY_PATH"; } >"$BACKUP/paths"
while IFS= read -r path; do
    mkdir -p "$BACKUP/$(dirname "$path")"
    if [ -L "$ROOT/$path" ] || { [ -e "$ROOT/$path" ] && [ ! -f "$ROOT/$path" ]; }; then
        die "Unsupported existing destination: $path"
    fi
    if [ -f "$ROOT/$path" ]; then
        cp -p "$ROOT/$path" "$BACKUP/$path"
    else
        : >"$BACKUP/$path.missing"
    fi
done <"$BACKUP/paths"
( cd "$BACKUP" && {
    sha256sum paths
    while IFS= read -r p; do
        if [ -f "$p" ]; then sha256sum "$p"; else sha256sum "$p.missing"; fi
    done <paths
} ) >"$BACKUP/SHA256SUMS"
: >"$BACKUP/complete"
# Arm rollback only after the snapshot is durable: from here any failure, even
# mid-replacement, restores the previous files (or aborts on a damaged snapshot).
: >"$WORK/rollback-armed"

# --- Install the release key and all files ---------------------------------
log 'Installing the release key and files…'
chmod 0644 "$WORK/key.pem"
rm -f "$ROOT/$KEY_PATH.new"
cp "$WORK/key.pem" "$ROOT/$KEY_PATH.new"
while read -r digest mode path; do
    mkdir -p "$ROOT/$(dirname "$path")"
    rm -f "$ROOT/$path.new"
    cp "$WORK/files/$path" "$ROOT/$path.new"
    chmod "$mode" "$ROOT/$path.new"
done <"$WORK/inventory"
mv -f "$ROOT/$KEY_PATH.new" "$ROOT/$KEY_PATH"
while read -r digest mode path; do
    mv -f "$ROOT/$path.new" "$ROOT/$path"
done <"$WORK/inventory"

# --- Final verification -----------------------------------------------------
log 'Verifying installed files…'
ok=1
while read -r digest mode path; do
    [ -f "$ROOT/$path" ] || { ok=0; break; }
    actual=$(sha256sum "$ROOT/$path"); actual=${actual%% *}
    [ "$actual" = "$digest" ] || { ok=0; break; }
done <"$WORK/inventory"
[ "$ok" = 1 ] || die 'Installed files failed post-install verification.'
[ "$(cat "$ROOT/usr/share/owrt-remote/panel-version")" = "$remote_v $remote_r" ] || die 'Installed version does not match the manifest.'

log "Migration complete: installed v$remote_v release $remote_r ($count files + release key)."
log 'Restart the panel/service, then use the standard update flow.'
rm -rf "$WORK"
exit 0
