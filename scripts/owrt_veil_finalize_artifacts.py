#!/usr/bin/env python3
"""Finalize artifacts for t54: extract the real aarch64 binary from the 1-r4 IPK
and (re)write SHA256SUMS."""
import gzip, hashlib, io, tarfile
from pathlib import Path

OUT = Path("/mnt/c/Users/k.zolotarev95/Documents/openwrt overlay/artifacts/owrt-veil-c-pkg-release-sync")
IPK = OUT / "owrt-veil-c_1-r4_aarch64_cortex-a53.ipk"

data = IPK.read_bytes()
outer = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
bin_blob = None
for m in outer.getmembers():
    if m.name.endswith("data.tar.gz"):
        dt = tarfile.open(fileobj=io.BytesIO(outer.extractfile(m).read()), mode="r:gz")
        for dm in dt.getmembers():
            if dm.name.endswith("/usr/sbin/owrt-veil"):
                bin_blob = dt.extractfile(dm).read()

if bin_blob is None:
    raise SystemExit("binary not found in ipk")

bin_path = OUT / "owrt-veil-aarch64_cortex-a53"
bin_path.write_bytes(bin_blob)

lines = []
for p in sorted(OUT.iterdir()):
    if p.is_file() and p.name in ("owrt-veil-c_1-r4_aarch64_cortex-a53.ipk", "owrt-veil-aarch64_cortex-a53"):
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        lines.append(f"{h}  {p.name}")
    elif p.is_file() and p.name == "opkg-update-test.log":
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        lines.append(f"{h}  {p.name}")

(OUT / "SHA256SUMS").write_text("\n".join(lines) + "\n")
print("binary size:", bin_path.stat().st_size)
print("binary sha256:", hashlib.sha256(bin_blob).hexdigest())
print("ipk sha256:", hashlib.sha256(data).hexdigest())
print("\n".join(lines))
print("--- dir ---")
for p in sorted(OUT.iterdir()):
    print(f"{p.stat().st_size:>8}  {p.name}")
