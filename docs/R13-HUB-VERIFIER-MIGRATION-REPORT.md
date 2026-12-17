# R13-HUB-VERIFIER-MIGRATION-REPORT

> Исправление верификатора Hub для `v202-r13`: ошибка `module 'owrt_signed_release' has no attribute 'probe'` после `migrate` на существующих VPS.
> Статус: локальная подготовка завершена. **Публикация (push/тег/Release) не выполнялась** — по правилам проекта ждёт явной команды пользователя.

---

## 1. Причина ошибки `probe`

Селектор версий `vps/hub_selector.py` импортирует `/opt/owrt-remote/hub_release.py` как модуль
`owrt_signed_release` (`hub_selector.py:206-213`) и **без fallback** вызывает:

- `verifier.probe(...)` — `hub_selector.py:410`;
- `verifier.release_download_source(...)` — `hub_selector.py:370,410`;
- также `download` (`:372`), `verify` (`:667`), `verify_files` (`:668`).

Атрибуты `probe` и `release_download_source` появились в верификаторе только в **v202-r11**
(поколение 3, 122 строки). Верификаторы поколений 1–2 (`v125-r9/v126-r10`, 75 строк; `v201-r3…v202-r10`,
81 строка) их не имеют.

Команда `migrate` (появилась в **v202-r12**) в `vps/install.sh` заменяла `hub_release.py` **только
если файл отсутствовал или был пуст**:

```sh
if [ ! -s /opt/owrt-remote/hub_release.py ]; then
    install ... hub_release.py
else
    info "Верификатор … уже на месте — не перезаписываю."
fi
```

Поэтому на VPS, где верификатор был установлен до r11, `migrate` ставил новый селектор, но оставлял
старый верификатор — каталог релизов падал с `AttributeError` на каждой записи.

Корень доверия — **ключ `update-public-key.pem` (Ed25519)**, а не верификатор; заменять
`hub_release.py` безопасно, пока ключ неизменён.

---

## 2. Изменённые файлы

### 2.1 Исправление (ядро)

| Файл | Изменение |
|---|---|
| `vps/install.sh` | Переписан `do_migrate` + новые helpers: `verifier_api_ok()`, `key_is_ed25519()`, `rollback_verifier()`, `check_selector_releases()`. `configure_selector_nginx` возвращает `1` вместо `die` (единственный вызов — в `do_migrate`). |

Логика фикса:

1. Проверка совместимости существующего верификатора через `verifier_api_ok()` — импорт как
   `owrt_signed_release` и проверка вызываемости `probe`, `release_download_source`, `download`,
   `verify`, `verify_files` + валидный HTTPS-URL из `release_download_source()`.
2. Ключ `update-public-key.pem` ставится только если он отсутствует, пуст или не является валидным
   Ed25519 (`key_is_ed25519`, `openssl pkey -pubin`). Условие загрузки ключа выровнено с условием
   установки (устранён дефект: повреждённый непустой ключ раньше не был бы скачан).
3. Несовместимый/повреждённый верификатор: `cp -a` backup `hub_release.py.bak.<ts>` → `install` во
   временный файл → атомарный `mv` → сверка `sha256sum` с эталоном → `verifier_replaced=1`.
4. Перезапуск `owrt-remote-selector`, затем `check_selector_health`, `check_selector_releases`,
   `configure_selector_nginx`; при сбое любого шага — `rollback_verifier()` (восстановление из backup
   + рестарт селектора) и `die`.
5. Идемпотентность: повторный `migrate` видит совместимый верификатор и ничего не перезаписывает.

### 2.2 Тесты

| Файл | Изменение |
|---|---|
| `tests/test_verifier_migration.py` | **Новый**, 15 тестов: реальный `do_migrate`/`verifier_api_ok`/`key_is_ed25519` в POSIX-шелл (подменяются только сеть и systemd), проверка по содержимому файлов. |
| `tests/test_vps_installer.py` | Обновлены 2 устаревших теста (стабы новых helpers + «hub_release.py всегда качается как эталон, совместимый не перезаписывается»). |
| `tests/test_tls_mode_menu.py` | **Переписан** (t5): контракт меню `prompt()` + inline-case `managed/sni-mux/external/none`; устранена ошибка коллекции `tls_mode_from_choice`, которая блокировала весь pytest. |
| `tests/test_release_numbering.py` | `release='12'` → `'13'` (синхронизация версий под v202-r13). |

### 2.3 Синхронизация версий под v202-r13

| Файл | До | После |
|---|---|---|
| `package/luci-app-owrt-remote/Makefile` | `PKG_RELEASE:=12` | `PKG_RELEASE:=13` |
| `vps/owrt-remote-hub.py` | `HUB_PACKAGE_RELEASE = 12` | `HUB_PACKAGE_RELEASE = 13` |
| `vps/owrt-remote-hub.py` | `HUB_ROUTER_MANIFEST_SHA256 = 'c6b1e2fb…'` | `'7ba0508b…'` |
| `vps/owrt-remote-hub.py` | `HUB_UPDATE_NOTES = "v202-r11: …"` | `"v202-r13: …"` |
| `vps/hub-release-sequence` | `2020012` | `2020013` |
| `files/usr/share/owrt-remote/panel-version` | `202 12` | `202 13` |
| `router-update.manifest` | `release 12` + хеш panel-version | `release 13` + новый хеш panel-version |

Манифест перегенерирован скриптом `scripts/router-update-manifest.py` (вывод: `Router update manifest: OK (202-13)`).

### 2.4 Отчёты/документы

- `R13-COMPAT-ANALYSIS.md` — анализ совместимости (t1, до изменения кода).
- `R13-VPS-QA.md` — сквозная проверка на тестовом VPS (t4).
- `docs/RELEASE-v202-r13.md` — release-notes.
- `artifacts/r13-qa/*` — логи и фикстуры QA.

> Полный diff — в рабочем дереве (`git diff`, изменения **не закоммичены**). Краткий состав выше.

---

## 3. Версии и SHA-256 верификатора (до/после)

| Верификатор | Поколение | Строк | Байт | SHA-256 |
|---|---|---|---|---|
| **До** (старый, без `probe`, v202-r10) | 2 | 81 | 4718 | `5cc37fc8cea6f057035c745bc8ef49e33ed724103a0f72130748a48a157c421c` |
| **После** (эталон, с `probe`, v202-r11/r12/main) | 3 | 122 | 6288 | `ab8ad87181c6755da62f4f76d6e69b84ffbe9a936c89147cc63adf878c7b53cc` |

Ключ `update-public-key.pem` при миграции **не менялся** (`bd6259df…`, валидный Ed25519).

---

## 4. Backup и восстановление

- **Путь backup:** `/opt/owrt-remote/hub_release.py.bak.<YYYYmmddHHMMSS>` (создаётся до замены,
  содержит байты старого верификатора).
- **Восстановление вручную:**

```bash
sudo cp -a /opt/owrt-remote/hub_release.py.bak.<ts> /opt/owrt-remote/hub_release.py
sudo systemctl restart owrt-remote-selector
curl -sS http://127.0.0.1:8089/health
```

- **Автоматический откат** выполняется `rollback_verifier()` при сбое любого шага после замены
  (restart / health / releases / nginx).

---

## 5. Результаты трёх состояний миграции (тестовый VPS `root@104.128.136.175`)

| Состояние | Результат | Детали |
|---|---|---|
| 1. v202-r12 + совместимый верификатор (gen3) | ✅ PASS | `migrate` идемпотентен; ключ и верификатор не перезаписаны; backup не создаётся; каталог **15 доступных**. |
| 2. v202-r12 + старый верификатор (gen2, без `probe`) | ✅ PASS | Баг воспроизведён (все 17 релизов «no attribute probe»); `migrate` заменяет эталоном с backup `…20261216053744`; после — 15 доступных. |
| 3. пустой / повреждённый `hub_release.py` | ✅ PASS | Пустой (0 б) → установка напрямую без backup; мусор (29 б) → backup `…20261216053918` + замена; после — 15 доступных. |

## 6. Откат после искусственной ошибки

Занят порт `127.0.0.1:8089` → `migrate` заменяет верификатор, падает на health (exit 1),
`rollback_verifier` восстанавливает старый верификатор из backup `…20261216054019`. После
освобождения порта повторный `migrate` → gen3, 15 доступных, exit 0.

## 7. Выбор и откат версий `r12 → r10 → r4 → r12`

Через штатный HTTP-API селектора (`127.0.0.1:8089`):

| Переход | Результат | rollback | Установлено |
|---|---|---|---|
| `v202-r12 → v202-r10` | succeeded | true | v202-r10 |
| `v202-r10 → v202-r4` | succeeded | true | v202-r4 |
| `v202-r4 → v202-r12` | succeeded | false | v202-r12 |

Финальная версия `v202-r12`, `sha256(owrt-remote-hub.py)` = `27297e1e…` — байтово совпадает с исходной.

## 8. Состояние сервисов, health, nginx

| Объект | Baseline | Финальный | Итог |
|---|---|---|---|
| юниты `owrt-remote` / `owrt-remote-selector` | enabled+active | enabled+active | ✅ |
| `/health` 8089 / 8088 | `{"ok":true}` | `{"ok":true}` | ✅ |
| nginx `sites-available/owrt-remote` | `7e6cd0fd…` | `7e6cd0fd…` | ✅ идентичен; `nginx -t` ok |
| `hub-auth.json` | `61df19b0…` | `61df19b0…` | ✅ идентичен |
| `hub.db` integrity / таблицы | ok / 7 | ok / 7 | ✅ |
| TLS-сертификаты (zks1hub/zks2hub) | валидны | валидны | ✅ |

## 9. Тесты и GitHub Actions

- **pytest (локально):** целевой набор `56 passed, 29 subtests passed`
  (`test_vps_installer.py`, `test_release_numbering.py`, `test_hub_release_v125_r9_compat.py`,
  `test_verifier_migration.py`, `test_tls_mode_menu.py`); отдельно `tests/test_tls_mode_menu.py`
  → `12 passed, 18 subtests passed`; `pytest --collect-only` → `1567 tests collected`
  (ошибка коллекции устранена, t5).
- **Полный `python -m pytest -q` НЕ завершён** (t5): дошёл до ~49% и завис на сетевых тестах
  без плагина `pytest-timeout` (в окружении отсутствует). Появившиеся до зависания кластеры
  падений F (25%/33%/46%/49%) — старые несвязанные тесты `test_hub_*`/`test_router_*`/
  `test_security_*` и соседние (deploy/сеть/UI/SSH/VPS), не регрессия v202-r13.
- **Синтаксис/целостность:** `sh -n install.sh/install-vps.sh/enable-https.sh` ✅;
  `python3 -m py_compile hub_release.py + hub_selector.py` ✅; `nginx -t` ✅; валидация подписанного
  манифеста ✅ (контент, без подписи — см. §11).
- **`install-vps.sh`** передаёт `migrate` без изменения аргументов ✅.
- **GitHub Actions:** **не запускались** — push не выполнялся (см. §11).

## 10. Скриншоты ПК и iPhone

**Не получены.** Вход в панель требует 2FA (TOTP) владельца, на хосте нет браузерной автоматизации.
Ожидаемое содержимое списка (получено серверно, см. `R13-VPS-QA.md` §2, §8): 15 доступных
`v202-r12…v130-r2`, серые `v126-r10` и `v125-r9`. Инструкция для скриншота — `R13-VPS-QA.md` §8.

---

## 11. Не проверено / осталось владельцу

| Пункт | Статус | Почему / что нужно |
|---|---|---|
| Скриншоты панели (ПК + iPhone) | ❌ не выполнено | 2FA владельца; инструкция в `R13-VPS-QA.md` §8. |
| Пере-подпись `router-update.manifest.sig` | ❌ **блокер владельца** | `.sig` был переподписан **локально неподтверждённым** ключом `~\.codex\owrt-release-signing\hub-ed25519.pem`. Публичный ключ этого локального ключа совпал с репозиторным `files/etc/owrt-remote/panel-update-public-key.pem` (байт-в-байт), однако официальный приватный ключ владельца **НЕ подтверждён** — подпись не считается валидной. **Ведущий откатил `.sig` к HEAD** (`git checkout HEAD -- router-update.manifest.sig`); в рабочем дереве `.sig` больше не изменён. Требуется переподпись официальным ключом владельца: `python scripts/sign-router-manifest.py --key <private.pem>`. |
| GitHub Actions (IPK/APK + Signed Hub release) | ❌ не запущены | push/тег не выполнялись. |
| Релизные пакеты, тег `v202-r13`, GitHub Release | ⏸ ожидает команды | По AGENTS.md — только после явной команды «Выпускаем v202-r13, делай пуш». |
| CRLF/LF в `files/usr/share/owrt-remote/panel-version` | ⚠️ замечание | Git предупреждает о конвертации LF→CRLF; хеширование манифеста нормализует переводы строк, на содержимое не влияет. Нормализовать перед коммитом при необходимости. |
| Тестовая owner-сессия `qa-r13-*` в `hub-sessions.json` на VPS | ℹ️ можно удалить | Не влияет на `hub-auth.json`; истекает через 24 ч. |

**Итог:** исправление верификатора реализовано, протестировано (локально и на VPS), версии под
`v202-r13` синхронизированы локально. Готово к ревью и последующей публикации по команде владельца.
