#!/bin/sh
set -u

APP_NAME="OWRT Hub"
STATE_DIR="${OWRT_REMOTE_STATE_DIR:-/var/lib/owrt-remote}"
ACME_WEBROOT="$STATE_DIR/acme-webroot"
HOSTNAME_ARG="${1:-${HTTPS_HOST:-}}"
REALITY_HOST="${2:-${OWRT_REMOTE_REALITY_SNI:-}}"
EMAIL="${EMAIL:-}"
STAGING="${STAGING:-0}"
TLS_CERT_MODE=""
TLS_CERT_PATH=""
TLS_KEY_PATH=""
SNAPSHOT_DIR=""
HTTPS_FINAL_OK=0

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
	$SUDO tar -C /etc/nginx -xf "$SNAPSHOT_DIR/nginx-config.tar"
	if $SUDO nginx -t >/dev/null 2>&1; then
		if [ -f "$SNAPSHOT_DIR/nginx-was-active" ]; then
			$SUDO systemctl enable nginx >/dev/null 2>&1 || true
		fi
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
	grep -rEl '^[[:space:]]*listen[[:space:]].*ssl' \
		/etc/nginx/sites-enabled /etc/nginx/conf.d 2>/dev/null | grep -q .
}

apt_get() {
	if ! command -v apt-get >/dev/null 2>&1; then
		die "нужен Ubuntu/Debian с apt-get"
	fi
	$SUDO apt-get -o DPkg::Lock::Timeout=300 "$@"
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

	command -v certbot >/dev/null 2>&1 || die "certbot не установился"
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
	set -- nginx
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
	$SUDO rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default
	$SUDO systemctl stop nginx >/dev/null 2>&1 || true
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
	listen 80 default_server;
	listen [::]:80 default_server;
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
	$SUDO rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default
}

start_nginx_http_bootstrap() {
	host="$1"
	write_nginx_http_bootstrap_config "$host"
	$SUDO nginx -t || die "nginx: конфигурация не прошла проверку"
	$SUDO systemctl enable --now nginx
	$SUDO systemctl restart nginx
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
	listen 127.0.0.1:9443 ssl;
	server_name $REALITY_HOST;
	ssl_certificate /etc/letsencrypt/live/$REALITY_HOST/fullchain.pem;
	ssl_certificate_key /etc/letsencrypt/live/$REALITY_HOST/privkey.pem;
	ssl_protocols TLSv1.2 TLSv1.3;
	server_tokens off;
	root /var/www/owrt-remote-status;
}
EOF
	# Debian/Ubuntu includes modules-enabled at nginx's top level.
	$SUDO tee /etc/nginx/modules-enabled/99-owrt-remote-stream.conf >/dev/null <<EOF
stream {
	map \$ssl_preread_server_name \$owrt_remote_backend {
		$host 127.0.0.1:8444;
		default 127.0.0.1:8443;
	}

	server {
		listen 443;
		listen [::]:443;
		ssl_preread on;
		proxy_pass \$owrt_remote_backend;
	}
}
EOF
}

enable_nginx_tls() {
	host="$1"
	cert_path="$2"
	key_path="$3"
	hsts_line=""
	panel_listen='listen 443 ssl;'
	if [ -n "$REALITY_HOST" ]; then
		write_reality_nginx
		panel_listen='listen 127.0.0.1:8444 ssl;'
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
Environment=OWRT_REMOTE_PUBLIC_URL=https://$host
Environment=OWRT_REMOTE_TLS_CERT=
Environment=OWRT_REMOTE_TLS_KEY=
Environment=OWRT_REMOTE_TLS_PORTS=
EOF
	# A public Certbot certificate also protects the reverse transport. Keep
	# its settings separate from the HTTP listeners and outside Hub source.
	if [ "$TLS_CERT_MODE" = letsencrypt ]; then
		$SUDO tee /etc/systemd/system/owrt-remote.service.d/reverse-tls.conf >/dev/null <<EOF
[Service]
Environment=OWRT_REMOTE_REVERSE_TLS_CERT=$cert_path
Environment=OWRT_REMOTE_REVERSE_TLS_KEY=$key_path
Environment=OWRT_REMOTE_REVERSE_TLS_SERVER_NAME=$host
EOF
	else
		warn 'Для reverse TLS нужен доверенный сертификат; самоподписанный веб-сертификат автоматически не назначается туннелю.'
	fi

	$SUDO mkdir -p /etc/nginx/conf.d /etc/nginx/sites-available /etc/nginx/sites-enabled
	$SUDO tee /etc/nginx/sites-available/owrt-remote >/dev/null <<EOF
server {
	listen 80 default_server;
	listen [::]:80 default_server;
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

	location / {
		proxy_pass http://127.0.0.1:8088;
		proxy_http_version 1.1;
		proxy_set_header Host \$http_host;
		proxy_set_header X-Real-IP \$remote_addr;
		proxy_set_header X-Forwarded-For \$remote_addr;
		proxy_set_header X-Forwarded-Proto https;
		proxy_set_header X-Forwarded-Host \$http_host;
		proxy_set_header X-Forwarded-Port 443;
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
	$SUDO rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default

	$SUDO mkdir -p /etc/letsencrypt/renewal-hooks/deploy
	$SUDO tee /etc/letsencrypt/renewal-hooks/deploy/owrt-remote-restart.sh >/dev/null <<'EOF'
#!/bin/sh
systemctl reload nginx >/dev/null 2>&1 || systemctl restart nginx >/dev/null 2>&1 || true
if systemctl is-active --quiet owrt-remote-xray; then
    systemctl try-restart owrt-remote-xray || exit 1
fi
EOF
	$SUDO chmod +x /etc/letsencrypt/renewal-hooks/deploy/owrt-remote-restart.sh

	if command -v ufw >/dev/null 2>&1; then
		$SUDO ufw allow 80/tcp >/dev/null 2>&1 || true
		$SUDO ufw allow 443/tcp >/dev/null 2>&1 || true
	fi

	$SUDO nginx -t || die "nginx: конфигурация не прошла проверку"
	$SUDO systemctl daemon-reload || die "systemd: не удалось перечитать службы"
	$SUDO systemctl restart owrt-remote || die "не удалось перезапустить Hub"
	$SUDO systemctl enable --now nginx || die "не удалось запустить nginx"
	$SUDO systemctl restart nginx || die "не удалось перезапустить nginx"
}

check_https() {
	i=1
	while [ "$i" -le 20 ]; do
		if curl -kfsS --max-time 3 --resolve "$host:443:127.0.0.1" "https://$host/health" >/dev/null 2>&1; then
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	return 1
}

main() {
	host="$(detect_host)"
	[ -n "$host" ] || die "не смог определить IP/домен. Запусти: sh -s -- YOUR_DOMAIN_OR_IP"

	printf '%s\n' "$host" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9.-]*$' || die "Некорректный адрес панели"
	if [ -n "$REALITY_HOST" ]; then
		for domain in "$host" "$REALITY_HOST"; do
			printf '%s\n' "$domain" | grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*$' ||
				die "Для SNI нужны два доменных имени"
		done
		[ "$host" != "$REALITY_HOST" ] || die "SNI Reality и домен панели должны различаться"
	elif [ -f /etc/nginx/modules-enabled/99-owrt-remote-stream.conf ]; then
		die "Укажите домен Reality вторым аргументом для действующей SNI-конфигурации"
	fi
	info "Включаю HTTPS для $APP_NAME..."
	info "Адрес: $host"
	trap cleanup_on_exit EXIT
	require_hub_files
	snapshot_nginx_state
	install_certbot
	install_nginx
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
		$SUDO systemctl enable --now nginx >/dev/null 2>&1 || true
		$SUDO systemctl restart nginx || die "не удалось перезапустить nginx с действующей конфигурацией"
	else
		start_nginx_http_bootstrap "$host"
	fi
	if ! check_nginx_http_bootstrap; then
		die "временный HTTP на 80 порту не отвечает локально. Проверь, не занят ли порт 80 другим сервисом"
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
	info "  sudo ss -lntp | grep -E ':(80|443|8088)'"
	info "  curl -k --resolve $host:443:127.0.0.1 https://$host/health"
	info "============================================================"
}

main "$@"
