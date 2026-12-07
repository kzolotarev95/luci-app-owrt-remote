# Implementation — retired-compat + v201-r4

База: `origin/main = 6257cd02860f02cf399dbd2fe60c1f1f39ee8f6d`.
Ветка: `fix/retired-compat-v201-r4` (создана от 6257cd0, без push).

## 1. Задача 1 — совместимость самообновления Hub со старым верификатором

`vps/owrt-remote-hub.py`, функция `run_hub_update_worker` (строка ~19639):

```python
retired_legacy_sequence = getattr(verifier, 'RETIRED_LEGACY_SEQUENCE', 1250009)
if info['sequence'] <= retired_legacy_sequence:
    raise ValueError('Релиз v125-r9 и старше снят с канала обновления; установка запрещена')
```

Раньше было прямое обращение `verifier.RETIRED_LEGACY_SEQUENCE`; на инсталляциях,
где `hub_release.py` установлен до v201-r3 (без этой константы), падал
`AttributeError` после `verify`/`verify_files`, до замены файлов. Теперь граница
`1250009` читается безопасно и совпадает с фикс-политикой `vps/hub_release.py`.

Сохранились: проверка подписи, хешей (`verify`/`verify_files`), монотонность
`sequence` (`trusted['sequence']`), защита от повторного номера другой сборкой и
запрет даунгрейда. Порядок проверок не менялся.

Регрессионный тест (в `tests/test_hub_update.py`):
- `test_worker_with_legacy_verifier_without_retired_constant_installs` — смешанная
  установка (старый верификатор из `tests/fixtures/hub_release_v125_r9.py` без
  константы + новый worker) устанавливает актуальный подписанный выпуск, без
  `AttributeError`.
- `test_worker_rejects_retired_sequence_before_replacing_files` — подписанный
  релиз с `sequence == 1250009` отклоняется до замены файлов и без запуска
  `systemctl`/записи точки отката.

Фикстура `tests/fixtures/hub_release_v125_r9.py` и `tests/test_hub_release_v125_r9_compat.py`
восстановлены из коммита `ffcd66d` (на 6257cd0 они отсутствовали).

## 2. Задача 2 — единая граница снятия v125

Подтверждённое правило: снимается версия ниже 125, либо версия 125 с
ревизией <= 9. `v125-r8`/`v125-r9` отклоняются, `v125-r10` и новее проходят
именно проверку снятия.

- Hub (`vps/hub_release.py`) уже использует `sequence <= 1250009` — корректно,
  оставлено без изменений.
- Роутер (`files/usr/lib/owrt-remote/panel-update.sh`):

```sh
if [ "$remote_v" -lt 125 ] || { [ "$remote_v" -eq 125 ] && [ "$remote_r" -le 9 ]; }; then
    error='Версия v'"$remote_v"'-r'"$remote_r"' снята с канала обновления. ...'
    return 1
fi
```

Было `[ "$remote_v" -le 125 ]`, что снимало всю линейку v125 включая v125-r10.

Тесты (`tests/test_router_panel_update.py`):
- `test_retired_v125_r8_manifest_is_blocked` — 125-r8 отказ.
- `test_retired_v125_manifest_is_blocked` — 125-r9 отказ (существующий).
- `test_v125_r10_passes_retirement_boundary_on_check` — 125-r10 `check` → `available`.
- `test_v125_r10_installs_past_retirement_boundary` — 125-r10 `install` → `succeeded`.
- `test_first_allowed_versions_pass_retirement_boundary` — v126 и v201 → `available`.

## 3. Задача 3 — установщик без vps_host и параметры v201-r4

Фикс `render-client` при пустом `vps_host` уже был в 6257cd0 (`install.sh:522`,
условие `enabled == 1 && -n vps_host`); код не менялся. Проверка чистой установки
без `vps_host` и повторной установки выполняется на фикстурах/в CI OpenWrt VM
(`scripts/test-openwrt-package-vm.py`), продакшн не трогался.

Параметры выпуска (подготовлены, публикация — только по команде владельца):

| Параметр | Значение |
|---|---|
| Тег | `v201-r4` |
| sequence Hub | `2010004` (`vps/hub-release-sequence`) |
| Рецепт | `PKG_VERSION:=201`, `PKG_RELEASE:=4` |
| Инвентарь роутера | `files/usr/share/owrt-remote/panel-version` = `201 4` |
| Ревизия Hub | `HUB_PACKAGE_RELEASE = 4` |

Синхронизированы: `package/luci-app-owrt-remote/Makefile`,
`vps/hub-release-sequence`, `files/usr/share/owrt-remote/panel-version`,
`vps/owrt-remote-hub.py` (`HUB_PACKAGE_RELEASE`, `HUB_UPDATE_NOTES`),
`router-update.manifest` (release 4 + свежие хеши) и `HUB_ROUTER_MANIFEST_SHA256`
(перегенерированы `scripts/router-update-manifest.py`).

Важно: `router-update.manifest.sig` намеренно НЕ переподписан — подпись требует
отдельного приватного ключа проекта (`scripts/sign-router-manifest.py --key <private>`).
При публикации владелец запускает этот скрипт, после чего тег `v201-r4` и
`source_revision` в подписанном `hub-release.json` указывают на один и тот же
коммит, а исправления `panel-update.sh` и `owrt-remote-hub.py` входят в
подписанные артефакты. Опубликованный `v201-r3` (тег и релизы) не перемещался.

## 4. Прогон тестов

Запуск: `python -m unittest <module> -v` (Python 3.12.5, cryptography 50.0.2,
Git for Windows `sh`/`openssl`).

| Набор | Результат |
|---|---|
| `tests.test_hub_update` | 40 OK (в т.ч. 2 новых регрессионных) |
| `tests.test_router_panel_update` | 19 OK (в т.ч. 5 новых/изменённых) |
| `tests.test_hub_release_v125_r9_compat` | 3 OK |
| `tests.test_release_numbering` | 14 OK + 1 ERROR (подпись манифеста, ожидаемо — нужен ключ владельца) |
| `tests.test_v126_tls_default` | OK (синхронизация версий обновлена на 201-4) |
| `tests.test_security_revision`, `test_local_port_check_install`, `test_signed_router_upgrade` | OK |

Предсуществующие, не связанные с этой задачей падения (подтверждены на чистом
6257cd0): `tests/test_legacy_panel_update_flow.py` (3, нужен VM-фикстур
`published-v125.py`) и `tests/test_mobile_api.py::MobileDeployTests`
(5 failures + 1 error, Windows/фикстур-зависимы).
