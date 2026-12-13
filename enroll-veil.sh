#!/bin/sh
# First-time Veil enrollment using a short-lived code issued by the Hub owner.
set -eu
umask 077

fail() { printf '%s\n' "$*" >&2; exit 1; }
origin=${1:-}
token=${2:-}
case "$origin" in https://*) ;; *) fail 'Требуется HTTPS-адрес Hub.' ;; esac
case "$token" in *[!A-Za-z0-9_-]*|'') fail 'Нужна команда из карточки Hub.' ;; esac
[ "${#token}" = 43 ] || fail 'Нужна свежая команда из карточки Hub.'
[ "$(id -u)" = 0 ] || fail 'Выполните команду по SSH от root на OpenWrt.'
for tool in wget curl uci jsonfilter; do
	command -v "$tool" >/dev/null 2>&1 || fail 'Сначала установите панель OWRT Remote.'
done

work="$(mktemp -d /tmp/owrt-veil-connect.XXXXXX)"
trap 'rm -f -- "$work/veil.sh" "$work/request.json" "$work/response.json" "$work/hub.pub"; rmdir "$work"' EXIT
trap 'exit 1' HUP INT TERM
base='https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main'
wget -O "$work/veil.sh" "$base/files/usr/lib/owrt-remote/veil.sh"
OWRT_VEIL_NO_SERVICE=1 sh "$work/veil.sh" install
if command -v opkg >/dev/null 2>&1; then
	opkg list-installed owrt-veil-c | grep -q '^owrt-veil-c - ' || fail 'Нативный пакет Veil не установлен. Проверьте сообщение установщика.'
else
	apk info -e owrt-veil-c >/dev/null || fail 'Нативный пакет Veil не установлен. Проверьте сообщение установщика.'
fi
/usr/sbin/owrt-veil gen-keys >/dev/null
pub="$(/usr/sbin/owrt-veil device-pub)"
printf '%s\n' "$pub" | grep -Eq '^[0-9a-f]{64}$' || fail 'Не удалось прочитать публичный ключ устройства.'
printf '{"token":"%s","device_pub":"%s"}' "$token" "$pub" >"$work/request.json"
http_code="$(curl --proto '=https' --max-time 25 -sS -o "$work/response.json" -w '%{http_code}' \
	-H 'Content-Type: application/json' --data-binary @"$work/request.json" "$origin/api/veil/enrollment/claim")"
if [ "$http_code" != 200 ]; then
	jsonfilter -i "$work/response.json" -e '@.error' >&2 || true
	fail 'Подключение не завершилось. Получите новую команду в карточке Hub.'
fi

field() { jsonfilter -i "$work/response.json" -e "@.$1"; }
device="$(field device_id)"
host="$(field host)"
port="$(field port)"
hub_pub="$(field hub_pub)"
printf '%s\n' "$hub_pub" | grep -Eq '^[0-9a-f]{64}$' || fail 'Hub вернул некорректный ключ гейтвея.'
[ -n "$device" ] && [ -n "$host" ] && [ -n "$port" ] || fail 'Ответ Hub неполный.'
current="$(uci -q get owrtveil.main.device_id || true)"
[ -z "$current" ] || [ "$current" = "$device" ] || fail 'Veil уже связан с другой карточкой.'
LC_ALL=C awk '{
	for (i = 1; i <= length($0); i += 2) {
		a = index("0123456789abcdef", substr($0,i,1)) - 1
		b = index("0123456789abcdef", substr($0,i+1,1)) - 1
		printf "%c", 16*a+b
	}
}' <<EOF >"$work/hub.pub"
$hub_pub
EOF
[ "$(wc -c <"$work/hub.pub")" -eq 32 ] || fail 'Не удалось сохранить публичный ключ гейтвея.'
if [ -s /etc/owrt-veil/hub.pub ] && ! cmp -s /etc/owrt-veil/hub.pub "$work/hub.pub"; then
	fail 'На роутере уже закреплён ключ другого гейтвея.'
fi
cp "$work/hub.pub" /etc/owrt-veil/hub.pub
uci set owrtveil.main=veil
uci set "owrtveil.main.device_id=$device"
uci set "owrtveil.main.hub_host=$host"
uci set "owrtveil.main.hub_port=$port"
uci set owrtveil.main.enabled=1
uci commit owrtveil
/etc/init.d/owrt-veil enable
/etc/init.d/owrt-veil restart
printf '%s\n' 'Veil зарегистрирован, служба запущена. Проверьте статус Online в карточке Hub.'
