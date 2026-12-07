# Verification Linux — ветка fix/retired-compat-v201-r4 (WSL2 Ubuntu-24.04)

Проверка изменений реализатора на Linux (без Docker, без обращения к продакшн-роутеру
192.168.2.1 и VPS 13.143.167.219). Рабочая ветка `fix/retired-compat-v201-r4` от базы
`6257cd0`; изменения не закоммичены (находятся в рабочем дереве) и не запушены.

## 0. Окружение

| Параметр | Значение |
|---|---|
| Дистрибутив | WSL2 Ubuntu-24.04 (ядро `6.18.58.1-microsoft-standard-WSL2`) |
| Python | 3.12.3 (`/usr/bin/python3`) |
| OpenSSL | 3.0.13 (есть `openssl pkeyutl -rawin`) |
| `sh` | `dash` (`/usr/bin/sh`) |
| `awk` | `mawk` (штатный awk Ubuntu; важно — см. §4) |
| git | 2.43.0 |
| cryptography | 41.0.7 (Ed25519 доступен) |
| pytest | не установлен — тестам не нужен (используется `unittest`) |

Дополнительные зависимости не потребовались: тесты используют `unittest`,
`cryptography` (Ed25519), `sh`/`openssl`/`sha256sum`/`awk`/`sed` из coreutils.

## 1. Метод проверки

Тесты запускались в **чистой LF-копии** рабочего дерева на нативной Linux-файловой
системе (`/root/owrt-linux-verify`). Причина: репозиторий смонтирован в WSL через
`/mnt/c`, а рабочий checkout Windows записан с `core.autocrlf=true`, из-за чего файлы
без явного правила `.gitattributes` (`*.sh`, `*.py` — только с расширением) лежат в
рабочем дереве с CRLF. Это ломает `dash` и даёт ложные падения, не связанные с diff
(подробности в §4).

Копия создана скриптом: `git ls-files -z` → копирование всех отслеживаемых файлов →
нормализация `\r\n` → `\n` для всех файлов, кроме `*.sig` и бинарных (по NUL-байту).
Так в копии оказываются ровно те же изменения, что и в рабочем дереве, но с LF.

Команды запуска (из `/root/owrt-linux-verify`):

```sh
python3 -m unittest tests.test_hub_update -v
python3 -m unittest tests.test_hub_release_v125_r9_compat -v
python3 -m unittest tests.test_router_panel_update -v
python3 -m unittest tests.test_signed_router_upgrade -v
python3 -m unittest tests.test_local_port_check_install -v
python3 -m unittest tests.test_mobile_api -v
python3 -m unittest tests.test_release_numbering -v
python3 -m unittest tests.test_v126_tls_default -v
python3 -m unittest tests.test_security_revision -v
python3 -m unittest tests.test_legacy_panel_update_flow -v
```

## 2. Сводка результатов

| Тест-модуль | Результат |
|---|---|
| `tests/test_hub_release_v125_r9_compat` | **3 OK** |
| `tests/test_hub_update` | **40 OK** |
| `tests/test_router_panel_update` | **19 OK** |
| `tests/test_signed_router_upgrade` | **3 OK** |
| `tests/test_local_port_check_install` | **3 OK** |
| `tests/test_mobile_api` | 29 OK + 2 skip (только Windows) + **5 FAIL + 1 ERROR** (MobileDeployTests, предсуществующее, §5) |
| `tests/test_release_numbering` | **8 OK** + 1 ERROR (подпись манифеста, отложено владельцу, §6) |
| `tests/test_v126_tls_default` | **6 OK** |
| `tests/test_security_revision` | **15 OK** |
| `tests/test_legacy_panel_update_flow` | **3 FAIL** (предсуществующее, §7) |

Ключевой вывод: **все новые регрессионные тесты реализатора проходят на Linux.**
Единственные падения — предсуществующие, не связанные с этим diff (MobileDeployTests,
legacy_panel_update_flow) либо ожидаемые и отложенные (подпись манифеста).

## 3. Новые регрессионные тесты — целевые проверки

Проверены точно по критериям приёмки задачи:

| Критерий | Тест | Результат |
|---|---|---|
| Совместимость со старым верификатором без `RETIRED_LEGACY_SEQUENCE` (нет AttributeError) | `test_hub_update.UpdateTests.test_worker_with_legacy_verifier_without_retired_constant_installs` | **OK** |
| Снятый релиз отклоняется до замены файлов | `test_hub_update.UpdateTests.test_worker_rejects_retired_sequence_before_replacing_files` | **OK** |
| Старый верификатор v125-r9 принимает переходный манифест | `test_hub_release_v125_r9_compat` (3 теста) | **3 OK** |
| Граница: 125-r9 отказ | `test_router_panel_update.RouterPanelUpdateTests.test_retired_v125_manifest_is_blocked` | **OK** |
| Граница: 125-r8 отказ | `test_router_panel_update...test_retired_v125_r8_manifest_is_blocked` | **OK** |
| Граница: 125-r10 проходит `check` | `test_router_panel_update...test_v125_r10_passes_retirement_boundary_on_check` | **OK** |
| Граница: 125-r10 устанавливается | `test_router_panel_update...test_v125_r10_installs_past_retirement_boundary` | **OK** |
| Первые разрешённые версии v126/v201 проходят | `test_router_panel_update...test_first_allowed_versions_pass_retirement_boundary` | **OK** |
| Снятый 1250009 отклоняется в download | `test_security_revision.SecurityTests.test_download_rejects_retired_v125_r9_release` | **OK** |

Подтверждён смысл правок из ветки:

- `vps/owrt-remote-hub.py:19639` — `getattr(verifier, 'RETIRED_LEGACY_SEQUENCE', 1250009)`
  убирает AttributeError, сохраняя границу снятия и проверки подписи/монотонности.
- `files/usr/lib/owrt-remote/panel-update.sh:203` — правило
  `[ "$remote_v" -lt 125 ] || { [ "$remote_v" -eq 125 ] && [ "$remote_r" -le 9 ]; }`
  даёт единую границу с Hub: v125-r9 и старше сняты, v125-r10 разрешён.

## 4. Ложные падения в прямом `/mnt/c`-прогоне (артефакт checkout, не diff)

Запуск тех же тестов напрямую из Windows-смонтированного репозитория даёт 6 падений
в `test_router_panel_update`, которых нет в чистой LF-копии:

- `etc/init.d/owrt-remote-migration`, `etc/init.d/owrt-remote`,
  `www/cgi-bin/owrt-remote`, `etc/hotplug.d/iface/99-owrt-remote`, `usr/sbin/owrt-remote`
  лежат в рабочем дереве с **CRLF** (расширение без `.sh` → правило `* text=auto` +
  `core.autocrlf=true`). `dash` не считает `\r` пробелом, поэтому `sh -n` падает
  «Syntax error: end of file unexpected (expecting "}")», а CGI возвращает пустой ответ.
- `mawk` (штатный awk Ubuntu) пишет предупреждения на `gsub(/\"/,...)` в
  `json_string()` (`panel-update.sh`). Это не фатально (идёт в stderr), но зашумляет.

Вывод: это артефакт Windows-checkout (воспроизводится и на чистой базе 6257cd0, файлы
diff не трогает), а не регрессия. В продакшн-сборке OpenWrt/CI файлы берутся с LF
(`.gitattributes` + CI), поэтому на OpenWrt проблемы нет. Для чистой Linux-проверки
достаточно LF-нормализации или проверки в отдельном Linux-чекауте.

## 5. MobileDeployTests — воспроизведение на Linux и привязка к diff

`tests/test_mobile_api.py::MobileDeployTests` падает и на Linux: **5 FAIL + 1 ERROR**
(ещё 2 PowerShell-теста корректно помечены `skipUnless(os.name == "nt")` и на Linux
пропускаются). На Windows падение фиксировалось как «6» (реализатор, база 6257cd0).

Причина **не связана с этим diff** — ветка не трогает ни `vps/deploy-native-mobile-api.ps1`,
ни `vps/mobile_api.py`, ни `vps/install.sh` (вырезку mobile_api). Разобрано два класса:

1. **Фикстура отстала от `$RemoteScript`.** Встроенный сценарий
   `vps/deploy-native-mobile-api.ps1` (`names='mobile_api.py hub.py hub_release.py …'`,
   15 файлов) требует полный набор файлов в `stage/`; фикстура `deploy()` кладёт только
   `hub.py` + `mobile_api.py`. Поэтому `apply_files()` падает на `test -s "$folder/$name"`
   для отсутствующих компонентов → `Native mobile API Install failed during replace (rc=1)`.
2. **Security-preflight против фикстурного `OLD_HUB = True`.** Для `real_bundle=True`
   сценарий требует `HUB_SECURITY_REVISION >= 1` у *установленного* hub, а фикстура
   задаёт `target_hub = OLD_HUB = True` → отказ
   «Security migration requires coordinated router credential and TLS changes…».

Это отдельная проблема сопровождения фикстуры развёртывания Mobile API, **в этот PR не
входит** и выносится в отдельный разбор (не блокирует приёмку исправлений задач 1–3).

## 6. `test_release_numbering` — ожидаемый ERROR по подписи манифеста

`tests/test_release_numbering.py`: **8 OK + 1 ERROR** в тесте
`test_manifest_content_checks_pass_before_the_signature`. `router-update.manifest`
перегенерирован под `201 4` (свежие хеши), но `router-update.manifest.sig` намеренно
**не переподписан** (нужен приватный ключ владельца). Тест проверяет контент и затем
подпись; падает `cryptography.exceptions.InvalidSignature` — это ровно тот отложенный
шаг публикации: при выпуске выполнить
`python scripts/sign-router-manifest.py --key <private>` и тест станет зелёным.

Параметры выпуска v201-r4 подтверждены: `PKG_VERSION=201`, `PKG_RELEASE=4`,
`panel-version = 201 4`, `vps/hub-release-sequence = 2010004`,
`HUB_PACKAGE_RELEASE = 4`, `HUB_ROUTER_MANIFEST_SHA256` обновлён под новый манифест.

## 7. `test_legacy_panel_update_flow` — предсуществующие 3 FAIL

3 падения с сообщением «В обновлении нет проверяемого скрипта обслуживания журналов».
Тест грузит **опубликованный v125-источник** (`git show a11ebe4f…:vps/owrt-remote-hub.py`)
и прогоняет его против текущего Hub, который уже требует компонент `log-maintenance.py`;
в старом v125 его нет. Это разрыв между опубликованной legacy-сборкой и текущим
протоколом самопроверки, **не связан с diff** (подтверждено реализатором на чистой
6257cd0). Отдельная проблема, в этот PR не входит.

## 8. Выводы

1. Изменения задач 1–3 **корректны и проходят все новые регрессионные тесты на Linux**
   (Ubuntu-24.04, Python 3.12.3, OpenSSL 3.0.13).
2. Единая граница снятых версий подтверждена: v125-r9 и старше отклоняются, v125-r10
   проходит `check` и `install`, v126/v201 проходят.
3. Совместимость самообновления со старым `hub_release.py` без
   `RETIRED_LEGACY_SEQUENCE` подтверждена (нет AttributeError, снятый sequence
   отклоняется до замены файлов).
4. Падения `MobileDeployTests` и `test_legacy_panel_update_flow` — предсуществующие,
   не связаны с diff, выносятся в отдельный разбор.
5. `router-update.manifest.sig` не переподписан и требует приватный ключ владельца при
   публикации — единственный отложенный шаг перед выпуском v201-r4.
6. При Linux-проверке из Windows-смонтированного дерева нужно учитывать CRLF в
   файлах без расширения (артефакт `core.autocrlf=true`); на OpenWrt/CI это не
   проявляется.
