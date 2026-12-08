---
title: FAQ и диагностика
description: Частые вопросы и диагностика OWRT Hub: панель не открывается, proxy error, SSH-терминал, мобильный интернет, команды диагностики.
---

# FAQ и диагностика

Частые проблемы при установке и эксплуатации OWRT Hub, а также команды диагностики на VPS и роутере.

## Базовые команды диагностики

На роутере:

```sh
owrt-remote doctor
owrt-remote status
owrt-remote heartbeat
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** `doctor` не находит критичных проблем, `status` показывает работающий сервис и Xray, `heartbeat` обновляет время последней связи в Hub.

На VPS:

```sh
sudo systemctl status owrt-remote --no-pager -l
sudo systemctl status owrt-remote-xray --no-pager -l
sudo journalctl -u owrt-remote -n 100 --no-pager
sudo ss -lntp | grep -E ':(80|443|8088|8445)\b'
curl -sS http://127.0.0.1:8088/health
curl -k https://127.0.0.1/health
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** сервисы `active (running)`, нужные порты слушаются, `/health` возвращает `{"ok":true}`.

## Панель VPS не открывается

Если на VPS `curl http://127.0.0.1:8088/health` отвечает `{"ok":true}`, но снаружи сайт не открывается — проблема почти всегда в firewall VPS-провайдера.

**Что сделать:** откройте в личном кабинете VPS порты:

```text
80/tcp
443/tcp
8088/tcp
8445/tcp
```

Затем проверьте сервисы и порты командами из раздела выше.

## Админка пишет `proxy error: [Errno 111] Connection refused`

Пересоберите Xray-конфиг и перезапустите службу:

```sh
sudo /opt/owrt-remote/owrt-remote-hub.py render-xray --out /etc/xray/owrt-remote.json
sudo systemctl restart owrt-remote-xray
sudo ss -lntp | grep -E ':(18080|18090|19080|19090)\b'
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** Xray перегенерирует конфиг, служба перезапускается, появляются слушатели для LuCI/SSH роутеров.

## SSH-терминал просит пароль и молчит

Проверьте Dropbear на роутере:

```sh
/etc/init.d/dropbear status
owrt-remote heartbeat
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** Dropbear работает, heartbeat свежий.

В веб-терминале (особенно с телефона) используйте нижние кнопки: **Вставить** — вставить текст, **Enter** — отправить Enter, **Отправить** — отправить команду или пароль.

## С мобильного интернета не открывается

Проверьте все варианты адреса:

```text
https://YOUR_VPS_IP/
http://YOUR_VPS_IP/
http://YOUR_VPS_IP:8088/
```

Если по Wi-Fi работает, а через мобильный интернет нет — откройте порты в firewall VPS-провайдера и проверьте:

```sh
sudo ss -lntp | grep -E ':(80|443|8088)'
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** порты `80`, `443`, `8088` слушаются.

## Чем отличаются IPK, APK роутера и Android APK?

- **IPK** — пакет роутера для OpenWrt 23.05/24.10 (менеджер `opkg`).
- **APK роутера** (`luci-app-owrt-remote_*_openwrt-25.12_noarch.apk`) — пакет роутера для OpenWrt 25.12 (менеджер `apk`).
- **Android APK** (`OWRT-Hub-Android-*.apk`) — приложение для телефона Android 8.0+.

Подробнее и точные имена файлов — на странице [Скачать](download.md).

## Как переключить язык документации (RU/EN)?

Сайт собран с `language: ru` — интерфейс и контент на русском. Переключатель RU/EN предусмотрен как механизм темы Material (i18n-плагин для мультиязычных сайтов), но **английские страницы создаются только при наличии готового перевода**. Сейчас перевода нет, поэтому документация только на русском; при появлении перевода EN-страницы будут добавлены без изменения русских слагов.

## Как удалить Hub или агент?

Удалить Hub с VPS полностью:

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo sh
```

**Среда выполнения:** VPS, обычный пользователь с `sudo`.
**Ожидаемый результат:** удаляются сервисы `owrt-remote` и `owrt-remote-xray`, каталоги `/opt/owrt-remote` и `/var/lib/owrt-remote`, nginx-конфиг HTTPS и правила `ufw`. Чтобы оставить базу роутеров, добавьте `sudo env PURGE=0 sh`.

Удалить агент с OpenWrt полностью:

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/uninstall.sh?v=$(date +%s)" | PURGE=1 sh
```

**Среда выполнения:** роутер OpenWrt, root.
**Ожидаемый результат:** удаляются CLI-агент, служба, веб-панель, пункт меню LuCI, rpcd ACL и конфиг.

## Где искать сообщество и помощь

Чат пользователей OWRT Hub: [Telegram-сообщество](https://t.me/+LZDsQJhUfcNhYWEy). В поддержку передавайте модель роутера, версию OpenWrt, ревизию панели (`cat /usr/share/owrt-remote/panel-version`) и текст ошибки. Пароли, токены, приватные ключи и полные экспорты карточек не публикуйте.
