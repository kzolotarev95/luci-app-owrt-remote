# R13-COMPAT-ANALYSIS — совместимость `hub_release.py` (API `probe`) для v202-r13

> Отчёт по задаче t1 «Анализ совместимости». Составлен **до** изменения кода.
> Версия отчёта: 1.0 (2026-12-16). Статус: только анализ, код не менялся.

## 1. Вывод (TL;DR)

Ошибка

```text
module 'owrt_signed_release' has no attribute 'probe'
```

вызывается тем, что селектор версий `vps/hub_selector.py` импортирует
`/opt/owrt-remote/hub_release.py` под именем модуля `owrt_signed_release`
(`hub_selector.py:206-213`) и вызывает `verifier.probe(...)`
(`hub_selector.py:410`) и `verifier.release_download_source(...)`
(`hub_selector.py:370,410`). Оба атрибута появились в верификаторе только в
релизе **v202-r11** (поколение 3). Команда `migrate` из `vps/install.sh`
(введена в **v202-r12**) **не заменяет** уже существующий `hub_release.py`:

```sh
# vps/install.sh:1486-1504 (do_migrate)
if [ ! -s /opt/owrt-remote/hub_release.py ]; then
    install ... hub_release.py
else
    info "Верификатор подписанных релизов уже на месте — не перезаписываю."
fi
```

Поэтому на VPS, где верификатор был установлен при v202-r10 или раньше
(поколения 1–2, без `probe`), `migrate` ставит новый селектор, но оставляет
старый верификатор — и список релизов ломается с `AttributeError`.

**Рекомендуемый критерий совместимости** (для фикса в `migrate`): верификатор
считается совместимым, если у загруженного модуля есть **вызываемые**
`probe`, `release_download_source`, `download`, `verify`, `verify_files`
(подробности в §6). Практически достаточно проверить наличие `probe` +
`release_download_source`: именно они отсутствуют в старых поколениях и именно
они вызываются без fallback.

## 2. Минимальный обязательный набор API, реально вызываемый `hub_selector.py`

Выписано по фактическому коду `vps/hub_selector.py` (модуль импортируется как
`owrt_signed_release` из `VERIFIER_FILE = APP_DIR / "hub_release.py"`,
`hub_selector.py:57,206-213`).

### 2.1 Обязательные атрибуты (вызываются БЕЗ `getattr`-fallback)

| API | Место вызова | Назначение | Строка в hub_selector.py |
|---|---|---|---|
| `probe(source=..., public_key=None)` | `_release_catalog_entry` | Скачать и проверить только манифест+подпись релиза; возвращает `(manifest, signature, info)` | `:410` |
| `release_download_source(tag)` | `fetch_candidate`, `_release_catalog_entry` | Базовый URL конкретного тега релиза | `:370`, `:410` |
| `download(source=..., public_key=..., minimum_sequence=...)` | `fetch_candidate` | Скачать+проверить полный комплект; возвращает `(files, manifest, signature, info)` | `:372` |
| `verify(manifest, signature, public_key)` | `_install_worker` | Повторно проверить подпись манифеста перед установкой | `:667` |
| `verify_files(info, files)` | `_install_worker` | Проверить SHA-256 каждого файла релиза | `:668` |

Отсутствие любого из этих атрибутов → `AttributeError` (или `NameError`) и
нерабочий список/выбор релизов.

### 2.2 Необязательные атрибуты (есть `getattr`-fallback)

| API | Место вызова | Fallback | Строка |
|---|---|---|---|
| `RELEASE_SOURCE` (константа) | `fetch_candidate` | `HUB_RELEASE_DOWNLOAD_BASE` (константа селектора) | `:367` |
| `RETIRED_LEGACY_SEQUENCE` (константа) | `_release_catalog_entry`, `_install_worker` | `RETIRED_LEGACY_SEQUENCE` селектора (`1250009`) | `:419`, `:672` |

### 2.3 Контракты данных (необходимы для корректной работы, не только для «не упасть»)

- `probe(...)` → кортеж из 3: `(manifest: bytes, signature: bytes, info: dict)`.
- `download(...)` → кортеж из 4: `(files: dict[str,bytes], manifest: bytes,
  signature: bytes, info: dict)`; порядок важен — селектор распаковывает
  `files, manifest, signature, info = self.signed_release` (`hub_selector.py:616`)
  и обращается `release[0]['owrt-remote-hub.py']` (`:377`), `release[1]`,
  `release[3]`.
- `info` — словарь с ключами: `schema` (int), `sequence` (int),
  `files` (dict: имя файла → `{'size': int, 'sha256': строка из 64 hex}`),
  опционально `source_revision` (строка из 40 hex).
- `files` должен содержать ключ `'owrt-remote-hub.py'`.
- `verify_files(info, files)` не возвращает значение; бросает `ValueError` при
  несовпадении размера/SHA-256.

## 3. Поколения верификатора и совместимость по тегам

Сравнение `vps/hub_release.py` по всем релизным тегам репозитория
(`git show <tag>:vps/hub_release.py`). Итог — три поколения:

### Поколение 1 (75 строк, **без** `probe`) — НЕСОВМЕСТИМО

Теги: **v125-r9, v126-r10**.

- Есть: `RELEASE_SOURCE`, `FILES` (ровно 9 файлов), `verify`, `verify_files`,
  `download` (кортеж из 4).
- Нет: `probe`, `release_download_source`, `RELEASE_DOWNLOAD_BASE`,
  `RETIRED_LEGACY_SEQUENCE`, `HUB_RELEASE_FILE_CAPS`.
- `verify` требует **точного** совпадения набора файлов манифеста с `FILES`
  (`set(info.get('files', {})) != set(FILES)`).
- `download` не проверяет `RETIRED_LEGACY_SEQUENCE`.

Байтовый эталон этого поколения в репо: `tests/fixtures/hub_release_v125_r9.py`
(реконструкция установленного v125-r9, тег 43277fc) и
`.test-output/_src-0be92cd/owrt-v125-r10/vps/hub_release.py`.

### Поколение 2 (81 строка, **без** `probe`) — НЕСОВМЕСТИМО

Теги: **v201-r3, v201-r4, v202, v202-r2 … v202-r10**.

- Есть: `RELEASE_SOURCE`, `RETIRED_LEGACY_SEQUENCE`, `FILES` (9 файлов),
  `verify` (точное совпадение набора), `verify_files`, `download`
  (кортеж из 4, с проверкой `RETIRED_LEGACY_SEQUENCE`).
- Нет: `probe`, `release_download_source`, `RELEASE_DOWNLOAD_BASE`,
  `HUB_RELEASE_FILE_CAPS`.

### Поколение 3 (122 строки, **есть** `probe`) — СОВМЕСТИМО

Теги: **v202-r11, v202-r12**, а также текущий `main`/HEAD (commit `94226b7`).

- Есть: `RELEASE_SOURCE`, `RELEASE_DOWNLOAD_BASE`, `RETIRED_LEGACY_SEQUENCE`,
  `HUB_RELEASE_FILE_CAPS`, `FILES` (обратносовместимый алиас `HUB_RELEASE_FILE_CAPS`),
  `release_download_source`, `probe`, `verify`, `verify_files`, `download`.
- `verify` допускает **подмножество** заявленного набора файлов (проверка
  `name in HUB_RELEASE_FILE_CAPS`), а не точное совпадение — это важное
  улучшение для будущих релизов.
- `probe` и `download` используют `_fetch` и проверку `RETIRED_LEGACY_SEQUENCE`.

### Сводная таблица поколений

| Теги | Строк | `probe` | `release_download_source` | `RELEASE_DOWNLOAD_BASE` | `RETIRED_LEGACY_SEQUENCE` | `HUB_RELEASE_FILE_CAPS` | Совместим с селектором |
|---|---|---|---|---|---|---|---|
| v125-r9, v126-r10 | 75 | — | — | — | — | — | НЕТ |
| v201-r3 … v202-r10 | 81 | — | — | — | да | — | НЕТ |
| v202-r11, v202-r12, main | 122 | да | да | да | да | да | ДА |

> `probe` и `release_download_source` впервые появились в **v202-r11**.
> VPS, чей верификатор последний раз устанавливался при v202-r10 или раньше,
> несовместим с селектором, который ставит `migrate` из v202-r12.

## 4. Файл-эталон `vps/hub_release.py.r7-selector-ref`

Файл `vps/hub_release.py.r7-selector-ref` (untracked) является байтовой копией
текущего `vps/hub_release.py` поколения 3 (после нормализации переводов строк
содержимое идентично). Текущий `vps/hub_release.py` также идентичен файлу из
тегов `v202-r11` и `v202-r12` (проверено через `git show`). То есть эталон
селектора = поколение 3 = то, что уже опубликовано в r11/r12.

## 5. Какие файлы можно безопасно обновлять при `migrate` (модель доверия)

Модель доверия: Ed25519-корень доверия — это **только**
`/opt/owrt-remote/update-public-key.pem` (публичный ключ). Верификатор
`hub_release.py` — исполняемый код проверки, а **не** корень доверия: его
замена не меняет, каким подписям доверяет система (пока ключ тот же).

| Файл | Обновлять при `migrate`? | Почему |
|---|---|---|
| `hub_release.py` (верификатор) | **ДА** (если несовместим — обязательно; иначе можно оставить) | Код проверки; корень доверия — ключ, а не верификатор. Замена безопасна при условии синтаксической проверки (`py_compile`) и, желательно, контрольной проверки живого манифеста. |
| `update-public-key.pem` (ключ Ed25519) | **НЕТ** без необходимости | Это корень доверия Ed25519. Менять только если отсутствует или повреждён (текущий `migrate` так и делает: ставит только при `! -s`). |
| `hub_selector.py`, `hub-selector-widget.js`, `hub-selector-widget.css`, `owrt-remote-selector.service`, `enable-https.sh` | **ДА** | Bootstrap-файлы селектора, не входят в подписанный комплект релиза. |
| Файлы подписанного релиза (`owrt-remote-hub.py`, `mobile_api.py`, `log-maintenance.py`, `router-models.json`, `hub_import.py`, `hub_fleet_*.py`) | **НЕТ** (не трогать) | Заменяются только через подписанное обновление; `migrate` их не должен касаться. |

Важно: `hub_release.py` **не входит** в подписанный манифест
(`HUB_RELEASE_FILE_CAPS` не содержит его имени), поэтому панельное
самообновление его никогда не меняет — на «старых» VPS он остаётся поколения 1
или 2 и обновляется только установщиком (`install` — всегда перезаписывает;
`migrate` — сейчас только при отсутствии файла).

## 6. Рекомендуемый критерий совместимости

Для фикса в `do_migrate` (работа Агента 2) предлагается следующий критерий.

Существующий `/opt/owrt-remote/hub_release.py` считается **совместимым**, если
при импорте (как это делает `hub_selector.py:206-213`) у модуля есть **все**
перечисленные атрибуты и они вызываемы:

1. `callable(getattr(module, 'probe', None))`
2. `callable(getattr(module, 'release_download_source', None))`
3. `callable(getattr(module, 'download', None))`
4. `callable(getattr(module, 'verify', None))`
5. `callable(getattr(module, 'verify_files', None))`

Минимальная детекция для конкретной ошибки `probe`:
`probe` и `release_download_source` — именно их нет в поколениях 1–2.

Порядок действий при несовместимости (рекомендация, не реализация):

1. Создать резервную копию текущего `hub_release.py` (например,
   `/opt/owrt-remote/hub_release.py.bak-<timestamp>` или каталог резерва селектора).
2. Скачать эталон поколения 3 (`vps/hub_release.py` из main) во временный файл.
3. Проверить `python3 -m py_compile` временного файла.
4. Атомарно заменить рабочий файл (запись во временный файл + `mv`/`install`).
5. Не трогать `update-public-key.pem`, если он уже есть и непустой.
6. Перезапустить `owrt-remote-selector`, проверить `/health` и список релизов.
7. При ошибке — восстановить из резервной копии, вернуть сервис и nginx.

Критерий должен допускать повторный запуск (идемпотентность): после успешной
замены повторный `migrate` видит совместимый верификатор и ничего не делает.

## 7. Примечания и ограничения

- Код в рамках этой задачи не менялся; изменён только добавлением этого
  отчёта `R13-COMPAT-ANALYSIS.md`.
- Сравнение проводилось по рабочим файлам и по всем релизным тегам через
  `git show`; содержимое проверялось на атрибуты `probe`,
  `release_download_source`, `RELEASE_DOWNLOAD_BASE`, `RETIRED_LEGACY_SEQUENCE`,
  `HUB_RELEASE_FILE_CAPS` и по числу строк.
- `vps/install-vps.sh` передаёт аргумент `migrate` в `vps/install.sh` без
  изменения (проверка аргументов: `install-vps.sh:24,38,47,51`); фикс
  реализуется в `vps/install.sh`, а не в обёртке.
- Строки кода могут сместиться после будущих правок; ссылки даны на текущий
  `main` (HEAD `94226b7`, он же тег `v202-r12`).
