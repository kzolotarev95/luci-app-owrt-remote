#!/bin/bash
# Rebuild the native owrt-veil-c package with the synced PKG_RELEASE via the
# official OpenWrt 24.10.4 mediatek/filogic SDK (already present in ~/veilc/sdk).
# Outputs go to artifacts/owrt-veil-c-pkg-release-sync/ in the repo.
set -euo pipefail

REPO="/mnt/c/Users/k.zolotarev95/Documents/openwrt overlay"
SDKROOT=~/veilc/sdk
SDKDIR=$(ls -d "$SDKROOT"/openwrt-sdk-24.10.4-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64)
OUT="$REPO/artifacts/owrt-veil-c-pkg-release-sync"
mkdir -p "$OUT"

cd "$SDKDIR"

echo "[1/4] staging package owrt-veil-c (with synced Makefile)..."
rm -rf package/owrt-veil-c
cp -r "$REPO/package/owrt-veil-c" package/owrt-veil-c

echo "[2/4] feeds install libsodium (idempotent)..."
./scripts/feeds install libsodium > "$OUT/feeds-install.log" 2>&1 || {
  echo "feeds install libsodium failed"; tail -30 "$OUT/feeds-install.log"; exit 1; }

echo "[3/4] make package/owrt-veil-c/compile ..."
make package/owrt-veil-c/compile V=s -j2 > "$OUT/build-sdk-aarch64-r4.log" 2>&1 || {
  echo "compile failed"; tail -80 "$OUT/build-sdk-aarch64-r4.log"; exit 1; }
echo "compile OK"

echo "[4/4] collecting artifacts..."
IPK=$(find bin/packages -name 'owrt-veil-c*.ipk' | head -1)
echo "IPK=$IPK"
if [ -z "$IPK" ]; then echo "NO IPK FOUND"; exit 1; fi
cp "$IPK" "$OUT/"
sha256sum "$IPK" > "$OUT/SHA256SUMS-aarch64"
BIN=$(find build_dir -name owrt-veil -type f | head -1)
if [ -n "$BIN" ]; then cp "$BIN" "$OUT/owrt-veil-aarch64_cortex-a53"; fi

echo "=== control (extracted) ==="
PKG=$(basename "$IPK")
python3 - "$IPK" <<'PY'
import sys, tarfile, gzip, io
ipk = sys.argv[1]
data = open(ipk,'rb').read()
# outer gzip tar
outer = tarfile.open(fileobj=io.BytesIO(data), mode='r:gz')
for m in outer.getmembers():
    if m.name.endswith('control.tar.gz'):
        ctrl = tarfile.open(fileobj=io.BytesIO(outer.extractfile(m).read()), mode='r:gz')
        for cm in ctrl.getmembers():
            if cm.name.endswith('control') or cm.name == './control':
                print(ctrl.extractfile(cm).read().decode())
                break
PY

echo "IPK name: $PKG"
echo "IPK sha256: $(sha256sum "$IPK" | awk '{print $1}')"
echo "IPK size: $(stat -c%s "$IPK")"
ls -la "$OUT"
echo "SDK_REBUILD_DONE"
