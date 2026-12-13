"""Static guards for the official OWRT Veil installer (install-veil.sh).

These verify the installer's contract without touching a router: it must drive
the real package manager (opkg/apk, never --force-deps), perform the full nine
steps, reference only GitHub sources, and never mutate the Xray / Tachyon /
Podkop / WAN configuration. The live cold-install verification runs separately
on the OpenWrt test stand.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLER = os.path.join(ROOT, "install-veil.sh")


def read_installer():
    with open(INSTALLER, "r", encoding="utf-8") as stream:
        return stream.read()


def test_installer_exists_and_executable():
    assert os.path.isfile(INSTALLER)
    with open(INSTALLER, "r", encoding="utf-8") as stream:
        first = stream.readline()
    assert first.rstrip("\n") == "#!/bin/sh", "installer должен начинаться с #!/bin/sh"
    # The executable bit is recorded via `git add --chmod=+x` so `./install-veil.sh`
    # works on the router; NTFS does not carry a POSIX exec bit for os.stat.


def test_installer_shell_syntax():
    shell = shutil.which("sh")
    cmd = [shell, "-n", INSTALLER]
    if shell is None:
        wsl = shutil.which("wsl")
        if wsl is None:
            import pytest
            pytest.skip("no POSIX shell available for sh -n")
        cmd = [wsl, "-e", "sh", "-n", _wsl_path(INSTALLER)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _wsl_path(path):
    return "/mnt/" + path[0].lower() + path[2:].replace("\\", "/")


def test_nine_steps_present():
    text = read_installer()
    labels = [
        "detect_platform",
        "install_package",
        "configure_veil",
        "provision_keys",
        "service-enable",
        "service-start",
        "heartbeat",
        "wait_hub_confirmation",
        "final_status",
    ]
    for label in labels:
        assert label in text, f"отсутствует шаг/этап {label}"


def _code_lines(text):
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def test_package_manager_install_without_force_deps():
    text = read_installer()
    assert "opkg install" in text
    assert "apk add" in text
    # The actual install commands never carry dependency-overriding flags.
    code = "\n".join(_code_lines(text))
    assert re.search(r"opkg install[^\n]*--force-deps", code) is None
    assert re.search(r"opkg install[^\n]*--nodeps", code) is None
    assert re.search(r"apk add[^\n]*--force-deps", code) is None
    assert re.search(r"apk add[^\n]*--nodeps", code) is None


def test_github_only_sources():
    text = read_installer()
    # Collect every URL host referenced by the installer.
    hosts = set(re.findall(r"https?://([A-Za-z0-9.-]+)", text))
    assert hosts, "installer должен содержать хотя бы один URL"
    allowed = {"raw.githubusercontent.com", "github.com"}
    bad = hosts - allowed
    assert not bad, f"не-GitHub хосты в URL: {sorted(bad)}"


def test_no_xray_tachyon_podkop_wan_mutation():
    text = read_installer()
    # The installer may only READ the agent config for default host/id, never write it.
    assert "uci set owrtremote" not in text
    assert "uci commit owrtremote" not in text
    for forbidden in ("reload_vps_xray", "restart_vps_xray", "make_server_xray_config",
                      "/etc/init.d/tachyon", "/etc/init.d/podkop", "uci set network"):
        assert forbidden not in text, f"запрещённое действие: {forbidden}"


def test_secret_safe():
    text = read_installer()
    # No shell xtrace; no logging of secrets or private key contents.
    assert "set -x" not in text
    assert "cat $DEVICE_KEY" not in text
    assert "cat $HUB_PUB_FILE" not in text
    # The agent's hub_token secret may appear only in comments, never in code.
    assert "hub_token" not in "\n".join(_code_lines(text))


# ---------------------------------------------------------------------------
# Functional OpenWrt 23/24/25 detection (detect-only mode under WSL sh)
# ---------------------------------------------------------------------------

_PLATFORM_RE = re.compile(
    r"Платформа: OpenWrt (\S+), (\S+), менеджер (\S+) \((\S+)/(\S+)\)"
)

_APK_SH = '#!/bin/sh\ncase "$1" in\n  --print-arch) printf "aarch64\\n" ;;\n  *) exit 0 ;;\nesac\n'
_OPKG_SH = (
    "#!/bin/sh\ncase \"$1\" in\n  print-architecture) "
    "printf 'arch all 1\\narch noarch 1\\narch aarch64_cortex-a53 10\\n' ;;\n"
    "  *) exit 0 ;;\nesac\n"
)


def _wsl():
    wsl = shutil.which("wsl")
    if wsl is None:
        import pytest
        pytest.skip("WSL unavailable for functional sh detection test")
    return wsl


def _run_detect(release_text=None, os_release_text=None, have_opkg=False,
                have_apk=False):
    """Run install-veil.sh in OWRT_VEIL_DETECT_ONLY=1 mode under WSL sh.

    Returns (CompletedProcess, parsed_platform_dict) where the dict maps
    series/arch/manager/extension/pkg_arch from the "Платформа:" line, or None
    when detection failed before printing it.
    """
    wsl = _wsl()
    tmp = tempfile.mkdtemp(prefix="veil-detect-")
    tmpw = _wsl_path(tmp)
    bind = os.path.join(tmp, "bin")
    os.makedirs(bind, exist_ok=True)

    chmod_targets = []
    if have_apk:
        with open(os.path.join(bind, "apk"), "w", encoding="utf-8", newline="\n") as f:
            f.write(_APK_SH)
        chmod_targets.append(f"{tmpw}/bin/apk")
    if have_opkg:
        with open(os.path.join(bind, "opkg"), "w", encoding="utf-8", newline="\n") as f:
            f.write(_OPKG_SH)
        chmod_targets.append(f"{tmpw}/bin/opkg")

    lines = ["#!/bin/sh", "export OWRT_VEIL_DETECT_ONLY=1"]
    if release_text is not None:
        relp = os.path.join(tmp, "openwrt_release")
        with open(relp, "w", encoding="utf-8", newline="\n") as f:
            f.write(release_text)
        lines.append(f"export OWRT_VEIL_RELEASE_FILE='{_wsl_path(relp)}'")
    if os_release_text is not None:
        osp = os.path.join(tmp, "os-release")
        with open(osp, "w", encoding="utf-8", newline="\n") as f:
            f.write(os_release_text)
        lines.append(f"export OWRT_VEIL_OS_RELEASE='{_wsl_path(osp)}'")
    lines.append(f"export PATH='{tmpw}/bin:/bin:/sbin:/usr/bin:/usr/sbin'")
    lines.append(f"exec sh '{_wsl_path(INSTALLER)}'")
    wrapper = os.path.join(tmp, "wrapper.sh")
    with open(wrapper, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")

    chmod_targets.append(_wsl_path(wrapper))
    subprocess.run([wsl, "-e", "chmod", "+x", *chmod_targets],
                   capture_output=True, text=True)

    result = subprocess.run([wsl, "-e", "sh", _wsl_path(wrapper)],
                            capture_output=True, encoding="utf-8",
                            errors="replace", timeout=90)
    parsed = None
    match = _PLATFORM_RE.search(result.stdout)
    if match:
        parsed = {
            "series": match.group(1),
            "arch": match.group(2),
            "manager": match.group(3),
            "extension": match.group(4),
            "pkg_arch": match.group(5),
        }
    return result, parsed


def test_detect_23_05_uses_opkg():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='23.05.5'\nDISTRIB_ARCH='aarch64_cortex-a53'\n",
        have_opkg=True,
    )
    assert result.returncode == 0, result.stderr
    assert p == {"series": "23.05", "arch": "aarch64_cortex-a53",
                 "manager": "opkg", "extension": "ipk", "pkg_arch": "all"}


def test_detect_24_10_uses_opkg():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='24.10.4'\nDISTRIB_ARCH='mipsel_24kc'\n",
        have_opkg=True,
    )
    assert result.returncode == 0, result.stderr
    assert p["manager"] == "opkg"
    assert p["extension"] == "ipk"
    assert p["pkg_arch"] == "all"


def test_detect_25_12_uses_apk():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='25.12.2'\nDISTRIB_ARCH='aarch64_cortex-a53'\n",
        have_apk=True,
    )
    assert result.returncode == 0, result.stderr
    assert p == {"series": "25.12", "arch": "aarch64_cortex-a53",
                 "manager": "apk", "extension": "apk", "pkg_arch": "noarch"}


def test_detect_23_falls_back_to_apk_when_opkg_missing():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='23.05.5'\nDISTRIB_ARCH='aarch64_cortex-a53'\n",
        have_apk=True,
    )
    assert result.returncode == 0, result.stderr
    assert p["manager"] == "apk"
    assert "opkg отсутствует" in result.stderr


def test_detect_25_falls_back_to_opkg_when_apk_missing():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='25.12.2'\nDISTRIB_ARCH='aarch64_cortex-a53'\n",
        have_opkg=True,
    )
    assert result.returncode == 0, result.stderr
    assert p["manager"] == "opkg"
    assert "apk отсутствует" in result.stderr


def test_detect_unknown_series_via_os_release_prefers_apk():
    result, p = _run_detect(
        os_release_text='ID=openwrt\nVERSION_ID="26.03.0"\n',
        have_apk=True,
    )
    assert result.returncode == 0, result.stderr
    assert p["series"] == "26.03"
    assert p["manager"] == "apk"


def test_detect_opkg_arch_fallback_when_release_file_has_no_arch():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='24.10.4'\n",
        have_opkg=True,
    )
    assert result.returncode == 0, result.stderr
    assert p["arch"] == "aarch64_cortex-a53"
    assert p["manager"] == "opkg"


def test_detect_apk_arch_fallback_when_release_file_has_no_arch():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='25.12.2'\n",
        have_apk=True,
    )
    assert result.returncode == 0, result.stderr
    assert p["arch"] == "aarch64"
    assert p["manager"] == "apk"


def test_detect_no_package_manager_fails():
    result, p = _run_detect(
        release_text="DISTRIB_RELEASE='24.10.4'\nDISTRIB_ARCH='aarch64_cortex-a53'\n",
    )
    assert result.returncode != 0
    assert "не найден пакетный менеджер" in result.stderr
    assert p is None
