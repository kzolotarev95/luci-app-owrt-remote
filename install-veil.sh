#!/bin/sh
# Official OWRT Veil installer (device side, OpenWrt router).
#
# Installs the reserve management transport "OWRT Veil" through the real package
# manager (opkg/apk), NOT by hand-copying files. The full flow:
#
#   1. determine architecture / OpenWrt series / package manager
#   2. install the owrt-veil package via opkg install (never --force-deps)
#   3. create the UCI configuration (/etc/config/owrtveil)
#   4. create or import the Ed25519 device key and the trusted gateway key
#   5. enable the service
#   6. start the service and wait for the gateway handshake (online)
#   7. send an agent heartbeat carrying the "veil" field
#   8. wait for Hub confirmation (accepted heartbeat + online state)
#   9. print the final status
#
# Sources and install commands are GitHub-only. Xray / Tachyon / Podkop / WAN
# configuration is never modified. Secrets (device.key, hub_token) are never
# written to stdout or the system log.
#
# Environment inputs (secret-free; pass the gateway public key explicitly):
#   OWRT_VEIL_HUB_HOST          gateway host (default: owrtremote.main.vps_host)
#   OWRT_VEIL_HUB_PORT          gateway port (default 8446)
#   OWRT_VEIL_DEVICE_ID         device id == router_id (default: owrtremote.main.router_id / "main")
#   OWRT_VEIL_HUB_PUB           trusted gateway public key: a 32-byte file path,
#                               64-hex string, or https:// GitHub URL
#   OWRT_VEIL_IMPORT_DEVICE_KEY optional path to an existing device.key (32 bytes)
#   OWRT_VEIL_IMPORT_DEVICE_PUB optional path to an existing device.pub (32 bytes)
#   OWRT_VEIL_ENABLED           service enabled flag (default 1)
#   OWRT_VEIL_VERSION           package version (default 1)
#   OWRT_VEIL_RELEASE           package release (default 1)
#   OWRT_VEIL_IPK_URL           override: full HTTPS URL of the .ipk/.apk
#   OWRT_VEIL_IPK_FILE          test/offline override: already-staged package file
#                               on the router (still installed via opkg/apk)
#   OWRT_VEIL_DETECT_ONLY       "1": detect platform + verify runtime, then exit
#                               without installing (preflight for 23/24/25)
#   OWRT_VEIL_RELEASE_FILE      override: path to the OpenWrt release file
#                               (default /etc/openwrt_release)
#   OWRT_VEIL_OS_RELEASE        override: path to /etc/os-release (default)

set -eu

export PATH="/bin:/sbin:/usr/bin:/usr/sbin:${PATH:-}"

RAW_BASE="${OWRT_VEIL_RAW_BASE:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"
RELEASE_BASE="${OWRT_VEIL_RELEASE_BASE:-https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download}"

HUB_HOST="${OWRT_VEIL_HUB_HOST:-}"
HUB_PORT="${OWRT_VEIL_HUB_PORT:-8446}"
DEVICE_ID="${OWRT_VEIL_DEVICE_ID:-}"
HUB_PUB="${OWRT_VEIL_HUB_PUB:-}"
IMPORT_DEVICE_KEY="${OWRT_VEIL_IMPORT_DEVICE_KEY:-}"
IMPORT_DEVICE_PUB="${OWRT_VEIL_IMPORT_DEVICE_PUB:-}"
IPK_URL="${OWRT_VEIL_IPK_URL:-}"
IPK_FILE="${OWRT_VEIL_IPK_FILE:-}"
ENABLED="${OWRT_VEIL_ENABLED:-1}"
DETECT_ONLY="${OWRT_VEIL_DETECT_ONLY:-0}"
RELEASE_FILE="${OWRT_VEIL_RELEASE_FILE:-/etc/openwrt_release}"
OS_RELEASE="${OWRT_VEIL_OS_RELEASE:-/etc/os-release}"

KEY_DIR="/etc/owrt-veil"
DEVICE_KEY="$KEY_DIR/device.key"
DEVICE_PUB="$KEY_DIR/device.pub"
HUB_PUB_FILE="$KEY_DIR/hub.pub"
CONFIG_FILE="/etc/config/owrtveil"
STATE_FILE="/tmp/owrt-veil/status.json"

umask 077
TMP="$(mktemp -d /tmp/owrt-veil-install.XXXXXX)"
cleanup() {
	rc=$?
	trap - EXIT INT TERM
	rm -rf "$TMP"
	exit "$rc"
}
trap cleanup EXIT
trap 'exit 1' INT TERM

# No shell xtrace: it could expose UCI tokens or key material.
info() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

truthy() {
	case "$1" in 1|yes|true|on|enabled) return 0 ;; *) return 1 ;; esac
}

uci_get() {
	local key default value
	key="$1"; default="$2"
	value="$(uci -q get "$key" 2>/dev/null || true)"
	[ -n "$value" ] && { printf '%s' "$value"; return 0; }
	printf '%s' "$default"
	return 0
}

run_step() {
	local label rc
	label="$1"; shift
	info "Step: $label"
	rc=0
	"$@" || rc=$?
	[ "$rc" = 0 ] || return "$rc"
	return 0
}

# ---------------------------------------------------------------------------
# Download (HTTPS-only; GitHub sources only in production)
# ---------------------------------------------------------------------------
fetch() {
	local url dst
	url="$1"; dst="$2"
	unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
	if command -v curl >/dev/null 2>&1; then
		curl -fsSL --connect-timeout 10 --max-time 120 --noproxy '*' --proto '=https' -o "$dst" "$url"
	elif command -v uclient-fetch >/dev/null 2>&1; then
		uclient-fetch -q -T 120 -O "$dst" "$url"
	elif command -v wget >/dev/null 2>&1; then
		wget -q -T 120 -O "$dst" "$url"
	else
		return 127
	fi
}

hex_to_bin() {
	# Portable hex -> binary (POSIX awk, no xxd/strtonum needed).
	printf '%s\n' "$1" | awk '{
		s = $0
		h = "0123456789abcdef"
		for (i = 1; i + 1 <= length(s); i += 2) {
			hi = index(h, tolower(substr(s, i, 1))) - 1
			lo = index(h, tolower(substr(s, i + 1, 1))) - 1
			if (hi < 0 || lo < 0) exit 1
			printf "%c", hi * 16 + lo
		}
	}'
}

is_hex64() {
	case "$1" in
		''|*[!0-9A-Fa-f]*) return 1 ;;
	esac
	[ "$(printf '%s' "$1" | wc -c)" = 64 ]
}

# ---------------------------------------------------------------------------
# Step 1: detect platform
# ---------------------------------------------------------------------------
platform_series=''
platform_arch=''
pkg_mgr=''
pkg_ext=''
pkg_arch=''

detect_platform() {
	platform_series='unknown'
	platform_arch='unknown'

	# OpenWrt 23/24/25 all still ship the legacy release file; read the
	# major.minor series and the target architecture from it.
	if [ -r "$RELEASE_FILE" ]; then
		platform_series="$(sed -n "s/^DISTRIB_RELEASE='\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p" "$RELEASE_FILE" | head -n1)"
		platform_arch="$(sed -n "s/^DISTRIB_ARCH='\([^']*\)'.*/\1/p" "$RELEASE_FILE" | head -n1)"
	fi
	[ -n "$platform_series" ] && [ "$platform_series" != unknown ] || platform_series='unknown'
	[ -n "$platform_arch" ] && [ "$platform_arch" != unknown ] || platform_arch='unknown'

	# apk-based builds (OpenWrt 25) also expose /etc/os-release with VERSION_ID;
	# fall back to it when the legacy release file is missing.
	if [ "$platform_series" = unknown ] && [ -r "$OS_RELEASE" ]; then
		platform_series="$(sed -n 's/^VERSION_ID=//p' "$OS_RELEASE" | head -n1 | tr -d "\"' " | cut -d. -f1-2)"
		[ -n "$platform_series" ] || platform_series='unknown'
	fi

	# Package manager by series (t25 rule): 23/24 -> opkg, 25 -> apk.
	# Fall back to the other manager when the preferred one is absent.
	have_opkg=0
	have_apk=0
	command -v opkg >/dev/null 2>&1 && have_opkg=1
	command -v apk  >/dev/null 2>&1 && have_apk=1
	major="${platform_series%%.*}"
	case "$major" in
		23|24)
			if [ "$have_opkg" = 1 ]; then
				pkg_mgr='opkg'
			elif [ "$have_apk" = 1 ]; then
				warn "OpenWrt $platform_series: opkg отсутствует, использую apk"
				pkg_mgr='apk'
			else
				die 'не найден пакетный менеджер (opkg/apk)'
			fi
			;;
		25)
			if [ "$have_apk" = 1 ]; then
				pkg_mgr='apk'
			elif [ "$have_opkg" = 1 ]; then
				warn "OpenWrt $platform_series: apk отсутствует, использую opkg"
				pkg_mgr='opkg'
			else
				die 'не найден пакетный менеджер (opkg/apk)'
			fi
			;;
		*)
			if [ "$have_apk" = 1 ]; then
				pkg_mgr='apk'
			elif [ "$have_opkg" = 1 ]; then
				pkg_mgr='opkg'
			else
				die 'не найден пакетный менеджер (opkg/apk)'
			fi
			;;
	esac

	case "$pkg_mgr" in
		apk)  pkg_ext='apk'; pkg_arch='noarch' ;;
		opkg) pkg_ext='ipk'; pkg_arch='all' ;;
	esac

	# Refine the reported architecture when the release file did not name one.
	if [ "$platform_arch" = unknown ]; then
		case "$pkg_mgr" in
			apk)  platform_arch="$(apk --print-arch 2>/dev/null || true)" ;;
			opkg) platform_arch="$(opkg print-architecture 2>/dev/null | awk '$1=="arch" && $2!="all" && $2!="noarch" && $3>=p {a=$2; p=$3} END {print a}')" ;;
		esac
		[ -n "$platform_arch" ] && [ "$platform_arch" != unknown ] || platform_arch='unknown'
	fi

	info "Платформа: OpenWrt $platform_series, $platform_arch, менеджер $pkg_mgr ($pkg_ext/$pkg_arch)"
	case "$platform_series" in
		23.*|24.*|25.*) ;;
		*) warn "неизвестная ветка OpenWrt '$platform_series'; пакет noarch, задай OWRT_VEIL_IPK_URL или OWRT_VEIL_IPK_FILE для загрузки" ;;
	esac
}

verify_runtime() {
	info 'Предпроверка среды (procd / ash / uci / менеджер пакетов):'
	if command -v procd >/dev/null 2>&1 || [ -x /sbin/procd ]; then
		info '  procd: есть'
	else
		warn '  procd: отсутствует (на реальном роутере обязателен; в SDK/контейнере служба не супервизится)'
	fi
	shell_is_ash=0
	[ -n "${ASH_VERSION:-}" ] && shell_is_ash=1
	case "$(readlink /bin/sh 2>/dev/null || true)" in *busybox*) shell_is_ash=1 ;; esac
	if [ "$shell_is_ash" = 1 ]; then
		info '  оболочка: BusyBox ash (/bin/sh)'
	else
		info '  оболочка: /bin/sh (не BusyBox ash)'
	fi
	if command -v uci >/dev/null 2>&1; then
		info '  uci: есть'
	else
		warn '  uci: отсутствует (конфигурация /etc/config/owrtveil недоступна)'
	fi
	info "  пакетный менеджер: $pkg_mgr ($pkg_ext/$pkg_arch)"
}

verify_deps() {
	info 'Проверка зависимостей (python3 + PyNaCl):'
	if command -v python3 >/dev/null 2>&1; then
		if python3 -c 'import nacl' >/dev/null 2>&1; then
			info '  python3 + PyNaCl: есть'
		else
			warn '  PyNaCl не импортируется: python3-pynacl не установлен; служба не запустится'
		fi
	else
		warn '  python3 отсутствует: python3-light не установлен; служба не запустится'
	fi
}

# ---------------------------------------------------------------------------
# Step 2: install package
# ---------------------------------------------------------------------------
install_package() {
	local pkg_file tag
	if [ -z "${IPK_FILE}${IPK_URL}${OWRT_VEIL_VERSION:-}${OWRT_VEIL_RELEASE:-}" ]; then
		fetch "$RAW_BASE/files/usr/lib/owrt-remote/veil.sh" "$TMP/veil.sh" || die 'не удалось скачать установщик нативного Veil'
		OWRT_VEIL_NO_SERVICE=1 sh "$TMP/veil.sh" install || die 'не удалось установить нативный Veil'
		case "$pkg_mgr" in
			opkg) opkg list-installed owrt-veil-c | grep -q '^owrt-veil-c - ' || die 'нативный Veil не установлен' ;;
			apk) apk info -e owrt-veil-c >/dev/null || die 'нативный Veil не установлен' ;;
		esac
		return
	fi
	OWRT_VEIL_VERSION="${OWRT_VEIL_VERSION:-1}"
	OWRT_VEIL_RELEASE="${OWRT_VEIL_RELEASE:-1}"
	pkg_file="$TMP/owrt-veil.$pkg_ext"
	if [ -n "$IPK_FILE" ]; then
		[ -f "$IPK_FILE" ] || die "OWRT_VEIL_IPK_FILE задан, но файл не найден: $IPK_FILE"
		cp "$IPK_FILE" "$pkg_file"
	else
		[ -n "$IPK_URL" ] || {
			# Release tag convention: first revision -> vVERSION, later -> vVERSION-rREVISION.
			if [ "$OWRT_VEIL_RELEASE" = 1 ]; then
				tag="v${OWRT_VEIL_VERSION}"
			else
				tag="v${OWRT_VEIL_VERSION}-r${OWRT_VEIL_RELEASE}"
			fi
			IPK_URL="${RELEASE_BASE}/${tag}/owrt-veil_${OWRT_VEIL_VERSION}-r${OWRT_VEIL_RELEASE}_openwrt-${platform_series}_${pkg_arch}.${pkg_ext}"
		}
		info "Скачиваю пакет: $IPK_URL"
		run_step "download-package" fetch "$IPK_URL" "$pkg_file" || \
			die "не удалось скачать пакет; убедись, что выпуск опубликован, или задай OWRT_VEIL_IPK_URL/OWRT_VEIL_IPK_FILE"
	fi
	[ -s "$pkg_file" ] || die "файл пакета пуст"

	case "$pkg_mgr" in
		opkg)
			run_step "opkg-update" opkg update || die "opkg update не удался (нужны доступные фиды прошивки)"
			run_step "opkg-install" opkg install "$pkg_file" || die "opkg install не удался (зависимости не форсируются)"
			;;
		apk)
			run_step "apk-update" apk update || die "apk update не удался"
			run_step "apk-add" apk add --allow-untrusted "$pkg_file" || die "apk add не удался"
			;;
		*) die "неизвестный пакетный менеджер" ;;
	esac
	verify_deps
}

# ---------------------------------------------------------------------------
# Step 3: create configuration
# ---------------------------------------------------------------------------
configure_veil() {
	# Resolve host / device id defaults from the agent if not provided.
	[ -n "$HUB_HOST" ] || HUB_HOST="$(uci_get owrtremote.main.vps_host '')"
	[ -n "$DEVICE_ID" ] || DEVICE_ID="$(uci_get owrtremote.main.router_id main)"
	[ -n "$HUB_HOST" ] || die "OWRT_VEIL_HUB_HOST не задан и owrtremote.main.vps_host пуст"

	[ -f "$CONFIG_FILE" ] || uci set owrtveil.main=veil
	uci -q get owrtveil.main >/dev/null 2>&1 || uci set owrtveil.main=veil
	uci set owrtveil.main.enabled="$ENABLED"
	uci set owrtveil.main.device_id="$DEVICE_ID"
	uci set owrtveil.main.hub_host="$HUB_HOST"
	uci set owrtveil.main.hub_port="$HUB_PORT"
	# Preserve operator-tuned timers/ports when already present; otherwise use
	# the package defaults from the conffile.
	uci commit owrtveil
	chmod 0600 "$CONFIG_FILE"
	info "Конфигурация: device_id=$DEVICE_ID hub=$HUB_HOST:$HUB_PORT enabled=$ENABLED"
}

# ---------------------------------------------------------------------------
# Step 4: create or import keys
# ---------------------------------------------------------------------------
install_hub_pub() {
	local src text
	src="$1"
	if [ -f "$src" ]; then
		if [ "$(wc -c < "$src")" = 32 ]; then
			cp "$src" "$HUB_PUB_FILE"
		else
			text="$(tr -d '\r\n ' < "$src")"
			is_hex64 "$text" || die "файл hub.pub должен быть 32 байта или 64 hex-символа"
			hex_to_bin "$text" > "$HUB_PUB_FILE"
		fi
	elif [ "${src#https://}" != "$src" ]; then
		info "Скачиваю доверенный ключ шлюза: $src"
		run_step "download-hub-pub" fetch "$src" "$TMP/hub.pub.dl" || die "не удалось скачать hub.pub"
		cp "$TMP/hub.pub.dl" "$HUB_PUB_FILE"
	elif is_hex64 "$src"; then
		hex_to_bin "$src" > "$HUB_PUB_FILE"
	else
		die "OWRT_VEIL_HUB_PUB должен быть путём к файлу, 64-hex строкой или https:// URL"
	fi
	chmod 0644 "$HUB_PUB_FILE"
	[ "$(wc -c < "$HUB_PUB_FILE")" = 32 ] || die "доверенный ключ шлюза должен быть ровно 32 байта"
}

provision_keys() {
	mkdir -p "$KEY_DIR"
	# Device key: import or generate (long-term Ed25519, mode 0600).
	if [ -n "$IMPORT_DEVICE_KEY" ]; then
		[ -f "$IMPORT_DEVICE_KEY" ] || die "OWRT_VEIL_IMPORT_DEVICE_KEY задан, но файл не найден"
		[ "$(wc -c < "$IMPORT_DEVICE_KEY")" = 32 ] || die "device.key должен быть 32 байта"
		cp "$IMPORT_DEVICE_KEY" "$DEVICE_KEY"
		chmod 0600 "$DEVICE_KEY"
		rm -f "$DEVICE_PUB"
	fi
	if [ -n "$IMPORT_DEVICE_PUB" ]; then
		[ -f "$IMPORT_DEVICE_PUB" ] || die "OWRT_VEIL_IMPORT_DEVICE_PUB задан, но файл не найден"
		[ "$(wc -c < "$IMPORT_DEVICE_PUB")" = 32 ] || die "device.pub должен быть 32 байта"
		cp "$IMPORT_DEVICE_PUB" "$DEVICE_PUB"
		chmod 0644 "$DEVICE_PUB"
	fi
	run_step "gen-keys" /usr/sbin/owrt-veil gen-keys >/dev/null || die "не удалось создать device.key"

	# Trusted gateway public key (hub.pub) must be provisioned explicitly.
	if [ -n "$HUB_PUB" ]; then
		install_hub_pub "$HUB_PUB"
	fi
	[ -s "$HUB_PUB_FILE" ] && [ "$(wc -c < "$HUB_PUB_FILE")" = 32 ] || \
		die "hub.pub не установлен: задай OWRT_VEIL_HUB_PUB (файл/hex/URL с ключом шлюза)"

	info "Ключи: device.key=$( [ -s "$DEVICE_KEY" ] && echo yes || echo no ) device.pub=$( [ -s "$DEVICE_PUB" ] && echo yes || echo no ) hub.pub=yes"
}

# ---------------------------------------------------------------------------
# Steps 5-8: enable, start, heartbeat, Hub confirmation
# ---------------------------------------------------------------------------
wait_state() {
	local want deadline state
	want="$1"; deadline="$2"
	while [ "$(date +%s)" -lt "$deadline" ]; do
		state="$(sed -n 's/.*"state":[[:space:]]*"\([^"]*\)".*/\1/p' "$STATE_FILE" 2>/dev/null | head -n1)"
		[ "$state" = "$want" ] && return 0
		sleep 1
	done
	return 1
}

start_and_wait() {
	run_step "service-enable" /etc/init.d/owrt-veil enable || die "не удалось включить службу"
	if /etc/init.d/owrt-veil running >/dev/null 2>&1; then
		run_step "service-restart" /etc/init.d/owrt-veil restart || die "не удалось перезапустить службу"
	else
		run_step "service-start" /etc/init.d/owrt-veil start || die "не удалось запустить службу"
	fi

	# Wait for the gateway handshake (online) before the heartbeat.
	info "Ожидаю online (handshake с гейтвеем, до 60с)..."
	deadline=$(( $(date +%s) + 60 ))
	if ! wait_state online "$deadline"; then
		warn "демон не перешёл в online за 60с (возможно, устройство не зарегистрировано на гейтвее)"
		return 1
	fi
	info "Демон в состоянии online."
	return 0
}

send_heartbeat() {
	[ -x /usr/sbin/owrt-remote ] || {
		warn "/usr/sbin/owrt-remote не найден: heartbeat агента (поле veil) недоступен"
		return 0
	}
	run_step "heartbeat" /usr/sbin/owrt-remote heartbeat rebind || {
		warn "heartbeat не прошёл (возможно, агент не настроен на Hub); veil-канал сам по себе работает"
		return 1
	}
	info "Heartbeat принят Hub (поле veil передано)."
	return 0
}

wait_hub_confirmation() {
	# Hub confirms the router only after a fresh heartbeat carries veil=online.
	local deadline
	deadline=$(( $(date +%s) + 30 ))
	while [ "$(date +%s)" -lt "$deadline" ]; do
		if [ -s /tmp/owrt-remote-heartbeat-last ] && grep -q 'reason=ok' /tmp/owrt-remote-heartbeat-last; then
			info "Подтверждение Hub: heartbeat reason=ok"
			return 0
		fi
		sleep 1
	done
	warn 'Hub не подтвердил heartbeat (reason=ok отсутствует)'
	return 1
}

# ---------------------------------------------------------------------------
# Step 9: final status
# ---------------------------------------------------------------------------
final_status() {
	info '---'
	info 'Итоговый статус:'
	if [ -x /usr/sbin/owrt-veil ]; then
		/usr/sbin/owrt-veil status
	else
		warn 'owrt-veil не установлен'
	fi
	if [ -x /usr/sbin/owrt-remote ]; then
		info '---'
		info 'Статус агента (veil_state из heartbeat):'
		/usr/sbin/owrt-remote status
		info '---'
		/usr/sbin/owrt-remote heartbeat-diagnostics
	fi
	info '---'
	if [ -x /usr/sbin/owrt-veil ] && [ "$(sed -n 's/.*"state":[[:space:]]*"\([^"]*\)".*/\1/p' "$STATE_FILE" 2>/dev/null | head -n1)" = online ]; then
		info 'OWRT Veil установлен и online. На Hub карточка роутера покажет Online после heartbeat.'
	else
		warn 'OWRT Veil не в состоянии online; проверь регистрацию устройства на гейтвее и hub.pub.'
	fi
}

# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
[ "$(id -u 2>/dev/null || echo 1)" = 0 ] || die 'нужны права root'
info 'OWRT Veil — официальная установка (9 шагов)'
detect_platform
verify_runtime
if truthy "$DETECT_ONLY"; then
	info 'Режим detect-only: платформа определена, установка не выполняется.'
	exit 0
fi
install_package
configure_veil
provision_keys
start_and_wait || warn 'сервис не вышел в online, но установка завершена; смотри итоговый статус'
send_heartbeat || true
wait_hub_confirmation || warn 'Hub не подтвердил heartbeat в течение 30с (проверь hub_url и токен агента)'
final_status
