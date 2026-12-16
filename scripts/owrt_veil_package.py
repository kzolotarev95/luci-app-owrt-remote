#!/usr/bin/env python3
"""Stage and build the noarch ``owrt-veil`` IPK, then verify its payload.

This is a local, portable packer for the device-side package (mirrors the IPK
layout produced by scripts/openwrt_package.py for the sibling package). The
release-grade native builds still go through the official OpenWrt SDKs; this
script only exercises the payload and measures its size locally.

Outputs:
  - the .ipk
  - a JSON report with IPK size and installed (payload) size
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "owrt-veil"
RECIPE = ROOT / "package" / PACKAGE
URL = "https://github.com/kzolotarev95/luci-app-owrt-remote"

# Files that must be executable in the package.
EXECUTABLES = {
    "usr/sbin/owrt-veil",
    "etc/init.d/owrt-veil",
    "usr/lib/owrt-veil/package.sh",
}
# Files that must be root-only (0600).
PRIVATE = {
    "etc/config/owrtveil",
}
# Dependency declarations mirrored from the Makefile.
DEPENDS = ["python3-light", "python3-pynacl"]


def payload():
    result = {}
    base = RECIPE / "root"
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if path.is_symlink():
            raise ValueError("unexpected source symlink: " + str(path))
        name = path.relative_to(base).as_posix()
        if "__pycache__" in name or name.endswith(".pyc"):
            continue
        data = path.read_bytes()
        if name in EXECUTABLES:
            mode = 0o755
        elif name in PRIVATE:
            mode = 0o600
        else:
            mode = 0o644
        result[name] = (data, mode)
    return result


def tar_bytes(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        directories = {
            parent.as_posix()
            for name in files
            for parent in PurePosixPath(name).parents
            if parent.as_posix() != "."
        }
        for name in sorted(directories):
            info = tarfile.TarInfo("./" + name + "/")
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.uid = info.gid = 0
            archive.addfile(info)
        for name, (content, mode) in sorted(files.items()):
            info = tarfile.TarInfo("./" + name)
            info.size = len(content)
            info.mode = mode
            info.uid = info.gid = 0
            archive.addfile(info, io.BytesIO(content))
    return gzip.compress(data.getvalue(), mtime=0)


def build_ipk(output, revision="1"):
    files = payload()
    version = "1"
    control = (
        f"Package: {PACKAGE}\nVersion: {version}-{revision}\nArchitecture: all\n"
        f"Depends: {', '.join(DEPENDS)}\nSection: utils\nLicense: MIT\n"
        f"Maintainer: kzolotarev95\nURL: {URL}\n"
        f"Installed-Size: {sum(len(data) for data, _ in files.values())}\n"
        "Description: OWRT Veil backup management transport client (device daemon)\n"
    )
    postinst = (
        "#!/bin/sh\n"
        '[ -n "${IPKG_INSTROOT}" ] || /bin/sh /usr/lib/owrt-veil/package.sh configure\n'
    ).encode()
    postrm = "#!/bin/sh\n[ -n \"${IPKG_INSTROOT}\" ] || rm -rf /tmp/owrt-veil\nexit 0\n".encode()
    metadata = {
        "control": (control.encode(), 0o644),
        "conffiles": (b"/etc/config/owrtveil\n", 0o644),
        "postinst": (postinst, 0o755),
        "postrm": (postrm, 0o755),
    }
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # OpenWrt opkg (24.10) expects a gzip-compressed TAR as the OUTER container
    # (containing ./debian-binary, ./control.tar.gz, ./data.tar.gz) — NOT an ar
    # archive. Verified against a real 24.10.4 feed IPK (libsodium), which
    # starts with gzip magic 1f 8b.
    output.write_bytes(
        tar_bytes({
            "debian-binary": (b"2.0\n", 0o644),
            "control.tar.gz": (tar_bytes(metadata), 0o644),
            "data.tar.gz": (tar_bytes(files), 0o644),
        })
    )
    return output, files


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="path to the .ipk to write")
    parser.add_argument("--revision", default="1")
    args = parser.parse_args()

    files = payload()
    output, _ = build_ipk(args.output, args.revision)
    installed = sum(len(data) for data, _ in files.values())
    report = {
        "package": PACKAGE,
        "version": "1",
        "package_release": args.revision,
        "architecture": "all",
        "ipk_bytes": output.stat().st_size,
        "installed_bytes": installed,
        "files": {
            name: {"bytes": len(data), "mode": oct(mode)}
            for name, (data, mode) in sorted(files.items())
        },
        "sha256": sha256(output),
        "note": (
            "installed_bytes covers only this package's payload; the declared "
            "python3-light + python3-pynacl dependencies add their own size."
        ),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
