#!/bin/sh
set -u

APP_NAME="OWRT Hub"
STATE_DIR="${OWRT_REMOTE_STATE_DIR:-/var/lib/owrt-remote}"
ACME_WEBROOT="$STATE_DIR/acme-webroot"
HOSTNAME_ARG="${1:-${HTTPS_HOST:-}}"
REALITY_HOST="${2:-${OWRT_REMOTE_REALITY_SNI:-}}"
# Порты nginx. Значения совпадают с дефолтами vps/install.sh; install.sh
# передаёт их явно, чтобы hub.env и конфиг nginx не разъезжались.
HTTP_PORT="${OWRT_REMOTE_HTTP_PORT:-80}"
HTTPS_PORT="${OWRT_REMOTE_HTTPS_PORT:-443}"
PANEL_TLS_PORT="${OWRT_REMOTE_PANEL_TLS_PORT:-8444}"
XRAY_LISTEN_PORT="${OWRT_REMOTE_XRAY_LISTEN_PORT:-8443}"
CAMO_PORT="${OWRT_REMOTE_REALITY_CAMO_PORT:-9443}"
# Внутренний слушатель прежних HTTPS-vhost (3x-ui/Xray): публичный 443 забирает
# stream-мультиплексор, чужие домены и соединения без SNI уходят сюда.
LEGACY_HTTPS_PORT="${OWRT_REMOTE_LEGACY_HTTPS_PORT:-10443}"
# Временный loopback-вход для проверки SNI-маршрута до переключения публичного 443.
SNI_TEST_PORT="${OWRT_REMOTE_SNI_TEST_PORT:-12443}"
# Каталоги, где ищем чужие vhost (http) и stream-блоки. Только Debian/Ubuntu
# layout — первая поддерживаемая схема по ТЗ; переопределяются для тестов/иных
# layout через OWRT_REMOTE_NGINX_*_CONF_DIRS.
NGINX_HTTP_CONF_DIRS="${OWRT_REMOTE_NGINX_HTTP_CONF_DIRS:-/etc/nginx/sites-enabled /etc/nginx/conf.d}"
NGINX_STREAM_CONF_DIRS="${OWRT_REMOTE_NGINX_STREAM_CONF_DIRS:-/etc/nginx/modules-enabled /etc/nginx/stream.d}"
EMAIL="${EMAIL:-}"
STAGING="${STAGING:-0}"
TLS_CERT_MODE=""
TLS_CERT_PATH=""
TLS_KEY_PATH=""
SNAPSHOT_DIR=""
HTTPS_FINAL_OK=0
# selector-only: добавить ТОЛЬКО маршруты селектора версий в существующий
# vhost панели, без перенастройки TLS/reality/stream (использует vps/install.sh
# `migrate` для догоняющей миграции существующего VPS).
SELECTOR_ONLY="${OWRT_REMOTE_SELECTOR_ONLY:-0}"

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

start_nginx_unit() {
	# За прогон nginx запускается ровно дважды: до Certbot (сохранённый vhost
	# или HTTP-bootstrap) и в enable_nginx_tls. Раньше стартов было пять
	# (`stop` в install_nginx плюс `enable --now` и `restart` в каждой ветке),
	# systemd отвечал start-limit-hit, EXIT-ловушка откатывала конфиг и
	# возвращала только что убранные дубли, `nginx -t` краснел (VM-ACCEPT D5).
	# reset-failed идемпотентен и снимает лимит, оставшийся от прошлого прогона.
	$SUDO systemctl enable nginx >/dev/null 2>&1 || true
	$SUDO systemctl reset-failed nginx >/dev/null 2>&1 || true
	$SUDO systemctl restart nginx
}

snapshot_nginx_state() {
	SNAPSHOT_DIR="$STATE_DIR/nginx-rollback-$(date +%Y%m%d-%H%M%S)-$$"
	$SUDO mkdir -p "$SNAPSHOT_DIR"
	if [ -d /etc/nginx ]; then
		$SUDO tar -C /etc/nginx -cf "$SNAPSHOT_DIR/nginx-config.tar" .
	fi
	if systemctl is-active --quiet nginx 2>/dev/null; then
		printf 'active\n' | $SUDO tee "$SNAPSHOT_DIR/nginx-was-active" >/dev/null
	fi
}

restore_nginx_state() {
	[ -n "${SNAPSHOT_DIR:-}" ] || return 0
	[ -f "$SNAPSHOT_DIR/nginx-config.tar" ] || return 0
	warn "Возвращаю сохранённую конфигурацию nginx (откат)..."
	# Восстанавливаем ровно то, что было в снапшоте: удаляем текущее дерево и
	# распаковываем снапшот заново. `tar -x` сам по себе не удаляет файлы,
	# созданные этим прогоном (stream-конфиг, перенесённые vhost), поэтому они
	# остались бы и конфликтовали с восстановленными слушателями 443.
	$SUDO rm -rf /etc/nginx
	$SUDO mkdir -p /etc/nginx
	$SUDO tar -C /etc/nginx -xf "$SNAPSHOT_DIR/nginx-config.tar"
	# Снапшот снят до чистки дублей, поэтому откат возвращает и их: после untar
	# на один порт снова два владельца, `nginx -t` красный (duplicate default
	# server), HTTPS не поднимается. Чистка идемпотентна; в EXIT-ловушке её
	# отказ не имеет права отменить восстановление, поэтому die внутри неё
	# гасится, а не выходит из скрипта.
	(
		die() { warn "чистка дублей при откате: $*"; exit 0; }
		cleanup_stale_nginx_configs
	) || true
	if $SUDO nginx -t >/dev/null 2>&1; then
		if [ -f "$SNAPSHOT_DIR/nginx-was-active" ]; then
			$SUDO systemctl enable nginx >/dev/null 2>&1 || true
		fi
		$SUDO systemctl reset-failed nginx >/dev/null 2>&1 || true
		$SUDO systemctl restart nginx >/dev/null 2>&1 || true
		info "Конфигурация nginx восстановлена."
	else
		warn "nginx не прошёл проверку после отката; проверь конфигурацию вручную"
	fi
}

cleanup_on_exit() {
	if [ "${HTTPS_FINAL_OK:-0}" != "1" ]; then
		restore_nginx_state
	fi
}

has_working_https_vhost() {
	# Действующим считаем любой серверный блок, уже терминирующий TLS для
	# панели (listen 443 ssl, либо loopback-порт 8444 за SNI-маршрутизацией).
	# -R (рекурсивно с переходом по симлинкам), а не -r: штатный vhost — это
	# sites-enabled/owrt-remote -> sites-available/owrt-remote, и `grep -r`
	# файл за симлинком не открывает, то есть guard молча не срабатывал.
	grep -REl '^[[:space:]]*listen[[:space:]].*ssl' \
		/etc/nginx/sites-enabled /etc/nginx/conf.d 2>/dev/null | grep -q .
}

# --- Канонический layout nginx ----------------------------------------------
# Этот скрипт — единственный владелец nginx-конфигов Hub. Ранний установщик
# (201-1) и ручные деплой-скрипты писали те же директивы в другие файлы:
#   conf.d/owrt-remote.conf       — второй `listen 80 default_server`, из-за
#                                   которого `nginx -t` падает с
#                                   «duplicate default server for 0.0.0.0:80»;
#   stream.d/owrt-remote.conf     — второй stream-сервер на 443: `nginx -t`
#                                   его пропускает, но SNI-маршрут достаётся
#                                   произвольному блоку, то есть рантайм
#                                   расходится с намерением;
#   conf.d/status-camouflage.conf — второй сервер на 127.0.0.1:9443 (второй
#                                   блок молча игнорируется с warning).
# Поэтому дубли удаляются в источнике, а не перекрываются конфигом.
remove_stale_nginx_file() {
	stale="$1"; reason="$2"
	[ -e "$stale" ] || [ -L "$stale" ] || return 0
	$SUDO rm -f "$stale" || die "не смог удалить устаревший конфиг nginx: $stale"
	info "Удалён устаревший конфиг nginx: $stale ($reason)"
}

cleanup_stale_nginx_configs() {
	for stale in \
		/etc/nginx/conf.d/owrt-remote.conf \
		/etc/nginx/stream.d/owrt-remote.conf \
		/etc/nginx/conf.d/status-camouflage.conf
	do
		remove_stale_nginx_file "$stale" "дубль: владелец порта теперь другой файл"
	done
	if [ -z "$REALITY_HOST" ]; then
		remove_stale_nginx_file /etc/nginx/modules-enabled/99-owrt-remote-stream.conf \
			"SNI-mux выключен: 443/tcp остаётся за TLS-панелью"
		remove_stale_nginx_file /etc/nginx/conf.d/owrt-remote-status.conf \
			"SNI-mux выключен: камуфляж на $CAMO_PORT не нужен"
	fi
	$SUDO rmdir /etc/nginx/stream.d >/dev/null 2>&1 || true
}

# --- sni-mux: совместимость с работающей 3x-ui за nginx ----------------------
# Публичные 80/443 остаются за nginx. Прежние HTTPS-vhost (3x-ui/Xray и другие
# сайты) переносятся на внутренний слушатель $LEGACY_HTTPS_PORT, а публичный 443
# забирает stream-мультиплексор по SNI. Переключение транзакционное: до правок
# выясняем владельцев портов, наличие чужого stream и конфликты SNI; при
# неоднозначности завершаемся с конкретной диагностикой, а сбой переключения
# возвращает прежнюю конфигурацию (restore_nginx_state в EXIT-ловушке).

# Все прежние сайты: слушают публичный 443 (до переноса) или внутренний
# $LEGACY_HTTPS_PORT (после). Наши файлы (sites-*/owrt-remote) исключены.
legacy_vhost_files() {
	# Порт считается отдельным токеном: после `listen` и пробелов идёт либо
	# `адрес:порт`, либо сразу `порт`. Так `listen 443 ssl` ловится, а `10443`
	# или `8443` не путаются с `443`.
	grep -REl -- '^[[:space:]]*listen[[:space:]]+([^[:space:];]*:)?(443|'"$LEGACY_HTTPS_PORT"')([[:space:];]|$)' \
		$NGINX_HTTP_CONF_DIRS 2>/dev/null |
		grep -vE '/sites-(enabled|available)/owrt-remote$' |
		sort -u
}

# Только те прежние vhost, что ещё на публичном 443 — их и переносим.
legacy_https_vhost_files() {
	legacy_vhost_files | while IFS= read -r f; do
		grep -Eq '^[[:space:]]*listen[[:space:]]+([^[:space:];]*:)?443([[:space:];]|$)' "$f" 2>/dev/null &&
			printf '%s\n' "$f"
	done
}

# Чужой stream-блок на публичном 443 (уже существующий SNI-мультиплексор).
foreign_stream_files() {
	grep -REl -- '^[[:space:]]*listen[[:space:]]+([^[:space:];]*:)?443([[:space:];]|$)' \
		$NGINX_STREAM_CONF_DIRS 2>/dev/null |
		grep -v '/99-owrt-remote-stream.conf$' |
		sort -u
}

# server_name прежних vhost (точные имена без wildcard/regex) — для поиска
# конфликта SNI с новыми доменами и для проверки старых маршрутов.
legacy_server_names() {
	files="$(legacy_vhost_files)"
	[ -n "$files" ] || return 0
	# shellcheck disable=SC2086
	grep -Eh -- '^[[:space:]]*server_name[[:space:]]' $files 2>/dev/null |
		sed -E 's/^[[:space:]]*server_name[[:space:]]+//; s/;[[:space:]]*$//; s/[[:space:]]*#.*$//' |
		tr ' ' '\n' |
		grep -vE '^(_|~|\*|\.)' |
		grep -v '^$' |
		sort -u
}

# Конфликт доменов: новый домен панели или Reality уже обслуживается прежним
# vhost — sni-mux затенял бы этот сайт. Остановка до переключения.
detect_sni_conflict() {
	[ -n "$REALITY_HOST" ] || return 0
	conflict=""
	for name in $(legacy_server_names); do
		case "$name" in
			"$host"|"$REALITY_HOST") conflict="$conflict $name" ;;
		esac
	done
	if [ -n "$conflict" ]; then
		die "Конфликт SNI: домен(ы)$conflict уже обслуживаются прежним nginx-vhost. Выберите другие домены или освободите их в nginx; sni-mux не переключал публичный 443."
	fi
}

# Перенос `listen ... 443 ... ssl` прежних vhost на внутренний слушатель
# 127.0.0.1:$LEGACY_HTTPS_PORT (IPv6 — на [::1]). Меняются только listen-строки;
# upstream, пути, TLS, WebSocket/gRPC и остальные директивы не трогаются.
rewrite_legacy_https_listeners() {
	files="$(legacy_https_vhost_files)"
	[ -n "$files" ] || return 0
	seen=""
	for f in $files; do
		[ -e "$f" ] || [ -L "$f" ] || continue
		# Debian-компоновка: sites-enabled/x — симлинк на sites-available/x.
		# Правка по симлинку через `sed -i` заменяет сам симлинк обычным файлом
		# (цель остаётся старой), поэтому резолвим реальный путь и дедуплицируем.
		real="$(readlink -f "$f" 2>/dev/null || printf '%s' "$f")"
		case " $seen " in *" $real "*) continue ;; esac
		seen="$seen $real"
		info "Переношу HTTPS-vhost $real на внутренний слушатель 127.0.0.1:$LEGACY_HTTPS_PORT"
		$SUDO sed -i --follow-symlinks -E \
			-e "s#^([[:space:]]*listen[[:space:]]+)\\[::\\]:443([[:space:];].*)\$#\\1[::1]:${LEGACY_HTTPS_PORT}\\2#" \
			-e "s#^([[:space:]]*listen[[:space:]]+)0\\.0\\.0\\.0:443([[:space:];].*)\$#\\1127.0.0.1:${LEGACY_HTTPS_PORT}\\2#" \
			-e "s#^([[:space:]]*listen[[:space:]]+)\\*:443([[:space:];].*)\$#\\1127.0.0.1:${LEGACY_HTTPS_PORT}\\2#" \
			-e "s#^([[:space:]]*listen[[:space:]]+)[^;[:space:]:]+:443([[:space:];].*)\$#\\1127.0.0.1:${LEGACY_HTTPS_PORT}\\2#" \
			-e "s#^([[:space:]]*listen[[:space:]]+)443([[:space:];].*)\$#\\1127.0.0.1:${LEGACY_HTTPS_PORT}\\2#" \
			"$real" || die "не удалось перенести $real на внутренний слушатель"
	done
}

# После переноса на loopback прежние vhost видят адрес 127.0.0.1 (stream-мульти-
# плексор), а не реальный IP клиента. Явно предупреждаем об IP-зависимых правилах,
# чтобы изменение семантики ACL/журналов не прошло молча.
warn_legacy_ip_acl() {
	files="$(legacy_vhost_files)"
	[ -n "$files" ] || return 0
	# shellcheck disable=SC2086
	if grep -REq -- '(^|[[:space:]])(allow|deny|geo|limit_conn|limit_req|real_ip)[[:space:]]' \
		$files 2>/dev/null; then
		warn "Перенесённые vhost содержат IP-зависимые правила (allow/deny/geo/limit_*/real_ip). После sni-mux они видят 127.0.0.1. Проверь ACL/журналы и при необходимости включи proxy_protocol вручную."
	fi
}

# Подготовка sni-mux рядом с работающими сайтами: диагностика конфликтов ДО
# правок, перенос прежних HTTPS-vhost на внутренний слушатель.
prepare_sni_mux_legacy() {
	[ -n "$REALITY_HOST" ] || return 0
	foreign="$(foreign_stream_files)"
	if [ -n "$foreign" ]; then
		die "Найден чужой stream-блок на 443: $foreign. sni-mux не может безопасно добавить маршруты к существующему stream — остановка до переключения."
	fi
	detect_sni_conflict
	rewrite_legacy_https_listeners
	warn_legacy_ip_acl
}

apt_get() {
	if ! command -v apt-get >/dev/null 2>&1; then
		die "нужен Ubuntu/Debian с apt-get"
	fi
	$SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get \
		-o DPkg::Lock::Timeout=300 -o Acquire::Retries=2 \
		-o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 "$@"
}

detect_host() {
	if [ -n "$HOSTNAME_ARG" ]; then
		printf '%s\n' "$HOSTNAME_ARG"
		return
	fi
	if command -v curl >/dev/null 2>&1; then
		host="$(curl -4fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
		if [ -n "$host" ]; then
			printf '%s\n' "$host"
			return
		fi
	fi
	hostname -I 2>/dev/null | awk '{print $1}'
}

is_ipv4() {
	printf '%s\n' "$1" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$'
}

install_certbot() {
	# Для доменов нужен стандартный webroot HTTP-01, доступный в пакетном Certbot.
	if ! is_ipv4 "$host"; then
		if certbot --version >/dev/null 2>&1; then
			return
		fi
		info "Устанавливаю Certbot из APT для доменного HTTPS..."
		apt_get update && apt_get install -y certbot ||
			die "Не удалось установить Certbot из APT."
		certbot --version || die "Пакет Certbot установлен, но команда не запускается."
		return
	fi
	if command -v certbot >/dev/null 2>&1 && certbot --help all 2>/dev/null | grep -q -- '--ip-address'; then
		return
	fi

	info "Ставлю свежий Certbot через snap..."
	apt_get update
	apt_get install -y snapd

	$SUDO systemctl enable --now snapd.socket >/dev/null 2>&1 || true
	$SUDO snap wait system seed.loaded >/dev/null 2>&1 || true
	$SUDO snap install core >/dev/null 2>&1 || true
	$SUDO snap refresh core >/dev/null 2>&1 || true
	if $SUDO snap list certbot >/dev/null 2>&1; then
		$SUDO snap refresh certbot >/dev/null 2>&1 || true
	else
		$SUDO snap install --classic certbot >/dev/null 2>&1 || true
	fi
	$SUDO ln -sf /snap/bin/certbot /usr/bin/certbot

	# `command -v` находит и сломанный симлинк /usr/bin/certbot (когда
	# `snap install --classic certbot` не создал /snap/bin/certbot, а остальные
	# шаги snap выше замолчены через `|| true`), поэтому проверяем, что certbot
	# реально запускается, а не просто присутствует в PATH.
	if ! certbot --version >/dev/null 2>&1; then
		die "certbot не установился: snap не создал /snap/bin/certbot. Установи вручную: sudo snap install --classic certbot && sudo ln -sf /snap/bin/certbot /usr/bin/certbot"
	fi
}

remove_stock_default_site() {
	# Убираем только штатный «Welcome to nginx» default-сайт: он забирает
	# `listen 80 default_server` и конфликтует с нашим HTTP-vhost. Если default
	# переделан админом под 3x-ui или свой сайт — не трогаем (совместимость).
	for f in /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default; do
		[ -e "$f" ] || [ -L "$f" ] || continue
		if grep -qi 'Welcome to nginx' "$f" 2>/dev/null ||
			grep -qE '^[[:space:]]*#[[:space:]]*(Please see|You should look)' "$f" 2>/dev/null; then
			$SUDO rm -f "$f"
			info "Удалён штатный default-сайт nginx: $f"
		else
			warn "$f не похож на штатный default-сайт nginx — не удаляю; проверь, что на порту $HTTP_PORT нет лишнего default_server."
		fi
	done
}

install_nginx() {
	info "Ставлю nginx для стабильного HTTPS..."
	apt_get update
	policy_created=0
	if [ ! -e /usr/sbin/policy-rc.d ]; then
		$SUDO tee /usr/sbin/policy-rc.d >/dev/null <<'EOF'
#!/bin/sh
exit 101
EOF
		$SUDO chmod +x /usr/sbin/policy-rc.d
		policy_created=1
	fi
	# nginx-full: нужен ngx_http_sub_filter_module для инжекции виджета
	# селектора версий в HTML дашборда (nginx-light/nginx-core его не содержат).
	set -- nginx-full
	if [ -n "$REALITY_HOST" ]; then
		set -- "$@" libnginx-mod-stream
	fi
	if ! apt_get install -y "$@"; then
		if [ "$policy_created" = "1" ]; then
			$SUDO rm -f /usr/sbin/policy-rc.d
		fi
		die "nginx не установился"
	fi
	if [ "$policy_created" = "1" ]; then
		$SUDO rm -f /usr/sbin/policy-rc.d
	fi
	remove_stock_default_site
}

ensure_openssl() {
	if command -v openssl >/dev/null 2>&1; then
		return
	fi
	info "Ставлю openssl для резервного HTTPS..."
	apt_get update
	apt_get install -y openssl
	command -v openssl >/dev/null 2>&1 || die "openssl не установился"
}

write_nginx_http_bootstrap_config() {
	host="$1"
	$SUDO mkdir -p /etc/nginx/conf.d /etc/nginx/sites-available /etc/nginx/sites-enabled
	$SUDO tee /etc/nginx/conf.d/owrt-remote-map.conf >/dev/null <<'EOF'
map $http_upgrade $owrt_remote_connection_upgrade {
	default upgrade;
	'' close;
}
EOF
	$SUDO tee /etc/nginx/sites-available/owrt-remote >/dev/null <<EOF
server {
	listen $HTTP_PORT default_server;
	listen [::]:$HTTP_PORT default_server;
	server_name $host _;

	location /.well-known/acme-challenge/ {
		root $ACME_WEBROOT;
		default_type text/plain;
	}

	location / {
		return 404;
	}
}
EOF
	$SUDO ln -sf /etc/nginx/sites-available/owrt-remote /etc/nginx/sites-enabled/owrt-remote
	remove_stock_default_site
}

start_nginx_http_bootstrap() {
	host="$1"
	write_nginx_http_bootstrap_config "$host"
	$SUDO nginx -t || die "nginx: конфигурация не прошла проверку"
	start_nginx_unit || die "не удалось запустить nginx"
}

require_hub_files() {
	# HTTPS setup must preserve the installed core, its matching modules and
	# service. Only the coordinated updater may replace the Hub installation.
	[ -s /opt/owrt-remote/owrt-remote-hub.py ] || die "Hub не установлен. Сначала установите полный комплект OWRT Hub."
	[ -s /etc/systemd/system/owrt-remote.service ] || die "Не найдена служба Hub; требуется восстановление установки."
}

ensure_hub_http() {
	$SUDO mkdir -p "$ACME_WEBROOT/.well-known/acme-challenge"
	$SUDO chmod 755 "$STATE_DIR" "$ACME_WEBROOT" "$ACME_WEBROOT/.well-known" "$ACME_WEBROOT/.well-known/acme-challenge" 2>/dev/null || true
	if ! curl -fsS --max-time 3 http://127.0.0.1:8088/health >/dev/null 2>&1; then
		$SUDO systemctl restart owrt-remote
	fi
	i=1
	while [ "$i" -le 20 ]; do
		if curl -fsS --max-time 2 http://127.0.0.1:8088/health >/dev/null 2>&1; then
			return
		fi
		sleep 1
		i=$((i + 1))
	done
	die "Hub не ответил на http://127.0.0.1:8088/health"
}

check_nginx_http_bootstrap() {
	token="owrt-remote-acme-probe-$$"
	probe_dir="$ACME_WEBROOT/.well-known/acme-challenge"
	probe_path="$probe_dir/$token"
	$SUDO mkdir -p "$probe_dir"
	printf '%s\n' "$token" | $SUDO tee "$probe_path" >/dev/null
	i=1
	while [ "$i" -le 20 ]; do
		if [ "$(curl -fsS --max-time 3 "http://127.0.0.1/.well-known/acme-challenge/$token" 2>/dev/null || true)" = "$token" ]; then
			$SUDO rm -f "$probe_path"
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	$SUDO rm -f "$probe_path"
	return 1
}

certbot_email_args() {
	if [ -n "$EMAIL" ]; then
		printf '%s\n' "-m $EMAIL"
	else
		printf '%s\n' "--register-unsafely-without-email"
	fi
}

issue_cert() {
	host="$1"
	email_args="$(certbot_email_args)"
	staging_arg=""
	if [ "$STAGING" = "1" ]; then
		staging_arg="--staging"
	fi

	if is_ipv4 "$host"; then
		info "Получаю Let's Encrypt SSL для IP: $host"
		# shellcheck disable=SC2086
		$SUDO certbot certonly --non-interactive --agree-tos $staging_arg $email_args \
			--cert-name "$host" \
			--webroot --webroot-path "$ACME_WEBROOT" \
			--preferred-profile shortlived \
			--ip-address "$host"
	else
		info "Получаю Let's Encrypt SSL для домена: $host"
		# shellcheck disable=SC2086
		$SUDO certbot certonly --non-interactive --agree-tos $staging_arg $email_args \
			--cert-name "$host" \
			--webroot --webroot-path "$ACME_WEBROOT" \
			-d "$host"
	fi
}

use_letsencrypt_cert() {
	host="$1"
	TLS_CERT_MODE="letsencrypt"
	TLS_CERT_PATH="/etc/letsencrypt/live/$host/fullchain.pem"
	TLS_KEY_PATH="/etc/letsencrypt/live/$host/privkey.pem"
	[ -f "$TLS_CERT_PATH" ] || return 1
	[ -f "$TLS_KEY_PATH" ] || return 1
	return 0
}

generate_self_signed_cert() {
	host="$1"
	ensure_openssl
	cert_dir="/etc/owrt-remote/selfsigned/$host"
	cert_path="$cert_dir/fullchain.pem"
	key_path="$cert_dir/privkey.pem"
	conf_path="/tmp/owrt-remote-openssl-$$.cnf"
	alt_kind="DNS"
	if is_ipv4 "$host"; then
		alt_kind="IP"
	fi
	$SUDO mkdir -p "$cert_dir"
	cat >"$conf_path" <<EOF
[req]
distinguished_name = dn
x509_extensions = v3_req
prompt = no

[dn]
CN = $host

[v3_req]
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @alt_names

[alt_names]
$alt_kind.1 = $host
EOF
	$SUDO openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 3650 \
		-keyout "$key_path" \
		-out "$cert_path" \
		-config "$conf_path" >/dev/null 2>&1 || {
		rm -f "$conf_path"
		die "не смог создать резервный TLS-сертификат"
	}
	rm -f "$conf_path"
	$SUDO chmod 600 "$key_path"
	$SUDO chmod 644 "$cert_path"
	TLS_CERT_MODE="selfsigned"
	TLS_CERT_PATH="$cert_path"
	TLS_KEY_PATH="$key_path"
}

write_reality_nginx() {
	default_backend="${1:-$LEGACY_HTTPS_PORT}"
	$SUDO mkdir -p /var/www/owrt-remote-status
	if [ ! -e /var/www/owrt-remote-status/index.html ]; then
		$SUDO tee /var/www/owrt-remote-status/index.html >/dev/null <<'EOF'
<!doctype html>
<html lang="en"><meta charset="utf-8"><title>Service status</title>
<h1>Service status</h1><p>Operational.</p></html>
EOF
	fi
	$SUDO tee /etc/nginx/conf.d/owrt-remote-status.conf >/dev/null <<EOF
server {
	listen $HTTP_PORT;
	listen [::]:$HTTP_PORT;
	server_name $REALITY_HOST;

	location /.well-known/acme-challenge/ {
		root $ACME_WEBROOT;
		default_type text/plain;
	}

	location / {
		return 301 https://$REALITY_HOST\$request_uri;
	}
}

server {
	listen 127.0.0.1:$CAMO_PORT ssl;
	server_name $REALITY_HOST;
	ssl_certificate /etc/letsencrypt/live/$REALITY_HOST/fullchain.pem;
	ssl_certificate_key /etc/letsencrypt/live/$REALITY_HOST/privkey.pem;
	ssl_protocols TLSv1.2 TLSv1.3;
	server_tokens off;
	root /var/www/owrt-remote-status;
}
EOF
	# Debian/Ubuntu включает modules-enabled на верхнем уровне nginx.
	# SNI-маршрут: панель → loopback TLS-терминатор; камуфляж (Reality) → Xray
	# Hub; чужие домены и без SNI → прежний маршрут по умолчанию (внутренний
	# слушатель с перенесёнными HTTPS-vhost 3x-ui/Xray, либо камуфляж Reality,
	# если прежних сайтов нет). Камуфляж отдаёт Reality-fallback
	# (dest=127.0.0.1:$CAMO_PORT), а не напрямую из stream: Reality-клиент
	# приходит с SNI=$REALITY_HOST и должен попадать именно в Xray.
	$SUDO tee /etc/nginx/modules-enabled/99-owrt-remote-stream.conf >/dev/null <<EOF
stream {
	map \$ssl_preread_server_name \$owrt_remote_backend {
		$host 127.0.0.1:$PANEL_TLS_PORT;
		$REALITY_HOST 127.0.0.1:$XRAY_LISTEN_PORT;
		default 127.0.0.1:$default_backend;
	}

	server {
		listen $HTTPS_PORT;
		listen [::]:$HTTPS_PORT;
		# Диагностический loopback-вход: тот же map, что и публичный 443, —
		# позволяет проверять SNI-маршрут до/после переключения и при откате.
		listen 127.0.0.1:$SNI_TEST_PORT;
		ssl_preread on;
		proxy_pass \$owrt_remote_backend;
	}
}
EOF
}

set_hub_env() {
	# EnvironmentFile (hub.env) применяется systemd ПОВЕРХ Environment= из
	# drop-in: пустое OWRT_REMOTE_PUBLIC_URL= в hub.env перекрывало значение
	# из https.conf, и Hub получал пустой PUBLIC_URL. Значения, которые уже
	# есть в hub.env, пишем прямо туда.
	name="$1"
	value="$2"
	file="/etc/owrt-remote/hub.env"
	$SUDO mkdir -p /etc/owrt-remote
	if [ -r "$file" ] && grep -q "^${name}=" "$file" 2>/dev/null; then
		$SUDO sed -i "s|^${name}=.*|${name}=${value}|" "$file"
	else
		printf '%s=%s\n' "$name" "$value" | $SUDO tee -a "$file" >/dev/null
	fi
}

enable_nginx_tls() {
	host="$1"
	cert_path="$2"
	key_path="$3"
	hsts_line=""
	panel_listen="listen $HTTPS_PORT ssl;"
	if [ -n "$REALITY_HOST" ]; then
		# Перенос прежних HTTPS-vhost на внутренний слушатель и диагностика
		# конфликтов ДО переключения публичного 443.
		prepare_sni_mux_legacy
		# default-маршрут stream: прежние сайты (если есть) — на внутренний
		# слушатель 10443; при чистой установке чужие SNI и соединения без SNI
		# уходят на камуфляж Reality.
		legacy_default="$LEGACY_HTTPS_PORT"
		[ -z "$(legacy_vhost_files)" ] && legacy_default="$CAMO_PORT"
		write_reality_nginx "$legacy_default"
		panel_listen="listen 127.0.0.1:$PANEL_TLS_PORT ssl;"
	fi
	[ -f "$cert_path" ] || die "не найден сертификат: $cert_path"
	[ -f "$key_path" ] || die "не найден ключ: $key_path"
	if [ "$TLS_CERT_MODE" = "letsencrypt" ]; then
		hsts_line='	add_header Strict-Transport-Security "max-age=31536000" always;'
	fi

	# HTTPS и HTTP-redirect обслуживает nginx. Hub остается только на
	# внутреннем HTTP-порту 8088, чтобы не смешивать web-сессии между
	# прямым :80 и проксированным :443.
	$SUDO mkdir -p /etc/systemd/system/owrt-remote.service.d
	$SUDO tee /etc/systemd/system/owrt-remote.service.d/https.conf >/dev/null <<EOF
[Service]
Environment=OWRT_REMOTE_EXTRA_PORTS=
Environment=OWRT_REMOTE_BIND=127.0.0.1
Environment=OWRT_REMOTE_TLS_CERT=
Environment=OWRT_REMOTE_TLS_KEY=
Environment=OWRT_REMOTE_TLS_PORTS=
EOF
	# PUBLIC_URL живёт в hub.env (EnvironmentFile), а не в drop-in Environment=:
	# systemd применяет EnvironmentFile поверх Environment=.
	set_hub_env OWRT_REMOTE_PUBLIC_URL "https://$host"
	# A public Certbot certificate also protects the reverse transport. Keep
	# its settings separate from the HTTP listeners and outside Hub source.
	# Reverse TLS живёт в hub.env (EnvironmentFile), а не в drop-in Environment=:
	# systemd применяет EnvironmentFile ПОВЕРХ Environment=, и пустые
	# OWRT_REMOTE_REVERSE_TLS_*= из write_hub_env затирали drop-in reverse-tls.conf.
	if [ "$TLS_CERT_MODE" = letsencrypt ]; then
		set_hub_env OWRT_REMOTE_REVERSE_TLS_CERT "$cert_path"
		set_hub_env OWRT_REMOTE_REVERSE_TLS_KEY "$key_path"
		set_hub_env OWRT_REMOTE_REVERSE_TLS_SERVER_NAME "$host"
	else
		warn 'Для reverse TLS нужен доверенный сертификат; самоподписанный веб-сертификат автоматически не назначается туннелю.'
	fi

	$SUDO mkdir -p /etc/nginx/conf.d /etc/nginx/sites-available /etc/nginx/sites-enabled
	$SUDO tee /etc/nginx/sites-available/owrt-remote >/dev/null <<EOF
server {
	listen $HTTP_PORT default_server;
	listen [::]:$HTTP_PORT default_server;
	server_name $host _;

	location /.well-known/acme-challenge/ {
		root $ACME_WEBROOT;
		default_type text/plain;
	}

	location / {
		return 301 https://$host\$request_uri;
	}
}

server {
	$panel_listen
	server_name $host;

	ssl_certificate $cert_path;
	ssl_certificate_key $key_path;
$hsts_line
	keepalive_timeout 15s;
	keepalive_requests 100;
	send_timeout 30s;
	reset_timedout_connection on;

	client_max_body_size 64m;

	# Селектор версий — отдельный bootstrap-сервис на 127.0.0.1:8089. Его API
	# переживает установку/откат любой версии Hub, поэтому маршрут фиксирован
	# в nginx и не зависит от содержимого релизного файла.
	# Внешний селектор версий: статические файлы виджета (отдельно от релиза
	# Hub, чтобы UI переживал установку/откат любой версии).
	location = /hub-selector-widget.js {
		alias /opt/owrt-remote/hub-selector-widget.js;
		default_type application/javascript;
		add_header Cache-Control "no-cache";
	}

	location = /hub-selector-widget.css {
		alias /opt/owrt-remote/hub-selector-widget.css;
		default_type text/css;
		add_header Cache-Control "no-cache";
	}

	location /api/hub-update {
		proxy_pass http://127.0.0.1:8089;
		proxy_http_version 1.1;
		proxy_set_header Host \$http_host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$remote_addr;
		proxy_set_header X-Forwarded-Proto https;
		proxy_set_header X-Forwarded-Host \$http_host;
		proxy_set_header X-Forwarded-Port $HTTPS_PORT;
		proxy_read_timeout 3600s;
		proxy_send_timeout 3600s;
		proxy_connect_timeout 30s;
		proxy_buffering off;
		proxy_request_buffering off;
	}

	# Дашборд: инжекция виджета селектора версий перед </head>.
	# sub_filter требует буферизацию ответа и несжатый HTML от upstream (Hub
	# отдаёт HTML без gzip; Accept-Encoding "" страхует от будущих изменений).
	location = / {
		proxy_pass http://127.0.0.1:8088;
		proxy_http_version 1.1;
		proxy_set_header Host \$http_host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$remote_addr;
		proxy_set_header X-Forwarded-Proto https;
		proxy_set_header X-Forwarded-Host \$http_host;
		proxy_set_header X-Forwarded-Port $HTTPS_PORT;
		proxy_set_header Upgrade \$http_upgrade;
		proxy_set_header Connection \$owrt_remote_connection_upgrade;
		proxy_set_header Accept-Encoding "";
		proxy_read_timeout 3600s;
		proxy_send_timeout 3600s;
		proxy_connect_timeout 30s;
		proxy_buffering on;
		proxy_request_buffering off;
		sub_filter '</head>' '<link rel="stylesheet" href="/hub-selector-widget.css"><script defer src="/hub-selector-widget.js"></script></head>';
		sub_filter 'data-hub-update type="button"' 'data-hub-update type="button" hidden';
		sub_filter_once on;
	}

	location / {
		proxy_pass http://127.0.0.1:8088;
		proxy_http_version 1.1;
		proxy_set_header Host \$http_host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$remote_addr;
		proxy_set_header X-Forwarded-Proto https;
		proxy_set_header X-Forwarded-Host \$http_host;
		proxy_set_header X-Forwarded-Port $HTTPS_PORT;
		proxy_set_header Upgrade \$http_upgrade;
		proxy_set_header Connection \$owrt_remote_connection_upgrade;
		proxy_read_timeout 3600s;
		proxy_send_timeout 3600s;
		proxy_connect_timeout 30s;
		proxy_buffering off;
		proxy_request_buffering off;
	}
}
EOF
	$SUDO ln -sf /etc/nginx/sites-available/owrt-remote /etc/nginx/sites-enabled/owrt-remote
	remove_stock_default_site

	$SUDO mkdir -p /etc/letsencrypt/renewal-hooks/deploy
	$SUDO tee /etc/letsencrypt/renewal-hooks/deploy/owrt-remote-restart.sh >/dev/null <<'EOF'
#!/bin/sh
systemctl reload nginx >/dev/null 2>&1 || systemctl restart nginx >/dev/null 2>&1 || true
if systemctl is-active --quiet owrt-remote-xray; then
    systemctl try-restart owrt-remote-xray || exit 1
elif [ -f /etc/xray/owrt-remote.json ]; then
    # Юнит с ConditionPathExists пропускался, пока не было конфига (для
    # reverse TLS нужен доверенный сертификат). Сертификат есть — поднимаем.
    systemctl start owrt-remote-xray >/dev/null 2>&1 || true
fi
EOF
	$SUDO chmod +x /etc/letsencrypt/renewal-hooks/deploy/owrt-remote-restart.sh

	if command -v ufw >/dev/null 2>&1; then
		$SUDO ufw allow "${HTTPS_PORT}/tcp" || warn "Не удалось открыть TCP $HTTPS_PORT в UFW."
	fi

	$SUDO nginx -t || die "nginx: конфигурация не прошла проверку"
	$SUDO systemctl daemon-reload || die "systemd: не удалось перечитать службы"
	$SUDO systemctl restart owrt-remote || die "не удалось перезапустить Hub"
	start_nginx_unit || die "не удалось перезапустить nginx"
}

check_https() {
	i=1
	while [ "$i" -le 20 ]; do
		if curl -kfsS --max-time 3 --resolve "$host:$HTTPS_PORT:127.0.0.1" "https://$host/health" >/dev/null 2>&1; then
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	return 1
}

http_code() { # http_code <url> [resolve-host:port]
	if [ -n "${2:-}" ]; then
		curl -ksS -o /dev/null --max-time 10 -w '%{http_code}' --resolve "$2" "$1" 2>/dev/null || true
	else
		curl -ksS -o /dev/null --max-time 10 -w '%{http_code}' "$1" 2>/dev/null || true
	fi
}

verify_legacy_routes() {
	# Прежние HTTPS-сайты обязаны отвечать и напрямую (внутренний слушатель
	# $LEGACY_HTTPS_PORT), и через публичный 443 (stream default → тот же
	# слушатель). Проверяем по точным server_name прежних vhost; «000»/пусто —
	# это разрыв соединения/TLS, а не ответ сайта.
	names="$(legacy_server_names)"
	[ -n "$names" ] || { info "Прежних HTTPS-vhost не обнаружено — default-маршрут sni-mux ведёт на камуфляж."; return 0; }
	broken=0
	count=0
	for name in $names; do
		count=$((count + 1))
		[ "$count" -le 10 ] || break
		direct="$(http_code "https://$name:$LEGACY_HTTPS_PORT/" "$name:$LEGACY_HTTPS_PORT:127.0.0.1")"
		public="$(http_code "https://$name/" "$name:$HTTPS_PORT:127.0.0.1")"
		if [ -n "$direct" ] && [ "$direct" != "000" ]; then
			info "Старый сайт $name: внутренний :$LEGACY_HTTPS_PORT → $direct, публичный :$HTTPS_PORT → ${public:-нет ответа}"
		else
			warn "Старый сайт $name не отвечает на внутреннем слушателе :$LEGACY_HTTPS_PORT (код: ${direct:-нет ответа})"
			broken=1
		fi
		if [ -z "$public" ] || [ "$public" = "000" ]; then
			warn "Старый сайт $name не отвечает через публичный :$HTTPS_PORT (stream default)"
			broken=1
		fi
	done
	[ "$count" -eq 0 ] || info "Проверено прежних HTTPS-сайтов: $count"
	return "$broken"
}

verify_nginx_runtime() {
	# nginx -t проверяет только синтаксис: два stream-сервера на одном порту и
	# два блока на одном loopback-порту он пропускает. Поэтому проверяем
	# фактический маршрут по SNI и реальный ответ камуфляжа.
	broken=0
	if [ -n "$REALITY_HOST" ]; then
		panel_code="$(http_code "https://$host/health" "$host:$HTTPS_PORT:127.0.0.1")"
		if [ "$panel_code" = "200" ]; then
			info "SNI-маршрут $host:$HTTPS_PORT → 127.0.0.1:$PANEL_TLS_PORT: 200 (панель)"
		else
			warn "SNI-маршрут $host:$HTTPS_PORT → 127.0.0.1:$PANEL_TLS_PORT не отвечает (код: ${panel_code:-нет ответа})"
			broken=1
		fi
		camo_code="$(http_code "https://$REALITY_HOST/" "$REALITY_HOST:$HTTPS_PORT:127.0.0.1")"
		if [ "$camo_code" = "200" ]; then
			info "SNI-маршрут $REALITY_HOST:$HTTPS_PORT → 127.0.0.1:$XRAY_LISTEN_PORT: 200 (камуфляж через Reality)"
		elif systemctl is-active --quiet owrt-remote-xray 2>/dev/null; then
			warn "SNI-маршрут $REALITY_HOST:$HTTPS_PORT → 127.0.0.1:$XRAY_LISTEN_PORT не отвечает (код: ${camo_code:-нет ответа})"
			broken=1
		else
			info "SNI-маршрут $REALITY_HOST:$HTTPS_PORT: пропущен — owrt-remote-xray ещё не запущен (стартует после настройки HTTPS)"
		fi
		camo_page="$(http_code "https://$REALITY_HOST:$CAMO_PORT/" "$REALITY_HOST:$CAMO_PORT:127.0.0.1")"
		if [ "$camo_page" = "200" ]; then
			info "Камуфляжная страница 127.0.0.1:$CAMO_PORT: 200"
		else
			warn "Камуфляжная страница 127.0.0.1:$CAMO_PORT не отвечает (код: ${camo_page:-нет ответа})"
			broken=1
		fi
		# Диагностический loopback SNI-вход должен повторять маршрут публичного 443.
		test_entry="$(http_code "https://$host:$SNI_TEST_PORT/health" "$host:$SNI_TEST_PORT:127.0.0.1")"
		if [ "$test_entry" = "200" ]; then
			info "Временный SNI-вход 127.0.0.1:$SNI_TEST_PORT → панель: 200"
		else
			warn "Временный SNI-вход 127.0.0.1:$SNI_TEST_PORT не отвечает (код: ${test_entry:-нет ответа})"
			broken=1
		fi
		verify_legacy_routes || broken=1
	else
		panel_code="$(http_code "https://$host/health" "$host:$HTTPS_PORT:127.0.0.1")"
		if [ "$panel_code" = "200" ]; then
			info "Панель https://$host:$HTTPS_PORT/health: 200"
		else
			warn "Панель https://$host:$HTTPS_PORT/health не отвечает (код: ${panel_code:-нет ответа})"
			broken=1
		fi
	fi
	return "$broken"
}

# --- selector-only: маршруты селектора на существующем VPS ------------------
# Добавляет ТОЛЬКО маршруты селектора версий в существующий vhost панели
# (hub-selector-widget.{js,css}, /api/hub-update -> 127.0.0.1:8089, инжекция
# виджета и скрытие старой кнопки). TLS/reality/stream и остальные директивы
# не трогаются. Идемпотентно: повторный запуск ничего не меняет.
selector_vhost_path() {
	for candidate in /etc/nginx/conf.d/owrt-hub-loopback.conf /etc/nginx/sites-enabled/owrt-remote; do
		[ -f "$candidate" ] || continue
		grep -Eq '^[[:space:]]*proxy_pass[[:space:]]+http://127\.0\.0\.1:8088;' "$candidate" || continue
		printf '%s\n' "$candidate"
		return 0
	done
	return 1
}

ensure_selector_map() {
	$SUDO mkdir -p /etc/nginx/conf.d
	[ -f /etc/nginx/conf.d/owrt-remote-map.conf ] && return 0
	$SUDO tee /etc/nginx/conf.d/owrt-remote-map.conf >/dev/null <<'EOF'
map $http_upgrade $owrt_remote_connection_upgrade {
	default upgrade;
	'' close;
}
EOF
}

enable_selector_routes() {
	vhost="$(selector_vhost_path)" || die "nginx: не найден активный vhost панели для подключения селектора"
	if grep -q 'location = /hub-selector-widget.js' "$vhost" 2>/dev/null; then
		info "nginx: маршруты селектора уже присутствуют в $vhost (повторный запуск безопасен)."
		$SUDO nginx -t >/dev/null 2>&1 || die "nginx: конфигурация не проходит проверку"
		return 0
	fi
	ensure_selector_map
	snippet="$(mktemp /tmp/owrt-selector-nginx.XXXXXX)" || die "не удалось создать временный файл"
	$SUDO tee "$snippet" >/dev/null <<EOF
	# Селектор версий — отдельный bootstrap-сервис на 127.0.0.1:8089. Его API
	# переживает установку/откат любой версии Hub, поэтому маршрут фиксирован
	# в nginx и не зависит от содержимого релизного файла.
	location = /hub-selector-widget.js {
		alias /opt/owrt-remote/hub-selector-widget.js;
		default_type application/javascript;
		add_header Cache-Control "no-cache";
	}

	location = /hub-selector-widget.css {
		alias /opt/owrt-remote/hub-selector-widget.css;
		default_type text/css;
		add_header Cache-Control "no-cache";
	}

	location /api/hub-update {
		proxy_pass http://127.0.0.1:8089;
		proxy_http_version 1.1;
		proxy_set_header Host \$http_host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$remote_addr;
		proxy_set_header X-Forwarded-Proto https;
		proxy_set_header X-Forwarded-Host \$http_host;
		proxy_set_header X-Forwarded-Port $HTTPS_PORT;
		proxy_read_timeout 3600s;
		proxy_send_timeout 3600s;
		proxy_connect_timeout 30s;
		proxy_buffering off;
		proxy_request_buffering off;
	}

	# Дашборд: инжекция виджета селектора версий перед </head>.
	location = / {
		proxy_pass http://127.0.0.1:8088;
		proxy_http_version 1.1;
		proxy_set_header Host \$http_host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$remote_addr;
		proxy_set_header X-Forwarded-Proto https;
		proxy_set_header X-Forwarded-Host \$http_host;
		proxy_set_header X-Forwarded-Port $HTTPS_PORT;
		proxy_set_header Upgrade \$http_upgrade;
		proxy_set_header Connection \$owrt_remote_connection_upgrade;
		proxy_set_header Accept-Encoding "";
		proxy_read_timeout 3600s;
		proxy_send_timeout 3600s;
		proxy_connect_timeout 30s;
		proxy_buffering on;
		proxy_request_buffering off;
		sub_filter '</head>' '<link rel="stylesheet" href="/hub-selector-widget.css"><script defer src="/hub-selector-widget.js"></script></head>';
		sub_filter 'data-hub-update type="button"' 'data-hub-update type="button" hidden';
		sub_filter_once on;
	}
EOF
	if ! $SUDO python3 - "$vhost" "$snippet" <<'PY'
import re
import sys
from pathlib import Path

vhost, snippet_path = sys.argv[1], sys.argv[2]
text = Path(vhost).read_text(encoding="utf-8-sig")
if "location = /hub-selector-widget.js" in text:
    raise SystemExit(0)
snippet = Path(snippet_path).read_text(encoding="utf-8").rstrip("\n")
lines = text.splitlines()
anchor = None
for i, line in enumerate(lines):
    if not re.match(r'^[ \t]*location[ \t]+/[ \t]*\{', line):
        continue
    for j in range(i + 1, len(lines)):
        if re.match(r'^[ \t]*\}', lines[j]):
            break
        if re.match(r'^[ \t]*proxy_pass[ \t]+http://127\.0\.0\.1:8088;', lines[j]):
            anchor = i
            break
    if anchor is not None:
        break
if anchor is None:
    raise SystemExit("не найден прокси-блок панели (proxy_pass http://127.0.0.1:8088) в " + vhost)
lines[anchor:anchor] = snippet.split("\n") + [""]
Path(vhost).write_text("\n".join(lines) + "\n", encoding="utf-8")
print("маршруты селектора вставлены в " + vhost)
PY
	then
		rm -f "$snippet"
		die "не удалось добавить маршруты селектора в $vhost"
	fi
	rm -f "$snippet"
	$SUDO nginx -t || die "nginx: конфигурация не прошла проверку после добавления маршрутов селектора"
	if ! $SUDO systemctl reload nginx >/dev/null 2>&1; then
		start_nginx_unit || die "не удалось перезапустить nginx"
	fi
	info "nginx: маршруты селектора добавлены в $vhost."
}

main() {
	if [ "$SELECTOR_ONLY" = "1" ]; then
		info "Настраиваю только маршруты селектора версий (без TLS/reality/stream)..."
		trap cleanup_on_exit EXIT
		require_hub_files
		snapshot_nginx_state
		enable_selector_routes
		HTTPS_FINAL_OK=1
		info "Маршруты селектора версий настроены."
		return 0
	fi
	host="$(detect_host)"
	[ -n "$host" ] || die "не смог определить IP/домен. Запусти: sh -s -- YOUR_DOMAIN_OR_IP"

	printf '%s\n' "$host" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9.-]*$' || die "Некорректный адрес панели"
	if [ -n "$REALITY_HOST" ]; then
		for domain in "$host" "$REALITY_HOST"; do
			printf '%s\n' "$domain" | grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*$' ||
				die "Для SNI нужны два доменных имени"
		done
		[ "$host" != "$REALITY_HOST" ] || die "SNI Reality и домен панели должны различаться"
	elif [ -e /etc/nginx/modules-enabled/99-owrt-remote-stream.conf ]; then
		warn "Найден конфиг SNI-mux без домена Reality: удалю его, чтобы 443/tcp остался у панели. Для sni-mux передай второй домен."
	fi
	info "Включаю HTTPS для $APP_NAME..."
	info "Адрес: $host"
	trap cleanup_on_exit EXIT
	require_hub_files
	snapshot_nginx_state
	install_certbot
	install_nginx
	# Один владелец на каждый порт: убираем дубли прежних установщиков до
	# того, как решаем, сохранять ли действующий vhost.
	cleanup_stale_nginx_configs
	if is_ipv4 "$host" && ! certbot --help all 2>/dev/null | grep -q -- '--ip-address'; then
		die "этот certbot не умеет IP-сертификаты. Нужен свежий certbot 5.4+ через snap."
	fi
	ensure_hub_http
	# Не заменяем действующий HTTPS-vhost до получения сертификата: временная
	# HTTP-конфигурация нужна только там, где HTTPS ещё не поднят. Иначе отказ
	# Certbot оставляет панель без HTTPS (возврат делает cleanup_on_exit).
	if has_working_https_vhost; then
		info "Действующий HTTPS-vhost найден; сохраняю его до получения сертификата."
		$SUDO nginx -t || die "nginx: действующая конфигурация не проходит проверку"
		start_nginx_unit || die "не удалось перезапустить nginx с действующей конфигурацией"
	else
		start_nginx_http_bootstrap "$host"
	fi
	if ! check_nginx_http_bootstrap; then
		die "временный HTTP на порту $HTTP_PORT не отвечает локально. Проверь, не занят ли порт $HTTP_PORT другим сервисом"
	fi
	# HTTP-01 требует входящий TCP ещё до первого вызова Certbot.
	if command -v ufw >/dev/null 2>&1; then
		$SUDO ufw allow "${HTTP_PORT}/tcp" || warn "Не удалось открыть TCP $HTTP_PORT в UFW для HTTP-01."
	fi
	if [ -n "$REALITY_HOST" ]; then
		(issue_cert "$REALITY_HOST" && use_letsencrypt_cert "$REALITY_HOST") ||
			die "Не получен сертификат для $REALITY_HOST"
	fi
	if issue_cert "$host" && use_letsencrypt_cert "$host"; then
		info "Let's Encrypt сертификат получен."
	else
		warn "Let's Encrypt не выдал сертификат. Включаю резервный HTTPS на самоподписанном сертификате."
		generate_self_signed_cert "$host"
	fi
	enable_nginx_tls "$host" "$TLS_CERT_PATH" "$TLS_KEY_PATH"
	if ! check_https; then
		$SUDO systemctl status owrt-remote --no-pager -l || true
		die "HTTPS не ответил на https://$host/health"
	fi
	# nginx -t уже прошёл внутри enable_nginx_tls; здесь проверяем рантайм:
	# фактический SNI-маршрут и ответ камуфляжа на loopback-порту.
	if ! verify_nginx_runtime; then
		warn "Рантайм nginx расходится с конфигом: смотри строки выше и /etc/nginx (nginx -t при этом зелёный)."
	fi
	HTTPS_FINAL_OK=1

	info ""
	info "============================================================"
	info "HTTPS включен"
	info "============================================================"
	if [ "$TLS_CERT_MODE" = "selfsigned" ]; then
		info "Сертификат: самоподписанный резервный"
	fi
	info "Панель:"
	info "  https://$host/"
	info "  http://$host/"
	info ""
	info "Проверь:"
	info "  sudo ss -lntp | grep -E ':($HTTP_PORT|$HTTPS_PORT|$PANEL_TLS_PORT|$CAMO_PORT|8088)'"
	info "  curl -k --resolve $host:$HTTPS_PORT:127.0.0.1 https://$host/health"
	if [ -n "$REALITY_HOST" ]; then
		info "  curl -k --resolve $host:$HTTPS_PORT:127.0.0.1 https://$host/health   # SNI → 127.0.0.1:$PANEL_TLS_PORT"
		info "  curl -k --resolve $REALITY_HOST:$CAMO_PORT:127.0.0.1 https://$REALITY_HOST:$CAMO_PORT/"
	fi
	info "============================================================"
}

main "$@"
