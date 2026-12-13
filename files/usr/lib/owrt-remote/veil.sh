#!/bin/sh
# OWRT Veil — native C client install / upgrade / remove (OpenWrt router).
#
# This is the single router-side manager for the reserve management transport
# "OWRT Veil". It installs and updates the NATIVE package ``owrt-veil-c``
# (package/owrt-veil-c) through the real package manager (opkg/apk), never by
# hand-copying files. It supersedes the legacy Python client (package/owrt-veil)
# and migrates an existing Python install to the native binary while preserving
# the device registration and keys.
#
# Sources are GitHub-only: the release package and its SHA256SUMS come from
# https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download.
# Xray / Tachyon / WAN configuration is never modified.
#
# Subcommands (default: install):
#   detect        print "series arch manager ext" and exit (no changes)
#   install       install or upgrade the native owrt-veil-c package (idempotent)
#   remove        remove Veil, preserving the panel package and shared deps
#   status        print install/run status (no secrets)
#   space-check   print available/required and exit 0 only when sufficient
#   permissions   enforce 0600 config/keys and 0700 key dir
#
# Environment (secret-free):
#   OWRT_VEIL_VERSION         package version (default 1)
#   OWRT_VEIL_RELEASE         package release (default 4)
#   OWRT_VEIL_TAG             override release tag (default: the panel's own
#                             release tag, e.g. v202-r7 — Veil ships inside it)
#   OWRT_VEIL_PACKAGE_URL     override: full HTTPS URL of the .ipk/.apk
#   OWRT_VEIL_PACKAGE_FILE    offline override: already-staged package file
#   OWRT_VEIL_SHA256          override expected SHA256 (hex, for URL/file override)
#   OWRT_VEIL_DETECT_ONLY     "1": detect + verify runtime, then exit (preflight)
#   OWRT_VEIL_SKIP_SPACE      "1": skip the overlay/tmp space gate
#   OWRT_VEIL_ENABLED         service enabled flag (default 1)
#   OWRT_VEIL_NO_SERVICE      "1": install files but do not enable/start service
#   OWRT_VEIL_REMOVE_PURGE    "1": remove keys/config on remove (default: keep)
#
# Exit codes:
#   0   installed/upgraded, already current, or skipped with a clear reason
#   3   unsupported platform (no artifact resolved)
#   70  insufficient space (also reported as a readable message)

set -eu

export PATH="/bin:/sbin:/usr/bin:/usr/sbin:${PATH:-}"

RELEASE_BASE="${OWRT_VEIL_RELEASE_BASE:-https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download}"

OWRT_VEIL_VERSION="${OWRT_VEIL_VERSION:-1}"
OWRT_VEIL_RELEASE="${OWRT_VEIL_RELEASE:-4}"
OWRT_VEIL_TAG="${OWRT_VEIL_TAG:-}"
PACKAGE_URL="${OWRT_VEIL_PACKAGE_URL:-}"
PACKAGE_FILE="${OWRT_VEIL_PACKAGE_FILE:-}"
EXPECTED_SHA256="${OWRT_VEIL_SHA256:-}"
DETECT_ONLY="${OWRT_VEIL_DETECT_ONLY:-0}"
SKIP_SPACE="${OWRT_VEIL_SKIP_SPACE:-0}"
ENABLED="${OWRT_VEIL_ENABLED:-1}"
NO_SERVICE="${OWRT_VEIL_NO_SERVICE:-0}"
REMOVE_PURGE="${OWRT_VEIL_REMOVE_PURGE:-0}"

PKG_NATIVE="owrt-veil-c"
PKG_LEGACY="owrt-veil"
KEY_DIR="/etc/owrt-veil"
DEVICE_KEY="$KEY_DIR/device.key"
DEVICE_PUB="$KEY_DIR/device.pub"
HUB_PUB_FILE="$KEY_DIR/hub.pub"
CONFIG_FILE="/etc/config/owrtveil"

umask 077
TMP="$(mktemp -d "${TMPDIR:-/tmp}/owrt-veil-manager.XXXXXX")"
cleanup() {
	rc=$?
	trap - EXIT INT TERM
	rm -rf "$TMP"
	exit "$rc"
}
trap cleanup EXIT
trap 'exit 1' INT TERM

info() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

truthy() {
	case "$1" in 1|yes|true|on|enabled) return 0 ;; *) return 1 ;; esac
}

# ---------------------------------------------------------------------------
# Platform detection
# ---------------------------------------------------------------------------
series=''
arch=''
pkg_mgr=''
pkg_ext=''

detect_platform() {
	local release_file os_release have_opkg have_apk major
	series='unknown'
	arch='unknown'
	release_file="${OWRT_VEIL_RELEASE_FILE:-/etc/openwrt_release}"
	os_release="${OWRT_VEIL_OS_RELEASE:-/etc/os-release}"

	if [ -r "$release_file" ]; then
		series="$(sed -n "s/^DISTRIB_RELEASE='\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p" "$release_file" | head -n1)"
		arch="$(sed -n "s/^DISTRIB_ARCH='\([^']*\)'.*/\1/p" "$release_file" | head -n1)"
	fi
	[ -n "$series" ] && [ "$series" != unknown ] || series='unknown'
	[ -n "$arch" ] && [ "$arch" != unknown ] || arch='unknown'

	if [ "$series" = unknown ] && [ -r "$os_release" ]; then
		series="$(sed -n 's/^VERSION_ID=//p' "$os_release" | head -n1 | tr -d "\"' " | cut -d. -f1-2)"
		[ -n "$series" ] || series='unknown'
	fi

	have_opkg=0; have_apk=0
	command -v opkg >/dev/null 2>&1 && have_opkg=1
	command -v apk  >/dev/null 2>&1 && have_apk=1
	major="${series%%.*}"
	case "$major" in
		23|24)
			if [ "$have_opkg" = 1 ]; then pkg_mgr='opkg'
			elif [ "$have_apk" = 1 ]; then pkg_mgr='apk'
			else pkg_mgr='unknown'; fi
			;;
		25)
			if [ "$have_apk" = 1 ]; then pkg_mgr='apk'
			elif [ "$have_opkg" = 1 ]; then pkg_mgr='opkg'
			else pkg_mgr='unknown'; fi
			;;
		*)
			if [ "$have_apk" = 1 ]; then pkg_mgr='apk'
			elif [ "$have_opkg" = 1 ]; then pkg_mgr='opkg'
			else pkg_mgr='unknown'; fi
			;;
	esac
	case "$pkg_mgr" in
		apk)  pkg_ext='apk' ;;
		opkg) pkg_ext='ipk' ;;
		*)    pkg_ext='' ;;
	esac

	if [ "$arch" = unknown ]; then
		case "$pkg_mgr" in
			apk)  arch="$(apk --print-arch 2>/dev/null || true)" ;;
			opkg) arch="$(opkg print-architecture 2>/dev/null | awk '$1=="arch" && $2!="all" && $2!="noarch" && $3>=p {a=$2; p=$3} END {print a}')" ;;
		esac
		[ -n "$arch" ] && [ "$arch" != unknown ] || arch='unknown'
	fi
}

package_installed() {
	case "$pkg_mgr" in
		opkg) opkg list-installed "$1" 2>/dev/null | grep -Fq "$1" ;;
		apk)  apk info -e "$1" >/dev/null 2>&1 ;;
		*)    return 1 ;;
	esac
}

# installed_kind: native | legacy | '' (none)
installed_kind() {
	if package_installed "$PKG_NATIVE"; then printf 'native'; return; fi
	if package_installed "$PKG_LEGACY"; then printf 'legacy'; return; fi
	printf ''
}

# ---------------------------------------------------------------------------
# Download (HTTPS-only; GitHub sources only in production)
# ---------------------------------------------------------------------------
fetch() {
	local url dst
	url="$1"; dst="$2"
	unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
	if command -v curl >/dev/null 2>&1; then
		curl -fsSL --connect-timeout 10 --max-time 180 --noproxy '*' --proto '=https' -o "$dst" "$url"
	elif command -v uclient-fetch >/dev/null 2>&1; then
		uclient-fetch -q -T 180 -O "$dst" "$url"
	elif command -v wget >/dev/null 2>&1; then
		wget -q -T 180 -O "$dst" "$url"
	else
		return 127
	fi
}

sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum "$1" | awk '{print $1}'
	elif command -v openssl >/dev/null 2>&1; then
		openssl dgst -sha256 "$1" | awk '{print $NF}'
	else
		return 1
	fi
}

release_tag() {
	if [ -n "$OWRT_VEIL_TAG" ]; then
		printf '%s' "$OWRT_VEIL_TAG"
		return
	fi
	# Veil is published inside the panel's GitHub release. Read the panel's
	# version file (installed next to us) to pick the exact release tag,
	# e.g. v202-r7. The Veil package keeps its own identity (1-r4).
	if tag="$(panel_release_tag)"; then
		printf '%s' "$tag"
		return
	fi
	# Fallback for a standalone Veil release (only before the panel is staged).
	if [ "$OWRT_VEIL_RELEASE" = 1 ]; then
		printf 'v%s' "$OWRT_VEIL_VERSION"
	else
		printf 'v%s-r%s' "$OWRT_VEIL_VERSION" "$OWRT_VEIL_RELEASE"
	fi
}

panel_release_tag() {
	local file ver rel
	file="${OWRT_VEIL_PANEL_VERSION_FILE:-/usr/share/owrt-remote/panel-version}"
	[ -r "$file" ] || return 1
	ver="$(sed -n 's/^\([0-9][0-9]*\) \([0-9][0-9]*\)$/\1/p' "$file" | head -n1)"
	rel="$(sed -n 's/^\([0-9][0-9]*\) \([0-9][0-9]*\)$/\2/p' "$file" | head -n1)"
	[ -n "$ver" ] && [ -n "$rel" ] || return 1
	printf 'v%s-r%s' "$ver" "$rel"
}

# Resolve and verify the package. Sets pkg_path (local file) and, when known,
# verifies its SHA256 against the project's published checksums.
resolve_package() {
	local tag sums_url sums digest name asset_name actual

	if [ -n "$PACKAGE_FILE" ]; then
		[ -f "$PACKAGE_FILE" ] || die "OWRT_VEIL_PACKAGE_FILE задан, но файл не найден: $PACKAGE_FILE"
		pkg_path="$PACKAGE_FILE"
		actual="$(sha256_of "$pkg_path")" || die 'нет sha256sum/openssl для проверки пакета'
		if [ -n "$EXPECTED_SHA256" ]; then
			[ "$actual" = "$EXPECTED_SHA256" ] || die "SHA256 не совпал: ожидался $EXPECTED_SHA256, получен $actual"
		fi
		pkg_sha256="$actual"
		return 0
	fi

	if [ -n "$PACKAGE_URL" ]; then
		pkg_url="$PACKAGE_URL"
		pkg_path="$TMP/owrt-veil-c.$pkg_ext"
		info "Скачиваю пакет: $pkg_url"
		fetch "$pkg_url" "$pkg_path" || die "не удалось скачать пакет; задай OWRT_VEIL_PACKAGE_URL/OWRT_VEIL_PACKAGE_FILE"
		actual="$(sha256_of "$pkg_path")" || die 'нет sha256sum/openssl для проверки пакета'
		if [ -n "$EXPECTED_SHA256" ]; then
			[ "$actual" = "$EXPECTED_SHA256" ] || die "SHA256 не совпал: ожидался $EXPECTED_SHA256, получен $actual"
		fi
		pkg_sha256="$actual"
		return 0
	fi

	# Default: discover the exact asset and its SHA256 from the release's own
	# SHA256SUMS (the project's integrity mechanism for published packages).
	tag="$(release_tag)"
	sums_url="${RELEASE_BASE}/${tag}/SHA256SUMS"
	sums="$TMP/SHA256SUMS"
	info "Скачиваю контрольные суммы: $sums_url"
	fetch "$sums_url" "$sums" || { warn "SHA256SUMS недоступен ($sums_url). Выпуск, возможно, ещё не опубликован."; return 3; }
	[ -s "$sums" ] || { warn 'SHA256SUMS пуст.'; return 3; }

	# The published asset is qualified by OpenWrt series AND architecture:
	# owrt-veil-c_1-r4_openwrt-24.10_aarch64_cortex-a53.ipk. Match the exact
	# name so 23.05 and 24.10 artifacts can never collide for the same arch.
	asset_name=''; pkg_sha256=''
	wanted="${PKG_NATIVE}_${OWRT_VEIL_VERSION}-r${OWRT_VEIL_RELEASE}_openwrt-${series}_${arch}.${pkg_ext}"
	while read -r digest name; do
		[ -n "$name" ] || continue
		[ "${#digest}" = 64 ] || continue
		[ "$name" = "$wanted" ] || continue
		asset_name="$name"; pkg_sha256="$digest"; break
	done <"$sums"
	[ -n "$asset_name" ] || { warn "В SHA256SUMS не найден артефакт $wanted (series=$series arch=$arch ext=$pkg_ext)."; return 3; }

	pkg_url="${RELEASE_BASE}/${tag}/${asset_name}"
	pkg_path="$TMP/$asset_name"
	info "Скачиваю пакет: $pkg_url"
	fetch "$pkg_url" "$pkg_path" || { warn "не удалось скачать пакет: $pkg_url"; return 3; }
	actual="$(sha256_of "$pkg_path")" || die 'нет sha256sum/openssl для проверки пакета'
	[ "$actual" = "$pkg_sha256" ] || die "SHA256 не совпал: ожидался $pkg_sha256, получен $actual"
	return 0
}

# ---------------------------------------------------------------------------
# Space gate
# ---------------------------------------------------------------------------
overlay_free_kib() {
	df -kP 2>/dev/null | awk '
		NR == 1 { next }
		{
			mount = $NF
			avail = $(NF-2)
			total = $(NF-4)
			if (total !~ /^[0-9]+$/ || avail !~ /^[0-9]+$/) next
			score = 0
			if (mount == "/overlay" || mount == "/rom/overlay") score = 400
			else if (mount == "/") score = 300
			else if ($1 == "overlayfs:/overlay") score = 250
			else if (mount ~ /^\/overlay(\/|$)/) score = 200
			if (score > best) { best = score; best_avail = avail }
		}
		END { if (best > 0) print best_avail }
	'
}

tmp_free_kib() {
	df -kP "${TMPDIR:-/tmp}" 2>/dev/null | awk 'NR==2 && $4 ~ /^[0-9]+$/ {print $4}'
}

libsodium_present() {
	if command -v opkg >/dev/null 2>&1 && opkg list-installed libsodium 2>/dev/null | grep -Fq libsodium; then
		return 0
	fi
	if command -v apk >/dev/null 2>&1 && apk info -e libsodium >/dev/null 2>&1; then
		return 0
	fi
	return 1
}

space_check() {
	local pkg_kib libsodium_kib required overlay tmp_ tmp_req
	[ -s "${pkg_path:-}" ] || die 'space-check: пакет не разрешён'
	pkg_kib="$(( ($(wc -c <"$pkg_path") + 1023) / 1024 ))"
	libsodium_kib=0
	libsodium_present || libsodium_kib=512
	# Installed package + staged download + peak upgrade (old + new) + libsodium + margin.
	required="$(( pkg_kib * 3 + libsodium_kib + 256 ))"
	tmp_req="$(( pkg_kib * 2 + 128 ))"
	overlay="$(overlay_free_kib)"
	tmp_="$(tmp_free_kib)"
	info "Место: overlay free=${overlay:-unknown} КиБ, tmp free=${tmp_:-unknown} КиБ, требуется overlay=${required} КиБ, tmp=${tmp_req} КиБ (пакет ${pkg_kib} КиБ)"
	if [ -n "$overlay" ] && [ "$overlay" -lt "$required" ]; then
		warn "Недостаточно места в writable overlay для Veil: доступно ${overlay} КиБ, требуется ${required} КиБ. Veil пропущен."
		return 70
	fi
	if [ -n "$tmp_" ] && [ "$tmp_" -lt "$tmp_req" ]; then
		warn "Недостаточно места во временном хранилище для Veil: доступно ${tmp_} КиБ, требуется ${tmp_req} КиБ. Veil пропущен."
		return 70
	fi
	return 0
}

# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------
enforce_permissions() {
	[ ! -e "$KEY_DIR" ] || chmod 0700 "$KEY_DIR"
	[ ! -f "$DEVICE_KEY" ] || chmod 0600 "$DEVICE_KEY"
	[ ! -f "$DEVICE_PUB" ] || chmod 0644 "$DEVICE_PUB"
	[ ! -f "$HUB_PUB_FILE" ] || chmod 0644 "$HUB_PUB_FILE"
	[ ! -f "$CONFIG_FILE" ] || chmod 0600 "$CONFIG_FILE"
}

# ---------------------------------------------------------------------------
# Install / upgrade
# ---------------------------------------------------------------------------
verify_runtime() {
	info 'Предпроверка среды (procd / менеджер пакетов):'
	if command -v procd >/dev/null 2>&1 || [ -x /sbin/procd ]; then
		info '  procd: есть'
	else
		warn '  procd: отсутствует (на реальном роутере обязателен; в SDK/контейнере служба не супервизится)'
	fi
	info "  менеджер: $pkg_mgr ($pkg_ext), arch=$arch"
}

backup_keys() {
	local dst
	dst="$TMP/keys-backup"
	mkdir -p "$dst"
	[ ! -e "$KEY_DIR" ] || cp -a "$KEY_DIR" "$dst/" 2>/dev/null || true
	[ ! -f "$CONFIG_FILE" ] || cp -a "$CONFIG_FILE" "$dst/config" 2>/dev/null || true
	printf '%s' "$dst"
}

restore_keys_if_missing() {
	local dst
	dst="$1"
	[ -d "$dst" ] || return 0
	mkdir -p "$KEY_DIR"
	if [ ! -s "$DEVICE_KEY" ] && [ -s "$dst/owrt-veil/device.key" ]; then cp "$dst/owrt-veil/device.key" "$DEVICE_KEY"; fi
	if [ ! -s "$DEVICE_PUB" ] && [ -s "$dst/owrt-veil/device.pub" ]; then cp "$dst/owrt-veil/device.pub" "$DEVICE_PUB"; fi
	if [ ! -s "$HUB_PUB_FILE" ] && [ -s "$dst/owrt-veil/hub.pub" ]; then cp "$dst/owrt-veil/hub.pub" "$HUB_PUB_FILE"; fi
	if [ ! -s "$CONFIG_FILE" ] && [ -s "$dst/config" ]; then cp "$dst/config" "$CONFIG_FILE"; fi
}

service_was_running() {
	[ -x /etc/init.d/owrt-veil ] && /etc/init.d/owrt-veil running >/dev/null 2>&1
}

start_or_restart_service() {
	if truthy "$NO_SERVICE"; then
		info 'OWRT_VEIL_NO_SERVICE=1: служба не включается/не запускается.'
		return 0
	fi
	[ -x /etc/init.d/owrt-veil ] || { warn '/etc/init.d/owrt-veil отсутствует'; return 0; }
	if service_was_running; then
		/etc/init.d/owrt-veil restart >/dev/null 2>&1 || warn 'перезапуск службы не удался'
	else
		/etc/init.d/owrt-veil enable >/dev/null 2>&1 || warn 'включение службы не удалось'
		/etc/init.d/owrt-veil start >/dev/null 2>&1 || warn 'запуск службы не удался (проверь конфиг/ключи)'
	fi
}

run_install_cmd() {
	case "$pkg_mgr" in
		opkg) opkg update || warn 'opkg update не удался (нужны доступные фиды прошивки)'; opkg install "$pkg_path" ;;
		apk)  apk add --allow-untrusted "$pkg_path" ;;
		*) return 1 ;;
	esac
}

install_package() {
	local kind was_running backup rc
	kind="$(installed_kind)"
	was_running=0
	service_was_running && was_running=1

	# Migration from the legacy Python client: the native package declares
	# CONFLICTS:=owrt-veil / PROVIDES:=owrt-veil, so the legacy package must go
	# first. Keys and UCI config are runtime data (not package-owned) and survive,
	# but we back them up and restore defensively.
	if [ "$kind" = legacy ]; then
		info "Обнаружен Python-клиент ($PKG_LEGACY). Мигрирую на нативный $PKG_NATIVE (ключи и регистрация сохраняются)."
		backup="$(backup_keys)"
		if [ -x /etc/init.d/owrt-veil ]; then /etc/init.d/owrt-veil stop >/dev/null 2>&1 || true; fi
		case "$pkg_mgr" in
			opkg) opkg remove "$PKG_LEGACY" || die "не удалось удалить $PKG_LEGACY (рабочий Veil сохранён)" ;;
			apk)  apk del "$PKG_LEGACY" || die "не удалось удалить $PKG_LEGACY (рабочий Veil сохранён)" ;;
			*) die "неизвестный пакетный менеджер" ;;
		esac
		rc=0; run_install_cmd || rc=$?
		if [ "$rc" != 0 ]; then
			warn "установка $PKG_NATIVE не удалась (rc=$rc); возвращаю $PKG_LEGACY"
			case "$pkg_mgr" in
				opkg) opkg install "$PKG_LEGACY" >/dev/null 2>&1 || warn "не удалось вернуть $PKG_LEGACY" ;;
				apk)  apk add "$PKG_LEGACY" >/dev/null 2>&1 || warn "не удалось вернуть $PKG_LEGACY" ;;
			esac
			restore_keys_if_missing "$backup"
			[ "$was_running" = 1 ] && start_or_restart_service
			return 1
		fi
		restore_keys_if_missing "$backup"
		/usr/sbin/owrt-veil gen-keys >/dev/null 2>&1 || true
		enforce_permissions
		start_or_restart_service
		return 0
	fi

	# Fresh install or same-name upgrade (native -> native). opkg/apk keep the
	# old package on failure, so a working Veil is preserved automatically.
	rc=0; run_install_cmd || rc=$?
	if [ "$rc" != 0 ]; then
		warn "установка/обновление $PKG_NATIVE не удалось (rc=$rc); рабочий Veil сохранён"
		[ "$was_running" = 1 ] && start_or_restart_service
		return 1
	fi
	/usr/sbin/owrt-veil gen-keys >/dev/null 2>&1 || true
	enforce_permissions
	start_or_restart_service
	return 0
}

do_install() {
	local rc kind installed
	detect_platform
	verify_runtime
	if truthy "$DETECT_ONLY"; then
		info 'Режим detect-only: платформа определена, установка не выполняется.'
		return 0
	fi
	if [ "$pkg_mgr" = unknown ] || [ -z "$pkg_ext" ]; then
		warn "не найден пакетный менеджер (opkg/apk); Veil пропущен."
		return 0
	fi
	case "$series" in
		23.*|24.*|25.*) ;;
		*) warn "неподдерживаемая ветка OpenWrt '$series'; Veil пропущен."; return 0 ;;
	esac

	rc=0; resolve_package || rc=$?
	if [ "$rc" = 3 ]; then
		warn "артефакт Veil недоступен для series=$series arch=$arch ext=$pkg_ext; Veil пропущен."
		return 0
	fi
	[ "$rc" = 0 ] || die "не удалось разрешить пакет Veil (rc=$rc)"
	[ -s "$pkg_path" ] || die 'файл пакета пуст'

	if ! truthy "$SKIP_SPACE"; then
		rc=0; space_check || rc=$?
		[ "$rc" != 70 ] || return 0
	fi

	kind="$(installed_kind)"
	if [ "$kind" = native ]; then
		installed=""
		if command -v opkg >/dev/null 2>&1; then
			installed="$(opkg list-installed "$PKG_NATIVE" 2>/dev/null | awk '{print $3}')"
		elif command -v apk >/dev/null 2>&1; then
			installed="$(apk info "$PKG_NATIVE" 2>/dev/null | head -n1)"
		fi
		if [ -n "$installed" ] && [ "$installed" = "${OWRT_VEIL_VERSION}-r${OWRT_VEIL_RELEASE}" ]; then
			info "Veil уже установлен в целевой версии ($PKG_NATIVE $installed)."
			enforce_permissions
			return 0
		fi
	fi

	install_package
	info "Veil: установка/обновление завершено ($PKG_NATIVE)."
}

do_remove() {
	local kind pkg_to_remove
	detect_platform
	kind="$(installed_kind)"
	if [ -z "$kind" ]; then
		info 'Veil не установлен; удалять нечего.'
		return 0
	fi
	case "$kind" in
		native) pkg_to_remove="$PKG_NATIVE" ;;
		legacy) pkg_to_remove="$PKG_LEGACY" ;;
		*) die 'неизвестное состояние Veil' ;;
	esac
	if [ -x /etc/init.d/owrt-veil ]; then
		/etc/init.d/owrt-veil stop >/dev/null 2>&1 || true
		/etc/init.d/owrt-veil disable >/dev/null 2>&1 || true
	fi
	case "$pkg_mgr" in
		opkg) opkg remove "$pkg_to_remove" || die "не удалось удалить $pkg_to_remove" ;;
		apk)  apk del "$pkg_to_remove" || die "не удалось удалить $pkg_to_remove" ;;
		*) die 'неизвестный пакетный менеджер' ;;
	esac
	info "Veil удалён (пакет: $pkg_to_remove)."
	if truthy "$REMOVE_PURGE"; then
		rm -rf "$KEY_DIR" /tmp/owrt-veil
		rm -f "$CONFIG_FILE"
		info 'Ключи, регистрация и конфиг /etc/config/owrtveil удалены (PURGE).'
	else
		info 'Ключи и регистрация сохранены в /etc/owrt-veil/ и /etc/config/owrtveil. Удали их вручную при необходимости.'
	fi
	info 'Основной пакет панели (luci-app-owrt-remote) и общие зависимости (libsodium/libgcc) не удаляются.'
}

do_status() {
	local kind
	detect_platform
	info "Пакет: $PKG_NATIVE (целевая версия ${OWRT_VEIL_VERSION}-r${OWRT_VEIL_RELEASE})"
	info "Платформа: OpenWrt $series, $arch, менеджер $pkg_mgr ($pkg_ext)"
	kind="$(installed_kind)"
	info "Установлено: ${kind:-нет}"
	if [ -x /usr/sbin/owrt-veil ]; then
		/usr/sbin/owrt-veil status 2>/dev/null || true
	else
		warn 'owrt-veil не установлен'
	fi
	if [ -x /etc/init.d/owrt-veil ]; then
		/etc/init.d/owrt-veil status 2>/dev/null || true
	fi
	enforce_permissions 2>/dev/null || true
	info "Ключи: device.key=$( [ -s "$DEVICE_KEY" ] && echo yes || echo no ) device.pub=$( [ -s "$DEVICE_PUB" ] && echo yes || echo no ) hub.pub=$( [ -s "$HUB_PUB_FILE" ] && echo yes || echo no )"
}

do_space_check() {
	local rc
	detect_platform
	rc=0; resolve_package || rc=$?
	[ "$rc" = 0 ] || { warn 'пакет не разрешён; space-check недоступен'; exit "$rc"; }
	space_check
}

do_detect() {
	detect_platform
	printf '%s %s %s %s\n' "$series" "$arch" "$pkg_mgr" "$pkg_ext"
}

case "${1:-install}" in
	detect) do_detect ;;
	install) do_install ;;
	remove) do_remove ;;
	status) do_status ;;
	space-check) do_space_check ;;
	permissions) detect_platform >/dev/null 2>&1 || true; enforce_permissions; info 'Права Veil приведены к 0600/0700.' ;;
	*) echo "Usage: veil.sh [detect|install|remove|status|space-check|permissions]" >&2; exit 2 ;;
esac
