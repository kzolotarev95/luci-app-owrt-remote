---
title: Режимы и два домена
description: Четыре режима открытия панели OWRT Hub (managed / sni-mux / external / none), порты и настройка двух доменов для Reality.
---

# Режимы и два домена

Hub умеет открывать панель четырьмя способами. Режим выбирается в мастере установки (переменная `OWRT_REMOTE_TLS_MODE`). На этой странице разобраны все четыре режима, а для `sni-mux` — отдельно настройка двух доменов, DNS, HTTPS и проверка редиректа каждого имени на свой HTTPS.

## Сводка режимов

| Режим | Панель | Транспорт роутеров | Когда выбирать |
| --- | --- | --- | --- |
| `managed` | HTTPS на этом VPS (nginx) | TLS на отдельном порту `8445` | Первая установка, один домен/IP |
| `sni-mux` | HTTPS на этом VPS, общий порт `443` | Reality, тот же `443` | Нужны два домена, маскировка трафика |
| `external` | Ваш reverse-proxy (Caddy / NPM / Traefik) | TLS на отдельном порту `8447` | HTTPS уже обслуживает ваш прокси |
| `none` | HTTP (без TLS) | TLS на `8445` | Локальная проверка панели |

Внутри Hub всегда слушает на `127.0.0.1:8088`; наружу его отдаёт nginx (режимы `managed`/`sni-mux`) или ваш прокси (режим `external`). В режиме `none` панель слушает на `0.0.0.0`, чтобы её можно было открыть по HTTP напрямую.

## `managed` — HTTPS на этом VPS

Самый простой вариант для первой установки. nginx терминирует HTTPS на `443`, выдаёт сертификат Let's Encrypt и проксирует запросы в Hub.

```text
Internet -> 443/nginx -> Hub (127.0.0.1:8088)
Роутеры  -> 8445/Xray  -> обратный туннель к Hub
```

Порты по умолчанию:

```text
80/tcp   — HTTP-панель и проверка Let's Encrypt (HTTP-01)
443/tcp  — HTTPS-панель через nginx
8088/tcp — прямой HTTP-порт Hub (можно закрыть в firewall после настройки)
8445/tcp — Xray / reverse endpoint (роутеры подключаются сюда)
```

Адрес панели — домен (A-запись на IP VPS) или публичный IP VPS.

## `sni-mux` — HTTPS и Reality на одном порту 443

Самый «закрытый» режим: панель и роутеры делят **один** публичный TCP `443`, а трафик роутеров прячется под Reality-камуфляж. Для него нужны **два разных домена**:

```text
домен панели      hub.example.net    -> панель (TLS, nginx -> 127.0.0.1:8444)
домен камуфляжа   status.example.net -> Reality (nginx stream -> 127.0.0.1:8443)
```

Оба домена должны иметь A-запись на один и тот же IP VPS. Снаружи `status.example.net` выглядит как обычный сайт (камуфляжная страница), а панель открывается только по `hub.example.net`.

Порты и слушатели по умолчанию:

```text
80/tcp        — выдача сертификатов (ACME HTTP-01) и HTTP-редирект
443/tcp       — SNI-mux: hub.example.net -> 8444, status.example.net -> 8443
8444/tcp      — TLS панели (loopback, за nginx)
8443/tcp      — Reality-слушатель Xray (loopback, за nginx stream)
9443/tcp      — камуфляжная страница (loopback, Reality-таргет)
8088/tcp      — Hub внутри
```

Reality-ключи (`x25519`) и `shortId` мастер генерирует автоматически при установке; публичная часть уходит в профили роутеров.

### DNS и порты для `sni-mux`

```sh
dig +short hub.example.net A
dig +short status.example.net A
```

**Среда выполнения:** ПК (управляющая машина).
**Ожидаемый результат:** обе команды возвращают один и тот же IP VPS.

```sh
ss -lntp | grep -E ':(80|443)\b'
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:** порты `80` и `443` слушаются (nginx/stream).

### Настройка HTTPS с двумя доменами

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh" -o enable-https.sh
EMAIL=you@example.net sh enable-https.sh hub.example.net status.example.net
```

**Среда выполнения:** VPS, root (замените `you@example.net` на свой e-mail для Let's Encrypt).
**Ожидаемый результат:** ставятся сертификаты для обоих доменов, генерируются HTTP-редирект на `:80` для каждого имени и SNI-mux на `:443`, разворачивается камуфляжная страница.

### Проверка редиректа каждого имени на свой HTTPS

```sh
nginx -t

# HTTP каждого имени уводит на свой HTTPS
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://hub.example.net/
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://status.example.net/

# Панель по SNI hub.example.net
curl -s -o /dev/null -w '%{http_code}\n' --resolve hub.example.net:443:127.0.0.1 https://hub.example.net/health
curl -s -o /dev/null -w '%{http_code}\n' --resolve hub.example.net:443:127.0.0.1 https://hub.example.net/

# Камуфляж по SNI status.example.net
curl -s -o /dev/null -w '%{http_code}\n' --resolve status.example.net:9443:127.0.0.1 https://status.example.net/
```

**Среда выполнения:** VPS, root.
**Ожидаемый результат:**

```text
nginx -t          -> syntax is ok / test is successful
http://hub.example.net/    -> 301 https://hub.example.net/
http://status.example.net/ -> 301 https://status.example.net/
https://hub.example.net/health -> 200
https://hub.example.net/        -> 401 (экран входа без сессии)
https://status.example.net/     -> 200 (камуфляжная страница)
```

!!! warning "Важный нюанс"
    HTTP-редирект **второго** домена на его собственный HTTPS (`status.example.net` → `https://status.example.net/`) исправлен в `enable-https.sh` начиная с ревизии, содержащей PR #60. Если на `:80` второй домен не уводит на свой HTTPS — обновите `enable-https.sh` до актуальной ветки `main` и перезапустите настройку.

## `external` — ваш внешний reverse-proxy

Выберите этот режим, если HTTPS уже обслуживает ваш Nginx Proxy Manager, Caddy или Traefik. Панель открывается через ваш прокси, а сертификат для **прямого** подключения роутеров к Xray задаётся отдельно переменными окружения установщика:

```text
OWRT_REMOTE_REVERSE_TLS_CERT        — сертификат reverse-туннеля
OWRT_REMOTE_REVERSE_TLS_KEY         — ключ reverse-туннеля
```

Роутеры подключаются к Xray на отдельном порту `8447` (по умолчанию). Веб-порты задаёт ваш внешний прокси.

## `none` — HTTP для локальной проверки

Режим без TLS: панель слушает на `0.0.0.0` и открывается по HTTP напрямую. Подходит только для локальной проверки установки — в публичной эксплуатации используйте один из режимов с HTTPS.

## Переключение режима

Режим хранится в едином конфиге `/etc/owrt-remote/hub.env` (`OWRT_REMOTE_TLS_MODE`). Перезаписать его можно мастером:

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install.sh?v=$(date +%s)" | sudo sh -s -- configure
```

**Среда выполнения:** VPS, обычный пользователь с `sudo`.
**Ожидаемый результат:** мастер заново спросит режим, адрес панели (и домен камуфляжа для `sni-mux`) и перезапишет `hub.env`; после этого перезапустите службы.
