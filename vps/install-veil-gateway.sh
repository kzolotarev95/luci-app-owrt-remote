#!/bin/sh
# =============================================================================
# OWRT Veil Gateway — установщик/обновление серверной части (VPS).
#
# Идемпотентен: повторный запуск сохраняет конфигурацию и ключи Gateway.
#   - Код и systemd-юнит обновляются на месте.
#   - Каталог состояния (/var/lib/owrt-veil: hub.key/hub.pub/veil.db) и
#     EnvironmentFile (/etc/owrt-veil/gateway.env) никогда не удаляются и не
#     перезаписываются.
#   - Уже работающий Gateway (управляемый или установленный вручную), который
#     отвечает на loopback /health, не трогается.
#
# Источник — только публичный GitHub:
#   https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main
# Базовый URL можно переопределить переменной RAW_BASE (используется
# установщиком Hub, чтобы качать артефакты из одного источника).
#
# Использование:
#   curl -fsSL https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install-veil-gateway.sh -o /tmp/install-veil-gateway.sh && sudo sh /tmp/install-veil-gateway.sh
# =============================================================================

set -eu

[ "$(id -u)" -eq 0 ] || { echo 'ERROR: run as root (sudo).' >&2; exit 1; }

base="${RAW_BASE:-https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main}"
service=owrt-veil-gateway.service
unit="/etc/systemd/system/$service"
prefix=/opt/owrt-veil
state=/var/lib/owrt-veil
env_file=/etc/owrt-veil/gateway.env
api_port="${OWRT_VEIL_API_PORT:-8098}"

info() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }

# API/health может быть перенастроен в EnvironmentFile. Учитываем его, чтобы
# проверка не «ошибочно» посчитала здоровый Gateway нерабочим.
if [ -z "${OWRT_VEIL_API_PORT:-}" ] && [ -r "$env_file" ]; then
    configured="$(sed -n 's/^[[:space:]]*OWRT_VEIL_API_PORT=//p' "$env_file" | tail -n 1 | tr -d '"' | tr -d "'")"
    [ -z "$configured" ] || api_port="$configured"
fi
health="http://127.0.0.1:${api_port}/health"

gateway_healthy() {
    curl -fsS --max-time 5 "$health" >/dev/null 2>&1
}

is_active() {
    systemctl is-active --quiet "$service" 2>/dev/null
}

need_cmd() { command -v "$1" >/dev/null 2>&1 || { echo "ERROR: не найдена команда: $1" >&2; exit 1; }; }

# ---------------------------------------------------------------------------
# 1. Быстрый путь: живой Gateway уже отвечает — ничего не меняем (сохраняем
#    ключи/конфигурацию и не перезапускаем работающую службу).
# ---------------------------------------------------------------------------
if gateway_healthy; then
    if is_active; then
        info "Veil Gateway уже активен (health: $health)."
    else
        info "Veil Gateway уже отвечает на $health вне юнита $service (ручная установка). Оставляю как есть."
    fi
    exit 0
fi

need_cmd curl
need_cmd systemctl
need_cmd python3

# ---------------------------------------------------------------------------
# 2. Зависимость: только проверенная библиотека cryptography.
# ---------------------------------------------------------------------------
if ! /usr/bin/python3 -c 'import cryptography' >/dev/null 2>&1; then
    info "Устанавливаю python3-cryptography..."
    if ! command -v apt-get >/dev/null 2>&1; then
        echo "ERROR: нужен apt-get (Ubuntu/Debian) для python3-cryptography." >&2
        exit 1
    fi
    apt-get update || { echo "ERROR: apt-get update не удался." >&2; exit 1; }
    apt-get install -y python3-cryptography || { echo "ERROR: не удалось установить python3-cryptography." >&2; exit 1; }
fi

# ---------------------------------------------------------------------------
# 3. Загрузка и проверка артефактов во временный каталог (до изменения системы).
# ---------------------------------------------------------------------------
fresh=1
# Явный `if` вместо AND-OR цепочки: под `set -e` последний `[ -e ... ]` в
# цепочке `|| ... && fresh=0` может коротко замкнуть и вернуть ненулевой код,
# что прервало бы установку на чистой машине.
if [ -e "$unit" ] || [ -e "$prefix/owrt-veil-gateway.py" ] || [ -e "$state" ]; then
    fresh=0
fi

tmp="$(mktemp -d)"
backup="$(mktemp -d)"
trap 'rm -rf "$tmp" "$backup"' EXIT
mkdir -p "$tmp/veil"

info "Загружаю код Veil Gateway из $base ..."
for file in owrt-veil-gateway.py owrt-veil-run.sh owrt-veil-gateway.service owrt-veil-backup.sh owrt-veil-rollback.sh; do
    curl -fsSL --max-time 60 "$base/vps/$file" -o "$tmp/$file" ||
        { echo "ERROR: не удалось загрузить vps/$file" >&2; exit 1; }
done
for file in __init__.py crypto.py frames.py handshake.py session.py; do
    curl -fsSL --max-time 60 "$base/veil/$file" -o "$tmp/veil/$file" ||
        { echo "ERROR: не удалось загрузить veil/$file" >&2; exit 1; }
done

# Валидация импортов и CLI до установки: не портим рабочую установку битым кодом.
if ! PYTHONPATH="$tmp" /usr/bin/python3 "$tmp/owrt-veil-gateway.py" --help >/dev/null; then
    echo "ERROR: скачанный код Veil Gateway не проходит проверку импорта/CLI." >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# 4. Резервная копия текущего кода/юнита (для отката при неудачном обновлении).
#    Каталог состояния и gateway.env намеренно не трогаем.
# ---------------------------------------------------------------------------
was_active=0
if is_active; then was_active=1; fi

if [ "$fresh" = 0 ]; then
    for file in owrt-veil-gateway.py owrt-veil-run.sh owrt-veil-backup.sh owrt-veil-rollback.sh; do
        [ ! -e "$prefix/$file" ] || cp -a "$prefix/$file" "$backup/$file"
    done
    for file in __init__.py crypto.py frames.py handshake.py session.py; do
        [ ! -e "$prefix/veil/$file" ] || cp -a "$prefix/veil/$file" "$backup/$file"
    done
    [ ! -e "$unit" ] || cp -a "$unit" "$backup/owrt-veil-gateway.service"
fi

# ---------------------------------------------------------------------------
# 5. Установка кода и юнита.
# ---------------------------------------------------------------------------
install -d -m 0755 "$prefix" "$prefix/veil"
install -d -m 0700 "$state"
install -m 0755 "$tmp/owrt-veil-gateway.py" "$tmp/owrt-veil-run.sh" "$tmp/owrt-veil-backup.sh" "$tmp/owrt-veil-rollback.sh" "$prefix/"
install -m 0644 "$tmp"/veil/*.py "$prefix/veil/"
install -m 0644 "$tmp/$service" "$unit"

restore_on_failure() {
    # Откатываем только то, что записал этот запуск; состояние/конфигурация остаются.
    if [ "$fresh" = 0 ]; then
        for file in owrt-veil-gateway.py owrt-veil-run.sh owrt-veil-backup.sh owrt-veil-rollback.sh; do
            [ ! -e "$backup/$file" ] || cp -a "$backup/$file" "$prefix/$file"
        done
        for file in __init__.py crypto.py frames.py handshake.py session.py; do
            [ ! -e "$backup/$file" ] || cp -a "$backup/$file" "$prefix/veil/$file"
        done
        if [ -e "$backup/owrt-veil-gateway.service" ]; then
            cp -a "$backup/owrt-veil-gateway.service" "$unit"
        else
            rm -f "$unit"
        fi
    else
        rm -f "$unit" "$prefix/owrt-veil-gateway.py" "$prefix/owrt-veil-run.sh" "$prefix/owrt-veil-backup.sh" "$prefix/owrt-veil-rollback.sh" "$prefix/veil/"*.py
        rmdir "$prefix/veil" "$prefix" 2>/dev/null || true
    fi
    systemctl daemon-reload >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------------------
# 6. Запуск службы и проверка loopback /health.
# ---------------------------------------------------------------------------
systemctl daemon-reload || { echo "ERROR: systemctl daemon-reload не удался." >&2; restore_on_failure; exit 1; }

started=0
if [ "$fresh" = 1 ]; then
    if systemctl enable --now "$service"; then
        started=1
    else
        echo "ERROR: не удалось включить/запустить $service." >&2
    fi
else
    systemctl enable "$service" >/dev/null 2>&1 || true
    if systemctl restart "$service"; then
        started=1
    else
        echo "ERROR: не удалось перезапустить $service." >&2
    fi
fi

ok=0
if [ "$started" = 1 ]; then
    i=1
    while [ "$i" -le 15 ]; do
        if gateway_healthy; then
            ok=1
            break
        fi
        sleep 1
        i=$((i + 1))
    done
fi

if [ "$ok" = 1 ]; then
    info "Veil Gateway готов. Роутерный транспорт: TCP 8446; API/health: $health."
    exit 0
fi

# ---------------------------------------------------------------------------
# 7. Ошибка видна: журнал службы + откат кода/юнита (ключи и конфигурация живы).
# ---------------------------------------------------------------------------
echo "ERROR: Veil Gateway не поднялся или не ответил на $health." >&2
journalctl -u "$service" -n 25 --no-pager >&2 || true
restore_on_failure
if [ "$fresh" = 0 ] && [ "$was_active" = 1 ]; then
    # Вернуть прежнюю (работавшую) сборку в строй, если до обновления служба жила.
    systemctl restart "$service" >/dev/null 2>&1 || true
fi
exit 1
