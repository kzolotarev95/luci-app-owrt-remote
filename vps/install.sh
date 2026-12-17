#!/bin/sh
# =============================================================================
# OWRT Hub — единый установщик серверной части (2.0.2, ветка 202-5)
#
#   Один вход: установка + конфигуратор + префлайт портов + HTTPS.
#   Реализует ТЗ "кастомные порты и выбор reverse-proxy" (PORT-CONFIG-DEV-SPEC):
#     - /etc/owrt-remote/hub.env — единый источник правды по портам и режимам;
#     - режимы TLS: managed | sni-mux | external | none;
#     - кастомные порты веб-панели, Xray и Reverse TLS;
#     - переиспользование чужого бинарника Xray (XRAY_MODE=reuse);
#     - префлайт занятых портов до записи конфигов;
#     - сниппет для внешнего reverse-proxy (X-Forwarded-For перезаписывается);
#     - Reality-ключи для sni-mux генерируются автоматически;
#     - камуфляжный сайт для sni-mux разворачивается из camouflage/.
#
#   Публичный репозиторий (откуда качаются артефакты Hub):
#     https://github.com/kzolotarev95/luci-app-owrt-remote
#
#   Быстрый старт (интерактивно):
#     curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install.sh" | sudo sh -s -- install
#
#   Неинтерактивно (всё из переменных окружения / hub.env):
#     sudo env \
#       OWRT_REMOTE_DOMAIN=hub.example.com \
#       OWRT_REMOTE_TLS_MODE=sni-mux \
#       OWRT_REMOTE_CAMO_DOMAIN=camouflage.example.com \
#       HUB_PASSWORD='...' \
#       HUB_CONFIRM=1 \
#       sh install.sh install
#
#   Подкоманды:
#     install     полная установка Hub (по умолчанию)
#     configure   перезаписать /etc/owrt-remote/hub.env (мастер или env)
#     preflight   только проверка портов выбранного режима
#     veil        установить/обновить Veil Gateway на существующем VPS (r8→r9)
#     migrate     догоняющая миграция: поставить только селектор версий на
#                 существующем VPS (r11-без-селектора), не трогая Hub/TLS/reality
#
#   vps/install-vps.sh остаётся совместимым именем для старых команд и
#   вызывает этот файл; второй установки в репозитории нет.
# =============================================================================

set -u

APP_NAME="OWRT Hub"
INSTALLER_VERSION="202-10"
RAW_BASE="${RAW_URL:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"
HUB_RELEASE_SOURCE="${HUB_RELEASE_SOURCE:-https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download}"
XRAY_INSTALL_SCRIPT_URL="${XRAY_INSTALL_SCRIPT_URL:-https://github.com/XTLS/Xray-install/raw/main/install-release.sh}"
STATE_DIR="${OWRT_REMOTE_STATE_DIR:-/var/lib/owrt-remote}"
HUB_ENV="/etc/owrt-remote/hub.env"
HUB_DIR="/opt/owrt-remote"
# Drop-in с сертификатом reverse TLS (устаревший источник): раньше его писала
# vps/enable-https.sh, теперь reverse TLS живёт в hub.env. transport_value
# читает его последним для совместимости со старыми установками.
REVERSE_TLS_DROP_IN="/etc/systemd/system/owrt-remote.service.d/reverse-tls.conf"

# ---- Учётные данные панели (первый вход) -----------------------------------
HUB_LOGIN="${HUB_LOGIN:-admin}"
HUB_PASSWORD="${HUB_PASSWORD:-}"
RESET_LOGIN="${RESET_LOGIN:-1}"
HUB_CONFIRM="${HUB_CONFIRM:-0}"
# AUTO_HTTPS=0 оставляет панель на HTTP и печатает ручную команду HTTPS.
AUTO_HTTPS="${AUTO_HTTPS:-1}"
# UFW: auto — открыть нужные порты и включить firewall (SSH открывается
# первым); keep — только правила, если ufw уже включён; off — не трогать ufw.
OWRT_REMOTE_UFW="${OWRT_REMOTE_UFW:-auto}"

if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi

info() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

apt_get() {
	if ! command -v apt-get >/dev/null 2>&1; then
		die "поддерживается Ubuntu/Debian с apt-get"
	fi
	$SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get \
		-o DPkg::Lock::Timeout=300 -o Acquire::Retries=2 \
		-o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 "$@"
}

need_cmd() { command -v "$1" >/dev/null 2>&1 || die "не найдена команда: $1"; }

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

xray_binary_path() {
	command -v xray 2>/dev/null || command -v /usr/local/bin/xray 2>/dev/null || command -v /usr/bin/xray 2>/dev/null || true
}

# ---- 1. hub.env: единый источник правды ------------------------------------
load_env_file() {
	[ -r "$HUB_ENV" ] || return 0
	# Явное окружение сильнее файла. Иначе hub.env прошлой установки перетирает
	# переданное значение: на живой VM `OWRT_REMOTE_TLS_MODE=sni-mux` в
	# окружении превращался в managed из файла, пережившего удаление
	# (VM-ACCEPT D7). `export -p` печатает значения в кавычках POSIX-шелла,
	# поэтому повторное применение безопасно и для паролей со спецсимволами.
	explicit="$(export -p 2>/dev/null |
		grep -E ' (OWRT_REMOTE_[A-Za-z0-9_]*|HUB_[A-Za-z0-9_]*|AUTO_HTTPS|RESET_LOGIN)=' || true)"
	# shellcheck disable=SC1090
	. "$HUB_ENV"
	[ -n "$explicit" ] || return 0
	eval "$explicit"
	# Какие имена файл пытался перекрыть, но победило окружение: печатаем
	# только имена — значения могут быть секретами (пароль панели).
	explicit_names=" $(printf '%s\n' "$explicit" |
		sed -n 's/^export \([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | tr '\n' ' ') "
	overridden=""
	for name in $(sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' "$HUB_ENV"); do
		case "$explicit_names" in
			*" $name "*) overridden="$overridden $name" ;;
		esac
	done
	[ -z "$overridden" ] || warn "hub.env: значения из окружения важнее файла:$overridden"
}

apply_mode_defaults() {
	# Режим присваивается здесь один раз, до первого чтения. Ниже он читается
	# без `:-`, а при `set -u` непустой переменной ещё не было: на чистой VM
	# без env `preflight` и `HUB_CONFIRM=1 install` падали на первом же чтении
	# с «OWRT_REMOTE_TLS_MODE: parameter not set» (VM-ACCEPT D1).
	OWRT_REMOTE_TLS_MODE="${OWRT_REMOTE_TLS_MODE:-managed}"
	# Порты TLS-терминатора панели и камуфляжа Reality присваиваются тоже здесь,
	# до выбора режима: enable_https() передаёт их в enable-https.sh без `:-` во
	# всех режимах, а дефолт стоял только в ветке sni-mux. На чистой VM
	# `install` с дефолтным managed падал на
	# «OWRT_REMOTE_PANEL_TLS_PORT: parameter not set» уже на шаге HTTPS и
	# оставлял установку наполовину: Hub жив, nginx не поставлен (VM-ACCEPT D3).
	OWRT_REMOTE_PANEL_TLS_PORT="${OWRT_REMOTE_PANEL_TLS_PORT:-8444}"
	OWRT_REMOTE_REALITY_CAMO_PORT="${OWRT_REMOTE_REALITY_CAMO_PORT:-9443}"
	# Дефолты подставляются по выбранному режиму, а не одним числом (ТЗ §5.5).
	case "$OWRT_REMOTE_TLS_MODE" in
		managed)
			OWRT_REMOTE_XRAY_LISTEN_PORT="${OWRT_REMOTE_XRAY_LISTEN_PORT:-8445}"
			OWRT_REMOTE_VLESS_PUBLIC_PORT="${OWRT_REMOTE_VLESS_PUBLIC_PORT:-$OWRT_REMOTE_XRAY_LISTEN_PORT}"
			OWRT_REMOTE_HTTP_PORT="${OWRT_REMOTE_HTTP_PORT:-80}"
			OWRT_REMOTE_HTTPS_PORT="${OWRT_REMOTE_HTTPS_PORT:-443}"
			;;
		sni-mux)
			OWRT_REMOTE_XRAY_LISTEN_PORT="${OWRT_REMOTE_XRAY_LISTEN_PORT:-8443}"
			OWRT_REMOTE_VLESS_PUBLIC_PORT="${OWRT_REMOTE_VLESS_PUBLIC_PORT:-443}"
			OWRT_REMOTE_HTTP_PORT="${OWRT_REMOTE_HTTP_PORT:-80}"
			OWRT_REMOTE_HTTPS_PORT="${OWRT_REMOTE_HTTPS_PORT:-443}"
			OWRT_REMOTE_REALITY_TARGET="${OWRT_REMOTE_REALITY_TARGET:-127.0.0.1:$OWRT_REMOTE_REALITY_CAMO_PORT}"
			;;
		external)
			OWRT_REMOTE_XRAY_LISTEN_PORT="${OWRT_REMOTE_XRAY_LISTEN_PORT:-8447}"
			OWRT_REMOTE_VLESS_PUBLIC_PORT="${OWRT_REMOTE_VLESS_PUBLIC_PORT:-$OWRT_REMOTE_XRAY_LISTEN_PORT}"
			OWRT_REMOTE_HTTP_PORT="${OWRT_REMOTE_HTTP_PORT:-}"
			OWRT_REMOTE_HTTPS_PORT="${OWRT_REMOTE_HTTPS_PORT:-}"
			;;
		none)
			OWRT_REMOTE_XRAY_LISTEN_PORT="${OWRT_REMOTE_XRAY_LISTEN_PORT:-8445}"
			OWRT_REMOTE_VLESS_PUBLIC_PORT="${OWRT_REMOTE_VLESS_PUBLIC_PORT:-$OWRT_REMOTE_XRAY_LISTEN_PORT}"
			OWRT_REMOTE_HTTP_PORT="${OWRT_REMOTE_HTTP_PORT:-}"
			OWRT_REMOTE_HTTPS_PORT="${OWRT_REMOTE_HTTPS_PORT:-}"
			;;
		*) die "OWRT_REMOTE_TLS_MODE должен быть managed|sni-mux|external|none" ;;
	esac
	OWRT_REMOTE_BIND="${OWRT_REMOTE_BIND:-127.0.0.1}"
	OWRT_REMOTE_PORT="${OWRT_REMOTE_PORT:-8088}"
	# Xray reverse: наружу слушает только sni-mux (за nginx stream); в остальных
	# режимах роутеры звонят на слушатель напрямую, поэтому 0.0.0.0.
	case "$OWRT_REMOTE_TLS_MODE" in
		sni-mux) OWRT_REMOTE_XRAY_LISTEN_HOST="${OWRT_REMOTE_XRAY_LISTEN_HOST:-127.0.0.1}" ;;
		*)       OWRT_REMOTE_XRAY_LISTEN_HOST="${OWRT_REMOTE_XRAY_LISTEN_HOST:-0.0.0.0}" ;;
	esac
	OWRT_REMOTE_XRAY_MODE="${OWRT_REMOTE_XRAY_MODE:-managed}"
	OWRT_REMOTE_XRAY_CONFIG="${OWRT_REMOTE_XRAY_CONFIG:-/etc/xray/owrt-remote.json}"
	OWRT_REMOTE_XRAY_SERVICE="${OWRT_REMOTE_XRAY_SERVICE:-owrt-remote-xray}"
	OWRT_REMOTE_REALITY_FINGERPRINT="${OWRT_REMOTE_REALITY_FINGERPRINT:-firefox}"
}

# HTTPS для managed/sni-mux терминируется nginx на стандартных портах: камуфляж
# и SNI-mux требуют публичные 80/443 (HTTP-01). Несовместимые значения ловим
# здесь, до записи конфигов, чтобы установка не «получилась наполовину».
check_tls_port_compatibility() {
	case "$OWRT_REMOTE_TLS_MODE" in
		managed|sni-mux)
			[ "$OWRT_REMOTE_HTTP_PORT" = "80" ] || die "в режиме $OWRT_REMOTE_TLS_MODE HTTP-порт фиксирован (80): ACME HTTP-01 и редирект отдаёт nginx. Для нестандартных портов используйте OWRT_REMOTE_TLS_MODE=external или none."
			[ "$OWRT_REMOTE_HTTPS_PORT" = "443" ] || die "в режиме $OWRT_REMOTE_TLS_MODE HTTPS-порт фиксирован (443): TLS-терминатор и SNI-mux слушают 443. Для нестандартных портов используйте OWRT_REMOTE_TLS_MODE=external или none."
			;;
		*) ;;
	esac
	# Один и тот же порт не может обслуживать панель и Xray-слушатель.
	[ "$OWRT_REMOTE_PORT" != "$OWRT_REMOTE_XRAY_LISTEN_PORT" ] || die "OWRT_REMOTE_PORT и OWRT_REMOTE_XRAY_LISTEN_PORT совпадают: панель и Xray разделяют порт."
}

write_hub_env() {
	$SUDO mkdir -p /etc/owrt-remote
	$SUDO tee "$HUB_ENV" >/dev/null <<EOF
# OWRT Hub — единый конфиг установки (генерируется vps/install.sh $INSTALLER_VERSION)
# Этот файл читает systemd (EnvironmentFile=-/etc/owrt-remote/hub.env) и сам Hub.
# Правки здесь применяются после: sudo systemctl restart owrt-remote owrt-remote-xray

# Режим TLS: managed | sni-mux | external | none (только установщик)
OWRT_REMOTE_TLS_MODE=${OWRT_REMOTE_TLS_MODE}
OWRT_REMOTE_DOMAIN=${OWRT_REMOTE_DOMAIN:-}
OWRT_REMOTE_CAMO_DOMAIN=${OWRT_REMOTE_CAMO_DOMAIN:-}
OWRT_REMOTE_PUBLIC_URL=${OWRT_REMOTE_PUBLIC_URL:-}
OWRT_REMOTE_ACME_EMAIL=${OWRT_REMOTE_ACME_EMAIL:-}

# Веб-панель (Hub)
OWRT_REMOTE_BIND=${OWRT_REMOTE_BIND}
OWRT_REMOTE_PORT=${OWRT_REMOTE_PORT}
OWRT_REMOTE_STATE_DIR=${STATE_DIR}

# Xray reverse transport
OWRT_REMOTE_VLESS_PORT=${OWRT_REMOTE_VLESS_PUBLIC_PORT}
OWRT_REMOTE_XRAY_LISTEN_HOST=${OWRT_REMOTE_XRAY_LISTEN_HOST}
OWRT_REMOTE_XRAY_LISTEN_PORT=${OWRT_REMOTE_XRAY_LISTEN_PORT}
OWRT_REMOTE_XRAY_MODE=${OWRT_REMOTE_XRAY_MODE}
OWRT_REMOTE_XRAY_BIN=${OWRT_REMOTE_XRAY_BIN:-}
OWRT_REMOTE_XRAY_CONFIG=${OWRT_REMOTE_XRAY_CONFIG}
OWRT_REMOTE_XRAY_SERVICE=${OWRT_REMOTE_XRAY_SERVICE}
OWRT_REMOTE_REVERSE_TRANSPORT=${OWRT_REMOTE_REVERSE_TRANSPORT:-tls}

# Reality (sni-mux)
OWRT_REMOTE_REALITY_SNI=${OWRT_REMOTE_REALITY_SNI:-}
OWRT_REMOTE_REALITY_PRIVATE_KEY=${OWRT_REMOTE_REALITY_PRIVATE_KEY:-}
OWRT_REMOTE_REALITY_PUBLIC_KEY=${OWRT_REMOTE_REALITY_PUBLIC_KEY:-}
OWRT_REMOTE_REALITY_SHORT_ID=${OWRT_REMOTE_REALITY_SHORT_ID:-}
OWRT_REMOTE_REALITY_FINGERPRINT=${OWRT_REMOTE_REALITY_FINGERPRINT:-firefox}
OWRT_REMOTE_REALITY_TARGET=${OWRT_REMOTE_REALITY_TARGET:-}
OWRT_REMOTE_REALITY_CAMO_PORT=${OWRT_REMOTE_REALITY_CAMO_PORT:-9443}

# HTTP/HTTPS (managed/sni-mux, nginx)
OWRT_REMOTE_HTTP_PORT=${OWRT_REMOTE_HTTP_PORT:-}
OWRT_REMOTE_HTTPS_PORT=${OWRT_REMOTE_HTTPS_PORT:-}
OWRT_REMOTE_PANEL_TLS_PORT=${OWRT_REMOTE_PANEL_TLS_PORT:-8444}

# external: готовый сертификат reverse-туннеля от вашего reverse-proxy
OWRT_REMOTE_REVERSE_TLS_CERT=${OWRT_REMOTE_REVERSE_TLS_CERT:-}
OWRT_REMOTE_REVERSE_TLS_KEY=${OWRT_REMOTE_REVERSE_TLS_KEY:-}
OWRT_REMOTE_REVERSE_TLS_SERVER_NAME=${OWRT_REMOTE_REVERSE_TLS_SERVER_NAME:-}

# Firewall (только установщик): auto | keep | off
OWRT_REMOTE_UFW=${OWRT_REMOTE_UFW}
EOF
	$SUDO chmod 600 "$HUB_ENV"
	info "Записан $HUB_ENV"
}

# ---- 2. Префлайт портов -----------------------------------------------------
port_conflict() { # port_conflict <port> — вернуть 0 если занят чужой службой
	port="$1"
	if command -v ss >/dev/null 2>&1; then
		# Только TCP (`-t`) и без заголовка (`-H`): с `-Hln` iproute2 6.1
		# (Ubuntu 24.04) печатает смешанный вывод tcp/udp/nl/u_str с колонкой
		# Netid, `awk '{print $4}'` берёт Send-Q вместо локального адреса, и
		# занятый порт объявлялся свободным (VM-ACCEPT D11).
		if $SUDO ss -Hltn 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]${port}$"; then
			return 0
		fi
	elif command -v lsof >/dev/null 2>&1; then
		if $SUDO lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
			return 0
		fi
	fi
	return 1
}

check_port() { # check_port <port> <назначение> — прервать при конфликте
	port="$1"; purpose="$2"
	[ -n "$port" ] || return 0
	port_conflict "$port" || return 0
	die "порт $port занят другой службой (нужен для: $purpose). Выбери свободный порт в hub.env."
}

# --- Диагностика nginx для sni-mux (до изменений) ----------------------------
# Проверяем, что к существующему nginx можно безопасно добавить stream-маршруты:
# нет чужого stream на 443 и нет конфликта SNI с прежними vhost. Запускается в
# preflight, то есть до установки пакетов и до записи конфигов.
sni_mux_nginx_conflicts() {
	[ -d /etc/nginx ] || return 0
	# Чужой stream-блок на 443 (уже существующий SNI-мультиплексор).
	foreign="$(grep -REl -- '^[[:space:]]*listen[[:space:]]+([^[:space:];]*:)?443([[:space:];]|$)' \
		/etc/nginx/modules-enabled /etc/nginx/stream.d 2>/dev/null |
		grep -v '/99-owrt-remote-stream.conf$' || true)"
	if [ -n "$foreign" ]; then
		die "Найден чужой stream-блок на 443 ($foreign). sni-mux не добавляет маршруты к существующему stream — остановка до изменений."
	fi
	# Конфликт SNI: домен панели/Reality уже обслуживается прежним vhost.
	names="$(grep -REh -- '^[[:space:]]*server_name[[:space:]]' \
		/etc/nginx/sites-enabled /etc/nginx/conf.d 2>/dev/null |
		sed -E 's/^[[:space:]]*server_name[[:space:]]+//; s/;[[:space:]]*$//; s/[[:space:]]*#.*$//' |
		tr ' ' '\n' | grep -v '^_' | grep -v '^$' | sort -u || true)"
	for domain in "${OWRT_REMOTE_DOMAIN:-}" "${OWRT_REMOTE_CAMO_DOMAIN:-}"; do
		[ -n "$domain" ] || continue
		for name in $names; do
			if [ "$name" = "$domain" ]; then
				die "Конфликт SNI: домен $domain уже обслуживается прежним nginx-vhost. Выберите другой домен; файлы Hub ещё не изменены."
			fi
		done
	done
}

preflight() {
	check_tls_port_compatibility
	case "$OWRT_REMOTE_TLS_MODE" in
		managed|sni-mux)
			check_port "$OWRT_REMOTE_HTTP_PORT" "ACME/HTTP"
			check_port "$OWRT_REMOTE_HTTPS_PORT" "публичный HTTPS"
			;;
		external|none) ;;
	esac
	check_port "$OWRT_REMOTE_XRAY_LISTEN_PORT" "слушатель Xray reverse"
	if [ "$OWRT_REMOTE_TLS_MODE" = "sni-mux" ]; then
		check_port "$OWRT_REMOTE_PANEL_TLS_PORT" "loopback TLS-терминатор панели"
		check_port "$OWRT_REMOTE_REALITY_CAMO_PORT" "камуфляжный сайт Reality"
		sni_mux_nginx_conflicts
	fi
	info "Префлайт портов: OK (режим ${OWRT_REMOTE_TLS_MODE})"
}

# ---- 3. Мастер configure ----------------------------------------------------
prompt() { # prompt <подсказка> <default> — читает с tty
	label="$1"; default="$2"
	printf '%s [%s]: ' "$label" "$default" >/dev/tty
	IFS= read -r value </dev/tty || value=""
	[ -n "$value" ] || value="$default"
	printf '%s\n' "$value"
}

configure_wizard() {
	if [ "$HUB_CONFIRM" = "1" ]; then
		info "Неинтерактивный режим (HUB_CONFIRM=1): беру значения из env/hub.env."
	elif ! (: </dev/tty) 2>/dev/null; then
		info "Терминал недоступен. Использую заданные параметры и стандартные значения."
		OWRT_REMOTE_DOMAIN="${OWRT_REMOTE_DOMAIN:-$(detect_public_vps_host)}"
	else
		info "Как открыть панель Hub?"
		info "  1. Настроить HTTPS на этом VPS (рекомендуется для первой установки)."
		info "  2. Использовать HTTPS и Reality на порту 443. Нужны два домена."
		info "  3. Использовать уже настроенный обратный прокси, например Caddy или Nginx Proxy Manager."
		info "  4. Открыть панель по HTTP для локальной проверки."
		default_mode=1
		case "${OWRT_REMOTE_TLS_MODE:-managed}" in
			sni-mux) default_mode=2 ;;
			external) default_mode=3 ;;
			none) default_mode=4 ;;
		esac
		case "$(prompt 'Выберите режим, Enter принимает значение в скобках' "$default_mode")" in
			1|managed) OWRT_REMOTE_TLS_MODE=managed ;;
			2|sni-mux) OWRT_REMOTE_TLS_MODE=sni-mux ;;
			3|external) OWRT_REMOTE_TLS_MODE=external ;;
			4|none) OWRT_REMOTE_TLS_MODE=none ;;
			*) die "Выберите режим от 1 до 4 и запустите установщик снова. Файлы Hub ещё не изменены." ;;
		esac
		case "$OWRT_REMOTE_TLS_MODE" in
			managed|sni-mux)
				info "Откройте в firewall провайдера TCP 80 для выдачи сертификата и TCP 443 для панели."
				info "Если используете домен, заранее направьте его DNS-записи на этот VPS."
				;;
		esac
		address_default="${OWRT_REMOTE_DOMAIN:-$(detect_public_vps_host)}"
		[ "$OWRT_REMOTE_TLS_MODE" != "sni-mux" ] || address_default="${OWRT_REMOTE_DOMAIN:-}"
		OWRT_REMOTE_DOMAIN="$(prompt 'Адрес панели без https:// и без пути' "$address_default")"
		case "$OWRT_REMOTE_TLS_MODE" in
			sni-mux)
				info "Укажите второй домен. Он тоже должен вести на этот VPS."
				OWRT_REMOTE_CAMO_DOMAIN="$(prompt 'Отдельный домен для Reality' "${OWRT_REMOTE_CAMO_DOMAIN:-}")"
				;;
		esac
	fi
	apply_mode_defaults
	if [ "$HUB_CONFIRM" != "1" ]; then
		case "${OWRT_REMOTE_DOMAIN:-}" in
			''|*/*|*:*|*[!A-Za-z0-9.-]*) die "Введите домен или публичный IPv4 без схемы, порта и пути." ;;
		esac
	fi
	if [ "$OWRT_REMOTE_TLS_MODE" = "sni-mux" ]; then
		# То же правило, что в enable-https.sh.
		for domain in "${OWRT_REMOTE_DOMAIN:-}" "${OWRT_REMOTE_CAMO_DOMAIN:-}"; do
			printf '%s\n' "$domain" | grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*$' ||
				die "Для SNI нужны два доменных имени"
		done
		[ "$OWRT_REMOTE_DOMAIN" != "$OWRT_REMOTE_CAMO_DOMAIN" ] || die "Для Reality нужны два разных домена."
	fi
}

# ---- 4. Базовые компоненты --------------------------------------------------
install_packages() {
	info "Обновляю индексы APT (при занятой блокировке ожидание до 300 секунд)..."
	apt_get update || die "Не удалось обновить индексы APT."
	info "Устанавливаю базовые пакеты..."
	apt_get install -y curl wget unzip python3 python3-venv openssh-client ca-certificates ufw openssl ||
		die "Не удалось установить базовые пакеты."
}

# ---- 5. Xray ---------------------------------------------------------------
take_over_foreign_xray_unit() {
	# Официальный установщик XTLS ставит и запускает свой xray.service со своим
	# /usr/local/etc/xray/config.json. Наш owrt-remote-xray запускает тот же
	# бинарник с нашим конфигом: два менеджера одного бинарника конкурируют за
	# порты и за /usr/local/etc/xray. Чужой юнит отключаю и маскирую; файл
	# остаётся, процедура возврата печатается в выводе.
	[ "$OWRT_REMOTE_XRAY_MODE" = "managed" ] || return 0
	command -v systemctl >/dev/null 2>&1 || return 0
	systemctl cat xray.service >/dev/null 2>&1 || return 0
	$SUDO systemctl disable --now xray >/dev/null 2>&1 || true
	unit="/etc/systemd/system/xray.service"
	backup="/etc/owrt-remote/xray.service.foreign"
	marker="/etc/owrt-remote/xray.service.mask"
	have_copy=0
	$SUDO mkdir -p /etc/owrt-remote
	# `systemctl mask` отказывается маскировать, когда файл юнита уже лежит в
	# /etc/systemd/system (официальный установщик кладёт туда обычный файл):
	# «Failed to mask unit: File ... already exists». Поэтому маскируем сами —
	# симлинком на /dev/null, ровно как это делает systemctl. Оригинал
	# сохраняем: без копии вернуть файл нечем, `systemctl unmask` удаляет
	# только симлинк. У пакетного юнита (симлинк в /lib/systemd/system) копия
	# не нужна: файл восстанавливается из пакета.
	if [ -f "$unit" ] && [ ! -L "$unit" ]; then
		if $SUDO cp -f "$unit" "$backup"; then
			$SUDO chmod 644 "$backup" >/dev/null 2>&1 || true
			have_copy=1
		else
			warn "не смог сохранить оригинал $unit в $backup"
		fi
	fi
	# Успех проверяется по факту: маской считается только линк на /dev/null.
	if $SUDO ln -sf /dev/null "$unit" 2>/dev/null && [ -L "$unit" ] &&
		[ "$(readlink "$unit" 2>/dev/null)" = "/dev/null" ]; then
		$SUDO systemctl daemon-reload >/dev/null 2>&1 || true
		# Маркер переживает перезагрузку и нужен uninstall: без него снять нашу
		# маску с пакетного юнита нечем (файла оригинала нет), а чужую маску
		# админа трогать нельзя. В маркере только путь юнита и признак копии.
		printf 'unit=%s\ncopy=%s\n' "$unit" "$have_copy" |
			$SUDO tee "$marker" >/dev/null 2>&1 ||
			warn "не смог записать маркер маски $marker: uninstall не отличит нашу маску от админской"
		info "Штатный xray.service официального установщика отключён и замаскирован: Xray управляет только ${OWRT_REMOTE_XRAY_SERVICE}."
		if [ "$have_copy" = "1" ]; then
			info "Вернуть штатный юнит: sudo rm -f $unit && sudo cp $backup $unit && sudo systemctl daemon-reload && sudo systemctl enable --now xray"
		else
			info "Вернуть штатный юнит: sudo rm -f $unit && sudo systemctl daemon-reload && sudo systemctl enable --now xray"
		fi
	else
		warn "не смог замаскировать xray.service ($unit): два юнита Xray могут конкурировать за конфиг и порты"
	fi
}

install_xray() {
	case "$OWRT_REMOTE_XRAY_MODE" in
		reuse)
			bin="${OWRT_REMOTE_XRAY_BIN:-$(xray_binary_path)}"
			[ -n "$bin" ] || die "OWRT_REMOTE_XRAY_MODE=reuse, но бинарник Xray не найден. Укажи OWRT_REMOTE_XRAY_BIN."
			[ -x "$bin" ] || die "бинарник Xray не исполняемый: $bin"
			OWRT_REMOTE_XRAY_BIN="$bin"
			info "Переиспользую Xray: $bin"
			if command -v systemctl >/dev/null 2>&1 && systemctl cat xray.service >/dev/null 2>&1; then
				warn "рядом есть чужой xray.service: в режиме reuse его не маскирую, проверь, что он не держит порты Hub"
			fi
			;;
		managed)
			if [ -z "$(xray_binary_path)" ]; then
				info "Ставлю Xray на VPS..."
				$SUDO bash -c "$(curl -fsSL "$XRAY_INSTALL_SCRIPT_URL")" @ install \
					|| warn "Xray не поставился автоматически; панель продолжит работу, Xray можно поставить позже."
			fi
			take_over_foreign_xray_unit
			;;
		*) die "OWRT_REMOTE_XRAY_MODE должен быть managed|reuse" ;;
	esac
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

install_hub_release() {
	# Подписанный комплект Hub берётся из releases/latest/download — ровно тот
	# же источник и та же политика версий, что у обновления из панели.
	# Верификатор hub_release.py и доверенный ключ — bootstrap-файлы установщика
	# из main: они не входят в подписанный комплект и заменяются только
	# установщиком, поэтому их источник остаётся на GitHub main.
	cache_bust="$(date +%s)"
	$SUDO wget -O /opt/owrt-remote/hub_release.py "$RAW_BASE/vps/hub_release.py?v=$cache_bust" || die "не удалось загрузить проверку подписанных релизов"
	$SUDO wget -O /opt/owrt-remote/update-public-key.pem "$RAW_BASE/vps/update-public-key.pem?v=$cache_bust" || die "не удалось загрузить доверенный ключ подписи"
	hub_release_id="$($SUDO python3 - /opt/owrt-remote/hub_release.py /opt/owrt-remote/update-public-key.pem /opt/owrt-remote "$HUB_RELEASE_SOURCE" <<'PY'
import importlib.util
import pathlib
import re
import sys

verifier_path, key_path, target_dir, source = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
spec = importlib.util.spec_from_file_location('owrt_signed_release', verifier_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

# download() скачивает hub-release.json/.sig, проверяет Ed25519-подпись
# доверенным ключом и sha256 каждого файла — то же, что делает обновление
# панели. Возвращает байты строго одной опубликованной ревизии.
files, manifest, signature, info = module.download(source=source, public_key=key_path, minimum_sequence=0)
hub_source = files['owrt-remote-hub.py']
version_match = re.search(rb'appBannerVersion[^>]*>(v[0-9]+)', hub_source)
if not version_match:
    raise SystemExit('В сборке не указана версия панели')
release_match = re.search(rb'(?m)^HUB_PACKAGE_RELEASE\s*=[ \t]*([1-9][0-9]*)[ \t]*(?:#.*)?\r?$', hub_source)
release = int(release_match.group(1)) if release_match else 1
version_text = version_match.group(1).decode('ascii')
if int(version_text[1:]) * 10000 + release != info['sequence']:
    raise SystemExit('Версия или ревизия сборки не соответствует подписанному манифесту')

target = pathlib.Path(target_dir)
for name, data in files.items():
    destination = target / name
    destination.write_bytes(data)
    destination.chmod(0o755 if name == 'owrt-remote-hub.py' else 0o644)

print('%s %s' % (version_text, release))
PY
	)" || die "не удалось загрузить и проверить подписанный комплект Hub"
	[ -n "$hub_release_id" ] || die "не удалось определить версию установленного Hub"
	HUB_INSTALLED_VERSION="$(printf '%s\n' "$hub_release_id" | awk '{print $1}')"
	HUB_INSTALLED_RELEASE="$(printf '%s\n' "$hub_release_id" | awk '{print $2}')"
	info "Установлен подписанный комплект Hub: $HUB_INSTALLED_VERSION-r$HUB_INSTALLED_RELEASE"
}

install_files() {
	cache_bust="$(date +%s)"
	$SUDO mkdir -p /opt/owrt-remote/static "$STATE_DIR" /etc/xray
	install_hub_release
	# Служебные файлы установщика (не входят в подписанный комплект) — из main.
	$SUDO wget -O /opt/owrt-remote/hub_extensions.py "$RAW_BASE/vps/hub_extensions.py?v=$cache_bust" || die "не удалось загрузить hub_extensions.py"
	$SUDO wget -O /opt/owrt-remote/owrt-remote-run.sh "$RAW_BASE/vps/owrt-remote-run.sh?v=$cache_bust"
	$SUDO wget -O /etc/systemd/system/owrt-remote.service "$RAW_BASE/vps/owrt-remote.service?v=$cache_bust"
	# Селектор версий — независимый bootstrap-сервис (не входит в подписанный
	# комплект релиза): переживает установку/откат любой версии Hub, включая
	# старые релизы без собственного селектора.
	$SUDO wget -O /opt/owrt-remote/hub_selector.py "$RAW_BASE/vps/hub_selector.py?v=$cache_bust" || die "не удалось загрузить селектор версий"
	$SUDO wget -O /etc/systemd/system/owrt-remote-selector.service "$RAW_BASE/vps/owrt-remote-selector.service?v=$cache_bust" || die "не удалось загрузить юнит селектора версий"
	# Статический виджет селектора (JS/CSS): инжектируется nginx в HTML
	# дашборда и не зависит от релизного файла Hub.
	$SUDO wget -O /opt/owrt-remote/hub-selector-widget.js "$RAW_BASE/vps/hub-selector-widget.js?v=$cache_bust" || die "не удалось загрузить виджет селектора версий (js)"
	$SUDO wget -O /opt/owrt-remote/hub-selector-widget.css "$RAW_BASE/vps/hub-selector-widget.css?v=$cache_bust" || die "не удалось загрузить виджет селектора версий (css)"
	$SUDO wget -O /opt/owrt-remote/enable-https.sh "$RAW_BASE/vps/enable-https.sh?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon.ico "$RAW_BASE/vps/static/favicon.ico?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon-32.png "$RAW_BASE/vps/static/favicon-32.png?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon-192.png "$RAW_BASE/vps/static/favicon-192.png?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/favicon-512.png "$RAW_BASE/vps/static/favicon-512.png?v=$cache_bust"
	$SUDO wget -O /opt/owrt-remote/static/apple-touch-icon.png "$RAW_BASE/vps/static/apple-touch-icon.png?v=$cache_bust"
	$SUDO chmod +x /opt/owrt-remote/owrt-remote-hub.py /opt/owrt-remote/owrt-remote-run.sh /opt/owrt-remote/enable-https.sh
}

install_python_deps() {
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
	xray_bin="$(xray_binary_path)"
	[ -n "$xray_bin" ] || return 0
	getent group xray >/dev/null || $SUDO groupadd --system xray
	id -u xray >/dev/null 2>&1 || $SUDO useradd --system --gid xray --no-create-home --shell /usr/sbin/nologin xray
	$SUDO tee /opt/owrt-remote/prepare-xray-runtime.py >/dev/null <<'PY'
import json
import os
from pathlib import Path
import sys
import tempfile

# Пути переопределяются только для проверок вне установки; в юните всегда
# используются дефолты (OWRT_REMOTE_XRAY_CONFIG из hub.env пишется в
# ConditionPathExists и ExecStart при установке).
source = Path(os.environ.get("OWRT_REMOTE_XRAY_CONFIG") or "/etc/xray/owrt-remote.json")
target = Path(os.environ.get("OWRT_REMOTE_XRAY_RUNTIME") or "/run/owrt-remote-xray/owrt-remote.json")


def fail(reason):
    """Чистое падение без traceback: юнит не уходит в цикл рестартов."""
    print("OWRT-XRAY-CONFIG: " + reason, file=sys.stderr)
    raise SystemExit(2)


try:
    config = json.loads(source.read_bytes())
except FileNotFoundError:
    fail("%s отсутствует: конфиг Xray ещё не сгенерирован. Для reverse TLS нужен доверенный сертификат; "
         "сгенерировать вручную: sudo /opt/owrt-remote/owrt-remote-run.sh render-xray --out %s" % (source, source))
except (OSError, ValueError) as error:
    fail("%s не читается как JSON (%s)" % (source, error))
for inbound in config.get("inbounds", []):
    tls = inbound.get("streamSettings", {}).get("tlsSettings", {})
    for certificate in tls.get("certificates", []):
        for name in ("certificate", "key"):
            filename = certificate.pop(name + "File", None)
            if not filename:
                continue
            try:
                certificate[name] = Path(filename).read_text(encoding="ascii").splitlines()
            except OSError as error:
                fail("сертификат reverse TLS не читается: %s (%s). Проверь OWRT_REMOTE_REVERSE_TLS_CERT/KEY "
                     "и перегенерируй конфиг: sudo /opt/owrt-remote/owrt-remote-run.sh render-xray --out %s"
                     % (filename, error, source))

try:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent)
except OSError as error:
    fail("нет доступа к %s (%s)" % (target.parent, error))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(config, output)
        # grp/pwd нужны только здесь: на путях отказа (нет конфига или
        # сертификата) скрипт обязан падать без посторонних импортов.
        import grp
        import pwd
        os.fchown(output.fileno(), pwd.getpwnam("xray").pw_uid, grp.getgrnam("xray").gr_gid)
    os.replace(temporary, target)
finally:
    Path(temporary).unlink(missing_ok=True)
PY
	$SUDO tee "/etc/systemd/system/${OWRT_REMOTE_XRAY_SERVICE}.service" >/dev/null <<EOF
[Unit]
Description=OpenWrt Remote Xray Reverse
After=network-online.target
Wants=network-online.target
# Конфиг Xray появляется только после выдачи доверенного сертификата reverse
# TLS. Без него юнит не запускается вообще (Condition) вместо цикла рестартов.
ConditionPathExists=$OWRT_REMOTE_XRAY_CONFIG
# Явный предел попыток: даже при ошибке внутри xray цикл не бесконечен.
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=simple
# Drop до не-root. Конфиг 0600 root копируется в /run root-ExecStartPre (+),
# процесс читает только свою private-копию под xray:xray.
User=xray
Group=xray
RuntimeDirectory=owrt-remote-xray
RuntimeDirectoryMode=0700
ExecStartPre=+/usr/bin/python3 /opt/owrt-remote/prepare-xray-runtime.py
ExecStart=$xray_bin run -config /run/owrt-remote-xray/owrt-remote.json
Restart=on-failure
RestartSec=3
# Код 2 = «нет валидного конфига» (prepare-xray-runtime.py объясняет причину).
# Такой отказ не лечится рестартом, поэтому не повторяем его.
RestartPreventExitStatus=2
# Все inbounds >1024, CAP_NET_BIND_SERVICE не нужен.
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
	$SUDO systemctl enable "$OWRT_REMOTE_XRAY_SERVICE" >/dev/null 2>&1 || true
}

# ---- 6. Reality-ключи и камуфляж (sni-mux) ---------------------------------
generate_reality_keys() {
	# Бинарник нужен только для генерации. Явная пара ключей (env или hub.env)
	# обязана работать и без Xray: иначе `configure`/`install` в sni-mux падал
	# на машине без Xray, хотя ключи уже заданы (VM-ACCEPT D6, остаток).
	if [ -z "${OWRT_REMOTE_REALITY_PRIVATE_KEY:-}" ] || [ -z "${OWRT_REMOTE_REALITY_PUBLIC_KEY:-}" ]; then
		bin="$(xray_binary_path)"
		[ -n "$bin" ] || die "нет ключей Reality и нет бинарника Xray: передайте OWRT_REMOTE_REALITY_PRIVATE_KEY/OWRT_REMOTE_REALITY_PUBLIC_KEY (env или hub.env) или поставьте Xray"
		info "Генерирую пару ключей Reality (xray x25519)..."
		# stderr не глотаем (раньше причина отказа исчезала), но сам вывод
		# x25519 в лог не идёт: там приватный ключ.
		err_file="$(mktemp 2>/dev/null || printf '%s' /tmp/owrt-x25519.$$)"
		pair="$($SUDO "$bin" x25519 2>"$err_file" || true)"
		# Xray 26.x печатает «PrivateKey:» и «Password (PublicKey):», прежние
		# версии — «Private key:» / «Public key:». Оба формата принимаются:
		# иначе ключи оставались пустыми при живом x25519 (VM-ACCEPT D8).
		OWRT_REMOTE_REALITY_PRIVATE_KEY="$(printf '%s\n' "$pair" |
			sed -n -e 's/^Private[[:space:]]*[Kk]ey:[[:space:]]*//p')"
		OWRT_REMOTE_REALITY_PUBLIC_KEY="$(printf '%s\n' "$pair" |
			sed -n -e 's/^Public[[:space:]]*[Kk]ey:[[:space:]]*//p' \
				-e 's/^Password (PublicKey):[[:space:]]*//p')"
		if [ -z "$OWRT_REMOTE_REALITY_PRIVATE_KEY" ] || [ -z "$OWRT_REMOTE_REALITY_PUBLIC_KEY" ]; then
			if [ -s "$err_file" ]; then
				warn "xray x25519 (stderr):"
				sed -n '1,5p' "$err_file" >&2 || true
			fi
			rm -f "$err_file" 2>/dev/null || true
			die "не удалось сгенерировать Reality-ключи: разбор вывода xray x25519 дал пустые ключи (см. stderr выше)"
		fi
		rm -f "$err_file" 2>/dev/null || true
	fi
	[ -n "${OWRT_REMOTE_REALITY_SHORT_ID:-}" ] || OWRT_REMOTE_REALITY_SHORT_ID="$(openssl rand -hex 8)"
	OWRT_REMOTE_REALITY_SNI="${OWRT_REMOTE_REALITY_SNI:-$OWRT_REMOTE_CAMO_DOMAIN}"
	info "Reality: sni=$OWRT_REMOTE_REALITY_SNI shortId=$OWRT_REMOTE_REALITY_SHORT_ID"
}

# nginx для sni-mux отдаёт камуфляж из /var/www/owrt-remote-status
# (этот же путь использует vps/enable-https.sh); контент берём из camouflage/.
install_camouflage_site() {
	root="/var/www/owrt-remote-status"
	$SUDO mkdir -p "$root"
	cache_bust="$(date +%s)"
	for asset in index.html history.html robots.txt sitemap.xml 404.html favicon.svg favicon.ico favicon.png; do
		if ! $SUDO wget -q -O "$root/$asset" "$RAW_BASE/camouflage/$asset?v=$cache_bust"; then
			warn "камуфляж: не удалось загрузить camouflage/$asset"
		fi
	done
	[ -s "$root/index.html" ] || die "камуфляж: не удалось развернуть camouflage/index.html"
	$SUDO chmod 644 "$root/index.html" "$root/history.html" "$root/robots.txt" "$root/sitemap.xml" "$root/404.html" "$root/favicon.svg" "$root/favicon.ico" "$root/favicon.png" 2>/dev/null || true
	info "Камуфляжный сайт развёрнут: $root"
}

# ---- 7. Режимы TLS ----------------------------------------------------------
# HTTPS для managed и sni-mux выполняет проверенный vps/enable-https.sh: он
# выпускает сертификат (включая IP-сертификаты), откатывает nginx при сбое и
# выставляет Reverse TLS (OWRT_REMOTE_REVERSE_TLS_*) для транспорта роутеров.
enable_https() {
	[ "$AUTO_HTTPS" = "1" ] || { warn "HTTPS пропущен: AUTO_HTTPS=0. Панель остаётся на http://${OWRT_REMOTE_BIND}:${OWRT_REMOTE_PORT}."; return 0; }
	[ -x /opt/owrt-remote/enable-https.sh ] || { warn "HTTPS пропущен: /opt/owrt-remote/enable-https.sh не найден"; return 0; }
	info "Включаю HTTPS/SSL (${OWRT_REMOTE_TLS_MODE})..."
	# Порты передаются явно: enable-https.sh ставит их в nginx, и они обязаны
	# совпадать с hub.env, иначе SNI-маршрут ведёт в чужой порт.
	if ! $SUDO env RAW_URL="$RAW_BASE" \
		OWRT_REMOTE_HTTP_PORT="$OWRT_REMOTE_HTTP_PORT" \
		OWRT_REMOTE_HTTPS_PORT="$OWRT_REMOTE_HTTPS_PORT" \
		OWRT_REMOTE_PANEL_TLS_PORT="$OWRT_REMOTE_PANEL_TLS_PORT" \
		OWRT_REMOTE_XRAY_LISTEN_PORT="$OWRT_REMOTE_XRAY_LISTEN_PORT" \
		OWRT_REMOTE_REALITY_CAMO_PORT="$OWRT_REMOTE_REALITY_CAMO_PORT" \
		/opt/owrt-remote/enable-https.sh "$OWRT_REMOTE_DOMAIN" "${OWRT_REMOTE_CAMO_DOMAIN:-}"; then
		warn "HTTPS не включился автоматически. Запусти вручную: sudo /opt/owrt-remote/enable-https.sh $OWRT_REMOTE_DOMAIN ${OWRT_REMOTE_CAMO_DOMAIN:-}"
		return 0
	fi
	HTTPS_OK=1
}

configure_external() {
	$SUDO mkdir -p /etc/owrt-remote
	$SUDO tee /etc/owrt-remote/reverse-proxy-snippet.conf >/dev/null <<EOF
# OWRT Hub: сниппет для внешнего reverse-proxy (NPM/nginx/caddy/traefik).
# X-Forwarded-For ПЕРЕЗАПИСЫВАЕТСЯ (не \$proxy_add_x_forwarded_for), иначе клиент
# подделает себе адрес. Для NPM в Docker см. ТЗ PORT-CONFIG-DEV-SPEC §5.3.
location / {
	proxy_pass http://127.0.0.1:${OWRT_REMOTE_PORT};
	proxy_http_version 1.1;
	proxy_set_header Host              \$host;
	proxy_set_header X-Real-IP         \$remote_addr;
	proxy_set_header X-Forwarded-For   \$remote_addr;
	proxy_set_header X-Forwarded-Proto https;
	proxy_set_header X-Forwarded-Host  \$host;
	proxy_set_header Upgrade           \$http_upgrade;
	proxy_set_header Connection        "upgrade";
	proxy_read_timeout 3600s;
	proxy_send_timeout 3600s;
}
EOF
	info "Сниппет для внешнего reverse-proxy записан: /etc/owrt-remote/reverse-proxy-snippet.conf"
	info "Скопируй его в свой NPM/caddy/traefik как upstream на 127.0.0.1:${OWRT_REMOTE_PORT}."
	info "Сертификат reverse-туннеля задаётся в hub.env: OWRT_REMOTE_REVERSE_TLS_CERT/KEY/SERVER_NAME."
}

# ---- 7b. Reverse TLS: конфиг и запуск Xray ---------------------------------
env_file_value() { # env_file_value <файл> <NAME> [префикс строки]
	# Читается как текст, без исполнения файла: hub.env и drop-in пишутся
	# установщиком, а не пользователем.
	file="$1"; name="$2"; prefix="${3:-}"
	[ -s "$file" ] || return 0
	sed -n "s/^${prefix}${name}=//p" "$file" | tail -n 1
}

transport_value() { # transport_value <NAME> — окружение → hub.env → drop-in
	name="$1"
	# eval, а не косвенное раскрытие: имена — константы этого файла, зато
	# `${NAME-}` не падает под set -u, когда переменной ещё нет.
	eval "value=\${$name-}"
	[ -n "$value" ] || value="$(env_file_value "$HUB_ENV" "$name")"
	[ -n "$value" ] || value="$(env_file_value "$REVERSE_TLS_DROP_IN" "$name" Environment=)"
	printf '%s\n' "$value"
}

reverse_tls_ready() {
	# TLS-inbound Xray требует доверенного сертификата. enable-https.sh пишет
	# сертификат Certbot в hub.env (OWRT_REMOTE_REVERSE_TLS_CERT/KEY);
	# самоподписанный для reverse TLS намеренно не назначается.
	# Внешний сертификат (external/reuse) задаётся прямо в hub.env.
	# Источники те же, что проверяет render_xray_config (transport_value),
	# иначе Xray оставался бы не запущен, хотя конфиг рендерится.
	cert="$(transport_value OWRT_REMOTE_REVERSE_TLS_CERT)"
	key="$(transport_value OWRT_REMOTE_REVERSE_TLS_KEY)"
	[ -n "$cert" ] && [ -s "$cert" ] && [ -n "$key" ] && [ -s "$key" ]
}

render_xray_config() {
	# hub.py берёт сертификат и Reality из окружения процесса: hub.env он сам
	# не читает, а drop-in reverse-tls.conf видит только systemd-юнит Hub.
	# Без явной передачи render-xray падал на первом же роутере
	# «Нужен сертификат reverse TLS», конфиг не создавался, Xray оставался
	# inactive (VM-ACCEPT D2). Источники те же, что проверяет reverse_tls_ready.
	render_cert="$(transport_value OWRT_REMOTE_REVERSE_TLS_CERT)"
	render_key="$(transport_value OWRT_REMOTE_REVERSE_TLS_KEY)"
	if [ -z "$render_cert" ] || [ -z "$render_key" ]; then
		warn "render-xray: нет сертификата reverse TLS — OWRT_REMOTE_REVERSE_TLS_CERT/KEY не заданы ни в hub.env, ни в $REVERSE_TLS_DROP_IN"
		return 2
	fi
	render_log="$($SUDO env \
		OWRT_REMOTE_REVERSE_TLS_CERT="$render_cert" \
		OWRT_REMOTE_REVERSE_TLS_KEY="$render_key" \
		OWRT_REMOTE_REVERSE_TLS_SERVER_NAME="$(transport_value OWRT_REMOTE_REVERSE_TLS_SERVER_NAME)" \
		OWRT_REMOTE_REALITY_SNI="$(transport_value OWRT_REMOTE_REALITY_SNI)" \
		OWRT_REMOTE_REALITY_PRIVATE_KEY="$(transport_value OWRT_REMOTE_REALITY_PRIVATE_KEY)" \
		OWRT_REMOTE_REALITY_PUBLIC_KEY="$(transport_value OWRT_REMOTE_REALITY_PUBLIC_KEY)" \
		OWRT_REMOTE_REALITY_SHORT_ID="$(transport_value OWRT_REMOTE_REALITY_SHORT_ID)" \
		OWRT_REMOTE_REALITY_TARGET="$(transport_value OWRT_REMOTE_REALITY_TARGET)" \
		OWRT_REMOTE_REALITY_FINGERPRINT="$(transport_value OWRT_REMOTE_REALITY_FINGERPRINT)" \
		"$HUB_DIR/owrt-remote-run.sh" render-xray \
		--listen-host "$OWRT_REMOTE_XRAY_LISTEN_HOST" \
		--listen-port "$OWRT_REMOTE_XRAY_LISTEN_PORT" \
		--out "$OWRT_REMOTE_XRAY_CONFIG" 2>&1)"
	render_rc=$?
	if [ "$render_rc" -ne 0 ]; then
		# Причина печатается, а не прячется: иначе Xray просто «inactive».
		warn "render-xray не сгенерировал $OWRT_REMOTE_XRAY_CONFIG (rc=$render_rc): $(printf '%s\n' "$render_log" | tail -n 3 | tr '\n' ' ')"
		return "$render_rc"
	fi
	return 0
}

start_xray() {
	# Без конфига owrt-remote-xray раньше уходил в цикл рестартов: ExecStartPre
	# падал на отсутствующем /etc/xray/owrt-remote.json. Теперь сначала
	# выясняем, есть ли доверенный сертификат: если нет — юнит не запускаем
	# вообще (ConditionPathExists) и объясняем, что сделать.
	XRAY_STATE=""
	[ -x "$HUB_DIR/owrt-remote-run.sh" ] || { XRAY_STATE="Hub не установлен"; return 0; }
	if ! reverse_tls_ready; then
		XRAY_STATE="не настроен: нет доверенного сертификата reverse TLS"
		info "Xray reverse не запускаю: $XRAY_STATE."
		info "  TLS-inbound Xray требует доверенный сертификат; самоподписанный для reverse TLS не назначается."
		info "  После выдачи сертификата: sudo $HUB_DIR/owrt-remote-run.sh render-xray --out $OWRT_REMOTE_XRAY_CONFIG && sudo systemctl restart $OWRT_REMOTE_XRAY_SERVICE"
		return 0
	fi
	if ! render_xray_config; then
		# render_xray_config уже напечатал причину; повторяем только состояние.
		XRAY_STATE="ошибка генерации конфига $OWRT_REMOTE_XRAY_CONFIG (причина выше)"
		warn "Xray reverse не запускаю: $XRAY_STATE"
		return 0
	fi
	xray_bin="$(xray_binary_path)"
	if [ -n "$xray_bin" ]; then
		if ! $SUDO "$xray_bin" run -test -config "$OWRT_REMOTE_XRAY_CONFIG" >/tmp/owrt-remote-xray-test.log 2>&1; then
			# Причина, а не только путь к логу: иначе установка кончается
			# молчаливым «Xray inactive».
			warn "xray -test не прошёл: $(tail -n 3 /tmp/owrt-remote-xray-test.log 2>/dev/null | tr '\n' ' ')"
			XRAY_STATE="конфиг не прошёл xray -test (/tmp/owrt-remote-xray-test.log)"
			return 0
		fi
	fi
	$SUDO systemctl daemon-reload >/dev/null 2>&1 || true
	$SUDO systemctl restart "$OWRT_REMOTE_XRAY_SERVICE" >/dev/null 2>&1 || true
	i=1
	while [ "$i" -le 10 ]; do
		if systemctl is-active --quiet "$OWRT_REMOTE_XRAY_SERVICE" 2>/dev/null; then
			XRAY_STATE="active"
			info "Xray reverse запущен: $OWRT_REMOTE_XRAY_CONFIG"
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	warn "Xray не запустился: $OWRT_REMOTE_XRAY_SERVICE не active"
	$SUDO journalctl -u "$OWRT_REMOTE_XRAY_SERVICE" -n 40 --no-pager || true
	XRAY_STATE="не запустился"
	return 0
}

# ---- 8. Firewall ------------------------------------------------------------
ssh_listen_ports() {
	# Порт SSH определяется по факту, а не предполагается: включение ufw с
	# заблокированным SSH отрезает доступ к VPS.
	ports=""
	if command -v sshd >/dev/null 2>&1; then
		ports="$($SUDO sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' || true)"
	fi
	if [ -z "$ports" ] && command -v ss >/dev/null 2>&1; then
		ports="$($SUDO ss -Hlntp 2>/dev/null | awk '/sshd/ {n = $4; sub(/.*:/, "", n); print n}' || true)"
	fi
	[ -n "$ports" ] || ports="22"
	printf '%s\n' "$ports" | sort -u
}

open_firewall() {
	case "$OWRT_REMOTE_UFW" in
		auto|keep|off) ;;
		*) die "OWRT_REMOTE_UFW должен быть auto|keep|off" ;;
	esac
	if ! command -v ufw >/dev/null 2>&1; then
		UFW_STATE="не установлен (firewall не трогаю)"
		warn "ufw не установлен: правила firewall не применяю. Открой вручную: SSH, ${OWRT_REMOTE_HTTP_PORT}/tcp, ${OWRT_REMOTE_HTTPS_PORT}/tcp, ${OWRT_REMOTE_VLESS_PUBLIC_PORT}/tcp"
		return 0
	fi
	if [ "$OWRT_REMOTE_UFW" = "off" ]; then
		UFW_STATE="не трогаю (OWRT_REMOTE_UFW=off)"
		warn "OWRT_REMOTE_UFW=off: firewall не трогаю. Для доступа нужны правила: ufw allow 22/tcp; ufw allow ${OWRT_REMOTE_HTTP_PORT}/tcp; ufw allow ${OWRT_REMOTE_HTTPS_PORT}/tcp; ufw allow ${OWRT_REMOTE_VLESS_PUBLIC_PORT}/tcp"
		return 0
	fi
	ufw_active=0
	$SUDO ufw status 2>/dev/null | grep -qi '^Status: active' && ufw_active=1
	if [ "$ufw_active" != "1" ] && [ "$OWRT_REMOTE_UFW" = "keep" ]; then
		UFW_STATE="выключен (OWRT_REMOTE_UFW=keep, правила не применяю)"
		warn "ufw выключен и OWRT_REMOTE_UFW=keep: правила не применяю, firewall остаётся выключенным"
		return 0
	fi
	# SSH открывается ПЕРВЫМ: включение ufw без него закрывает доступ к VPS.
	ssh_ports="$(ssh_listen_ports)"
	for ssh_port in $ssh_ports; do
		$SUDO ufw allow "${ssh_port}/tcp" >/dev/null 2>&1 || warn "не удалось открыть SSH-порт ${ssh_port}/tcp в ufw"
	done
	info "UFW: SSH открыт ($(printf '%s' "$ssh_ports" | tr '\n' ' ' | sed 's/ $//')/tcp)"
	case "${OWRT_REMOTE_TLS_MODE}" in
		managed|sni-mux)
			$SUDO ufw allow "${OWRT_REMOTE_HTTP_PORT}/tcp" >/dev/null 2>&1 || true
			$SUDO ufw allow "${OWRT_REMOTE_HTTPS_PORT}/tcp" >/dev/null 2>&1 || true
			;;
		external)
			# Веб наружу отдаёт внешний прокси; Xray reverse — публичный порт.
			$SUDO ufw allow "${OWRT_REMOTE_VLESS_PUBLIC_PORT}/tcp" >/dev/null 2>&1 || true
			;;
		none)
			case "$OWRT_REMOTE_BIND" in
				127.*|::1|localhost) ;;
				*) $SUDO ufw allow "${OWRT_REMOTE_PORT}/tcp" >/dev/null 2>&1 || true ;;
			esac
			;;
	esac
	# Фактический Reverse TLS порт определяется конфигом Hub. Правило ставится
	# независимо от Reality SNI: смешанный TLS+Reality Hub держит TLS-агентов.
	if [ -x "$HUB_DIR/owrt-remote-run.sh" ]; then
		case "${OWRT_REMOTE_TLS_MODE}" in
			managed|sni-mux|external)
				$SUDO "$HUB_DIR/owrt-remote-run.sh" reverse-firewall --apply || die "не удалось открыть фактический порт Reverse TLS Hub"
				;;
			none)
				# Xray reverse в режиме none по умолчанию не настраивается: нет
				# доверенного сертификата reverse TLS, конфиг не рендерится и
				# порт не слушается. reverse-firewall без конфига поставил бы
				# правило на дефолтный 8445 для несуществующего слушателя (O1).
				# Применяем только когда конфиг реально сгенерирован (админ
				# задал сертификат reverse TLS в hub.env).
				if [ -s "$OWRT_REMOTE_XRAY_CONFIG" ]; then
					$SUDO "$HUB_DIR/owrt-remote-run.sh" reverse-firewall --apply || warn "правило Reverse TLS не применено (режим ${OWRT_REMOTE_TLS_MODE}); проверь UFW вручную"
				else
					info "UFW: порт Reverse TLS не открываю — в режиме none Xray reverse не настроен."
				fi
				;;
		esac
	fi
	if [ "$ufw_active" != "1" ]; then
		# Правила (включая SSH) уже на месте — только теперь включаем.
		if $SUDO ufw --force enable >/dev/null 2>&1; then
			info "UFW включён с заранее открытым SSH"
		else
			UFW_STATE="ошибка включения"
			warn "не удалось включить ufw. Firewall остаётся выключенным; правила добавлены, включи вручную: sudo ufw enable (SSH уже разрешён)"
			return 0
		fi
	fi
	UFW_STATE="$($SUDO ufw status 2>/dev/null | head -n 1 | sed 's/^Status: //')"
	info "UFW: ${UFW_STATE:-статус неизвестен}"
}

# ---- 8b. Veil Gateway ---------------------------------------------------------
apply_veil_ufw() {
	# 8446/tcp — публичный порт Veil Gateway. Правило добавляется аддитивно:
	# текущий режим ufw (вкл/выкл) и существующие правила не меняются, ufw не
	# включается принудительно.
	if [ "$OWRT_REMOTE_UFW" = "off" ]; then
		return 0
	fi
	if ! command -v ufw >/dev/null 2>&1; then
		warn "ufw не установлен: правило 8446/tcp для Veil Gateway не добавлено. Открой TCP 8446 вручную."
		return 0
	fi
	if ! $SUDO ufw status 2>/dev/null | grep -qi '^Status: active'; then
		warn "ufw выключен: правило 8446/tcp не добавлено (firewall не включаю). Включите вручную: sudo ufw allow 8446/tcp && sudo ufw enable"
		return 0
	fi
	if $SUDO ufw allow 8446/tcp >/dev/null 2>&1; then
		info "UFW: правило 8446/tcp для Veil Gateway добавлено."
	else
		warn "не удалось добавить правило ufw allow 8446/tcp. Добавьте вручную."
	fi
}

install_veil_gateway() {
	# Загружает и выполняет vps/install-veil-gateway.sh (идемпотентно), затем
	# открывает 8446/tcp. Ошибка установки/запуска остаётся видимой в выводе и в
	# итоговом состоянии VEIL_STATE; установка Hub при этом не откатывается.
	veil_installer="$(mktemp)" || die "не удалось создать временный файл"
	if ! curl -fsSL --max-time 60 "$RAW_BASE/vps/install-veil-gateway.sh" -o "$veil_installer"; then
		rm -f "$veil_installer"
		VEIL_STATE="не установлен: не удалось загрузить install-veil-gateway.sh"
		warn "$VEIL_STATE"
		return 0
	fi
	if $SUDO env RAW_BASE="$RAW_BASE" sh "$veil_installer"; then
		VEIL_STATE="активен (TCP 8446)"
		apply_veil_ufw
	else
		VEIL_STATE="не запущен (см. ошибку выше)"
		warn "Hub установлен, но Veil Gateway не запущен — причина в выводе выше. Повторно: curl -fsSL ${RAW_BASE}/vps/install-veil-gateway.sh -o /tmp/install-veil-gateway.sh && sudo sh /tmp/install-veil-gateway.sh"
	fi
	rm -f "$veil_installer"
}

# ---- 9. Старт и проверка ----------------------------------------------------
start_hub() {
	$SUDO "$HUB_DIR/owrt-remote-run.sh" init >/tmp/owrt-remote-init.log 2>&1 || {
		cat /tmp/owrt-remote-init.log >&2
		die "не смог создать базу Hub"
	}
	if [ "$RESET_LOGIN" = "1" ]; then
		[ -n "$HUB_PASSWORD" ] || HUB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
		$SUDO "$HUB_DIR/owrt-remote-run.sh" set-login --username "$HUB_LOGIN" --password "$HUB_PASSWORD" >/dev/null
	fi
	$SUDO systemctl daemon-reload
	$SUDO systemctl enable --now owrt-remote
	$SUDO systemctl restart owrt-remote
}

# Селектор версий ставится и включается рядом с Hub: его API
# (/api/hub-update/*) nginx направляет на 127.0.0.1:8089, а не в монолит.
start_selector() {
	$SUDO systemctl daemon-reload
	$SUDO systemctl enable --now owrt-remote-selector
}

check_hub() {
	i=1
	while [ "$i" -le 20 ]; do
		if curl -fsS --max-time 2 "http://127.0.0.1:${OWRT_REMOTE_PORT}/health" >/dev/null 2>&1; then
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	warn "Hub не ответил на http://127.0.0.1:${OWRT_REMOTE_PORT}/health"
	$SUDO systemctl status owrt-remote --no-pager -l || true
	$SUDO journalctl -u owrt-remote -n 80 --no-pager || true
	return 1
}

# Проверка публичного входа. Раньше она жила внутри check_hub и выполнялась до
# того, как enable-https.sh поднимал nginx, поэтому установка рапортовала «порт
# 80 не ответил» при полностью рабочей панели. Теперь проверка идёт после
# TLS-этапа и говорит только о том, что действительно измерено.
check_web_entry() {
	WEB_ENTRY_STATE=""
	WEB_ENTRY_HTTP=""
	WEB_ENTRY_HTTPS=""
	case "${OWRT_REMOTE_TLS_MODE}" in
		managed|sni-mux)
			if [ "${HTTPS_OK:-0}" != "1" ]; then
				WEB_ENTRY_STATE="https-not-configured"
				return 0
			fi
			WEB_ENTRY_HTTP="$(curl -sS -o /dev/null --max-time 5 -w '%{http_code}' \
				"http://127.0.0.1:${OWRT_REMOTE_HTTP_PORT}/" 2>/dev/null || true)"
			WEB_ENTRY_HTTPS="$(curl -ksS -o /dev/null --max-time 5 -w '%{http_code}' \
				--resolve "${OWRT_REMOTE_DOMAIN}:${OWRT_REMOTE_HTTPS_PORT}:127.0.0.1" \
				"https://${OWRT_REMOTE_DOMAIN}:${OWRT_REMOTE_HTTPS_PORT}/health" 2>/dev/null || true)"
			if [ "$WEB_ENTRY_HTTP" = "301" ] && [ "$WEB_ENTRY_HTTPS" = "200" ]; then
				WEB_ENTRY_STATE="ok"
			else
				WEB_ENTRY_STATE="failed"
			fi
			;;
		none)
			WEB_ENTRY_HTTP="$(curl -sS -o /dev/null --max-time 5 -w '%{http_code}' \
				"http://127.0.0.1:${OWRT_REMOTE_PORT}/health" 2>/dev/null || true)"
			if [ "$WEB_ENTRY_HTTP" = "200" ]; then
				WEB_ENTRY_STATE="ok"
			else
				WEB_ENTRY_STATE="failed"
			fi
			;;
		*) WEB_ENTRY_STATE="external" ;;
	esac
	return 0
}

# ---- 10. Печать результата --------------------------------------------------
print_result() {
	info ""
	info "============================================================"
	if [ -n "${HUB_INSTALLED_VERSION:-}" ] && [ -n "${HUB_INSTALLED_RELEASE:-}" ]; then
		info "$APP_NAME — итог установки (Hub $HUB_INSTALLED_VERSION-r$HUB_INSTALLED_RELEASE)"
	else
		info "$APP_NAME — итог установки (версия Hub не определена)"
	fi
	info "Установщик: $INSTALLER_VERSION (диагностический номер)"
	info "============================================================"
	info "Режим TLS: ${OWRT_REMOTE_TLS_MODE}"
	info "Конфиг:    $HUB_ENV"
	case "${OWRT_REMOTE_TLS_MODE}" in
		managed)
			# HTTPS обещаем только когда он действительно включён: при
			# AUTO_HTTPS=0 или сбое enable-https.sh установщик раньше печатал
			# https:// для панели, которой по HTTPS нет (VM-ACCEPT D10).
			if [ "${HTTPS_OK:-0}" = "1" ]; then
				info "Панель: https://${OWRT_REMOTE_DOMAIN}/"
			else
				info "Панель: http://${OWRT_REMOTE_BIND}:${OWRT_REMOTE_PORT}/ (HTTPS не включён)"
			fi
			;;
		sni-mux)
			if [ "${HTTPS_OK:-0}" = "1" ]; then
				info "Панель: https://${OWRT_REMOTE_DOMAIN}/  (камуфляж: ${OWRT_REMOTE_CAMO_DOMAIN})"
			else
				info "Панель: http://${OWRT_REMOTE_BIND}:${OWRT_REMOTE_PORT}/ (HTTPS не включён, камуфляж не поднят)"
			fi
			;;
		external)  info "Панель: через ваш reverse-proxy -> http://127.0.0.1:${OWRT_REMOTE_PORT}" ;;
		none)
		case "${OWRT_REMOTE_BIND:-127.0.0.1}" in
			127.*|::1|localhost)
				tunnel_host="$OWRT_REMOTE_BIND"
				[ "$tunnel_host" != "::1" ] || tunnel_host="[::1]"
				info "Панель: http://127.0.0.1:${OWRT_REMOTE_PORT}/ через SSH-туннель"
				info "  ssh -N -L 127.0.0.1:${OWRT_REMOTE_PORT}:${tunnel_host}:${OWRT_REMOTE_PORT} root@${OWRT_REMOTE_DOMAIN:-VPS}"
				;;
			*) info "Панель: http://${OWRT_REMOTE_DOMAIN:-${OWRT_REMOTE_BIND}}:${OWRT_REMOTE_PORT}/" ;;
		esac
		;;
	esac
	info "Вход: $HUB_LOGIN / $HUB_PASSWORD"
	# Только измеренные факты: строки ниже заполняются проверками, а не
	# предположениями, поэтому «не ответил» печатается лишь при реальном отказе.
	case "${WEB_ENTRY_STATE:-}" in
		ok)
			if [ "$OWRT_REMOTE_TLS_MODE" = "none" ]; then
				info "Публичный вход: http ${WEB_ENTRY_HTTP:-?} на 127.0.0.1:${OWRT_REMOTE_PORT}"
			else
				info "Публичный вход: http :${OWRT_REMOTE_HTTP_PORT} -> ${WEB_ENTRY_HTTP:-?} (редирект на HTTPS), https /health -> ${WEB_ENTRY_HTTPS:-?}"
			fi
			;;
		failed)
			warn "Публичный вход не отвечает как ожидалось: http :${OWRT_REMOTE_HTTP_PORT} -> ${WEB_ENTRY_HTTP:-нет ответа}, https /health -> ${WEB_ENTRY_HTTPS:-нет ответа}"
			;;
		https-not-configured)
			info "Публичный вход: HTTPS не включён (см. строки выше), панель на loopback:${OWRT_REMOTE_PORT} жива"
			;;
		external)
			info "Публичный вход: за внешним reverse-proxy (см. сниппет)"
			;;
		*) info "Публичный вход: не проверялся" ;;
	esac
	info "Xray reverse: ${XRAY_STATE:-не проверялся}"
	info "UFW: ${UFW_STATE:-не проверялся}"
	info "Veil Gateway: ${VEIL_STATE:-не проверялся}"
	info "Проверка:"
	info "  sudo systemctl status owrt-remote --no-pager -l"
	info "  sudo ss -lntp | grep -E ':(${OWRT_REMOTE_PORT}|${OWRT_REMOTE_VLESS_PUBLIC_PORT}|${OWRT_REMOTE_HTTP_PORT}|${OWRT_REMOTE_HTTPS_PORT})'"
	info "  curl -sS http://127.0.0.1:${OWRT_REMOTE_PORT}/health"
	if [ "${VEIL_STATE:-}" = "активен (TCP 8446)" ]; then
		info "  sudo systemctl status owrt-veil-gateway --no-pager -l"
		info "  sudo ss -lntp | grep ':8446'"
		info "  curl -sS http://127.0.0.1:8098/health"
		info "  sudo ufw status | grep 8446"
	fi
	if [ "$OWRT_REMOTE_TLS_MODE" = "external" ]; then
		info "  cat /etc/owrt-remote/reverse-proxy-snippet.conf"
	fi
	case "$OWRT_REMOTE_TLS_MODE" in
		managed|sni-mux)
			if [ "${HTTPS_OK:-0}" != "1" ]; then
				info "Включить HTTPS вручную после проверки DNS и firewall провайдера:"
				info "  sudo /opt/owrt-remote/enable-https.sh ${OWRT_REMOTE_DOMAIN} ${OWRT_REMOTE_CAMO_DOMAIN:-}"
			fi
			;;
	esac
	case "$OWRT_REMOTE_TLS_MODE" in
		managed) info "Firewall провайдера — TCP 80 и 443 для панели, ${OWRT_REMOTE_VLESS_PUBLIC_PORT} для роутеров." ;;
		sni-mux) info "Firewall провайдера — TCP 80 для выдачи сертификата, 443 для панели и роутеров." ;;
		external) info "Firewall провайдера — TCP ${OWRT_REMOTE_VLESS_PUBLIC_PORT} для роутеров. Веб-порты задаёт внешний прокси." ;;
		none) info "Порт HTTP-панели — TCP ${OWRT_REMOTE_PORT}. Для локальной панели используйте SSH-туннель." ;;
	esac
	info ""
	if [ "${XRAY_STATE:-}" = "active" ]; then
		info "Подключение первого роутера"
		info "  1. Войдите в Hub и нажмите «Добавить роутер»."
		info "  2. Установите агент на OpenWrt по инструкции в README."
		info "  3. Откройте «OpenWrt config» в карточке и выполните весь блок команд на роутере."
		info "  4. В Hub нажмите «Обновить Xray CFG» и откройте LuCI из карточки."
	else
		info "Для подключения роутера сначала запустите Xray. Причина указана в строке «Xray reverse»."
		case "${XRAY_STATE:-}" in
			*'нет доверенного сертификата'*)
				case "$OWRT_REMOTE_TLS_MODE" in
					managed|sni-mux) info "Проверьте DNS и доступность TCP 80, затем повторите настройку HTTPS с Let's Encrypt." ;;
					external|none) info "Укажите доверенный сертификат и ключ Xray в $HUB_ENV (OWRT_REMOTE_REVERSE_TLS_CERT и OWRT_REMOTE_REVERSE_TLS_KEY)." ;;
				esac
				;;
		esac
		info "Журнал Xray на VPS"
		info "  sudo journalctl -u ${OWRT_REMOTE_XRAY_SERVICE:-owrt-remote-xray} -n 40 --no-pager"
	fi
	info "============================================================"
}

# ---- 11. Главные подкоманды ------------------------------------------------
require_new_installation() {
	if [ -e /opt/owrt-remote/owrt-remote-hub.py ] || [ -e "$STATE_DIR/hub.db" ]; then
		die "Hub уже установлен. Используйте обновление через панель; повторная установка не заменяет согласованный переход роутеров. Файлы не изменены."
	fi
}

do_preflight() {
	load_env_file
	apply_mode_defaults
	preflight
}

do_configure() {
	load_env_file
	configure_wizard
	preflight
	if [ "$OWRT_REMOTE_TLS_MODE" = "sni-mux" ]; then
		OWRT_REMOTE_REVERSE_TRANSPORT=reality
		generate_reality_keys
	fi
	write_hub_env
	$SUDO systemctl daemon-reload 2>/dev/null || true
	info "Конфигурация обновлена. Перезапусти: sudo systemctl restart owrt-remote owrt-remote-xray"
}

do_install() {
	require_new_installation
	[ -z "$HUB_PASSWORD" ] || [ "${#HUB_PASSWORD}" -ge 12 ] || die 'HUB_PASSWORD должен содержать минимум 12 символов; файлы Hub не изменены'
	info "Ставлю $APP_NAME ($INSTALLER_VERSION)..."
	load_env_file
	configure_wizard
	info "Проверяю порты выбранного режима..."
	preflight
	install_packages
	need_cmd curl
	need_cmd wget
	need_cmd python3
	# Порядок: Xray ставится ДО генерации Reality-ключей (ключи делает сам
	# `xray x25519`; на чистой VM генерация шла раньше установки и sni-mux
	# падал с «для Reality нужен бинарник Xray», VM-ACCEPT D6), а hub.env
	# пишется строго после генерации, иначе ключи не попадут в файл.
	install_xray
	if [ "$OWRT_REMOTE_TLS_MODE" = "sni-mux" ]; then
		OWRT_REMOTE_REVERSE_TRANSPORT=reality
		generate_reality_keys
	fi
	write_hub_env
	install_files
	install_python_deps
	install_xray_service
	$SUDO systemctl daemon-reload
	# Hub поднимается ДО настройки TLS: enable-https.sh проверяет
	# http://127.0.0.1:<порт>/health и сам перезапускает службу.
	start_hub
	check_hub || die "Hub установлен, но сервис не поднялся. Лог выше."
	start_selector
	case "${OWRT_REMOTE_TLS_MODE}" in
		managed|sni-mux)
			[ "$OWRT_REMOTE_TLS_MODE" = "sni-mux" ] && install_camouflage_site
			enable_https
			;;
		external) configure_external ;;
		none) ;;
	esac
	# enable-https.sh пишет reverse TLS в hub.env ПОСЛЕ старта Hub (start_hub)
	# и сам перезапускает owrt-remote (daemon-reload + restart) в конце
	# enable_nginx_tls, поэтому окружение процесса уже перечитало
	# OWRT_REMOTE_REVERSE_TLS_CERT/KEY. Отдельный перезапуск здесь не нужен.
	# Конфиг Xray рендерится до firewall: reverse-firewall иначе ставит правило
	# на порт по умолчанию, а не на фактический из конфига.
	start_xray
	# Публичный вход проверяется ПОСЛЕ nginx: до этого порт 80 занят не был.
	check_web_entry
	open_firewall
	install_owrt_account
	install_log_limits
	if [ "${OWRT_REMOTE_INSTALL_VEIL:-1}" = "1" ]; then
		install_veil_gateway
	else
		VEIL_STATE="пропущен (OWRT_REMOTE_INSTALL_VEIL=0)"
	fi
	print_result
}

do_veil() {
	# Обновление с r8 / повторная установка Gateway на существующем VPS.
	# Не требует новой установки Hub (в отличие от `install`) и не трогает
	# остальную систему. Идемпотентно сохраняет ключи и конфигурацию Gateway.
	load_env_file
	if [ "${OWRT_REMOTE_INSTALL_VEIL:-1}" != "1" ]; then
		info "OWRT_REMOTE_INSTALL_VEIL=0: установка Veil Gateway пропущена."
		exit 0
	fi
	install_veil_gateway
	info ""
	info "Veil Gateway: ${VEIL_STATE:-не проверялся}"
	info "Проверка:"
	info "  sudo systemctl status owrt-veil-gateway --no-pager -l"
	info "  sudo ss -lntp | grep ':8446'"
	info "  curl -sS http://127.0.0.1:8098/health"
	if [ "${VEIL_STATE:-}" != "активен (TCP 8446)" ]; then
		# Команда `veil` — выделенный путь обновления Gateway: при сбое она
		# обязана завершаться с ошибкой, чтобы результат был виден вызывающему
		# (в отличие от `install`, где сбой Gateway не откатывает установку Hub).
		die "Veil Gateway не установлен/не запущен: ${VEIL_STATE:-причина не определена}"
	fi
}

# ---- 12. Миграция селектора на существующем VPS -----------------------------
# Однокомандная догоняющая миграция: ставит ТОЛЬКО bootstrap селектора версий
# (файлы, unit и nginx-маршруты) на VPS, где Hub уже установлен — в т.ч.
# r11-без-селектора. В отличие от `install` НЕ вызывает require_new_installation
# и НЕ вызывает install_hub_release: текущий релиз Hub, его версия, TLS,
# reality/stream и настройки не трогаются. Повторный запуск безопасен.
configure_selector_nginx() {
	# enable-https.sh — штатный владелец nginx-конфигов Hub. Для догоняющей
	# миграции обновляем его до текущей версии main (только он, не релиз Hub)
	# и вызываем в режиме selector-only: маршруты селектора без TLS/reality/
	# stream, со snapshot_nginx_state/restore_nginx_state и nginx -t.
	$SUDO install -m 755 "$migrate_stage/enable-https.sh" /opt/owrt-remote/enable-https.sh
	if ! $SUDO env RAW_URL="$RAW_BASE" \
		OWRT_REMOTE_SELECTOR_ONLY=1 \
		OWRT_REMOTE_HTTP_PORT="${OWRT_REMOTE_HTTP_PORT:-}" \
		OWRT_REMOTE_HTTPS_PORT="${OWRT_REMOTE_HTTPS_PORT:-}" \
		OWRT_REMOTE_PANEL_TLS_PORT="${OWRT_REMOTE_PANEL_TLS_PORT:-}" \
		OWRT_REMOTE_XRAY_LISTEN_PORT="${OWRT_REMOTE_XRAY_LISTEN_PORT:-}" \
		OWRT_REMOTE_REALITY_CAMO_PORT="${OWRT_REMOTE_REALITY_CAMO_PORT:-}" \
		/opt/owrt-remote/enable-https.sh "${OWRT_REMOTE_DOMAIN:-}"; then
		return 1
	fi
}

check_selector_health() {
	# Селектор обязан ответить на 127.0.0.1:8089/health ДО того, как миграция
	# начнёт менять nginx-конфиг: если bootstrap-сервис не стартует, уходим с
	# ошибкой, не трогая vhost панели (snapshot/restore не требуется, конфиг цел).
	i=1
	while [ "$i" -le 20 ]; do
		if curl -fsS --max-time 2 http://127.0.0.1:8089/health >/dev/null 2>&1; then
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	warn "Селектор версий не ответил на http://127.0.0.1:8089/health"
	$SUDO systemctl status owrt-remote-selector --no-pager -l || true
	$SUDO journalctl -u owrt-remote-selector -n 80 --no-pager || true
	return 1
}

# Проверка совместимости верификатора hub_release.py с селектором версий.
# Селектор импортирует /opt/owrt-remote/hub_release.py как модуль
# owrt_signed_release (hub_selector.py:206-213) и БЕЗ fallback вызывает probe,
# release_download_source, download, verify, verify_files (hub_selector.py:370,
# :372, :410, :667-668). Верификаторы до v202-r11 (поколения 1-2) этих
# атрибутов не имеют, из-за чего список релизов падает с ошибкой
# 'module owrt_signed_release has no attribute probe' — docs/R13-COMPAT-ANALYSIS.md.
# Возвращает 0, если все обязательные атрибуты вызываемы и
# release_download_source возвращает HTTPS-URL, иначе 1.
verifier_api_ok() {
	[ -s "$1" ] || return 1
	python3 - "$1" <<'PY' || return 1
import importlib.util
import sys

path = sys.argv[1]
try:
    spec = importlib.util.spec_from_file_location('owrt_signed_release', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
except Exception as exc:
    print('verifier import failed: %s' % exc, file=sys.stderr)
    sys.exit(1)

required = ('probe', 'release_download_source', 'download', 'verify', 'verify_files')
missing = [name for name in required if not callable(getattr(module, name, None))]
if missing:
    print('verifier missing callable API: %s' % ', '.join(missing), file=sys.stderr)
    sys.exit(1)
source = module.release_download_source('v202-r13')
if not (isinstance(source, str) and source.startswith('https://')):
    print('verifier release_download_source returned invalid source: %r' % (source,), file=sys.stderr)
    sys.exit(1)
PY
}

# Является ли файл валидным публичным ключом Ed25519 (PEM). Корень доверия —
# /opt/owrt-remote/update-public-key.pem; меняем его только если отсутствует,
# пуст или повреждён.
key_is_ed25519() {
	[ -s "$1" ] || return 1
	$SUDO openssl pkey -pubin -in "$1" -text -noout 2>/dev/null | grep -qi 'ed25519'
}

# Откат замены верификатора: вернуть старый файл из резервной копии и
# перезапустить селектор. Вызывается только после сбоя, когда замена уже была
# выполнена (verifier_replaced=1); при отсутствии замены ничего не делает.
rollback_verifier() {
	[ "${verifier_replaced:-0}" = "1" ] || return 0
	if [ -n "${verifier_backup:-}" ] && [ -s "$verifier_backup" ]; then
		warn "Откат: восстанавливаю верификатор из $verifier_backup"
		$SUDO mv -f "$verifier_backup" /opt/owrt-remote/hub_release.py \
			|| warn "Не удалось восстановить верификатор из резервной копии"
	fi
	verifier_replaced=0
	verifier_backup=""
	$SUDO systemctl restart owrt-remote-selector >/dev/null 2>&1 || true
}

# Проверка после перезапуска селектора: установленный верификатор способен
# строить список релизов (probe + release_download_source), а доверенный ключ —
# валидный Ed25519.
check_selector_releases() {
	if ! verifier_api_ok /opt/owrt-remote/hub_release.py; then
		warn "Верификатор несовместим с селектором (нет probe/release_download_source)."
		return 1
	fi
	if ! key_is_ed25519 /opt/owrt-remote/update-public-key.pem; then
		warn "Доверенный ключ подписи отсутствует или не является ключом Ed25519."
		return 1
	fi
	info "Список релизов: верификатор совместим (probe/release_download_source), ключ Ed25519 валиден."
	return 0
}

do_migrate() (
	info "Ставлю/обновляю селектор версий на существующем VPS ($INSTALLER_VERSION)..."
	load_env_file
	need_cmd curl
	need_cmd wget
	need_cmd python3
	need_cmd openssl
	need_cmd sha256sum
	$SUDO mkdir -p /opt/owrt-remote
	cache_bust="$(date +%s)"
	# Селектор + unit + эталон верификатора (bootstrap, не входят в подписанный
	# комплект релиза). Перезапись тех же байтов идемпотентна. hub_release.py
	# качаем всегда: он служит эталоном поколения 3 (с probe) для замены
	# устаревшего верификатора на существующих VPS.
	migrate_stage="$(mktemp -d)" || die "не удалось создать временный каталог"
	trap 'rm -rf -- "$migrate_stage"' EXIT
	verifier_replaced=0
	verifier_backup=""
	set -- hub_selector.py hub-selector-widget.js hub-selector-widget.css owrt-remote-selector.service enable-https.sh hub_release.py
	# Ключ качаем по тому же критерию, по которому ниже решаем, ставить ли его:
	# если он уже валидный Ed25519 — не качаем и не перезаписываем; если отсутствует,
	# пуст или повреждён — качаем и устанавливаем заново (R13: условие загрузки
	# должно совпадать с условием установки, иначе повреждённый ключ не был бы скачан).
	key_is_ed25519 /opt/owrt-remote/update-public-key.pem || set -- "$@" update-public-key.pem
	for asset do
		wget -O "$migrate_stage/$asset" "$RAW_BASE/vps/$asset?v=$cache_bust" || die "не удалось загрузить $asset"
		[ -s "$migrate_stage/$asset" ] || die "получен пустой файл $asset"
	done
	python3 -m py_compile "$migrate_stage/hub_selector.py" || die "селектор не прошёл проверку синтаксиса"
	python3 -m py_compile "$migrate_stage/hub_release.py" || die "эталон верификатора не прошёл проверку синтаксиса"
	sh -n "$migrate_stage/enable-https.sh" || die "настройщик nginx не прошёл проверку синтаксиса"
	$SUDO install -m 644 "$migrate_stage/hub_selector.py" "$migrate_stage/hub-selector-widget.js" "$migrate_stage/hub-selector-widget.css" /opt/owrt-remote/
	$SUDO install -m 644 "$migrate_stage/owrt-remote-selector.service" /etc/systemd/system/owrt-remote-selector.service
	# Доверенный ключ Ed25519 — корень доверия (НЕ верификатор). Ставим только
	# если отсутствует, пуст или повреждён; валидный существующий ключ не трогаем.
	if key_is_ed25519 /opt/owrt-remote/update-public-key.pem; then
		info "Доверенный ключ подписи уже на месте — не перезаписываю."
	else
		warn "Доверенный ключ подписи отсутствует или повреждён — устанавливаю заново."
		$SUDO install -m 644 "$migrate_stage/update-public-key.pem" /opt/owrt-remote/update-public-key.pem
	fi
	# Верификатор hub_release.py — исполняемый код проверки, а не корень доверия.
	# До v202-r11 он не имел probe/release_download_source, из-за чего селектор
	# падал с 'module owrt_signed_release has no attribute probe'. Несовместимый
	# верификатор заменяем эталоном поколения 3 с резервной копией и откатом.
	if [ ! -s /opt/owrt-remote/hub_release.py ]; then
		$SUDO install -m 644 "$migrate_stage/hub_release.py" /opt/owrt-remote/hub_release.py
		info "Верификатор подписанных релизов установлен."
	elif verifier_api_ok /opt/owrt-remote/hub_release.py; then
		info "Верификатор подписанных релизов совместим с селектором — не перезаписываю."
	else
		warn "Верификатор подписанных релизов несовместим с селектором — заменяю эталоном (с backup)."
		verifier_backup="/opt/owrt-remote/hub_release.py.bak.$(date +%Y%m%d%H%M%S)"
		$SUDO cp -a /opt/owrt-remote/hub_release.py "$verifier_backup" \
			|| die "не удалось создать резервную копию верификатора"
		tmp_verifier="/opt/owrt-remote/.hub_release.py.tmp.$$"
		$SUDO install -m 644 "$migrate_stage/hub_release.py" "$tmp_verifier" \
			|| die "не удалось записать новый верификатор"
		$SUDO mv -f "$tmp_verifier" /opt/owrt-remote/hub_release.py \
			|| die "не удалось заменить верификатор"
		verifier_replaced=1
		installed_sha="$(sha256sum /opt/owrt-remote/hub_release.py | awk '{print $1}')"
		reference_sha="$(sha256sum "$migrate_stage/hub_release.py" | awk '{print $1}')"
		if [ "$installed_sha" != "$reference_sha" ]; then
			rollback_verifier
			die "SHA-256 установленного верификатора не совпал с эталоном"
		fi
		info "Резервная копия старого верификатора: $verifier_backup"
	fi
	$SUDO python3 -m py_compile /opt/owrt-remote/hub_selector.py || die "hub_selector.py не прошёл python3 -m py_compile"
	start_selector
	if ! $SUDO systemctl restart owrt-remote-selector; then
		rollback_verifier
		die "не удалось перезапустить селектор версий"
	fi
	if ! check_selector_health; then
		rollback_verifier
		die "селектор версий не прошёл проверку health"
	fi
	if ! check_selector_releases; then
		rollback_verifier
		die "селектор версий не прошёл проверку списка релизов"
	fi
	if ! configure_selector_nginx; then
		rollback_verifier
		die "не удалось настроить nginx-маршруты селектора"
	fi
	info ""
	info "Селектор версий установлен и запущен."
	info "  Проверка: curl -sS http://127.0.0.1:8089/health"
	info "  Кнопка «Выбрать версию» появится в шапке панели после перезагрузки страницы."
	if [ "$verifier_replaced" = "1" ]; then
		info "  Верификатор обновлён; резервная копия: $verifier_backup"
	fi
	info "  Повторный запуск безопасен (идемпотентно)."
)

case "${1:-install}" in
	install)   do_install ;;
	configure) do_configure ;;
	preflight) do_preflight ;;
	veil)      do_veil ;;
	migrate)   do_migrate ;;
	*) echo "Usage: $0 install|configure|preflight|veil|migrate" >&2; exit 2 ;;
esac
