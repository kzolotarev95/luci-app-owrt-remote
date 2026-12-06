# ARCHITECTURE-NOTES — OWRT Hub (ветка codex/kz-v201-r3)

> Read-only карта архитектуры. Код не изменялся; только этот документ добавлен.
> Составлено для командного аудита: heartbeat rc=3, перезапуск Xray роутера,
> ошибка reverse TLS на VPS, разделение управления Xray VPS/роутера.

## 1. Контекст репозитория

- Репозиторий: `C:\Users\k.zolotarev95\Documents\owrt-201-r3-release`
- Ветка: `codex/kz-v201-r3`
- HEAD: `6257cd0` — `fix: пропуск render-client при пустом vps_host; тесты под retired v125-r9 floor`
- Последние коммиты:
  - `b2e21d1` feat: понятная установка VPS и запрет обновления на v125-r9
  - `bfe8845` Sign router-update.manifest for v201-r3
  - `3f7887d` Port accepted OWRT Hub 201-3 to the kz update channel
- Origin: `https://github.com/kzolotarev95/luci-app-owrt-remote` (только GitHub; GitVerse/GitLab не используются).
- Рабочее дерево чистое на момент аудита (`git status` без изменений до добавления этого файла).
- **БД Hub не хранится в репозитории** — это runtime-состояние на VPS (`/var/lib/owrt-remote/hub.db` через `OWRT_REMOTE_STATE_DIR`). Файл `hub.db` в дереве отсутствует.

## 2. Компоненты (топология)

```
┌────────────────────────────┐        HTTPS (hub_url/public_url)
│ Роутер OpenWrt             │ ──────────────────────────────────────┐
│  files/** (owrt-remote)    │                                        │
│  - /usr/sbin/owrt-remote   │  POST /api/heartbeat ────────────────▶ │
│  - /etc/init.d/owrt-remote │  (agent_identity/boot_id/uptime/…)     │
│  - control.sh (Xray ctl)   │                                        │
│  - apply-config.sh         │ ◀── hub_update + xray_command ──────── │
│  - /www/cgi-bin/owrt-remote│                                        │
│        (LuCI-интерфейс)    │                                        │
└──────────────┬─────────────┘                                        │
               │ VLESS reverse-туннель                                ▼
               │ (vps_host:vps_port 8445, vless_uuid)     ┌──────────────────────────┐
               └──────────────────────────────────────────▶│ VPS Xray (сервер)        │
                                                           │ /etc/xray/owrt-remote.json│
                                                           │ systemd owrt-remote-xray  │
                                                           └────────────┬─────────────┘
                                                                        │ reverse inbound
                                                                        ▼
┌──────────────────────────────────────────────────────────┐  ┌──────────────────────────┐
│ Hub backend (Python)                                     │  │ nginx (sni-mux)          │
│  vps/owrt-remote-hub.py  (+ hub_*.py, mobile_api.py)     │  │ :80/:443, panel TLS      │
│  systemd: owrt-remote.service (127.0.0.1:8088)           │  │ обратный прокси на 8088  │
│  entry: owrt-remote-run.sh serve                         │  └──────────────────────────┘
│  CLI: owrt-remote-run.sh render-xray / print-openwrt …    │
└──────────────────────────────────────────────────────────┘
        ▲
        │ HTTPS (браузер / Android APK 0.3.x)
   ┌────┴─────┐
   │ Пользователь │  (LuCI на роутере, Hub-панель, Android-приложение)
   └──────────┘
```

Три «владельца» процесса:
1. **Роутерный агент** (`files/**`, `package/luci-app-owrt-remote`): `/usr/sbin/owrt-remote` — shell-агент + LuCI-интерфейс.
2. **Hub backend** (`vps/owrt-remote-hub.py` + модули `hub_*.py`, `mobile_api.py`, `file_manager.py`): HTTP-сервер, SQLite, рендер конфигов, управление Xray VPS.
3. **VPS Xray (сервер)**: отдельный процесс (`systemd owrt-remote-xray`), конфиг `/etc/xray/owrt-remote.json` генерирует backend.

Дополнительно: **Android-клиент** (`android/**`, APK в `android/apk/*.apk`) — WebView-обёртка над Hub-панелью, использует `HubApiClient.java`/`HubUrlPolicy.java`.

## 3. Потоки данных

### 3.1 Heartbeat (опрос)
1. `procd`-инстанс `heartbeat` запускает `owrt-remote heartbeat-loop` (`files/etc/init.d/owrt-remote` L79-85; `files/usr/sbin/owrt-remote` L1432-1446).
2. Каждый интервал (`heartbeat_interval`, min 10с) → `send_heartbeat` (`L1192-1276`).
3. Формируется payload `heartbeat_json` (`L851-920`): `id`, `agent_identity`=sha256(vless_uuid), `agent_boot_id`, `sample_uptime_ms` (системный аптайм), статусы, `xray_control`, `vps_host_control`, `xray_control_result`, `tachyon`, `event`.
4. `POST /api/heartbeat` с `hub_token` по кандидатным endpoint'ам (`heartbeat_candidate_endpoints` L1083-1105: hub_url → public_url → vps_host варианты).
5. Backend-обработчик `vps/owrt-remote-hub.py` L23691-23739: `agent_ok()` → `heartbeat(conn,payload)` → `xray_control_exchange()` → при необходимости `reload_vps_xray()` → ответ `{ok, router, hub_update, heartbeat_ignored, xray_command, xray_reload, xray_restart}`.
6. Роутер применяет `hub_update` (`heartbeat_apply_hub_update` L1127-1167) и `xray_command` (`xray_control_dispatch` L1252).

### 3.2 rebind (heartbeat rebind)
- Команда `owrt-remote heartbeat rebind` → `send_heartbeat rebind` → payload c `event="rebind"`.
- Используется в `apply-config.sh` после применения настроек и в LuCI `run_action heartbeat`.

### 3.3 Применение настроек (export → paste → apply)
1. Hub генерирует UCI-экспорт (`make_openwrt_config` L5493; CLI `owrt-remote-run.sh print-openwrt`).
2. Пользователь вставляет блок в LuCI роутера (`files/www/cgi-bin/owrt-remote`).
3. `apply-config.sh` (`files/usr/lib/owrt-remote/apply-config.sh`) **разбирает блок как данные** (awk-валидатор, whitelist ключей `owrtremote.main.*`), применяет `uci set` + `uci commit`, затем `owrt-remote render-client`, затем `owrt-remote heartbeat rebind`.
4. LuCI оборачивает через `OWRT_REMOTE_APPLY_TRACE` (stage-маркеры `render-client`/`heartbeat`) для понятных ошибок (`cgi-bin/owrt-remote` L291-321).
5. При отказе на стадии `heartbeat` сообщается «Ошибка отправки Heartbeat после применения настроек», но уже применённые UCI-команды не откатываются.

### 3.4 Управление Xray VPS (сервер)
- Конфиг сервера: `make_server_xray_config` (`vps/owrt-remote-hub.py` L4889+) → `server_transport_settings` (TLS/Reality).
- Перезапуск сервера: `reload_vps_xray` (L5300-5325) — пишет `/etc/xray/owrt-remote.json`, `systemctl restart owrt-remote-xray`; `restart_vps_xray` (L5328-5345); `maybe_restart_vps_xray_after_wan_reconnect` (L5364-5388).
- Триггеры: регистрация/смена портов роутера (через heartbeat, `_xray_reload_required`), кнопка «Обновить/Рестарт Xray VPS» в Hub, wan-reconnect.
- Проверки перед записью: `check_vps_xray_ports` (L5151), `check_reverse_firewall` (L5236).

### 3.5 Управление Xray роутера (через Heartbeat)
1. Hub ставит команду в очередь: `xray_control_enqueue` (L4505-4537) в таблицу `router_xray_commands` (действия `start|stop|restart|set-host`).
2. Следующий heartbeat забирает команду: `xray_control_exchange` (L4544-4590) → ответ `xray_command {id, action, parameters?}`.
3. Роутер принимает: `xray_control_dispatch` (`files/usr/lib/owrt-remote/control.sh` L78-115) → сохраняет `running`-состояние → `ubus call service add` инстанс `control` (`xray-control-worker`).
4. Worker `xray_control_worker` (control.sh L310-337) → `xray_control_execute` (L117-153): для `stop`/`start`/`restart` управляет procd-инстансом `xray` (удаляет/добавляет), `set-host` → `vps_host_control_execute` (L201-274) с rollback и подтверждением heartbeat.
5. Результат возвращается в следующем heartbeat через `xray_control_result` (payload L913) → backend `xray_control_exchange` L4552-4578 фиксирует статус.

## 4. Инвентарь файлов и границы владения

Границы владения (для правок и проверок):
- **backend** = `vps/owrt-remote-hub.py` (ядро) + тесно связанные `vps/hub_*.py`, `vps/mobile_api.py`, `vps/file_manager.py`, `vps/log-maintenance.py`.
- **openwrt** = `files/**` (агент, init.d, LuCI, hotplug, скрипты) + `package/luci-app-owrt-remote/**` (сборка IPK/APK, Makefile/`PKG_VERSION`).
- **devops** = `vps/*.sh` (install-vps.sh, install.sh, enable-https.sh, uninstall-vps.sh, owrt-remote-run.sh), systemd-юниты (`vps/owrt-remote.service`, `owrt-remote-fleet.service`), nginx/конфиги (`vps/security-profile.conf`), plus `scripts/**` (деплой/диагностика) и корневые `install.sh`, `install-agent.sh`, `upgrade-agent.sh`, `uninstall.sh`.
- **qa** = `tests/**` (pytest + `.cjs` UI-тесты) и `scripts/*-vm.py`/`run-fleet-ci.py`.

Ключевые файлы:

| Файл | Роль |
|---|---|
| `vps/owrt-remote-hub.py` (25 220 строк) | Backend: HTTP, SQLite, heartbeat, xray control, рендер конфигов |
| `vps/owrt-remote-run.sh` | entry: `serve` / `render-xray` / `print-openwrt` (venv→app) |
| `vps/owrt-remote.service` | systemd-юнит Hub (127.0.0.1:8088, `EnvironmentFile=/etc/owrt-remote/hub.env`) |
| `vps/install.sh` (1174) | Установка VPS: рендер xray-конфига, unit owrt-remote-xray, reality, nginx snippet |
| `vps/enable-https.sh` (703) | Certbot HTTPS, nginx sni-mux, drop-in `reverse-tls.conf` |
| `vps/hub_legacy_bridge.py` | Миграция v125→v126/201 (пере-маппинг env TLS) |
| `files/usr/sbin/owrt-remote` (2253) | Агент роутера: heartbeat, render-client, xray run, control |
| `files/usr/lib/owrt-remote/control.sh` (337) | Xray-команды через Heartbeat (dispatch/worker/execute/set-host) |
| `files/usr/lib/owrt-remote/apply-config.sh` | Безопасное применение UCI-экспорта Hub |
| `files/etc/init.d/owrt-remote` | procd: инстансы `xray` + `heartbeat` |
| `files/www/cgi-bin/owrt-remote` (1249) | LuCI-интерфейс (действия start/stop/restart/heartbeat/install_xray_tmp, применение конфига) |
| `files/etc/config/owrtremote` | Конфиг UCI (main.*) |
| `files/etc/hotplug.d/iface/99-owrt-remote` | Перезапуск при смене интерфейса |
| `package/luci-app-owrt-remote/Makefile` | Версия пакета `PKG_VERSION`/`PKG_RELEASE` |
| `tests/**` | Покрытие (в т.ч. `test_heartbeat_transport.py`, `test_xray_control*.py`, `test_reverse_tls_lifecycle.py`, `test_vps_host_heartbeat.py`) |
| `.github/workflows/*.yml` | CI: hub-signed-release, openwrt-packages, tls-default-check, installation-preservation |

## 5. Общие env-имена — точка координации (критично)

Семейство **`OWRT_REMOTE_REVERSE_TLS_*`** используется одновременно backend и devops:

- `OWRT_REMOTE_REVERSE_TLS_CERT` / `OWRT_REMOTE_REVERSE_TLS_KEY` — путь к fullchain/privkey доверенного сертификата для **reverse-туннеля Xray**.
- `OWRT_REMOTE_REVERSE_TLS_SERVER_NAME` — SNI/имя сервера для клиентской стороны туннеля.
- Устаревшие имена **`OWRT_REMOTE_TLS_CERT/KEY/SERVER_NAME`** (старая web-TLS) читаются как fallback в backend (`L5042-5043`, `L5069`) и `hub_legacy_bridge.py` (`L211-212`), но в новых drop-in обнуляются (`enable-https.sh` L463-464 `Environment=OWRT_REMOTE_TLS_CERT=`).

Потребители/поставщики:
1. **Backend** (`vps/owrt-remote-hub.py` L5042-5045) читает их из окружения процесса при рендере серверного Xray-конфига (`server_transport_settings`). Если файлов нет — `ValueError('Нужен сертификат reverse TLS: OWRT_REMOTE_REVERSE_TLS_CERT/KEY')`. Fallback-путь по умолчанию `/etc/owrt-remote/tls/*.pem` (обычно отсутствует — реальный сертификат Certbot в `/etc/letsencrypt/live/<host>/`).
2. **devops install.sh** (`L776-784 transport_value`, `L786-797 reverse_tls_ready`, `L799-832 render_xray_config`) читает из env → `hub.env` → drop-in и **явно пробрасывает** в `owrt-remote-run.sh render-xray` (комментарий VM-ACCEPT D2).
3. **devops enable-https.sh** (`L470-475`) пишет drop-in `/etc/systemd/system/owrt-remote.service.d/reverse-tls.conf` только в режиме `letsencrypt`.
4. **hub_legacy_bridge.py** (`L186-219`, `L286-294`) переносит значения при подписанном обновлении.

Координационные риски (см. §6, баг 3):
- Backend видит переменные только если они в `hub.env` или systemd drop-in (через `EnvironmentFile`/drop-in). Прямой CLI `render-xray` без env-передачи падает с той же ошибкой.
- Три источника (env → hub.env → drop-in) могут расходиться; `transport_value` берёт первый непустой, но backend в рантайме (`reload_vps_xray` из heartbeat) читает только окружение systemd-юнита.
- Имена делятся между «web-TLS» и «reverse-TLS»: нельзя путать пустой web-TLS (L463-464) с reverse-TLS.

## 6. Риски и точки координации по 4 багам

### Баг 1 — Heartbeat rc=3 «Hub проигнорировал отчёт» после применения настроек
- Источник на роутере: `files/usr/sbin/owrt-remote` L1236-1241 (`heartbeat_ignored:true` → `rc=3; reason=heartbeat_ignored`), проявляется на этапе `heartbeat rebind` из `apply-config.sh`.
- Источник в backend: `heartbeat()` ставит `_heartbeat_ignored` в 4 местах:
  - L4629-4636 — tombstone или `heartbeat_requires_identity` при несовпадении `agent_identity` (=sha256(vless_uuid));
  - L4647-4662 — упорядочение по `agent_boot_id`+`sample_uptime_ms` (retired boot / `sample <= previous` / downgrade без ordering-полей);
  - L4743-4746 — `changed.rowcount==0` (UPDATE не затронул строку: несовпадение `vless_uuid` или `deleted_at`);
  - L4756-4758 — гонка выделения `tachyon_entry_port`.
- Координация: после применения настроек меняются `vless_uuid`/`hub_token`/`hub_url`; `agent_identity` и `vless_uuid` в БД должны смениться согласованно, иначе первый heartbeat после `rebind` игнорируется. Упорядочение зависит от `sample_uptime_ms` (системный аптайм, `remote_clock_ms` L922-924) — перезапуск службы (не ребут) сохраняет boot_id и монотонность, но `heartbeat_requires_identity`/повторная регистрация — отдельный путь.
- Код-точка для диагностики: `tests/test_heartbeat_transport.py` (`test_ignored_heartbeat_does_not_apply_response_or_retry` L91-127), `tests/test_xray_apply.py` (`test_remote_provision_restores_previous_uci_if_hub_ignores_heartbeat` L69-87), `tests/test_vps_host_heartbeat.py`.

### Баг 2 — не перезапускается Xray роутера из интерфейса
- LuCI `run_action` (`files/www/cgi-bin/owrt-remote` L323-391): `restart` = `uci_set enabled 1` + `/etc/init.d/owrt-remote restart` (рестарт всего procd-сервиса, обе инстанции `xray`+`heartbeat`). Отдельного «рестарта только Xray» в этом блоке нет; `install_xray_tmp` (L367-385) тоже идёт через `/etc/init.d/owrt-remote restart`.
- Управление Xray по командам идёт через `control.sh` (`restart` в `xray_control_execute` L117-153): удаление/добавление procd-инстанса `xray` через `ubus call service add/delete`, затем опрос `xray_running` 20×1с.
- Точки отказа: `render_client_config` требует непустой `vps_host` (`owrt-remote` L722 `[ -n "$vps_host" ] || die "vps_host пустой"`) — HEAD-коммит уже добавил пропуск render-client при пустом `vps_host` на стороне `install.sh`; если на роутере `vps_host` пуст, `run_xray`/`render-client` падает, Xray не стартует. Также `validate_xray_config` (`-test -config`) и `ensure_xray_available` блокируют запуск при несовместимом бинарнике.
- Координация: разделить «перезапуск службы owrt-remote» (LuCI `restart`) и «перезапуск Xray-процесса» (через heartbeat/control.sh или локальную команду) — см. баг 4.

### Баг 3 — «Нужен сертификат reverse TLS: OWRT_REMOTE_REVERSE_TLS_CERT/KEY» при управлении Xray на VPS
- Backend `server_transport_settings` (`vps/owrt-remote-hub.py` L5028-5046): для `security=tls` проверяет `Path(cert).is_file()`/`Path(key).is_file()`; при отсутствии — `ValueError` (L5045).
- Возникает при `reload_vps_xray` (L5300) / `restart_vps_xray` / `cmd_render_xray` (L24938), если процесс не получил env из `hub.env`/drop-in или файлы отсутствуют. Клиентская сторона (`client_transport_settings` L5055-5070) при TLS без SNI падает иначе (serverName из `OWRT_REMOTE_REVERSE_TLS_SERVER_NAME`).
- devops `install.sh render_xray_config` (L799-832) уже лечит CLI-путь явной передачей env; рантайм-путь (heartbeat → reload_vps_xray) зависит от systemd-окружения юнита `owrt-remote.service` (EnvironmentFile + drop-in `reverse-tls.conf`).
- Координация: единый источник правды для reverse-TLS env между backend (рантайм) и devops (install/enable-https/render-xray). Разводка web-TLS (`OWRT_REMOTE_TLS_*`, ныне пустые) и reverse-TLS (`OWRT_REMOTE_REVERSE_TLS_*`) обязательна.

### Баг 4 — разделение управления Xray VPS и Xray роутера
- VPS Xray управляется backend-функциями (`reload_vps_xray`/`restart_vps_xray`, `owrt-remote-xray` systemd, конфиг `/etc/xray/owrt-remote.json`), роутерный Xray — heartbeat-командами + `control.sh` + procd `xray` (`/etc/xray/owrt-remote-client.json`).
- Общая точка входа в Hub-панель различает контекст через `vps_host_control` (payload L912) и команду `set-host`; UI-тексты в `hub-language.json` L1277 и JS-подсказки (`owrt-remote-hub.py` L16098, L16897) связывают «Обновить/Рестарт Xray VPS» и heartbeat роутера.
- Риск: перепутать имена конфигов (`owrt-remote.json` сервер vs `owrt-remote-client.json` клиент), services (`owrt-remote-xray` vs procd-инстанс `xray`), и env (`OWRT_REMOTE_XRAY_CONFIG`/`OWRT_REMOTE_XRAY_SERVICE` в backend L5301-5302 vs `xray_config`/`xray_bin` в UCI роутера).

## 7. Жёсткие ограничения (соблюдать во всех правках)

- Только локально; **не пушить/не коммитить в remote** без отдельного подтверждения пользователя.
- Не удалять/сбрасывать БД Hub (`hub.db`, runtime на VPS).
- Не удалять зарегистрированные устройства и их ID (`routers.id`, `vless_uuid`, `ssh_vless_uuid`).
- Не ротировать токены/ключи (`hub_token`, `vless_uuid`, Reality-ключи).
- Не ослаблять TLS/авторизацию (не включать `allowInsecure`, не менять `heartbeat_requires_identity`, не ослаблять whitelist apply-config).
- Не публиковать секреты в логах/гите (redaction в control.sh L327, в heartbeat-логах только безопасные поля).
- Сохранять действующие туннели (reverse-туннель VLESS, sni-mux nginx, drop-in TLS).
- Минимальные изменения; обратная совместимость (legacy `OWRT_REMOTE_TLS_*`, `hub_legacy_bridge`, `vps_host` fallback).
- Исправлять первопричины, а не подавлять сообщения (не глушить `heartbeat_ignored`, не маскировать ошибку reverse TLS).

## 8. Точки для интеграционной проверки

- `tests/test_heartbeat_transport.py` и `tests/test_heartbeat_transport_deploy.py` — transport/rebind/ignored.
- `tests/test_xray_apply.py`, `test_xray_control.py`, `test_xray_control_agent.py`, `test_xray_boot_deploy.py` — применение и управление Xray роутера.
- `tests/test_reverse_tls_lifecycle.py`, `test_isolated_tls_probe.py`, `test_v126_tls_default.py`, `test_hub_tls_*` — reverse TLS и TLS-порты.
- `tests/test_vps_host_heartbeat.py`, `test_host_policy.py`, `test_wan_*` — host/wan-политика.
- `scripts/test-fleet-end-to-end-vm.py`, `scripts/test-router-migration-vm.py`, `run-fleet-ci.py` — сквозные VM-сценарии.
- `scripts/check-security-publication.py` — gate секретности/публикации.
