# Миграция v125 → актуальный агент: разбор, маршруты, порядок публикации

Статус: **кандидат для ревью**. Это отдельная ветка `release/owrt-v125-bridge`
поверх `main` (`43bf34a`, 126-r10). Ветки `release/owrt-transition`,
`release/owrt-final` и PR №41 не затрагиваются.

---

## 1. Два отказа — точные места и причины

### Отказ 2 (роутер/агент) — «неподдерживаемый или повреждённый манифест»

```
Источник обновления содержит неподдерживаемый или повреждённый манифест.
Установлено: v125 · В GitHub: v126
```

- Файл: `files/usr/lib/owrt-remote/panel-update.sh`, функция `validate_manifest()`
  возвращает 1, строка ошибки присваивается перед вызовом.
- Механизм: у обновлятора **жёстко зашит список путей** (`paths=` в начале файла).
  `validate_manifest` требует, чтобы каждый путь манифеста входил в этот список
  **и** чтобы количество записей манифеста совпадало с количеством путей в списке.
- Причина: v125/v125-r2/v125-r3 знают **16 путей**, а `main` отдаёт манифест на
  **25 путей** → проверка проваливается ещё до подписи.

### Отказ 1 (Hub / VPS) — «нет проверяемого скрипта обслуживания журналов»

```
Не удалось проверить обновление: В обновлении нет проверяемого скрипта обслуживания журналов.
```

- Файл: `vps/owrt-remote-hub.py`, функция `hub_log_maintenance_payload(source=…)`
  выбрасывает `ValueError('В обновлении нет проверяемого скрипта обслуживания журналов.')`,
  а `HubUpdateManager._check()` оборачивает его в «Не удалось проверить обновление: …».
- Причина: старый Hub (v125/v125-r2/v125-r3) при проверке источника обновлений
  требует встроенные константы `HUB_LOG_MAINTENANCE_SHA256`/`HUB_LOG_MAINTENANCE_BUNDLE`.
  В `main` они **сознательно удалены** (обслуживание журналов вынесено в отдельный
  подписанный файл `vps/log-maintenance.py`, а `scripts/embed-security-bridge.py`
  для `PKG_VERSION >= 126` удаляет блок совместимости). Старый Hub не может
  самообновиться на новый формат — это ошибка **Hub**, а не агента.

Вывод: отказ 2 — это **роутер/агент** (чинится маршрутом ниже), отказ 1 — это
**Hub на VPS** (нужен отдельный legacy-переход Hub, см. §4).

---

## 2. Подтверждённые группы v125

| Версия | Тег | panel-version | путей в манифесте | проверка подписи | ключ `panel-update-public-key.pem` | Отказ 2 | Отказ 1 (Hub) |
|---|---|---|---|---|---|---|---|
| v125 | `230f05b` | `125 1` | 16 | нет | нет | да | да |
| v125-r2 | `c334c69` | `125 2` | 16 | нет | нет | да | да |
| v125-r3 | `7fa9d45` | `125 3` | 16 | нет | нет | да | да |
| v125-r9 | `43277fc` | `125 9` | 25 | да (`openssl pkeyutl -rawin`) | да | **нет** | **нет** |

Факты:

- `panel-update.sh` у v125/v125-r2/v125-r3 **идентичен** (16 путей, без проверки
  подписи, без доверенного ключа).
- `panel-update.sh` у v125-r9 и v126-r10 отличаются только удалением guard-блоков
  bootstrap/migration; **список 25 путей совпадает**.
- Источник обновления у всех — `raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote`
  и `api.github.com/.../commits/main` (все читают `main`).

16 путей v125 (порядок не важен, важен состав):
```
usr/sbin/owrt-remote
usr/lib/owrt-remote/wan.sh
usr/lib/owrt-remote/control.sh
usr/lib/owrt-remote/tachyon.sh
usr/lib/owrt-remote/retire-logs.sh
usr/lib/owrt-remote/panel-update.sh
usr/lib/owrt-remote/panel-download.sh
etc/init.d/owrt-remote
etc/hotplug.d/iface/99-owrt-remote
www/cgi-bin/owrt-remote
www/luci-static/resources/owrt_remote_effects.js
www/luci-static/resources/owrt_remote_update.js
www/luci-static/resources/view/owrt_remote.js
usr/share/luci/menu.d/luci-app-owrt-remote.json
usr/share/rpcd/acl.d/luci-app-owrt-remote.json
usr/share/owrt-remote/panel-version
```

25 путей v125-r9 / v126-r10 = те же 16 + 9 новых:
```
usr/lib/owrt-remote/apply-config.sh
usr/lib/owrt-remote/migration.sh
usr/lib/owrt-remote/bootstrap.sh
usr/lib/owrt-remote/verify-xray.sh
usr/lib/owrt-remote/upgrade.sh
etc/owrt-remote/xray-trusted-catalog
etc/owrt-remote/xray-trusted-catalog.sig
etc/owrt-remote/xray-update-public-key.pem
etc/init.d/owrt-remote-migration
```
(ключ `panel-update-public-key.pem` в манифест **не входит** — ставится один раз `install.sh`.)

---

## 3. Маршрут обновления

| Установлено | Маршрут |
|---|---|
| v125, v125-r2, v125-r3 (16 путей) | **Ручной переход** `upgrade-agent.sh` (подпись + хеши до замены) → 126-r10, далее штатно через панель |
| v125-r9 (25 путей, ключ есть) | **Штатно**: манифест `main` уже совместим (25 путей), подпись проверяется |
| 126-r10 | штатно (текущий `release/owrt-transition` → 127-1 и т.д.) |

Почему v125/v125-r2/v125-r3 — ручной маршрут, а не манифест-бридж:

- Старый обновлятор жёстко требует **ровно 16 путей** и **не проверяет подпись**.
- Мост из 16 путей может обновить `panel-update.sh`, но **не может поставить
  доверенный ключ** (`etc/owrt-remote/panel-update-public-key.pem` не входит в 16
  путей) и **сам не подписан** — то есть такой мост не дал бы проверяемый переход.
- Поэтому переход выполняет `upgrade-agent.sh`: он зашивает публичный ключ канала
  как якорь доверия, проверяет подписанный манифест и SHA-256 каждого файла **до**
  замены, ставит ключ и все 25 файлов, а при сбое восстанавливает прежние.

---

## 4. Отказ 1 (Hub) — решение: отдельный legacy-переход через bridge

Старый Hub v125 не может самообновиться на `main`: его `hub_log_maintenance_payload`
ожидает встроенный скрипт журналов в константах, а `main` вынес его в отдельный
подписанный файл. Это **сознательное** расхождение: `scripts/embed-security-bridge.py`
для `PKG_VERSION >= 126` удаляет блок `# BEGIN GENERATED V125 COMPATIBILITY ADAPTER`.

**Решение владельца: отдельный legacy-переход через `vps/hub_legacy_bridge.py`;
константы `HUB_LOG_MAINTENANCE_*` в `main` НЕ возвращать.** Ошибку обновления Hub
(отказ 1) и несовместимость манифеста агента (отказ 2) закрывать **отдельными
прогонами**, а не одним общим обновлением.

Проверено на исходном `v125` (тег `230f05b`), что цепочка поддерживается:

- Старый updater читает кандидата через AST (`ast.parse(source)`) и ищет константы
  `HUB_LOG_MAINTENANCE_SHA256`/`HUB_LOG_MAINTENANCE_BUNDLE`; затем вызывает
  `log-maintenance.py install --backup <backup>`, `run`, `rollback --backup`.
- `vps/hub_legacy_bridge.py` принимает те же действия `install|run|rollback` + `--backup`
  и при `install` выполняет переход (снапшот, проверка подписи релиза, установка
  файлов, план роутеров), а `run`/`rollback` сохраняют ABI старого воркера.
- Бандл `HUB_LOG_MAINTENANCE_BUNDLE`, который `scripts/embed-security-bridge.py`
  генерирует для старого формата, декомпрессируется в **точный** `hub_legacy_bridge.py`,
  SHA-256 сходится с `HUB_LOG_MAINTENANCE_SHA256`. Это подтверждает, что старый
  воркер, разворачивая «скрипт журналов», на деле запускает legacy-мост.

Публикация Hub для старых установок поэтому идёт отдельным путём (legacy bridge),
а не через штатный `_check`/`run_hub_update_worker`, и не требует возврата констант
в `main`.

---

## 5. Состав ветки

- `upgrade-agent.sh` — ручной подписанный переход v125 (16 путей) → 126-r10.
  Откат: если контрольная сумма резервной копии не сходится, восстановление
  **прерывается** и повреждённые файлы не попадают в рабочее дерево; отчёт
  сохраняется в `rollback-failed.log`.
- `tests/test_v125_bridge_rollback.py` — отрицательный тест: испорченный файл в
  резервной копии не восстанавливается в рабочее дерево (плюс положительный
  случай целой копии).
- `docs/V125-MIGRATION.md` — этот документ.

Остальные файлы ветки не меняются относительно `main` (`43bf34a`).

## 6. Получение `upgrade-agent.sh` и привязка PIN (проверяемо)

Сам скрипт распространяется **только через подписанную ревизию** и проверяется
внешним fingerprint ключа, а не доверяет содержимому по URL:

1. Сформировать **подписанный** релиз на фиксированном коммите: подписать
   `router-update.manifest` ключом канала (`scripts/sign-router-manifest.py --key …`).
2. Записать SHA этого **подписанного** коммита в `PIN` внутри `upgrade-agent.sh`
   (сейчас в ветке стоит `43bf34a…` — только для стенда, перед публикацией
   заменить на подписанную ревизию). `PIN` никогда не указывает на движущуюся ветку:
   подпись и хеши файлов осмысленны только для одного фиксированного дерева.
3. Владелец v125/v125-r2/v125-r3 получает скрипт **по фиксированной подписанной
   ревизии**, не через `main`:
   ```sh
   PIN=43bf34af2901addce2a16023fa83287f55d160e5   # заменить на подписанный SHA
   curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/$PIN/upgrade-agent.sh" -o /tmp/upgrade-agent.sh
   # сверка fingerprint ключа канала из шапки скрипта:
   #   MrBj2CihCoPqFMEHoxmLDXUdvKkhwW2hB4lJN/hyhF0=
   openssl pkeyutl -pubin -in <ключ-из-шапки> -verify 2>/dev/null; # пример — полная проверка в шапке
   sh /tmp/upgrade-agent.sh
   ```
   Одноразовый fingerprint канала (`MrBj2CihCoPqFMEHoxmLDXUdvKkhwW2hB4lJN/hyhF0=`)
   владелец сверяет с README разработчика **вне канала обновления**.
4. Слить ветку `release/owrt-v125-bridge` в `main` **отдельно**, до/параллельно с
   переходным 127-1 (ветки `release/owrt-transition` и `release/owrt-final` не трогать).

## 7. Порядок проверки

1. Логический стенд уже покрывает: подпись верная/чужая, изменённый файл,
   несовместимый список путей, пропущенный мост, откат с целой и с повреждённой
   резервной копией (`python -m unittest tests.test_v125_bridge_rollback`).
2. На реальном OpenWrt отдельно прогнать:
   - **сбой во время замены файлов** (прервать `mv`/`cp` после снапшота) → откат,
     файлы и доступ сохраняются;
   - **успешный переход** → возврат heartbeat, reverse-SSH и LuCI;
   - роутер со **старым общим токеном**: установка агента и ключа подписи сама по
     себе не подтверждает, что Hub примет heartbeat — проверить принятие на стороне Hub.
3. Hub (отказ 1) и агент (отказ 2) проверять **раздельными прогонами**; Hub — через
   legacy bridge (§4).

Перед публикацией в `main` по-прежнему нужны подписи владельца канала и прогон на
реальном OpenWrt. На пользовательских роутерах обновление не запускать.
