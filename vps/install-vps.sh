#!/bin/sh
set -u

APP_NAME="OWRT Hub"
INSTALLER_VERSION="2026-08-17-https-bootstrap-v1"
RAW_BASE="${RAW_URL:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"
XRAY_INSTALL_SCRIPT_URL="${XRAY_INSTALL_SCRIPT_URL:-https://github.com/XTLS/Xray-install/raw/main/install-release.sh}"
STATE_DIR="${OWRT_REMOTE_STATE_DIR:-/var/lib/owrt-remote}"
HUB_LOGIN="${HUB_LOGIN:-admin}"
HUB_PASSWORD="${HUB_PASSWORD:-}"
RESET_LOGIN="${RESET_LOGIN:-1}"
AUTO_HTTPS="${AUTO_HTTPS:-1}"

if [ "$(id -u)" -eq 0 ]; then
	SUDO=""
else
	SUDO="sudo"
fi

info() {
	printf '%s\n' "$*"
}

warn() {
	printf 'WARN: %s\n' "$*" >&2
}

die() {
	printf 'ERROR: %s\n' "$*" >&2
	exit 1
}

apt_get() {
	if ! command -v apt-get >/dev/null 2>&1; then
		die "поддерживается Ubuntu/Debian с apt-get"
	fi
	$SUDO apt-get -o DPkg::Lock::Timeout=300 "$@"
}

need_cmd() {
	command -v "$1" >/dev/null 2>&1 || die "не найдена команда: $1"
}

detect_public_vps_host() {
	if command -v curl >/dev/null 2>&1; then
		host="$(curl -4fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
		if [ -n "$host" ]; then
			printf '%s\n' "$host"
			return
		fi
	fi
	hostname -I 2>/dev/null | awk '{print $1}'
}

prompt_vps_host() {
	default_host="$(detect_public_vps_host)"
	host=""

	if [ -r /dev/tty ] && [ -w /dev/tty ]; then
		printf '\n' >/dev/tty
		printf 'IP или домен VPS для панели Hub\n' >/dev/tty
		if [ -n "$default_host" ]; then
			printf 'Нажми Enter, чтобы взять найденный IP: %s\n' "$default_host" >/dev/tty
		fi
		printf 'IP/домен VPS: ' >/dev/tty
		IFS= read -r host </dev/tty || host=""
	fi

	if [ -z "$host" ]; then
		host="$default_host"
	fi
	printf '%s\n' "$host"
}

detect_vps_host() {
	if [ -n "${VPS_HOST:-}" ]; then
		printf '%s\n' "$VPS_HOST"
		return
	fi
	if [ "${1:-}" != "" ]; then
		printf '%s\n' "$1"
		return
	fi
	prompt_vps_host
}

install_packages() {
	apt_get update
	apt_get install -y curl wget unzip python3 python3-venv openssh-client ca-certificates ufw openssl
}

install_xray_binary() {
	if command -v xray >/dev/null 2>&1 || command -v /usr/local/bin/xray >/dev/null 2>&1 || command -v /usr/bin/xray >/dev/null 2>&1; then
		return
	fi
	info "Ставлю Xray на VPS..."
	if ! $SUDO bash -c "$(curl -fsSL "$XRAY_INSTALL_SCRIPT_URL")" @ install; then
		warn "Xray не поставился автоматически. Панель Hub все равно будет работать, Xray можно поставить позже."
	fi
}

install_mobile_api() {
	# Extract the exact helper from the downloaded Hub rather than downloading
	# a second moving branch snapshot. Validate before an atomic replacement.
	if ! $SUDO python3 - /opt/owrt-remote/owrt-remote-hub.py /opt/owrt-remote/mobile_api.py <<'PY'
import ast
import base64
import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import zlib

values = {}
for node in ast.parse(Path(sys.argv[1]).read_bytes()).body:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        name = node.targets[0].id
        if name in {'HUB_MOBILE_API_SHA256', 'HUB_MOBILE_API_BUNDLE'}:
            values[name] = ast.literal_eval(node.value)
digest = values.get('HUB_MOBILE_API_SHA256')
bundle = values.get('HUB_MOBILE_API_BUNDLE')
if (not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest)
        or not isinstance(bundle, str) or len(bundle) > 262144):
    raise SystemExit('Hub has no validated native mobile API payload')
unpack = zlib.decompressobj()
data = unpack.decompress(base64.b64decode(bundle, validate=True), 131073)
if not unpack.eof or unpack.unused_data or not 1000 <= len(data) <= 131072:
    raise SystemExit('Invalid native mobile API payload size')
if hashlib.sha256(data).hexdigest() != digest:
    raise SystemExit('Native mobile API checksum mismatch')
compile(data, 'mobile_api.py', 'exec', dont_inherit=True)
target = Path(sys.argv[2])
fd, temporary = tempfile.mkstemp(prefix='.mobile-api-', dir=target.parent)
try:
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)
finally:
    Path(temporary).unlink(missing_ok=True)
print('Native mobile API installed: ' + digest)
PY
	then
		die "не удалось проверить и установить мобильный API Hub"
	fi
}

install_files() {
	cache_bust="$(date +%s)"
	$SUDO mkdir -p /opt/owrt-remote/static "$STATE_DIR" /etc/xray
	$SUDO wget -O /opt/owrt-remote/owrt-remote-hub.py "$RAW_BASE/vps/owrt-remote-hub.py?v=$cache_bust" || die "не удалось загрузить Hub"
	for component in hub_release.py hub_import.py hub_extensions.py hub_fleet_migration.py hub_fleet_api.py hub_fleet_driver.py hub_fleet_bootstrap.py update-public-key.pem log-maintenance.py router-models.json; do
		$SUDO wget -O "/opt/owrt-remote/$component" "$RAW_BASE/vps/$component?v=$cache_bust" || die "не удалось загрузить $component"
	done
	install_mobile_api
	$SUDO wget -O /opt/owrt-remote/owrt-remote-run.sh "$RAW_BASE/vps/owrt-remote-run.sh?v=$cache_bust"
	$SUDO wget -O /etc/systemd/system/owrt-remote.service "$RAW_BASE/vps/owrt-remote.service?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/enable-https.sh "$RAW_BASE/vps/enable-https.sh?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon.ico "$RAW_BASE/vps/static/favicon.ico?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon-32.png "$RAW_BASE/vps/static/favicon-32.png?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon-192.png "$RAW_BASE/vps/static/favicon-192.png?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon-512.png "$RAW_BASE/vps/static/favicon-512.png?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/apple-touch-icon.png "$RAW_BASE/vps/static/apple-touch-icon.png?v=$cache_bust"
	$SUDO chmod +x /opt/owrt-remote/owrt-remote-hub.py /opt/owrt-remote/owrt-remote-run.sh /opt/owrt-remote/enable-https.sh
}

install_python_deps() {
	info "РЎС‚Р°РІР»СЋ Web Push РґР»СЏ СЂРµР°Р»СЊРЅС‹С… push-СѓРІРµРґРѕРјР»РµРЅРёР№..."
	if ! $SUDO python3 -m venv /opt/owrt-remote/venv; then
		warn "РќРµ СЃРјРѕРі СЃРѕР·РґР°С‚СЊ Python venv. Hub Р·Р°РїСѓСЃС‚РёС‚СЃСЏ, РЅРѕ Web Push РЅСѓР¶РЅРѕ РґРѕСЃС‚Р°РІРёС‚СЊ РїРѕР·Р¶Рµ."
		return 0
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python -m pip install --upgrade pip wheel >/dev/null; then
		warn "РќРµ СЃРјРѕРі РѕР±РЅРѕРІРёС‚СЊ pip РІ venv."
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python -m pip install --upgrade pywebpush >/dev/null; then
		warn "РќРµ СЃРјРѕРі РїРѕСЃС‚Р°РІРёС‚СЊ pywebpush. РџСЂРѕРІРµСЂСЊ internet/DNS РЅР° VPS."
	fi
}

install_python_deps_v2() {
	info "Ставлю Python-модули Hub: Web Push и Passkey/WebAuthn..."
	if ! $SUDO python3 -m venv /opt/owrt-remote/venv; then
		warn "Не смог создать Python venv. Hub запустится, но Web Push и Passkey/WebAuthn могут не работать."
		return 0
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python -m pip install --upgrade pip wheel >/dev/null; then
		warn "Не смог обновить pip внутри venv."
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python -m pip install --upgrade pywebpush >/dev/null; then
		warn "Не смог поставить pywebpush. Проверь internet/DNS на VPS."
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python -m pip install --upgrade fido2 >/dev/null; then
		warn "Не смог поставить fido2 для Passkey/WebAuthn. Проверь internet/DNS на VPS."
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python -m pip install cryptography >/dev/null; then
		warn "Не смог поставить cryptography для сохранения SSH-паролей Web File Manager."
	fi
	if ! $SUDO /opt/owrt-remote/venv/bin/python - <<'PY' >/dev/null 2>&1
from pywebpush import webpush, WebPushException  # noqa: F401
from fido2.server import Fido2Server  # noqa: F401
PY
	then
		warn "Hub venv создался, но Web Push/Passkey модули не импортируются. Выполни: sudo /opt/owrt-remote/venv/bin/python -m pip install --upgrade pywebpush fido2"
	fi
}

install_log_limits() {
	info "Настраиваю ежедневную ротацию журналов и защиту диска..."
	if ! command -v logrotate >/dev/null 2>&1; then
		apt_get install -y logrotate || die "не удалось установить logrotate"
	fi
	maintenance_candidate="$(mktemp /tmp/owrt-log-maintenance.XXXXXX.py)" || die "не удалось создать временный файл"
	if ! curl -fsSL --max-time 120 -o "$maintenance_candidate" "$RAW_BASE/vps/log-maintenance.py?v=$(date +%s)"; then
		rm -f "$maintenance_candidate"
		die "не удалось загрузить обслуживание журналов"
	fi
	if ! $SUDO python3 "$maintenance_candidate" install; then
		rm -f "$maintenance_candidate"
		die "не удалось настроить обслуживание журналов; смотри причину выше"
	fi
	rm -f "$maintenance_candidate"
}

install_owrt_account() {
	if getent passwd owrt >/dev/null; then
		return
	fi
	getent group owrt >/dev/null || $SUDO groupadd --system owrt
	$SUDO useradd --system --gid owrt --home-dir /nonexistent \
		--no-create-home --shell /usr/sbin/nologin owrt
}

install_xray_service() {
	xray_bin="$(command -v xray || command -v /usr/local/bin/xray || command -v /usr/bin/xray || true)"
	[ -n "$xray_bin" ] || return 0
	getent group xray >/dev/null || $SUDO groupadd --system xray
	id -u xray >/dev/null 2>&1 || $SUDO useradd --system --gid xray --no-create-home --shell /usr/sbin/nologin xray
	$SUDO tee /opt/owrt-remote/prepare-xray-runtime.py >/dev/null <<'PY'
import grp
import json
import os
from pathlib import Path
import pwd
import tempfile

source = Path("/etc/xray/owrt-remote.json")
target = Path("/run/owrt-remote-xray/owrt-remote.json")
config = json.loads(source.read_bytes())
for inbound in config.get("inbounds", []):
    tls = inbound.get("streamSettings", {}).get("tlsSettings", {})
    for certificate in tls.get("certificates", []):
        for name in ("certificate", "key"):
            filename = certificate.pop(name + "File", None)
            if filename:
                certificate[name] = Path(filename).read_text(encoding="ascii").splitlines()

fd, temporary = tempfile.mkstemp(dir=target.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(config, output)
        os.fchown(output.fileno(), pwd.getpwnam("xray").pw_uid, grp.getgrnam("xray").gr_gid)
    os.replace(temporary, target)
finally:
    Path(temporary).unlink(missing_ok=True)
PY
	$SUDO tee /etc/systemd/system/owrt-remote-xray.service >/dev/null <<EOF
[Unit]
Description=OpenWrt Remote Xray Reverse
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Drop до не-root (аудит v130r2, 2026-12-04). Конфиг 0600 root копируется в /run
# root-ExecStartPre (+), процесс читает только свою private-копию под xray:xray.
User=xray
Group=xray
RuntimeDirectory=owrt-remote-xray
RuntimeDirectoryMode=0700
ExecStartPre=+/usr/bin/python3 /opt/owrt-remote/prepare-xray-runtime.py
ExecStart=$xray_bin run -config /run/owrt-remote-xray/owrt-remote.json
Restart=on-failure
RestartSec=3
# --- systemd hardening (аудит v130r2, 2026-12-04) ---
# Все inbounds >1024 (8443 + 18xxx/19xxx), поэтому CAP_NET_BIND_SERVICE не нужен.
CapabilityBoundingSet=
AmbientCapabilities=
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectKernelLogs=yes
ProtectClock=yes
ProtectHostname=yes
RestrictRealtime=yes
LockPersonality=yes
RestrictSUIDSGID=yes
MemoryDenyWriteExecute=yes
RemoveIPC=yes
SystemCallArchitectures=native
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6

[Install]
WantedBy=multi-user.target
EOF
	$SUDO systemctl enable owrt-remote-xray >/dev/null 2>&1 || true
}

open_firewall() {
	if command -v ufw >/dev/null 2>&1; then
		$SUDO ufw allow 80/tcp >/dev/null 2>&1 || true
		$SUDO ufw allow 443/tcp >/dev/null 2>&1 || true
		# Панель слушает только 127.0.0.1:8088 и отдаётся через nginx на 443.
		# Публичный порт 8088 не открываем (аудит v130r2).
		# Use the actual Hub listeners. A hardcoded 8443 rule left updated
		# 8445 clients blocked even though Xray's local TLS test succeeded.
		# Run regardless of Reality: the audit opens only non-loopback VLESS
		# listeners (TLS on 8445) and skips the loopback Reality listener
		# (127.0.0.1:8443), so a mixed TLS+Reality Hub keeps its TLS agents.
		$SUDO /opt/owrt-remote/owrt-remote-run.sh reverse-firewall --apply || die "не удалось открыть фактический порт Reverse TLS Hub"
	fi
}

start_hub() {
	$SUDO /opt/owrt-remote/owrt-remote-run.sh init >/tmp/owrt-remote-init.log 2>&1 || {
		cat /tmp/owrt-remote-init.log >&2
		die "не смог создать базу Hub"
	}
	if [ "$RESET_LOGIN" = "1" ]; then
		[ -n "$HUB_PASSWORD" ] || HUB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
		$SUDO /opt/owrt-remote/owrt-remote-run.sh set-login --username "$HUB_LOGIN" --password "$HUB_PASSWORD" >/dev/null
	fi
	$SUDO systemctl daemon-reload
	$SUDO systemctl enable --now owrt-remote
	$SUDO systemctl restart owrt-remote
}

check_hub() {
	HUB_PORT80_OK=0
	info "Жду запуск Hub..."
	i=1
	while [ "$i" -le 20 ]; do
		if curl -fsS --max-time 2 http://127.0.0.1:8088/health >/tmp/owrt-remote-health.log 2>&1; then
			if curl -fsS --max-time 2 http://127.0.0.1/health >/dev/null 2>&1; then
				HUB_PORT80_OK=1
			fi
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	warn "Hub не ответил на http://127.0.0.1:8088/health"
	$SUDO systemctl status owrt-remote --no-pager -l || true
	$SUDO journalctl -u owrt-remote -n 80 --no-pager || true
	return 1
}

enable_https() {
	host="$1"
	HTTPS_OK=0
	if [ "$AUTO_HTTPS" != "1" ]; then
		warn "HTTPS пропущен: AUTO_HTTPS=0"
		return 0
	fi
	if [ "$host" = "YOUR_VPS_IP" ]; then
		warn "HTTPS пропущен: не смог определить IP/домен VPS"
		return 0
	fi
	if [ ! -x /opt/owrt-remote/enable-https.sh ]; then
		warn "HTTPS пропущен: /opt/owrt-remote/enable-https.sh не найден"
		return 0
	fi
	info "Включаю HTTPS/SSL..."
	if $SUDO env RAW_URL="$RAW_BASE" /opt/owrt-remote/enable-https.sh "$host" "${OWRT_REMOTE_REALITY_SNI:-}"; then
		HTTPS_OK=1
		return 0
	fi
	warn "HTTPS не включился автоматически. Проверьте локальный Hub и запустите enable-https.sh вручную."
	return 0
}

print_result() {
	host="$1"
	info ""
	info "============================================================"
	info "$APP_NAME установлен"
	info "============================================================"
	info "Панель:"
	if [ "${HTTPS_OK:-0}" = "1" ]; then
		info "  https://$host/"
	fi
	if [ "${HUB_PORT80_OK:-0}" = "1" ]; then
		info "  http://$host/"
	else
		info "  http://$host/       (порт 80 не ответил, проверь firewall или занятый порт)"
	fi
	info ""
	info "Вход:"
	info "  login:    $HUB_LOGIN"
	info "  password: $HUB_PASSWORD"
	info ""
	info "Проверка на VPS:"
	info "  sudo systemctl status owrt-remote --no-pager -l"
	info "  sudo ss -lntp | grep -E ':(80|443|8088|8445)'"
	info "  curl -sS http://127.0.0.1:8088/health"
	if [ "${HTTPS_OK:-0}" = "1" ]; then
		info "  curl -k --resolve $host:443:127.0.0.1 https://$host/health"
	fi
	info ""
	info "Если снаружи не открывается, открой в firewall VPS-провайдера:"
	info "  80/tcp, 443/tcp"
	if [ -z "${OWRT_REMOTE_REALITY_SNI:-}" ]; then
		info "  8445/tcp для Reverse TLS по умолчанию"
	fi
	if [ "${HTTPS_OK:-0}" != "1" ]; then
		info ""
		info "Включить HTTPS вручную:"
		info '  curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo sh -s -- '"$host"
	fi
	info "============================================================"
}

require_new_installation() {
	if [ -e /opt/owrt-remote/owrt-remote-hub.py ] || [ -e "$STATE_DIR/hub.db" ]; then
		die "Hub уже установлен. Используйте обновление через панель; повторная установка не заменяет согласованный переход роутеров. Файлы не изменены."
	fi
}

main() {
	require_new_installation
	info "Ставлю $APP_NAME..."
	[ -z "$HUB_PASSWORD" ] || [ "${#HUB_PASSWORD}" -ge 12 ] || die 'HUB_PASSWORD должен содержать минимум 12 символов; файлы Hub не изменены'
	info "Installer: $INSTALLER_VERSION"
	install_packages
	need_cmd curl
	need_cmd wget
	need_cmd python3
	host="$(detect_vps_host "${1:-}")"
	[ -n "$host" ] || host="YOUR_VPS_IP"
	info "IP/домен VPS: $host"
	install_xray_binary
	install_files
	install_python_deps_v2
	install_owrt_account
	install_xray_service
	open_firewall
	start_hub
	check_hub || die "Hub установлен, но сервис не поднялся. Лог выше."
	enable_https "$host"
	install_log_limits
	print_result "$host"
}

main "${1:-}"
