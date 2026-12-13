#!/bin/bash
# Offline opkg update/rollback test: owrt-veil (Python 1-3) -> owrt-veil-c (native 1-r4).
# Uses the OpenWrt 24.10.4 SDK's own opkg with --offline-root; no real device touched.
set -uo pipefail

REPO="/mnt/c/Users/k.zolotarev95/Documents/openwrt overlay"
SDKBIN=~/veilc/sdk/openwrt-sdk-24.10.4-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64/staging_dir/host/bin
OPKG="$SDKBIN/opkg"
OLD="$REPO/artifacts/owrt-veil_1-r3_all.ipk"
NEW="$REPO/artifacts/owrt-veil-c-pkg-release-sync/owrt-veil-c_1-r4_aarch64_cortex-a53.ipk"
OUT="$REPO/artifacts/owrt-veil-c-pkg-release-sync"
LOG="$OUT/opkg-update-test.log"
ROOT=$(mktemp -d)
CONF=$(mktemp)

: > "$LOG"
log() { echo "$*" | tee -a "$LOG"; }

mkdir -p "$ROOT/usr/lib/opkg" "$ROOT/etc" "$ROOT/tmp" "$ROOT/usr/sbin" "$ROOT/etc/init.d"

# Minimal opkg config: offline root already set by -o; declare architectures.
cat > "$CONF" <<EOF
dest root /
arch all 1
arch noarch 1
arch aarch64_cortex-a53 10
EOF

FORCE="--force-depends --force-space"
log "=== ROOT=$ROOT CONF=$CONF ==="
log "=== version comparison ==="
"$OPKG" compare-versions 1-r4 ">>" 1-3 && log "1-r4 > 1-3 : TRUE"
"$OPKG" compare-versions 1-r4 ">>" 1-r1 && log "1-r4 > 1-r1 : TRUE"

log "=== print-architecture ==="
"$OPKG" -o "$ROOT" -f "$CONF" print-architecture

log "=== STEP 1: install OLD Python owrt-veil 1-3 ==="
"$OPKG" -o "$ROOT" -f "$CONF" $FORCE install "$OLD"
log "--- list-installed (expect owrt-veil 1-3) ---"
"$OPKG" -o "$ROOT" -f "$CONF" list-installed
log "--- status owrt-veil ---"
"$OPKG" -o "$ROOT" -f "$CONF" status owrt-veil

# Simulate user-modified conffile + pre-existing runtime keys.
echo "# user-modified marker for update test" >> "$ROOT/etc/config/owrtveil"
mkdir -p "$ROOT/etc/owrt-veil"
printf '0123456789abcdef0123456789abcdef' > "$ROOT/etc/owrt-veil/device.key"
printf 'fedcba9876543210fedcba9876543210' > "$ROOT/etc/owrt-veil/device.pub"
printf 'ffffffffffffffffffffffffffffffff' > "$ROOT/etc/owrt-veil/hub.pub"
chmod 0600 "$ROOT/etc/config/owrtveil" "$ROOT/etc/owrt-veil/device.key"
chmod 0644 "$ROOT/etc/owrt-veil/device.pub" "$ROOT/etc/owrt-veil/hub.pub"

log "--- conffile + keys BEFORE update ---"
ls -la "$ROOT/etc/config/owrtveil" "$ROOT/etc/owrt-veil/"

log "=== STEP 2: install NEW native owrt-veil-c 1-r4 (Conflicts: owrt-veil) ==="
"$OPKG" -o "$ROOT" -f "$CONF" $FORCE install "$NEW"
log "--- list-installed (expect owrt-veil-c 1-r4, owrt-veil gone) ---"
"$OPKG" -o "$ROOT" -f "$CONF" list-installed
log "--- status owrt-veil (expect not installed) ---"
"$OPKG" -o "$ROOT" -f "$CONF" status owrt-veil
log "--- status owrt-veil-c (expect 1-r4) ---"
"$OPKG" -o "$ROOT" -f "$CONF" status owrt-veil-c
log "--- whatprovides owrt-veil ---"
"$OPKG" -o "$ROOT" -f "$CONF" whatprovides owrt-veil

log "--- conffile + keys AFTER update ---"
ls -la "$ROOT/etc/config/owrtveil" "$ROOT/etc/owrt-veil/"
log "--- conffile tail (marker must survive) ---"
tail -3 "$ROOT/etc/config/owrtveil"

log "=== STEP 3: rollback (remove native, reinstall old Python 1-3) ==="
"$OPKG" -o "$ROOT" -f "$CONF" $FORCE remove owrt-veil-c
"$OPKG" -o "$ROOT" -f "$CONF" $FORCE install "$OLD"
log "--- list-installed after rollback ---"
"$OPKG" -o "$ROOT" -f "$CONF" list-installed
log "--- conffile + keys AFTER rollback ---"
ls -la "$ROOT/etc/config/owrtveil" "$ROOT/etc/owrt-veil/"
tail -3 "$ROOT/etc/config/owrtveil"

log "=== DONE root=$ROOT ==="
