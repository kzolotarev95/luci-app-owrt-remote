#!/bin/sh
# Проверка установщика Hub (install-vps.sh) через точку входа main():
#   - чистая установка без HUB_PASSWORD: init создаёт учётку и hub-login.txt
#     (как load_auth), пароль из hub-login.txt сохраняется;
#   - чистая установка с HUB_PASSWORD: применяется именно он, даже если init
#     уже создал учётку;
#   - повторный запуск при установленном Hub идёт в ветку обслуживания и
#     НЕ скачивает файлы, не трогает systemd-юниты, firewall и HTTPS;
#   - обслуживание с RESET_LOGIN=0 сохраняет учётку, БД и hub-login.txt;
#   - обслуживание с RESET_LOGIN=1 атомарно заменяет hub-login.txt и учётку;
#   - сбой set-login: прежний hub-login.txt сохранён, временный файл удалён;
#   - ошибка подготовки (целевой путь — каталог, либо не создать временный
#     файл): прежний hub-login.txt сохранён, set-login не вызывался;
#   - сбой финальной замены: новый (уже действующий) пароль остаётся во
#     временном файле (0600), путь сообщается root, сам пароль не выводится;
#   - права state-файлов: STATE_DIR=700, hub.db/hub-login.txt/hub-auth.json=600;
#   - установщик не удаляет HTTPS-материалы, а enable-https.sh не ослабляет
#     права STATE_DIR и держит ACME webroot вне каталога состояния.
#
# Запуск на стенде Ubuntu/Debian (без sudo, без сети):
#   sh tests/test-install-idempotent.sh
set -u

HERE="$(CDPATH= cd "$(dirname "$0")" && pwd)"
INSTALLER="$HERE/../vps/install-vps.sh"
[ -f "$INSTALLER" ] || { echo "SKIP: нет установщика $INSTALLER" >&2; exit 2; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/owrt-install-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

STATE="$TMP/state"
BIN="$TMP/opt/owrt-remote"
MARKER="$TMP/hub-installed-marker"
FLAG="$TMP/full-install-ran"
mkdir -p "$STATE" "$BIN"

# Фейковый owrt-remote-run.sh: init создаёт БД и (при отсутствии auth)
# бутстрапит учётку + hub-login.txt, как load_auth реального Hub; set-login
# пишет только hub-auth.json (пароль в открытом виде хранит лишь hub-login.txt,
# который ведёт установщик). Поддержка инъекции сбоя set-login — для проверки,
# что прежний hub-login.txt сохраняется.
cat > "$BIN/owrt-remote-run.sh" <<'EOF'
#!/bin/sh
set -u
state_dir="${OWRT_REMOTE_STATE_DIR:-/var/lib/owrt-remote}"
if [ -n "${OWRT_TEST_FAIL_SET_LOGIN:-}" ] && [ "${1:-}" = "set-login" ]; then
	echo "injected set-login failure" >&2
	exit 1
fi
case "${1:-}" in
  init)
    [ -e "$state_dir/hub.db" ] || printf 'db-v1\n' > "$state_dir/hub.db"
    if [ ! -e "$state_dir/hub-auth.json" ]; then
      printf '{"username":"admin","password":"bootstrap-secret"}\n' > "$state_dir/hub-auth.json"
      printf 'username: admin\npassword: bootstrap-secret\n' > "$state_dir/hub-login.txt"
    fi
    ;;
  set-login)
    u=""; p=""
    shift
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --username) u="$2"; shift 2 ;;
        --password) p="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    printf '{"username":"%s","password":"%s"}\n' "$u" "$p" > "$state_dir/hub-auth.json"
    ;;
esac
exit 0
EOF
chmod +x "$BIN/owrt-remote-run.sh"

# Загружаем установщик как библиотеку (main не выполняется).
OWRT_REMOTE_LIB_ONLY=1
. "$INSTALLER"

# Песочница: без sudo, изолированные пути, детерминированный пароль.
SUDO=""
STATE_DIR="$STATE"
HUB_RUN="$BIN/owrt-remote-run.sh"
HUB_INSTALL_MARKER="$MARKER"
HUB_LOGIN="admin"
HUB_PASSWORD=""
RESET_LOGIN="0"
export OWRT_REMOTE_STATE_DIR="$STATE"
generate_password() { printf 'generated-secret-0123456789'; }

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
perms() { stat -c '%a' "$1"; }

# Тяжёлые/системные шаги полной установки подменяем моками. Каждый помечает
# себя во FLAG — так проверяем, что ветка обслуживания их не вызывает.
flag_full() { : > "$FLAG"; }
install_packages() { flag_full; }
install_xray_binary() { flag_full; }
install_files() { flag_full; }
install_python_deps_v2() { flag_full; }
install_xray_service() { flag_full; }
open_firewall() { flag_full; }
install_log_limits() { flag_full; }
enable_https() { HTTPS_OK=0; flag_full; }
systemctl() { flag_full; }
need_cmd() { :; }
detect_vps_host() { printf '203.0.113.10'; }
check_hub() { HUB_PORT80_OK=1; return 0; }

# Инъекции сбоев на уровне установщика (mktemp/mv). Управляются переменными
# OWRT_TEST_FAIL_*; в обычном режиме делегируют реальной команде.
mktemp() {
	if [ -n "${OWRT_TEST_FAIL_MKTEMP:-}" ]; then
		echo "injected mktemp failure" >&2
		return 1
	fi
	command mktemp "$@"
}
mv() {
	if [ -n "${OWRT_TEST_FAIL_MV:-}" ]; then
		echo "injected mv failure" >&2
		return 1
	fi
	command mv "$@"
}

# Чистое окружение / установленный Hub.
make_fresh() { rm -rf "$STATE" "$MARKER" "$FLAG"; mkdir -p "$STATE"; }
make_installed() {
	make_fresh
	touch "$MARKER"
	printf 'db-v1\n' > "$STATE/hub.db"
	printf '{"username":"admin","password":"user-changed-secret"}\n' > "$STATE/hub-auth.json"
	printf 'username: admin\npassword: user-changed-secret\n' > "$STATE/hub-login.txt"
}
no_temp_left() {
	leftover="$(ls "$STATE"/.hub-login.* 2>/dev/null)"
	[ -z "$leftover" ] || fail "остался временный файл пароля: $leftover"
}

# --- 1. Чистая установка без HUB_PASSWORD: init создаёт учётку и
#        hub-login.txt; установщик их не перезаписывает. ---
make_fresh
RESET_LOGIN=0
HUB_PASSWORD=""
( main >/dev/null 2>&1 ) || fail "чистая установка без HUB_PASSWORD завершилась с ошибкой"
[ -e "$STATE/hub.db" ] || fail "чистая установка не создала hub.db"
[ -e "$STATE/hub-auth.json" ] || fail "чистая установка не создала hub-auth.json"
[ -e "$STATE/hub-login.txt" ] || fail "чистая установка не создала hub-login.txt"
grep -q 'bootstrap-secret' "$STATE/hub-login.txt" || fail "hub-login.txt не сохранил пароль от init (bootstrap)"
grep -q '"password":"bootstrap-secret"' "$STATE/hub-auth.json" || fail "hub-auth.json не сохранил учётку от init"
[ "$(perms "$STATE")" = "700" ] || fail "STATE_DIR не 700 (получено $(perms "$STATE"))"
[ "$(perms "$STATE/hub.db")" = "600" ] || fail "hub.db не 600 (получено $(perms "$STATE/hub.db"))"
[ "$(perms "$STATE/hub-login.txt")" = "600" ] || fail "hub-login.txt не 600 (получено $(perms "$STATE/hub-login.txt"))"
[ "$(perms "$STATE/hub-auth.json")" = "600" ] || fail "hub-auth.json не 600 (получено $(perms "$STATE/hub-auth.json"))"
no_temp_left

# --- 2. Чистая установка с HUB_PASSWORD: применяется именно он, даже если
#        init уже создал учётку. ---
make_fresh
RESET_LOGIN=0
HUB_PASSWORD="explicit-password-123456"
( main >/dev/null 2>&1 ) || fail "чистая установка с HUB_PASSWORD завершилась с ошибкой"
grep -q 'explicit-password-123456' "$STATE/hub-login.txt" || fail "HUB_PASSWORD не записан в hub-login.txt"
grep -q '"password":"explicit-password-123456"' "$STATE/hub-auth.json" || fail "HUB_PASSWORD не применён в hub-auth.json"
no_temp_left

# --- 3. Обслуживание (Hub установлен, RESET_LOGIN=0) сохраняет учётку, БД и
#        hub-login.txt, и НЕ выполняет шаги полной установки. ---
make_installed
printf 'db-v2-with-routers\n' > "$STATE/hub.db"
printf '{"username":"admin","password":"user-changed-secret"}\n' > "$STATE/hub-auth.json"
printf 'username: admin\npassword: user-changed-secret\n' > "$STATE/hub-login.txt"
AUTH_USER_CHANGED="$(cat "$STATE/hub-auth.json")"
DB_USER_CHANGED="$(cat "$STATE/hub.db")"
LOGIN_USER_CHANGED="$(cat "$STATE/hub-login.txt")"
rm -f "$FLAG"
RESET_LOGIN=0
HUB_PASSWORD=""
( main >/dev/null 2>&1 ) || fail "обслуживание (RESET_LOGIN=0) завершилось с ошибкой"
[ "$(cat "$STATE/hub-auth.json")" = "$AUTH_USER_CHANGED" ] || fail "обслуживание (RESET_LOGIN=0) изменило учётку"
[ "$(cat "$STATE/hub.db")" = "$DB_USER_CHANGED" ] || fail "обслуживание (RESET_LOGIN=0) изменило БД"
[ "$(cat "$STATE/hub-login.txt")" = "$LOGIN_USER_CHANGED" ] || fail "обслуживание (RESET_LOGIN=0) изменило hub-login.txt"
[ ! -e "$FLAG" ] || fail "обслуживание вызвало шаги полной установки (скачивание/systemd/firewall/HTTPS)"

# --- 4. Обслуживание с RESET_LOGIN=1 атомарно заменяет учётку и hub-login.txt. ---
make_installed
rm -f "$FLAG"
RESET_LOGIN=1
HUB_PASSWORD=""
( main >/dev/null 2>&1 ) || fail "обслуживание (RESET_LOGIN=1) завершилось с ошибкой"
grep -q '"username":"admin"' "$STATE/hub-auth.json" || fail "RESET_LOGIN=1 не перезаписал учётку"
grep -q 'generated-secret-0123456789' "$STATE/hub-auth.json" || fail "RESET_LOGIN=1 не записал новый пароль в учётку"
grep -q 'generated-secret-0123456789' "$STATE/hub-login.txt" || fail "RESET_LOGIN=1 не обновил hub-login.txt"
[ ! -e "$FLAG" ] || fail "обслуживание с RESET_LOGIN=1 вызвало шаги полной установки"
no_temp_left

# --- 5. Сбой set-login: прежний hub-login.txt сохранён, временный файл удалён. ---
make_installed
printf 'username: admin\npassword: previous-password\n' > "$STATE/hub-login.txt"
RESET_LOGIN=1
HUB_PASSWORD=""
export OWRT_TEST_FAIL_SET_LOGIN=1
if ( main >/dev/null 2>&1 ); then
	fail "main() должна завершиться ошибкой при сбое set-login"
fi
unset OWRT_TEST_FAIL_SET_LOGIN
grep -q 'previous-password' "$STATE/hub-login.txt" || fail "при сбое set-login hub-login.txt перезаписан паролем, который Hub не принял"
no_temp_left

# --- 6. Ошибка подготовки: целевой путь — каталог. Проверка пути допускает
#        замену и останавливает операцию до set-login. ---
make_installed
rm -rf "$STATE/hub-login.txt"
mkdir "$STATE/hub-login.txt"
printf 'auth-keep-dir\n' > "$STATE/hub-auth.json"
AUTH_BEFORE="$(cat "$STATE/hub-auth.json")"
RESET_LOGIN=1
HUB_PASSWORD=""
if ( main >/dev/null 2>&1 ); then
	fail "main() должна завершиться ошибкой при каталоге вместо hub-login.txt"
fi
[ "$(cat "$STATE/hub-auth.json")" = "$AUTH_BEFORE" ] || fail "при каталоге вместо hub-login.txt set-login изменил учётку"
[ -d "$STATE/hub-login.txt" ] || fail "hub-login.txt изменился при каталоге вместо файла"

# --- 7. Ошибка подготовки: не создать временный файл. Прежний hub-login.txt
#        жив, set-login не вызывался, временный файл не остался. ---
make_installed
printf 'username: admin\npassword: previous-password\n' > "$STATE/hub-login.txt"
printf 'auth-keep-mktemp\n' > "$STATE/hub-auth.json"
AUTH_BEFORE="$(cat "$STATE/hub-auth.json")"
RESET_LOGIN=1
HUB_PASSWORD=""
export OWRT_TEST_FAIL_MKTEMP=1
if ( main >/dev/null 2>&1 ); then
	fail "main() должна завершиться ошибкой при сбое создания временного файла"
fi
unset OWRT_TEST_FAIL_MKTEMP
[ "$(cat "$STATE/hub-auth.json")" = "$AUTH_BEFORE" ] || fail "при сбое mktemp set-login изменил учётку"
grep -q 'previous-password' "$STATE/hub-login.txt" || fail "при сбое mktemp hub-login.txt изменился"
no_temp_left

# --- 8. Сбой финальной замены: новый (уже действующий) пароль остаётся во
#        временном файле (0600), путь сообщается root, пароль в stderr не
#        выводится. ---
make_installed
printf 'username: admin\npassword: old-password\n' > "$STATE/hub-login.txt"
printf 'old-auth\n' > "$STATE/hub-auth.json"
RESET_LOGIN=1
HUB_PASSWORD=""
export OWRT_TEST_FAIL_MV=1
if ( main >/dev/null 2>"$TMP/err.log" ); then
	fail "main() должна завершиться ошибкой при сбое финальной замены hub-login.txt"
fi
unset OWRT_TEST_FAIL_MV
grep -q 'generated-secret-0123456789' "$STATE/hub-auth.json" || fail "set-login не применил новый пароль до сбоя финальной замены"
tmpfile="$(ls "$STATE"/.hub-login.* 2>/dev/null | head -n 1)"
[ -n "$tmpfile" ] || fail "временный файл с новым паролем не сохранён"
grep -q 'generated-secret-0123456789' "$tmpfile" || fail "временный файл не содержит действующий пароль"
[ "$(perms "$tmpfile")" = "600" ] || fail "временный файл не 600 (получено $(perms "$tmpfile"))"
grep -q 'old-password' "$STATE/hub-login.txt" || fail "при сбое финальной замены прежний hub-login.txt изменился"
grep -q '.hub-login' "$TMP/err.log" || fail "путь временного файла не сообщён root"
grep -q 'generated-secret-0123456789' "$TMP/err.log" && fail "пароль выведен в stderr"

# --- 9. Обслуживание срабатывает и по маркеру установки (без hub.db). ---
make_fresh
touch "$MARKER"
rm -f "$FLAG"
RESET_LOGIN=0
HUB_PASSWORD=""
( main >/dev/null 2>&1 ) || fail "обслуживание по маркеру установки завершилось с ошибкой"
[ ! -e "$FLAG" ] || fail "обслуживание по маркеру установки вызвало шаги полной установки"

# --- 10. print_result не печатает пароль в открытом виде. ---
if grep -Eq 'password:[[:space:]]*\$HUB_PASSWORD' "$INSTALLER"; then
	fail "установщик печатает пароль в открытом виде"
fi

# --- 11. Установщик не удаляет HTTPS-материалы (сертификаты/nginx-конфиг). ---
if grep -Eq 'rm[[:space:]-]+[^|]*(/etc/letsencrypt|/etc/nginx/sites-enabled/owrt-remote)' "$INSTALLER"; then
	fail "установщик содержит удаление HTTPS-материалов"
fi

# --- 12. enable-https.sh не ослабляет права STATE_DIR и держит ACME webroot
#         вне каталога состояния. ---
HTTPS_SH="$HERE/../vps/enable-https.sh"
if [ -f "$HTTPS_SH" ]; then
	if grep -Eq 'chmod[[:space:]]+755[[:space:]]+"\$STATE_DIR"' "$HTTPS_SH"; then
		fail "enable-https.sh выставляет 755 на STATE_DIR"
	fi
	if grep -Eq 'ACME_WEBROOT="\$STATE_DIR/acme-webroot"' "$HTTPS_SH"; then
		fail "ACME webroot внутри STATE_DIR"
	fi
fi

echo "OK: main() — чистая установка (с/без HUB_PASSWORD), обслуживание, сброс RESET_LOGIN=1, сбои set-login/подготовки/финальной замены hub-login.txt, защита HTTPS-материалов и ACME webroot вне STATE_DIR проверены."
