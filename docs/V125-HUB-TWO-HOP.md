# Обновление ранних v125 Hub на v126-r10 — двухшаговый маршрут (PR №43)

Статус: **обновлено 2026-12-04; маршрут ожидает проверки** (VM-прогон `--bundle` и
повторная публикация артефактов не выполнены). Описывает маршрут VPS-части (Hub),
не роутерный агент (тот — в PR №47 / `docs/V125-ROUTER-UPGRADE.md`).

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
health-check), но берёт bundle явно. Статически путь корректен (см.
`scripts/install-hub-v126.py`); **VM-прогон ожидается** — QEMU/образ отсутствуют в
текущем окружении, поэтому работоспособность `--bundle` в этом PR не подтверждена
и остаётся блокером.

Согласованность компонентов `--bundle` проверена статически: `sign-hub-release.py`
собирает ровно те 9 файлов (`owrt-remote-hub.py`, `mobile_api.py`,
`log-maintenance.py`, `router-models.json`, `hub_import.py`, `hub_fleet_migration.py`,
`hub_fleet_api.py`, `hub_fleet_driver.py`, `hub_fleet_bootstrap.py`), что перечислены
в `vps/hub_release.py:FILES` и которые `prepare()` читает из каталога bundle; тот же
список загружается в релиз workflow (`hub-signed-release.yml`, секция `files:`).
Sequence `1260017` берётся из `vps/hub-release-sequence`. То есть bundle от
`workflow_dispatch` подходит для `--bundle` без переупаковки.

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

- [ ] VM-прогон `install-hub-v126.py --bundle` (QEMU/образ недоступны в текущем
      окружении). Если он достаточен, патч `OWRT_RELEASE_SOURCE` не нужен.
- [ ] Перепубликация подписанных Hub-артефактов v126-r10 через `workflow_dispatch`
      на ветке `fix/v126-r10-tls-test-import` (HEAD `b6877490…`; источник подписи —
      дерево `017c16c`, подтверждено; публикацию исторических артефактов
      согласуем отдельно).
- [ ] Слияние после ревью.
