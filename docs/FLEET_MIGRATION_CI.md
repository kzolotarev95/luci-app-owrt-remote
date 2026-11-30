# Сквозная проверка перехода перед выпуском

`fleet-migration-check.yml` — повторно используемый workflow с пятью независимыми
сценариями `complete`, `rollback`, `selection`, `recovery`, `rearm-lock`.
Подписанный Hub и публикация IPK/APK зависят
от успешного завершения этого workflow. Ошибка хотя бы одного сценария запрещает
публикацию соответствующего результата; реальные GitHub Actions ещё не запускались,
поскольку изменения остаются локальными.

`scripts/run-fleet-ci.py` создаёт отдельную временную копию исходников и новый
одноразовый Ed25519-ключ. В копии пересчитываются trust pins и подписанный router
inventory; оригинальные исходники и публичный ключ проекта не меняются. Входных
параметров для настоящего ключа проекта/SSH к рабочему VPS у runner нет.
Приватный тестовый ключ остаётся на управляющей машине и удаляется с копией;
VM получают только публичный ключ и подписи. GitHub signing secrets не передаются
в этот job. Для Linux используются настоящие процессы Hub и Xray; вызовы systemd
этого набора адаптированы, реальные systemd проверяются отдельным Ubuntu-набором.

Образы OpenWrt 25.12.6 и Xray 26.10.21 закреплены URL и SHA256. При восстановлении
кэша хеш проверяется заново. Повреждённый архив или redirect на HTTP отвергается.
Артефакты содержат только JSON-результат, переходы этапов и подписанный тестовый
manifest. VM-диски, исходники временной копии, SSH-ключи, profile/vault и приватный
ключ подписи не загружаются в artifacts.

Сценарии выполняют настоящий старый updater v125 из закреплённого коммита,
первый подписанный bootstrap двух OpenWrt, отдельные ключи, сохранение старого
транспорта при выключенном узле и перезапуски Hub. В `complete` теряется ответ
COMMIT, выключается питание второго устройства, затем проверяются TLS, reverse
HTTP/SSH, retired и очистка временных данных. В `rollback` после TLS preflight
обрывается настоящий endpoint, COMMIT запрещён, ожидается восстановление старых
UUID/config и reverse HTTP/SSH обоих устройств.

`selection` оставляет в базе четыре пустые карточки и ждёт подтверждения только
двух выбранных установленных роутеров. `recovery` сначала воспроизводит неудачный
TLS-переход, проверяет возврат прежнего канала, ожидание занятого kernel lock,
повторную подготовку с теми же профилями и успешный переход. `rearm-lock` — узкий
тест одного настоящего OpenWrt: старый `flock -w` отклоняется BusyBox, переносимый
`flock -n` дожидается блокировки и сохраняет UCI. Xray этим узким тестом не
проверяется; runner требует для него отдельные признаки результата, а для
остальных четырёх сценариев — два устройства и настоящий Xray.

В workflow подписанного Hub дополнительно выполняется
`tests.test_legacy_panel_update_flow`: настоящие HTTP-запросы владельца к старой
v125, сессия, Origin/CSRF, выбор сборки и запуск неизменённого опубликованного
updater. Транспорт релиза, systemd-run и health в этом наборе заменены фикстурами;
подписи, SQLite и файлы настоящие. Linux-повтор запускается отдельным локальным
Ubuntu-стендом без замены kernel flock. `tests.test_hub_update` проверяет также
следующую подписанную версию после завершённого перехода: TLS-конфиг, ключи,
данные роутеров и журнал миграции не меняются ни при успехе, ни при откате Hub.

Быстрая локальная проверка изоляции без VM и сети:

```powershell
python scripts/run-fleet-ci.py --scenario complete --prepare-only
python -m unittest tests.test_fleet_end_to_end tests.test_fleet_preflight tests.test_security_publication -v
```

Полный набор в Linux:

```sh
python scripts/run-fleet-ci.py --scenario complete --qemu /usr/bin/qemu-system-x86_64
python scripts/run-fleet-ci.py --scenario rollback --qemu /usr/bin/qemu-system-x86_64
python scripts/run-fleet-ci.py --scenario selection --qemu /usr/bin/qemu-system-x86_64
python scripts/run-fleet-ci.py --scenario recovery --qemu /usr/bin/qemu-system-x86_64
python scripts/run-fleet-ci.py --scenario rearm-lock --qemu /usr/bin/qemu-system-x86_64
```

Этот workflow не доказывает совместимость всех CPU/OpenWrt. Пользователь
подтвердил контрольный переход своего VPS. После заключительных локальных
проверок 30.11.2026 флаг готовности включён; GitHub Actions ещё не запускались,
публикация выполняется только по отдельной команде и после успешных checks.
