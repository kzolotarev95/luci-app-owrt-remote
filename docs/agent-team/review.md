# Review — fix/retired-compat-v201-r4 (база 6257cd0)

Вердикт: **pass** (неблокирующие замечания — см. §6).

Ревью выполнено по полному diff рабочего дерева ветки `fix/retired-compat-v201-r4`
относительно `origin/main = 6257cd0` (HEAD ветки = 6257cd0, изменения лежат в рабочем
дереве и индексе, не закоммичены — см. F3). Команды проверки:
`git diff HEAD`, чтение файлов, прогон ключевых наборов тестов на Windows
(Python 3.12.5, cryptography 50.0.2, Git-for-Windows `sh`/`openssl`), сверка хешей
манифеста и `HUB_ROUTER_MANIFEST_SHA256`.

## 1. Состав изменений

| Файл | Суть |
|---|---|
| `vps/owrt-remote-hub.py` | `getattr(verifier,'RETIRED_LEGACY_SEQUENCE',1250009)`; `HUB_PACKAGE_RELEASE=4`; `HUB_ROUTER_MANIFEST_SHA256`; `HUB_UPDATE_NOTES` |
| `files/usr/lib/owrt-remote/panel-update.sh` | граница снятия v125 (строка 203) |
| `package/luci-app-owrt-remote/Makefile` | `PKG_RELEASE:=4` |
| `files/usr/share/owrt-remote/panel-version` | `201 4` |
| `vps/hub-release-sequence` | `2010004` |
| `router-update.manifest` | `release 4` + свежие хеши `panel-update.sh`/`panel-version` |
| `tests/…` (6 файлов) | регрессии и синхронизация версий |
| `tests/fixtures/hub_release_v125_r9.py`, `tests/test_hub_release_v125_r9_compat.py` | восстановлены (новые в рабочем дереве) |

`router-update.manifest.sig` намеренно не изменён (требует приватный ключ владельца).

## 2. Критерий 1 — совместимость со старым верификатором

- `vps/owrt-remote-hub.py:19643` — прямого обращения `verifier.RETIRED_LEGACY_SEQUENCE`
  больше нет; используется `getattr(verifier, 'RETIRED_LEGACY_SEQUENCE', 1250009)`.
- Порядок и полнота проверок сохранены: подпись (`verifier.verify`, строка 19632),
  хеши (`verifier.verify_files`, 19637), монотонность `info['sequence'] < trusted['sequence']`
  (19646), защита повторного номера другой сборкой (19648–19650), даунгрейд
  (`hub_update_require_version`, 19661). Проверка снятия (19644) стоит до
  записи точки отката (19669) и замены файлов.
- Регрессионные тесты присутствуют: `test_worker_with_legacy_verifier_without_retired_constant_installs`
  (смешанная установка без AttributeError) и `test_worker_rejects_retired_sequence_before_replacing_files`
  (снятый `sequence=1250009` отклоняется до замены, `subprocess.run` не вызывается,
  `previous.py` не создаётся). Фикстура `tests/fixtures/hub_release_v125_r9.py`
  действительно не содержит `RETIRED_LEGACY_SEQUENCE` (проверено).

Вывод: критерий выполнен.

## 3. Критерий 2 — единая граница снятия v125

- Hub (`vps/hub_release.py:19,75`) снимает `sequence <= 1250009` — без изменений, корректно.
- Роутер `files/usr/lib/owrt-remote/panel-update.sh:203`:
  `if [ "$remote_v" -lt 125 ] || { [ "$remote_v" -eq 125 ] && [ "$remote_r" -le 9 ]; }; then`
  — снимает `< v125` и `v125` с ревизией `<= 9`; `v125-r10` и новее разрешены.
- Тесты: `125-r9` (существующий) и `125-r8` (новый) отказ; `125-r10` проходит
  `check` (→ `available`) и `install` (→ `succeeded`); `v126`/`v201` проходят `check`.
  Роутер проверен и для `check`, и для `install`.

Вывод: критерий выполнен. Границы Hub и роутера совпадают.

## 4. Критерий 3 — параметры выпуска v201-r4

- `vps/hub-release-sequence` = `2010004` (sequence = 201*10000 + 4).
- `package/luci-app-owrt-remote/Makefile` = `PKG_VERSION:=201`, `PKG_RELEASE:=4`.
- `files/usr/share/owrt-remote/panel-version` = `201 4`; `HUB_PACKAGE_RELEASE = 4`;
  `router-update.manifest` = `release 4`.
- Хеши артефактов пересчитаны и сходятся (проверено независимо):
  `sha256(panel-update.sh) = 0d36d687…b817f0`, `sha256(panel-version) = 22720503…a9ff2`,
  `sha256(router-update.manifest) = 4797955d…c9042` — совпадают со значениями в манифесте
  и в `HUB_ROUTER_MANIFEST_SHA256`.
- Исправление входит в артефакты: `panel-update.sh` (граница) — в роутерный манифест;
  `owrt-remote-hub.py` (getattr) — подписанный компонент Hub.
- `v201-r3` не тронут: тег `v201-r3` → `b2e21d1` на месте, `Makefile` версию 201 не меняет,
  `tests/VERSION.md` фиксирует сохранение прежних версий и тегов.
- «Тег и source_revision — один коммит» — отложено до публикации: в текущем состоянии
  подпись манифеста и `hub-release.json` не выпускаются, это делает владелец
  (`scripts/sign-router-manifest.py --key <private>` после коммита). Реализация это
  явно фиксирует (`docs/agent-team/implementation.md:86-91`).

Вывод: критерий выполнен в объёме, достижимом без приватного ключа; оставшееся —
законный отложенный шаг публикации.

## 5. Критерий 4 — отчёт о проверке Linux/OpenWrt

`docs/agent-team/verification-linux.md` присутствует и полон: окружение (WSL2 Ubuntu-24.04),
метод (чистая LF-копия), сводная таблица по 10 тест-наборам, разбор CRLF-артефакта
Windows-checkout (§4), MobileDeployTests вынесены отдельно как предсуществующие (§5),
`test_release_numbering` ERROR по подписи — отдельно (§6), `test_legacy_panel_update_flow`
— отдельно (§7). Критерий выполнен.

## 6. Неблокирующие замечания (не требуют правок кода)

- **F1 (low)** — `vps/install.sh:3` и `vps/install.sh:43`: комментарий «ветка 201-3» и
  `INSTALLER_VERSION="201-3"` не обновлены на `201-4`. Маркер информационный, кода
  установщика этот PR не меняет (фикс пустого `vps_host` уже в 6257cd0), на канал
  обновления/sequence не влияет. При желании обновить в момент публикации.
- **F2 (low)** — `README.md:1` баннер по-прежнему ссылается на `docs/RELEASE-v201-r3.md`,
  а `docs/RELEASE-v201-r4.md` отсутствует. Это шаг публикации (по AGENTS.md README
  проверяется перед пушем); для самого PR не блокирует.
- **F3 (info)** — изменения не закоммичены (рабочее дерево + индекс), единого коммита
  пока нет. Для открытия PR изменения нужно закоммитить; «тег и source_revision — один
  коммит» будет выполнено при коммите+теге+подписи владельцем.

Ни одно замечание не противоречит критериям приёмки и не меняет вердикт.

## 7. Независимый прогон (этот ревьюер, Windows)

| Набор | Результат |
|---|---|
| `tests.test_hub_update` | **40 OK** (оба новых регрессионных `ok`) |
| `tests.test_hub_release_v125_r9_compat` | **3 OK** |
| `tests.test_router_panel_update` | **19 OK** (4 новых/изменённых граничных `ok`) |
| `tests.test_release_numbering` | **8 OK + 1 ERROR** (`InvalidSignature` в `test_manifest_content_checks_pass_before_the_signature` — ожидаемо, отложено владельцу) |

Проверено: ошибка в `test_release_numbering` возникает именно на подписи
(`scripts/router-update-manifest.py:77`), контентные проверки (панель-версия, JS-кэш,
содержимое манифеста) проходят до неё. Примечание: из-за порядка в `generate(check=True)`
проверка `HUB_ROUTER_MANIFEST_SHA256` (строки 83–88) в падающем тесте не достигается;
хеш сверен этим ревьюером вручную — он корректен.

## 8. Текст PR (готово для публикации)

**Заголовок:** `fix: совместимость самообновления со старым верификатором и единая граница снятых v125 (v201-r4)`

**Описание:**

- **Самообновление Hub** (`vps/owrt-remote-hub.py`): `run_hub_update_worker` больше не
  обращается к `verifier.RETIRED_LEGACY_SEQUENCE` напрямую — используется
  `getattr(..., 1250009)`. На инсталляциях со старым `hub_release.py` (без константы)
  самообновление больше не падает с `AttributeError`; проверки подписи, хешей,
  монотонности `sequence` и запрет снятых релизов сохранены.
- **Единая граница снятия** (`files/usr/lib/owrt-remote/panel-update.sh`): роутер снимает
  версии `< v125` и `v125` с ревизией `<= 9`; `v125-r10` и новее разрешены. Граница
  совпадает с Hub (`sequence <= 1250009`).
- **Параметры v201-r4**: `PKG_VERSION:=201`, `PKG_RELEASE:=4`, `panel-version = 201 4`,
  `hub-release-sequence = 2010004`, `HUB_PACKAGE_RELEASE = 4`, манифест роутера
  перегенерирован (свежие хеши) и перепривязан `HUB_ROUTER_MANIFEST_SHA256`.
- **Регрессионные тесты**: смешанная установка без `AttributeError`, отказ снятого
  `sequence=1250009` до замены файлов; границы роутера `125-r8/r9` отказ и `125-r10`
  проходит `check`+`install`; восстановлена фикстура старого верификатора v125-r9.
- `router-update.manifest.sig` не переподписан (нужен приватный ключ владельца);
  `v201-r3` не тронут.

**Чеклист:**

- [x] getattr-фолбэк вместо прямого доступа к константе верификатора
- [x] подпись/хеши/монотонность/запрет снятых релизов сохранены
- [x] единая граница: `<= 1250009` (Hub) и `<125 || (==125 && <=9)` (роутер)
- [x] `125-r8/r9` отказ, `125-r10` `check`+`install`, `v126/v201` проходят
- [x] `PKG_VERSION:=201`, `PKG_RELEASE:=4`, `sequence=2010004`, `HUB_PACKAGE_RELEASE=4`
- [x] хеши манифеста и `HUB_ROUTER_MANIFEST_SHA256` пересчитаны и сходятся
- [x] отчёт о проверке Linux приложен; падения Mobile API вынесены отдельно
- [ ] перед публикацией: закоммитить изменения; `scripts/sign-router-manifest.py --key <private>`;
      тег `v201-r4` + `source_revision` на один коммит; обновить README/INSTALLER_VERSION (F1/F2)
