#!/usr/bin/env python3
"""Offline opkg verification of the owrt-veil release version sync (t54).

Two scenarios, using the OpenWrt 24.10.4 SDK's own opkg with --offline-root (no
real device touched). Dependency packages are minimal stubs because the test is
about the package-manager update semantics (version comparison, Conflicts/Provides,
conffile preservation, keys, rollback), not about libsodium/python payloads.

Scenario 1 (the task's "from 1-3"): owrt-veil 1-3 (Python) -> owrt-veil-c 1-r4 (native)
   opkg detects the Conflicts/Provides relationship; the standard rename procedure
   is `opkg remove owrt-veil` then `opkg install owrt-veil-c`. Conffile and keys
   must survive; rollback restores the Python package.

Scenario 2 (same-name bump): owrt-veil-c 1-r1 -> owrt-veil-c 1-r4
   a direct `opkg install` (and `opkg upgrade` from a local feed) upgrades in place.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = Path("/mnt/c/Users/k.zolotarev95/Documents/openwrt overlay")
OPKG = Path.home() / "veilc/sdk/openwrt-sdk-24.10.4-mediatek-filogic_gcc-13.3.0_musl.Linux-x86_64/staging_dir/host/bin/opkg"
OUT = REPO / "artifacts/owrt-veil-c-pkg-release-sync"
LOG = OUT / "opkg-update-test.log"

OLD_PY = REPO / "artifacts/owrt-veil_1-r3_all.ipk"
OLD_NATIVE = REPO / "artifacts/owrt-veil-c-native/owrt-veil-c_1-r1_aarch64_cortex-a53.ipk"
NEW_NATIVE = OUT / "owrt-veil-c_1-r4_aarch64_cortex-a53.ipk"


def log(msg: str) -> None:
    print(msg, flush=True)
    with LOG.open("a") as f:
        f.write(msg + "\n")


def sh(args, check=False) -> subprocess.CompletedProcess:
    log("### " + " ".join(str(a) for a in args))
    cp = subprocess.run([str(a) for a in args], capture_output=True, text=True)
    for line in (cp.stdout + cp.stderr).splitlines():
        if line.strip():
            log("    " + line)
    if check and cp.returncode != 0:
        raise RuntimeError(f"rc={cp.returncode}: {args}")
    return cp


def opkg(root: Path, *args, check=False) -> subprocess.CompletedProcess:
    return sh([OPKG, "-f", str(root / "opkg.conf"), "-o", str(root), *args], check=check)


def gz_tar(files, dirs=None):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for d in sorted(dirs or []):
            ti = tarfile.TarInfo("./" + d.rstrip("/") + "/"); ti.type = tarfile.DIRTYPE; ti.mode = 0o755; ti.uid = ti.gid = 0; t.addfile(ti)
        for name, (content, mode) in sorted(files.items()):
            ti = tarfile.TarInfo("./" + name); ti.size = len(content); ti.mode = mode; ti.uid = ti.gid = 0; t.addfile(ti, io.BytesIO(content))
    return gzip.compress(buf.getvalue(), mtime=0)


def stub_ipk(name, version, arch="aarch64_cortex-a53"):
    control = f"Package: {name}\nVersion: {version}\nArchitecture: {arch}\nSection: libs\nLicense: MIT\nInstalled-Size: 0\nDescription: stub for offline opkg test\n".encode()
    return gz_tar({"debian-binary": (b"2.0\n", 0o644), "control.tar.gz": (gz_tar({"control": (control, 0o644)}), 0o644), "data.tar.gz": (gz_tar({}), 0o644)})


def new_root(tmp: Path, name: str) -> Path:
    root = Path(tmp) / name
    for d in ["usr/lib/opkg", "etc", "tmp", "usr/sbin", "etc/init.d", "etc/owrt-veil"]:
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "opkg.conf").write_text("dest root /\narch all 1\narch noarch 1\narch aarch64_cortex-a53 10\n")
    return root


def install_stub_deps(root: Path, stubs_dir: Path, dep_specs):
    for name, ver in dep_specs:
        p = stubs_dir / f"{name}.ipk"
        p.write_bytes(stub_ipk(name, ver))
        opkg(root, "install", p, check=True)


def add_user_state(root: Path):
    """Simulate user-modified conffile + pre-existing runtime keys."""
    conf = root / "etc/config/owrtveil"
    conf.write_text(conf.read_text() + "# user-modified marker for update test\n")
    os.chmod(conf, 0o600)
    for name, mode, data in [
        ("device.key", 0o600, b"0123456789abcdef0123456789abcdef"),
        ("device.pub", 0o644, b"fedcba9876543210fedcba9876543210"),
        ("hub.pub", 0o644, b"ffffffffffffffffffffffffffffffff"),
    ]:
        p = root / "etc/owrt-veil" / name
        p.write_bytes(data)
        os.chmod(p, mode)


def show_state(root: Path, label: str):
    log(f"--- {label} ---")
    for p in ["etc/config/owrtveil", "etc/owrt-veil/device.key", "etc/owrt-veil/device.pub", "etc/owrt-veil/hub.pub"]:
        fp = root / p
        if fp.exists():
            log(f"    {p}: {fp.stat().st_size}B mode={oct(fp.stat().st_mode & 0o777)}")
        else:
            log(f"    {p}: MISSING")
    conf = root / "etc/config/owrtveil"
    if conf.exists():
        tail = conf.read_text().splitlines()[-1:]
        log(f"    conffile tail: {tail!r}")


def main():
    LOG.write_text("")
    tmp = Path(tempfile.mkdtemp(prefix="owrt-veil-opkg-"))
    stubs = Path(tmp) / "stubs"; stubs.mkdir()

    log("=== version comparison (opkg) ===")
    r = sh([OPKG, "compare-versions", "1-r4", ">>", "1-3"])
    log(f"  1-r4 >> 1-3 : {'TRUE' if r.returncode == 0 else 'FALSE'}")
    r = sh([OPKG, "compare-versions", "1-r4", ">>", "1-r1"])
    log(f"  1-r4 >> 1-r1 : {'TRUE' if r.returncode == 0 else 'FALSE'}")

    NATIVE_DEPS = [("libc", "1.2.5-r4"), ("libsodium", "1.0.19-r1"), ("libgcc1", "13.3.0-r4")]
    PY_DEPS = [("python3-light", "3.11.18-r1"), ("python3-pynacl", "1.6.0-r1")]

    ############################################################################
    log("\n========== SCENARIO 1: owrt-veil 1-3 (Python) -> owrt-veil-c 1-r4 (native) ==========")
    root = new_root(tmp, "scenario1")
    install_stub_deps(root, stubs, NATIVE_DEPS + PY_DEPS)
    opkg(root, "install", OLD_PY, check=True)
    add_user_state(root)
    show_state(root, "S1 state after Python 1-3 install + user edits")

    log("\n[S1] opkg install owrt-veil-c over owrt-veil (Conflicts: expected to refuse)")
    opkg(root, "install", NEW_NATIVE)  # expect conflict refusal
    log("[S1] standard rename procedure: remove Python then install native")
    opkg(root, "remove", "owrt-veil", check=True)
    opkg(root, "install", NEW_NATIVE, check=True)
    opkg(root, "list-installed")
    show_state(root, "S1 state after native 1-r4 install (conffile + keys must survive)")

    log("\n[S1] rollback: remove native, reinstall Python 1-3")
    opkg(root, "remove", "owrt-veil-c", check=True)
    opkg(root, "install", OLD_PY, check=True)
    opkg(root, "list-installed")
    show_state(root, "S1 state after rollback")

    ############################################################################
    log("\n========== SCENARIO 2: owrt-veil-c 1-r1 -> 1-r4 (same-name upgrade) ==========")
    root = new_root(tmp, "scenario2")
    install_stub_deps(root, stubs, NATIVE_DEPS)
    opkg(root, "install", OLD_NATIVE, check=True)
    add_user_state(root)
    show_state(root, "S2 state after native 1-r1 install + user edits")

    log("\n[S2] direct opkg install of 1-r4 over 1-r1 (same name)")
    opkg(root, "install", NEW_NATIVE, check=True)
    opkg(root, "list-installed")
    show_state(root, "S2 state after 1-r4 install (conffile + keys must survive)")

    log("\n[S2] rollback: opkg install 1-r1 back (downgrade)")
    opkg(root, "--force-downgrade", "install", OLD_NATIVE, check=True)
    opkg(root, "list-installed")
    show_state(root, "S2 state after downgrade to 1-r1")

    log("\n=== DONE tmp=" + str(tmp) + " ===")


if __name__ == "__main__":
    main()
