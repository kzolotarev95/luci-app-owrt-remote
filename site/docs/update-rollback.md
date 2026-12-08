---
title: Обновление и откат
description: Обновление действующего Hub и роутеров OpenWrt (проверенный путь v130-r2 → v202-r1), бэкап, резервный доступ и откат.
---

# Обновление и откат

На этой странице — как обновить **уже работающий** OWRT Hub (VPS-панель) и агенты на роутерах, сделать бэкап и откатиться при сбое. В качестве проверенного примера описан переход **v130-r2 → v202-r1** (обновлены 10 роутеров и сам Hub, потерь доступа не было).

## Как устроено обновление

Обе части обновляются **подписанными** комплектами из GitHub, с проверкой подписи и контрольных сумм:

| Компонент | Канал обновления | Как запускается |
| --- | --- | --- |
| Hub (VPS-панель) | GitHub Releases `latest` (`hub-release.json` + `hub-release.sig`) | кнопка **«Обновление панели»** (самообновление) |
| Роутер (агент) | ветка `main` (`router-update.manifest` + `router-update.manifest.sig`) | штатный апдейтер `/usr/lib/owrt-remote/upgrade.sh` |

Ключевые значения проверенного релиза **v202**:

```text
Тег релиза v202     sequence 2020001, source_revision c2c3145aff15e8cb45e15be10c7b1def5f0bb89f
Пакеты роутера      202-r1 (ревизия манифеста 013a0a94af6999382ab691cd44e6488238a9b698)
```

!!! tip "Порядок проверенного пути"
    Сначала обновляются **роутеры** (по одному), затем **Hub**. Агент `202-r1` совместим с Hub `v130-r2`; обратный порядок тоже поддерживается, но проверен именно «роутеры → Hub».

## 1. Определите текущую версию и транспорт

На VPS посмотрите базу Hub (SQLite):

```sh
sqlite3 /var/lib/owrt-remote/hub.db \
  "select id, name, transport_security, vless_port, entry_port, ssh_entry_port,
          deleted_at, datetime(last_seen,'unixepoch') from routers order by id;"
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** строки устройств. `transport_security = tls` и `vless_port = 8445` — признак старого TLS-транспорта (как в проверенном пути v130-r2). Строки с `deleted_at != 0` — удалённые карточки, их не обновляют.

На роутере:

```sh
cat /usr/share/owrt-remote/panel-version
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** две цифры — версия и ревизия (например `130 2` до обновления, `202 1` после).

## 2. Сделайте бэкап и резервный доступ (до любых изменений)

### Бэкап VPS (Hub)

Создайте консистентную копию базы и архивы критичных каталогов:

```sh
STAMP=$(date +%Y%m%d-%H%M%S)
mkdir -p /root/owrt-prebackup-$STAMP && cd /root/owrt-prebackup-$STAMP

# консистентная копия SQLite + проверка целостности
sqlite3 /var/lib/owrt-remote/hub.db "PRAGMA integrity_check;"
sqlite3 /var/lib/owrt-remote/hub.db ".backup hub.db"
sqlite3 hub.db "PRAGMA integrity_check;"

# данные и код Hub (без hub.db, чтобы не ловить «file changed as we read it»)
tar -C /var/lib/owrt-remote -czf hub-data.tgz --exclude=hub.db .
tar -C /opt/owrt-remote -czf hub-code.tgz .

# конфигурация и окружение
tar -C /etc -czf etc-owrt.tgz owrt-remote
tar -C /etc -czf nginx.tgz nginx
tar -C /etc -czf systemd.tgz systemd/system/owrt-remote*.service
tar -C /etc -czf xray-etc.tgz xray
tar -C /usr/local/etc -czf xray-usrlocal.tgz xray 2>/dev/null || true
tar -C /etc -czf letsencrypt.tgz letsencrypt
tar -C /etc -czf ssl.tgz ssl 2>/dev/null || true
tar -C /etc -czf ufw.tgz ufw 2>/dev/null || true

# контрольные суммы
sha256sum *.tgz hub.db > SHA256SUMS
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** `integrity_check = ok` (оба раза), все архивы читаются (`gzip -t *.tgz` без ошибок).

Затем выгрузите архив **вне** обновляемого устройства и сверьте сумму:

```sh
tar -czf /root/owrt-prebackup-$STAMP.tgz /root/owrt-prebackup-$STAMP
```

**Среда выполнения:** VPS, root, затем ПК.

```sh
scp <alias-vps>:/root/owrt-prebackup-$STAMP.tgz .
sha256sum owrt-prebackup-$STAMP.tgz
```

**Среда выполнения:** ПК.
**Ожидаемый результат:** контрольная сумма совпадает с суммой на VPS. Основная база — `/var/lib/owrt-remote/hub.db` (файл `data.db` нулевого размера, если лежит рядом, — устаревший, не используйте его).

### Резервный SSH, независимый от Xray

Резервный вход нужен, потому что при перезапуске Xray (а это происходит при обновлении и переходе на Reality) штатный обратный SSH из карточки может оборваться. Правильный резерв держится на **обычном `sshd` VPS**, а не на Xray-канале:

- на роутере — ключ dropbear и постоянный туннель `dbclient -R <порт>:127.0.0.1:22` к VPS через `sshd/22`;
- на VPS — публичная часть ключа в `authorized_keys` с ограничением `permitlisten="127.0.0.1:<порт>"` (уникальный порт на каждый роутер).

Проверка независимости:

```sh
ss -lntp | grep 127.0.0.1:<backup_port>
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** порт слушает `sshd` (владелец — `sshd`, не Xray).

Проверьте вход отдельным подключением и запомните хост-ключ:

```sh
ssh-keyscan -p <backup_port> 127.0.0.1
ssh -p <backup_port> root@127.0.0.1 'hostname; cat /etc/openwrt_release | head -1'
```

**Среда выполнения:** VPS, root (отдельная сессия).
**Ожидаемый результат:** по резервному порту приходит **правильный** роутер — имя хоста и отпечаток ключа совпадают с ожидаемым. Если hostname/ключ не совпадают — туннель ведёт на чужое/старое устройство, не используйте его.

## 3. Обновите роутеры (по одному)

Источник — подписанный манифест на ветке `main`. Проверка кандидата (управляющая машина):

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/013a0a94af6999382ab691cd44e6488238a9b698/router-update.manifest" -o manifest
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/013a0a94af6999382ab691cd44e6488238a9b698/router-update.manifest.sig" -o manifest.sig
head -3 manifest
openssl pkeyutl -verify -pubin -inkey <panel-update-public-key.pem> -rawin -in manifest -sigfile manifest.sig
```

**Среда выполнения:** ПК / VPS с ключом подписи канала.
**Ожидаемый результат:** `head -3` показывает `OWRT_ROUTER_UPDATE 1 / version 202 / release 1`, а проверка подписи — `Signature Verified Successfully`.

Установка на **одном** роутере (через резервный SSH):

```sh
sh /usr/lib/owrt-remote/upgrade.sh
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** внутри — `check → install <revision> → verify`. Механизм заменяет только файлы из манифеста и **не трогает** `/etc/config`.

Проверьте каждый пункт после установки:

```sh
cat /usr/share/owrt-remote/panel-version
/usr/sbin/owrt-remote status
uci show owrtremote.main | grep -E 'router_id|hub_url|vps_host|transport_security'
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** `panel-version = 202 1`, агент работает (`xray_state: running`), профиль (router_id, hub_url, vps_host, transport_security) сохранён.

На VPS проверьте свежий heartbeat и туннель:

```sh
sqlite3 /var/lib/owrt-remote/hub.db "select id, datetime(last_seen,'unixepoch') from routers where id='<router>';"
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<entry_port>/
ssh -p <ssh_entry_port> root@127.0.0.1 'cat /usr/share/owrt-remote/panel-version'
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** свежий `last_seen`, LuCI через Hub отвечает `200`, обратный SSH показывает `202 1`.

!!! warning "Останавливайтесь перед следующим роутером"
    Если после установки heartbeat не возобновился или LuCI/SSH не отвечают — верните прежнюю сборку (раздел 5) через резервный SSH и **не переходите** к следующему роутеру.

Повторите шаг для остальных роутеров **по одному**, с теми же проверками.

## 4. Обновите Hub (VPS)

Штатный путь — подписанное **самообновление** панели по каналу `releases/latest` (тот же код, что кнопка «Обновление панели»). Оно сохраняет базу, карточки, настройки и подключения — чистая переустановка не выполняется.

Канал и проверка источника:

```text
https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download/hub-release.json
https://github.com/kzolotarev95/luci-app-owrt-remote/releases/latest/download/hub-release.sig
```

Верификатор `vps/hub_release.py` проверяет подпись (`openssl pkeyutl`) против установленного ключа, анти-откат по `sequence` и sha256 каждого файла. Релизы `v125-r9` и старше сняты с канала.

Запуск обновления — **кнопка «Обновление панели»** в Hub (рекомендуемый путь). Проверка после обновления:

```sh
grep -E 'appBannerVersion|HUB_PACKAGE_RELEASE|HUB_SECURITY_REVISION' /opt/owrt-remote/owrt-remote-hub.py
curl -s http://127.0.0.1:8088/health
curl -s -o /dev/null -w '%{http_code}\n' https://127.0.0.1/health
curl -s -o /dev/null -w '%{http_code}\n' https://127.0.0.1/
sqlite3 /var/lib/owrt-remote/hub.db "PRAGMA integrity_check;"
sqlite3 /var/lib/owrt-remote/hub.db "select count(*) from routers where coalesce(deleted_at,0)=0;"
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** баннер `v202`; `/health` = `{"ok":true}`; вход владельца сохранён (файл `hub-auth.json` не изменился); `integrity_check = ok`; все активные устройства с свежим heartbeat.

## 5. Откат

### Откат одного роутера

Роутер обновлялся подписанным апдейтером, который хранит полный снимок предыдущей сборки:

```sh
sh /usr/lib/owrt-remote/panel-update.sh rollback
```

**Среда выполнения:** роутер OpenWrt, root (через резервный SSH).
**Ожидаемый результат:** восстанавливается прежняя сборка; проверьте `panel-version`, `owrt-remote status` и heartbeat.

Для ручного возврата транспорта (если меняли транспорт, например на Reality):

```sh
uci set owrtremote.main.transport_security='tls'
uci set owrtremote.main.vps_port='8445'
uci set owrtremote.main.tls_server_name='hub.example.net'
uci commit owrtremote && owrt-remote render-client && /etc/init.d/owrt-remote restart
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** карточка в Hub снова показывает прежний транспорт, свежий `last_seen`, LuCI/обратный SSH отвечают.

### Откат Hub / nginx / Xray

`enable-https.sh` сам снимает снапшот nginx и при неудаче откатывает его (каталог `/var/lib/owrt-remote/nginx-rollback-*`). Для ручного отката верните конфиги из бэкапа (раздел 2):

```sh
tar -C /etc/nginx -xf <backup>/nginx.tgz
cp <backup>/hub.db /var/lib/owrt-remote/hub.db
systemctl daemon-reload
systemctl restart owrt-remote owrt-remote-xray nginx
nginx -t
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** `nginx -t` зелёный; `https://hub.example.net/health` = 200, `/` = 401; карточки снова с прежним транспортом и свежим heartbeat.

## Локальный хук `xray-router-port-policy.py` и применимость шагов

При переходе на Reality (раздел про `sni-mux` на странице [Режимы и два домена](modes.md)) есть одна точка остановки, связанная с **локальным** хуком.

**Статус в репозитории.** Файл `scripts/xray-router-port-policy.py` присутствует в репозитории и на ветке `main` GitHub, **но** он не входит ни в подписанный комплект роутеров (`router-update.manifest`), ни в подписанный комплект Hub (`hub_release.py` → список `FILES`), ни в штатный установщик. Это наследие более ранних работ: на VPS он мог быть установлен вручную как `ExecStartPre` службы `owrt-remote-xray` (путь `/opt/owrt-remote/xray-router-port-policy.py`).

**Как понять, что хук установлен у вас:**

```sh
systemctl cat owrt-remote-xray | grep ExecStartPre
ls -l /opt/owrt-remote/xray-router-port-policy.py
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** если `ExecStartPre` ссылается на `xray-router-port-policy.py` (или файл существует) — хук установлен; если ничего нет — хук отсутствует.

**Применимость шагов:**

- Хук **отсутствует** (чистая установка из GitHub `main`) — пропустите правку: переход на Reality пойдёт без неё.
- Хук **присутствует** — до перехода на Reality его нужно исправить или удалить. Его функция `plan()` падает с `This recovery policy requires completed TLS migration` (ждёт инбаунд с `security == 'tls'`, а Reality имеет `security == 'reality'`) либо группирует клиентов по `vless_port` 8445 и откатывает Reality-слушатель 8443 обратно в TLS-слушатели. Перед первым рестартом `owrt-remote-xray` с Reality-конфигом это вызовет падение службы или «исчезновение» Reality-слушателя.

Минимальная правка (с бэкапом `cp xray-router-port-policy.py xray-router-port-policy.py.bak`): в начало `plan()` добавить короткое замыкание — при наличии любого инбаунда с `streamSettings.security == 'reality'` вернуть конфиг без изменений (no-op). Точную форму правки сверяйте с репозиторием/текущим файлом на VPS.

> Публикация фикса `xray-router-port-policy.py` в подписанный комплект — отдельное решение владельца; в штатной установке этого хука нет.
