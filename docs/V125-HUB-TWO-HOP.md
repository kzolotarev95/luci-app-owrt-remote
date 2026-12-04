# Обновление ранних v125 Hub на v126-r10 — двухшаговый маршрут (PR №43)

Статус: **обновлено 2026-12-04; VM-прогон `--bundle` выполнен** — установка
`v125-r9 → v126-r10` и откат подтверждены в отдельной Ubuntu VM (см. «Результаты
VM-прогона»). Осталось: перепубликация артефактов и слияние (после ревью).
Описывает маршрут VPS-части (Hub), не роутерный агент (тот — в PR №47 /
`docs/V125-ROUTER-UPGRADE.md`).

## Точка отказа (обнаружена при проверке)

Второй шаг маршрута (`v125-r9 → v126-r10`) сейчас **невыполним через штатную
кнопку** по трём причинам:

1. **Источник релиза зашит, его нельзя закрепить.** В `vps/hub_release.py`
   (v125-r9, `fd2afe1`) константа `RELEASE_SOURCE` жёстко равна
   `https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download`,
   а единственный вызов `verifier.download(public_key=…, minimum_sequence=…)` в
   `fetch_candidate()` не передаёт `source`. В `HubUpdateManager.__init__`
   параметр `source` вычисляется и тут же перезаписывается той же жёсткой строкой.
   Переменной окружения для релизного источника нет (есть только `RAW_REPO_BASE`
   для raw.githubusercontent).
2. **`releases/latest` уже не v126-r10, а v130-r2** (опубликован 2026-12-03
   22:30). Кнопка штатного обновления на v125-r9 теперь скачает `hub-release.json`
   от v130-r2 (`sequence=1300002`), а не v126-r10.
3. **Дополнительно**: в релизе `v126-r10` отсутствуют подписанные Hub-артефакты
   (`hub-release.json`, `hub-release.sig` и 9 `.py`). Его workflow «Signed Hub
   release» (run `46644507306`, 01.12) упал на job `tls-defaults` → шаг подписи
   пропущен. `releases/download/v126-r10/hub-release.json` → 404. То есть даже
   закрепив источник, подписанный v126-r10 оттуда не скачать, пока артефакты не
   перепубликованы.

Вывод: старый Hub **нельзя** направить на нужный релиз без изменения кода и без
перепубликации артефактов v126-r10. До этого штатную кнопку для второго шага
рекомендовать нельзя — она скачивает v130-r2.

## Откуда `workflow_dispatch` берёт дерево для подписи (проверено статически)

Вопрос «подтверждает ли `release_tag`, из какого коммита собраны файлы» снимается
самим workflow `.github/workflows/hub-signed-release.yml` (шаг `release`, строки
34–50):

- Тег `v126-r10` указывает ровно на `017c16c`
  (`git rev-parse v126-r10^{commit}` → `017c16cbe85d07393d9af88e389d2ed9dd70e41d`).
- Источник подписи — **отделённый worktree на теге**, а не HEAD ветки, на которой
  запущен dispatch: `git worktree add --detach "$source" "$tag"` (строка 48). То
  есть подписывается дерево тега `v126-r10`, а не ветка.
- До подписи workflow проверяет происхождение и не даёт подписать «не то» дерево
  (строки 42–47): `openwrt_package.release_tag()` от HEAD должен совпасть с
  `release_tag` (`PKG_VERSION`/`PKG_RELEASE` из `package/luci-app-owrt-remote/Makefile`),
  и `git diff --exit-code "$tag" HEAD -- vps files package` — каталоги `vps`,
  `files`, `package` у HEAD обязаны быть байт-в-байт равны тегу.

Вывод: `workflow_dispatch` с `publish_release: true, release_tag: v126-r10`
**соберёт подписанные артефакты именно из дерева `017c16c`** и прикрепит их к
тегу `v126-r10`. Точный реф для dispatch — ветка
`fix/v126-r10-tls-test-import` (HEAD `b6877490c08b9c3421c7f623672b486ff0f3c8f1`):
она стоит на `017c16c`, поэтому `release_tag() == v126-r10` и каталоги
`vps files package` байт-в-байт равны тегу, а правка одной строки
(`from tests import test_host_policy as base`) чинит `tls-defaults`. Этот job
обязателен (`needs: tls-defaults`), и на самом дереве тега `017c16c` он снова
упадёт (`import test_host_policy as base` недостижим под
`python -m unittest tests.test_xray_control_agent`). На `main` (v130-r2) guard
`release_tag() == v126-r10` упадёт.

## Минимальное исправление (отдельным патчем, подпись/откат не меняются)

- (a) **Отложено.** В `vps/hub_release.py` заменить `RELEASE_SOURCE` на
  `os.environ.get('OWRT_RELEASE_SOURCE', '…/releases/latest/download')`; в
  `HubUpdateManager.__init__` не перезаписывать переданный `source`. Нужен ли
  этот патч пользовательскому маршруту, решает VM-прогон `--bundle`: если
  установка закреплённого релиза через `--bundle` достаточна, патч не требуется.
- (b) Перепубликовать подписанные Hub-артефакты v126-r10 через уже
  предусмотренный `workflow_dispatch` («Signed Hub release», `publish_release:
  true`, `release_tag: v126-r10`) **на ветке
  `fix/v126-r10-tls-test-import`** (HEAD `b6877490…`). Эта ветка — единственный
  готовый реф, где `release_tag() == v126-r10`, `vps files package` равны тегу и
  `tls-defaults` проходит (правка импорта). Подтверждено, что источник подписи —
  тег `v126-r10` = дерево `017c16c` (см. раздел выше). Публикацию исторических
  артефактов согласуем отдельно.

Штатный документированный способ установить **закреплённый подписанный** релиз
без сетевого `latest` уже есть: `scripts/install-hub-v126.py install --bundle
<каталог> --expected-ip <IPv4>`. Он использует тот же установленный verifier/ключ
и тот же `HubUpdateManager.start()` (та же проверка подписи, анти-rollback и
health-check), но берёт bundle явно. Согласованность компонентов `--bundle`
проверена: `sign-hub-release.py` собирает ровно те 9 файлов, что перечислены в
`vps/hub_release.py:FILES` и которые `prepare()` читает из каталога bundle;
sequence `1260017` берётся из `vps/hub-release-sequence`. Bundle от
`workflow_dispatch` подходит для `--bundle` без переупаковки.

## Результаты VM-прогона `--bundle` (выполнен 2026-12-04)

Стенд: отдельная Ubuntu 24.04.5 VM (QEMU/KVM на локальной WSL2, 2 vCPU / 2 GiB
RAM, root SSH). mos-VPS не подходит (1.9 GiB RAM, QEMU не установлен), поэтому
прогон выполнен на локальной WSL2 — это не влияет на проверяемый код (тот же
verifier, тот же `HubUpdateManager.start()`, та же БД).

Исходный Hub и комплект:

| Объект | Значение |
|---|---|
| Исходный Hub (v125-r9) | `fd2afe1` (`HUB_LOADED_VERSION=v125`, `RELEASE=9`; code-revision `ec133ddfb5b2…860f7c60d`) |
| Комплект v126-r10 | `017c16c` (`source_revision=017c16cbe85d…9dd70e41d`, `sequence=1260017`) |
| Тестовый ключ (public SHA-256) | `d7a68b0ca4603e8cb61d32a434abe30b589c307b103875bad6ad54971bcacb72` |

Команда запуска (внутри VM, root):

```sh
/opt/owrt-remote/venv/bin/python scripts/install-hub-v126.py install \
  --bundle /tmp/bundle --expected-ip 10.0.2.15
```

До обновления в VM созданы: карточка роутера `pilot-test-router` и контрольная
запись в таблице `pilot_control` (`sentinel = v125-r9-before-update`); вход
`admin` подтверждён (`verify_login=True`), heartbeat записан (`last_seen`
обновлён). Доверие к тестовому ключу включено только внутри VM: штатный
`update-public-key.pem` сохранён в `update-public-key.pem.prod-bak`, в
`/opt/owrt-remote/update-public-key.pem` подставлен тестовый ключ.

Результаты:

- **Установка:** `V126_HUB_INSTALLED={"sequence":1260017,"revision":"28ff823fa44c…5c977c"}`;
  `revision` равен SHA-256 `owrt-remote-hub.py` из bundle. После — `HUB_LOADED_VERSION=v126`,
  `RELEASE=10`; вход прежней учёткой `True`; карточка и контрольная запись сохранены;
  heartbeat свежий (`last_seen` обновлён).
- **Откат (явный):** `install-hub-v126.py rollback --backup /root/owrt-hub-v126-before-…`
  → `V126_HUB_ROLLED_BACK`; code-revision вернулась к `ec133ddfb5b2…`.
- **Отказ до записи (неверная подпись):** подпись `hub-release.sig` испорчена →
  `V126_HUB_FAILED=ValueError: Подпись релиза не прошла проверку; файлы не заменены`.
  Это отказ **до** замены файлов (проверка в `prepare()`/`verifier.verify`), а не
  откат: ни один файл не записан, Hub остался на v125-r9, вход/heartbeat/данные целы.
- **Автоматический откат (сбой после начала замены):** подписанный комплект с
  корректной подписью, но с намеренным падением Hub при запуске (`raise RuntimeError`
  в начале `owrt-remote-hub.py`) → `V126_HUB_FAILED=ValueError: Signed installation was
  not confirmed; the normal updater attempted automatic recovery`. Worker записал новый
  Hub (`changed=True`), перезапустил сервис, новая ревизия не прошла health-check
  (`Новая сборка не прошла проверку работоспособности. Предыдущий файл восстановлен.`),
  после чего восстановил прежний `owrt-remote-hub.py`: code-revision вернулась к
  `ec133ddfb5b2…`, `trusted-release.json` не записан, health `200` на прежней ревизии.
- **Возврат к снимку:** qcow2-снимок `v125-r9-base` → чистый v125-r9, штатный ключ
  `bd6259df2cc1…8902d91e`, карточка + контрольная запись + heartbeat целы.

Вывод: `install-hub-v126.py install --bundle` доводит `v125-r9` до подписанного
`v126-r10`; неверная подпись отказывает **до** записи, а сбой новой сборки после
начала замены автоматически возвращает прежний Hub; явный откат и снимок тоже
возвращают прежнюю ревизию с сохранением данных. Патч `OWRT_RELEASE_SOURCE` для
закреплённого маршрута **не требуется** (достаточно `--bundle` + перепубликация артефактов).

## Закреплённый маршрут (точные ревизии)

| Шаг | Переход | Ревизия/тег |
|---|---|---|
| Hop 1 | v125 → v125-r9 | `a11ebe4f` → `fd2afe1` |
| Hop 2 | v125-r9 → v126-r10 | `fd2afe1` → `017c16c` (release), sequence `1260017` |

VM-тест второго шага использует `c461dfc` (дерево идентично `017c16c`).

## Критерии успеха

- Hop 1: `install → run`, откат, сохранение данных роутеров (9/9 по VM-отчёту).
- Hop 2: вход прежней учёткой, рабочая сессия, контрольная запись БД сохранена,
  свежий heartbeat от того же роутера.

## Порядок отката

- Hop 1: `hub_legacy_bridge.py rollback --backup <backup>` (снапшот, сделанный
  при `install`).
- Hop 2: `scripts/install-hub-v126.py rollback --backup <V126_HUB_BACKUP>` —
  только точный путь `owrt-hub-v126-before-…` из вывода установки; проверяет
  контрольные суммы и не понижает floor подписанного релиза. При сбое кнопки
  штатный worker сам восстанавливает прежний файл и health-check.

## Открытые блокеры

- [x] VM-прогон `install-hub-v126.py --bundle` — **выполнен** (см. «Результаты
      VM-прогона»); патч `OWRT_RELEASE_SOURCE` не нужен.
- [ ] Перепубликация подписанных Hub-артефактов v126-r10 через `workflow_dispatch`
      на ветке `fix/v126-r10-tls-test-import` (HEAD `b6877490…`; источник подписи —
      дерево `017c16c`, подтверждено; публикацию исторических артефактов
      согласуем отдельно).
- [ ] Слияние после ревью.
