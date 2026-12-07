# Research 6257cd0 — воспроизведение AttributeError, граница снятия, установщик

База анализа: `origin/main = 6257cd02860f02cf399dbd2fe60c1f1f39ee8f6d`.
Все чтения файлов базы выполнялись через `git show 6257cd0:<файл>`, рабочая ветка
(`release/owrt-v125-r10`) не менялась.

## 0. Зафиксированные SHA

| Имя | SHA |
|---|---|
| `origin/main` | `6257cd02860f02cf399dbd2fe60c1f1f39ee8f6d` |
| `v201-r3` (tag → commit) | `b2e21d1b7c880fb18edb41cdcff1432546100011` |
| `v201-r3^` (родитель, подпись манифеста v201-r3) | `bfe8845f8a8c903891da45e52e271288bdef5163` |

Соответствие sequence: `sequence = version*10000 + release`.

| Версия | sequence |
|---|---|
| v125-r9 | 1250009 |
| v125-r10 | 1250010 |
| v201-r3 | 2010003 |
| v201-r4 | 2010004 |

---

## 1. Задача 1 — совместимость самообновления Hub со старым hub_release.py

### 1.1 Механика загрузки верификатора

`vps/owrt-remote-hub.py` (6257cd0):

- **`signed_release_module()` — строки 184–194.** Загружает отдельно установленный
  `APP_DIR / 'hub_release.py'` через `importlib` (имя модуля `owrt_signed_release`).
  Если файла нет — `ValueError`. Модуль **не** берётся из кандидата и **не** скачивается:
  он ставится локальным установщиком (`vps/install.sh:481` перечисляет
  `hub_release.py` отдельным компонентом).

```python
def signed_release_module():
    import importlib.util
    path = APP_DIR / 'hub_release.py'
    if not path.is_file():
        raise ValueError('Нужна установка модуля подписанных релизов через локальный установщик.')
    spec = importlib.util.spec_from_file_location('owrt_signed_release', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
```

- **`hub_release.py` НЕ входит в подписанный набор самообновления.**
  `vps/hub_release.py:20–25` определяет `FILES` из девяти файлов:
  `owrt-remote-hub.py`, `mobile_api.py`, `log-maintenance.py`, `router-models.json`,
  `hub_import.py`, `hub_fleet_migration.py`, `hub_fleet_api.py`, `hub_fleet_driver.py`,
  `hub_fleet_bootstrap.py`. `hub_release.py` в наборе отсутствует, поэтому после
  самообновления панели установленный верификатор остаётся прежним.

### 1.2 Порядок проверок в `run_hub_update_worker` (строки 19611–19695)

Функция `run_hub_update_worker` (строка **19611**) выполняет проверки в строгом порядке,
**до** замены файлов:

1. `hub_update_validate(candidate.read_bytes())` (19630) — размер, маркеры
   `class App:` / `class Handler(` / `def dashboard_html(` / `def main():`,
   `class HubUpdateManager:` / `panel-update-worker` / `HUB_LOADED_REVISION`, компилируется.
2. `verifier = signed_release_module()` (19631) — загрузка установленного верификатора.
3. `verifier.verify(release.json, release.sig, APP_DIR/'update-public-key.pem')`
   (19632–19633) — проверка Ed25519-подписи (`openssl pkeyutl -verify -rawin`) и
   структуры манифеста (`schema==1`, `sequence` int ≥ 1, `set(files)==set(FILES)`,
   для каждого файла `size` int в диапазоне и `sha256` ровно 64 hex-символа).
4. `verifier.verify_files(info, signed_files)` (19634–19637) — сверка SHA-256
   каждого подписанного файла с манифестом.
5. `trusted = hub_update_trust(directory)` (19638) — чтение `trusted-release.json`
   (последний подтверждённый `sequence` + `manifest_sha256`); при отсутствии
   `{'sequence': 0, 'manifest_sha256': ''}` (см. `hub_update_trust`, 19736–19745).
6. **Проверка снятия (19639)**:
   ```python
   if info['sequence'] <= verifier.RETIRED_LEGACY_SEQUENCE:
       raise ValueError('Релиз v125-r9 и старше снят с канала обновления; установка запрещена')
   ```
7. Монотонность sequence / запрет даунгрейда (19641–19642):
   ```python
   if info['sequence'] < trusted['sequence']:
       raise ValueError('Отклонён старый подписанный релиз')
   ```
8. Защита от повторного использования номера другой сборкой (19643–19645):
   `info['sequence'] == trusted['sequence']` и `trusted['manifest_sha256'] != manifest_digest`
   → отказ.
9. `hub_update_require_version(data, hub_update_version(previous), hub_update_release(previous))`
   (19589–19595) — запрет понижения версии/ревизии через `hub_update_older_version`.
10. Дальше: `hub_security_baseline` обеих сборок, health-проверка, соответствие
    `mobile_api.py` подписанному релизу, запись точек отката и замена файлов.

### 1.3 Воспроизведение AttributeError

Установленный старый верификатор v125-r9 (реконструкция тега 43277fc,
`tests/fixtures/hub_release_v125_r9.py`) содержит `verify`, `verify_files`, `download`,
но **не** содержит константу `RETIRED_LEGACY_SEQUENCE`.

Минимальное воспроизведение (запущено локально, Python 3.12.5):

```python
import importlib.util, pathlib
p = pathlib.Path('tests/fixtures/hub_release_v125_r9.py')
spec = importlib.util.spec_from_file_location('old_hub_release', p)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

hasattr(m, 'RETIRED_LEGACY_SEQUENCE')  # False
hasattr(m, 'verify')                   # True
hasattr(m, 'verify_files')             # True
m.RETIRED_LEGACY_SEQUENCE
# AttributeError: module 'old_hub_release' has no attribute 'RETIRED_LEGACY_SEQUENCE'
```

Результат прогона (стенд воспроизвёл падение):

```
has RETIRED_LEGACY_SEQUENCE: False
has verify: True
has verify_files: True
has download: True
--- trying access ---
AttributeError: module 'old_hub_release' has no attribute 'RETIRED_LEGACY_SEQUENCE'
```

Точное место падения — `vps/owrt-remote-hub.py:19639`. Строка выполняется **после**
успешных `verify` и `verify_files`, но **до** `previous = target.read_bytes()` и любой
записи файлов. Поэтому файлы не повреждаются: исключение ловится общим `except`
(19657+), `changed`/`mobile_changed` ещё `False`, откат не требуется — обновление
просто блокируется, но с невнятным текстом `module 'owrt_signed_release' has no
attribute 'RETIRED_LEGACY_SEQUENCE'` вместо ожидаемого «снят с канала обновления».

Причина: `hub_release.py` не обновляется самообновлением (не входит в `FILES`), поэтому
на инсталляциях, развёрнутых до v201-r3, верификатор остаётся старым, а новый
`owrt-remote-hub.py` уже обращается к отсутствующей константе.

### 1.4 Файлы и строки для исправления (Задача 1)

| Файл | Строка | Что менять |
|---|---|---|
| `vps/owrt-remote-hub.py` | 19639 | `verifier.RETIRED_LEGACY_SEQUENCE` → безопасное чтение с fallback `getattr(verifier, 'RETIRED_LEGACY_SEQUENCE', 1250009)` (или локальная константа-дубль, синхронная с `hub_release.py`) |

Смежный тест-фикс уже сделан в 6257cd0: mock `signed_release_module` в
`tests/test_hub_update.py:92` и `tests/test_mobile_api.py:562` теперь пробрасывает
`RETIRED_LEGACY_SEQUENCE=verifier.RETIRED_LEGACY_SEQUENCE` — то есть тесты имитируют
**новый** верификатор и поэтому не ловят сценарий со старым. Нужен регрессионный тест,
где mock верификатора построен на фикстуре `tests/fixtures/hub_release_v125_r9.py`
(без константы) и проверяет, что `run_hub_update_worker` не падает с AttributeError.

---

## 2. Задача 2 — граница снятых версий

### 2.1 Текущие проверки

| Компонент | Файл:строка | Проверка | Снимает | v125-r10 (1250010) |
|---|---|---|---|---|
| Hub `download()` | `vps/hub_release.py:75` | `info['sequence'] <= RETIRED_LEGACY_SEQUENCE` (`=1250009`) | sequence ≤ 1250009 (v125-r9 и старше) | **разрешён** |
| Hub worker | `vps/owrt-remote-hub.py:19639` | `info['sequence'] <= verifier.RETIRED_LEGACY_SEQUENCE` | ≤ 1250009 | **разрешён** (но падает на старом верификаторе, см. §1) |
| Роутер | `files/usr/lib/owrt-remote/panel-update.sh:203` | `[ "$remote_v" -le 125 ]` | вся линейка v125 (любая ревизия) | **снят** ❌ |

### 2.2 Расхождение

- Hub снимает `v125-r9` (sequence 1250009) и старше; `v125-r10` (1250010) остаётся
  разрешённым.
- Роутер снимает **всю** линейку `v125`, включая `v125-r10` (remote_v=125, remote_r=10),
  потому что сравнивает только номер версии, без ревизии.

Это противоречит цели «снять v125-r9 и старше, разрешить v125-r10»: роутер слишком
агрессивен.

### 2.3 Файл и строки для исправления (Задача 2)

| Файл | Строка | Что менять |
|---|---|---|
| `files/usr/lib/owrt-remote/panel-update.sh` | 203 | `if [ "$remote_v" -le 125 ]; then` → учитывать ревизию: `if [ "$remote_v" -lt 125 ] \|\| { [ "$remote_v" -eq 125 ] && [ "$remote_r" -le 9 ]; }; then` (снимать v<125 и v125-r9, разрешить v125-r10) |

`remote_v` и `remote_r` уже доступны в `worker()` (извлекаются `validate_manifest`,
см. `panel-update.sh` `validate_manifest` — строки с `remote_v`/`remote_r`).

Существующий тест `tests/test_router_panel_update.py:165` (`test_retired_v125_manifest_is_blocked`)
проверяет только `make_manifest(125, release=9)`. После правки он останется зелёным,
но нужен дополнительный регрессионный кейс: `make_manifest(125, release=10)` должен
**проходить** (`check` → `available`), а не блокироваться.

---

## 3. Задача 3 — установщик без vps_host

Коммит `6257cd0` (фикс) меняет `install.sh` (1 файл, `+4 -1` в счётчике diff):

```diff
@@ -517,7 +517,9 @@ install_xray_runtime
 if [ "${ROOT%/}" = "" ]; then
 	# Respect disabled clients and an intentional Remote stop. First-time
 	# installs need OpenWrt config from Hub before a tunnel can be started.
-	if [ "$(uci -q get owrtremote.main.enabled 2>/dev/null || true)" = 1 ]; then
+	# An enabled-but-unprovisioned device (no VPS host yet) must not fail the
+	# install on render-client: skip the tunnel start until Hub config lands.
+	if [ "$(uci -q get owrtremote.main.enabled 2>/dev/null || true)" = 1 ] && [ -n "$(uci -q get owrtremote.main.vps_host 2>/dev/null || true)" ]; then
 		run_step config-test /usr/sbin/owrt-remote render-client || die "Xray configuration validation failed"
 		run_step service-enable /etc/init.d/owrt-remote enable
```

### 3.1 Что меняет фикс

До фикса: при установке на реальный роутер (`ROOT` пустой) блок `config-test`/
`service-enable`/`service-start`/`verify_xray_start`/`verify_heartbeat` выполнялся,
если `owrtremote.main.enabled == 1`, **независимо** от наличия `vps_host`. На свежем
устройстве, где config из Hub ещё не добавлен (`vps_host` пуст), `render-client`
падал и `die "Xray configuration validation failed"` обрывал установку.

После фикса: блок запуска туннеля выполняется только когда устройство **и** включено
(`enabled == 1`) **и** задан `vps_host` (непустой). Иначе уходит в ветку `else`
`info 'Установлено. Добавьте OpenWrt config из Hub для запуска туннеля'` — установка
завершается успешно, туннель стартует позже, после поступления конфигурации.

Точное место: `install.sh:522` (условие `enabled == 1 && -n vps_host`), блок строк
522–531; `else`-ветка на 532–534.

---

## 4. Инвентарь тестов

Запуск: **unittest** (`python -m unittest <module>` или
`python -m unittest discover -s tests -p '<pattern>'`); pytest не используется
(в репозитории нет `pytest.ini`/`pyproject.toml`/`requirements.txt`/`conftest.py`).
CI (`openwrt-packages.yml`) ставит `cryptography==50.0.2` и запускает
`python -m unittest discover ...`.

Зависимости:
- Python 3.12, `cryptography==50.0.2` (Ed25519 в тестах).
- `openssl` (`pkeyutl -verify -rawin`) — нужен верификатору; на Windows Git for Windows
  предоставляет `sh.exe` и `openssl` (тесты сами подмешивают `Git/usr/bin` в `PATH`).
- POSIX `sh` для shell-тестов (`@unittest.skipUnless(SH, ...)`); на Windows используется
  `Git/usr/bin/sh.exe`, на Linux — системный `sh` + `jsonfilter`/`sha256sum`/`openssl`.

| Тест | Файл | Что проверяет / связь с задачами |
|---|---|---|
| Hub self-update | `tests/test_hub_update.py` | Полный цикл `run_hub_update_worker`; на 6257cd0 mock верификатора пробрасывает `RETIRED_LEGACY_SEQUENCE` (строка 92) — **релевантен Задаче 1** (нужен новый кейс со старым верификатором) |
| Совместимость v125-r9 манифеста | `tests/test_hub_release_v125_r9_compat.py` | На диске (ветка release), **не в 6257cd0**. Загружает фикстуру как «исходный v125-r9»; сейчас проверяет только набор из 9 файлов, **не** RETIRED_LEGACY_SEQUENCE |
| Фикстура старого верификатора | `tests/fixtures/hub_release_v125_r9.py` | На диске (ветка release), **не в 6257cd0**. Реконструкция верификатора v125-r9 без `RETIRED_LEGACY_SEQUENCE` — источник воспроизведения AttributeError |
| Mobile update | `tests/test_mobile_api.py` | Строка 562: mock `signed_release_module` с `RETIRED_LEGACY_SEQUENCE` — **релевантен Задаче 1** |
| Локальный подписанный порт-фикс | `tests/test_local_port_check_install.py` | Наследует `UpdateTests.setUp`, использует `sequence=2010003`; проверяет анти-даунгрейд `trusted-release.json` (sequence 2010004 → «older than») |
| Router panel update | `tests/test_router_panel_update.py` | Реальный worker-транзакция роутера; `test_retired_v125_manifest_is_blocked` (строка 165) — **релевантен Задаче 2** (сейчас только r9) |
| Signed router upgrade | `tests/test_signed_router_upgrade.py` | Bulk-обновление ждёт подписанный updater (`upgrade.sh`) |
| Legacy panel update flow | `tests/test_legacy_panel_update_flow.py` | Опубликованный v125 owner HTTP check/start → старый worker → signed bridge |
| Security revision / signed release | `tests/test_security_revision.py` | `test_download_rejects_retired_v125_r9_release` (строка 154) — проверка `hub_release.download()` снимает sequence 1250009 — **релевантен Задаче 2** (Hub-сторона) |

Дополнительно (косвенно): `tests/test_fleet_selection_refresh.py` (sequence 1250006/1250007)
и `tests/test_legacy_security_bridge.py` (sequence 1250005/1250006) используют старые
sequence, но не затрагивают границу снятия напрямую.

---

## 5. Сводка файлов и строк для исправлений

| # | Файл | Строка (6257cd0) | Суть |
|---|---|---|---|
| 1 | `vps/owrt-remote-hub.py` | 19639 | Fallback для отсутствующей `RETIRED_LEGACY_SEQUENCE` у старого верификатора |
| 2 | `files/usr/lib/owrt-remote/panel-update.sh` | 203 | Снимать только `v<125` и `v125-r9`; разрешить `v125-r10` |

Плюс регрессионные тесты:
- Задача 1 — кейс `run_hub_update_worker` с верификатором на базе
  `tests/fixtures/hub_release_v125_r9.py` (без константы) не должен давать AttributeError.
- Задача 2 — `tests/test_router_panel_update.py`: `make_manifest(125, release=10)`
  должно быть разрешено (не «снята с канала»).
