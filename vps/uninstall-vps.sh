#!/bin/sh
set -u

APP_NAME="OWRT Hub"
STATE_DIR="${OWRT_REMOTE_STATE_DIR:-/var/lib/owrt-remote}"
PURGE="${PURGE:-1}"
REMOVE_XRAY="${REMOVE_XRAY:-0}"
XRAY_REMOVE_SCRIPT_URL="${XRAY_REMOVE_SCRIPT_URL:-https://github.com/XTLS/Xray-install/raw/main/install-release.sh}"
HUB_ENV="/etc/owrt-remote/hub.env"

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

stop_service() {
	name="$1"
	if command -v systemctl >/dev/null 2>&1; then
		$SUDO systemctl stop "$name" >/dev/null 2>&1 || true
		$SUDO systemctl disable "$name" >/dev/null 2>&1 || true
	fi
}

remove_ufw_rule() {
	port="$1"
	if command -v ufw >/dev/null 2>&1; then
		$SUDO ufw --force delete allow "$port/tcp" >/dev/null 2>&1 || true
	fi
}

# ---- ufw: какие порты закрывать --------------------------------------------
# Установщик открывает в ufw не фиксированный набор, а порты из hub.env
# (install.sh, шаг UFW): в managed/sni-mux — HTTP и HTTPS, в external —
# публичный порт VLESS (дефолт 8447), в none — порт панели (на приёмке в VM
# это был нестандартный 8089). Прежний захардкоженный список
# 80/443/8088/8443/8445 оставлял такое правило висеть после штатного
# uninstall, а отчёт перечислял не то, что закрыто (D12).
#
# Legacy-порты остаются в наборе: их открывали установки прежних версий, а
# hub.env после них может отсутствовать вовсе (старая установка или повторный
# uninstall) — тогда набор не должен оказаться пустым.
UFW_LEGACY_PORTS="80 443 8088 8443 8445"

# SSH в набор не входит осознанно. Установщик открывает SSH-порт первым, до
# включения ufw (install.sh, open_firewall), но снятие правила на SSH-порт
# может отрезать администратора от сервера. Правило SSH uninstall не трогает
# никогда, даже если порт панели в hub.env совпал с SSH-портом.
ssh_listen_ports() {
	# Тот же способ определения, что в установщике: закрывать надо ровно те
	# порты, которые он открывал, а не только 22.
	ports=""
	if command -v sshd >/dev/null 2>&1; then
		ports="$($SUDO sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' || true)"
	fi
	if [ -z "$ports" ] && command -v ss >/dev/null 2>&1; then
		ports="$($SUDO ss -Hlntp 2>/dev/null | awk '/sshd/ {n = $4; sub(/.*:/, "", n); print n}' || true)"
	fi
	[ -n "$ports" ] || ports="22"
	printf '%s\n' "$ports" | sed '/^$/d'
}

env_file_value() { # env_file_value <файл> <NAME>
	# Читается как текст, без исполнения файла — так же, как install.sh:
	# hub.env правит человек, а uninstall идёт от root, поэтому `source`/`eval`
	# чужого файла здесь недопустимы.
	file="$1"; name="$2"
	[ -s "$file" ] || return 0
	sed -n "s/^${name}=//p" "$file" | tail -n 1
}

numeric_port() { # numeric_port <значение> — только число, иначе пусто
	case "${1:-}" in
		'' | *[!0-9]*) printf '' ;;
		*) printf '%s' "$1" ;;
	esac
}

ufw_port_list() {
	# Порты hub.env плюс legacy-значения, каждый ровно один раз: 80/443 есть и
	# в файле (managed), и в legacy-списке, а `ufw --force delete allow` для
	# одного порта дважды — лишний шум в отчёте и в логе ufw.
	ports=""
	add_port() {
		case " $ports " in
			*" $1 "*) return 0 ;;
		esac
		ports="$ports $1"
	}
	ssh_ports=" $(ssh_listen_ports | tr '\n' ' ') "
	for name in OWRT_REMOTE_HTTP_PORT OWRT_REMOTE_HTTPS_PORT \
		OWRT_REMOTE_VLESS_PORT OWRT_REMOTE_VLESS_PUBLIC_PORT OWRT_REMOTE_PORT; do
		port="$(numeric_port "$(env_file_value "$HUB_ENV" "$name")")"
		[ -n "$port" ] || continue
		case "$ssh_ports" in
			*" $port "*) continue ;;
		esac
		add_port "$port"
	done
	for port in $UFW_LEGACY_PORTS; do
		case "$ssh_ports" in
			*" $port "*) continue ;;
		esac
		add_port "$port"
	done
	printf '%s' "$ports" | sed 's/^ *//'
}

close_ufw_ports() { # close_ufw_ports <список через пробел>
	closed=""
	for port in ${1:-}; do
		remove_ufw_rule "$port"
		closed="$closed $port"
	done
	UFW_CLOSED="$(printf '%s' "$closed" | sed 's/^ *//')"
}

ufw_ports_report() { # ufw_ports_report <список через пробел> — «80/tcp, 443/tcp»
	[ -n "${1:-}" ] || { printf 'нет правил'; return 0; }
	printf '%s' "$1" | sed 's/ /\/tcp, /g; s/$/\/tcp/'
}

remove_xray_binary() {
	if [ "$REMOVE_XRAY" != "1" ]; then
		return
	fi
	if ! command -v curl >/dev/null 2>&1; then
		warn "curl не найден, Xray binary не удален"
		return
	fi
	info "Удаляю Xray binary через официальный installer..."
	$SUDO bash -c "$(curl -fsSL "$XRAY_REMOVE_SCRIPT_URL")" @ remove >/dev/null 2>&1 || true
}

# Установщик маскирует чужой xray.service симлинком на /dev/null, а оригинал
# кладёт копией в /etc/owrt-remote (D4). Каталог сейчас будет удалён целиком,
# поэтому копию возвращаем на место до rm -rf: иначе маска останется, а
# возвращать будет нечего (`systemctl unmask` удаляет только линк). Чью маску
# снимать, решает маркер установщика: без маркера юнит мог замаскировать
# админ, и тогда его нельзя трогать.
restore_foreign_xray_unit() {
	unit="/etc/systemd/system/xray.service"
	backup="/etc/owrt-remote/xray.service.foreign"
	marker="/etc/owrt-remote/xray.service.mask"
	[ -r "$marker" ] || return 0
	marked_unit="$(sed -n 's/^unit=//p' "$marker" 2>/dev/null | sed -n 1p)"
	have_copy="$(sed -n 's/^copy=//p' "$marker" 2>/dev/null | sed -n 1p)"
	[ -n "$marked_unit" ] && unit="$marked_unit"
	if [ -L "$unit" ] && [ "$(readlink "$unit" 2>/dev/null)" = "/dev/null" ]; then
		$SUDO rm -f "$unit" || { warn "не смог снять маску с $unit"; return 0; }
		if [ "$have_copy" = "1" ] && [ -s "$backup" ]; then
			$SUDO cp -f "$backup" "$unit" || { warn "не смог вернуть $unit из $backup"; return 0; }
			$SUDO chmod 644 "$unit" >/dev/null 2>&1 || true
			info "Возвращён прежний xray.service официального установщика (копия: $backup)."
		else
			info "Маска снята с $unit: маскировал этот установщик, файл юнита остаётся за пакетом Xray."
		fi
		info "  Автозапуск: sudo systemctl daemon-reload && sudo systemctl enable --now xray"
	else
		info "xray.service не замаскирован этим установщиком — маскировку не трогаю."
	fi
}

main() {
	info "Удаляю $APP_NAME с VPS..."

	# Порты для ufw читаются здесь — ДО удаления каталога /etc/owrt-remote ниже.
	# После него hub.env уже нет, и в набор попали бы только legacy-порты:
	# установка в external (8447) или none (порт панели) оставила бы правила
	# открытыми, а отчёт перечислял бы не то, что закрыто (D12).
	ufw_ports="$(ufw_port_list)"

	stop_service owrt-remote
	stop_service owrt-remote-selector
	stop_service owrt-remote-xray
	restore_foreign_xray_unit

	$SUDO rm -f /etc/systemd/system/owrt-remote.service
	$SUDO rm -f /etc/systemd/system/owrt-remote-selector.service
	$SUDO rm -f /etc/systemd/system/owrt-remote-xray.service
	$SUDO rm -rf /etc/systemd/system/owrt-remote.service.d
	$SUDO rm -f /etc/letsencrypt/renewal-hooks/deploy/owrt-remote-restart.sh
	$SUDO rm -f /etc/nginx/conf.d/owrt-remote-map.conf
	$SUDO rm -f /etc/nginx/conf.d/owrt-remote-status.conf
	$SUDO rm -f /etc/nginx/modules-enabled/99-owrt-remote-stream.conf
	# Устаревшие файлы прежних установщиков: если они остались, nginx получает
	# дубли (второй default_server, второй stream на 443, второй блок на 9443).
	$SUDO rm -f /etc/nginx/conf.d/owrt-remote.conf
	$SUDO rm -f /etc/nginx/stream.d/owrt-remote.conf
	$SUDO rm -f /etc/nginx/conf.d/status-camouflage.conf
	$SUDO rmdir /etc/nginx/stream.d >/dev/null 2>&1 || true
	$SUDO rm -f /etc/nginx/sites-enabled/owrt-remote
	$SUDO rm -f /etc/nginx/sites-available/owrt-remote
	$SUDO rm -rf /opt/owrt-remote
	$SUDO rm -f /etc/xray/owrt-remote.json
	# hub.env переживал удаление и потом перетирал явное окружение следующей
	# установки (на живой VM переданный sni-mux превращался в managed из
	# файла). Остатки Hub в /etc/owrt-remote удаляются целиком.
	$SUDO rm -rf /etc/owrt-remote

	if [ "$PURGE" = "1" ]; then
		$SUDO rm -rf "$STATE_DIR"
	fi

	close_ufw_ports "$ufw_ports"

	remove_xray_binary

	if command -v systemctl >/dev/null 2>&1; then
		$SUDO systemctl daemon-reload >/dev/null 2>&1 || true
		$SUDO systemctl reset-failed owrt-remote owrt-remote-selector owrt-remote-xray >/dev/null 2>&1 || true
		$SUDO systemctl reload nginx >/dev/null 2>&1 || true
	fi

	info ""
	info "============================================================"
	info "$APP_NAME удален"
	info "============================================================"
	info "Удалено:"
	info "  /opt/owrt-remote"
	info "  /etc/systemd/system/owrt-remote.service"
	info "  /etc/systemd/system/owrt-remote-selector.service"
	info "  /etc/systemd/system/owrt-remote-xray.service"
	info "  /etc/systemd/system/owrt-remote.service.d"
	info "  /etc/letsencrypt/renewal-hooks/deploy/owrt-remote-restart.sh"
	info "  /etc/nginx/conf.d/owrt-remote-map.conf"
	info "  /etc/nginx/conf.d/owrt-remote-status.conf"
	info "  /etc/nginx/modules-enabled/99-owrt-remote-stream.conf"
	info "  /etc/nginx/sites-enabled/owrt-remote"
	info "  /etc/nginx/sites-available/owrt-remote"
	info "  /etc/owrt-remote (hub.env)"
	info "  /etc/xray/owrt-remote.json"
	if [ "$PURGE" = "1" ]; then
		info "  $STATE_DIR"
	else
		info "Оставлено:"
		info "  $STATE_DIR"
	fi
	info ""
	info "Порты ufw закрыты: $(ufw_ports_report "${UFW_CLOSED:-}")"
	info "SSH-порт в ufw не трогаю: снятие правила может отрезать доступ к серверу."
	if [ "$REMOVE_XRAY" != "1" ]; then
		info "Xray binary не удалялся. Чтобы удалить и его: REMOVE_XRAY=1"
	fi
	info "============================================================"
}

main "$@"
