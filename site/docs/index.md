---
title: OWRT Hub
description: Удалённый доступ к OpenWrt (LuCI + SSH) через собственный VPS без открытых портов.
icon: material/home-outline
---

# OWRT Hub

**OWRT Hub** — это связка из VPS-панели и OpenWrt-агента, которая даёт удобный удалённый доступ к вашим роутерам **без проброса LuCI и SSH наружу**.

Роутер сам устанавливает исходящее соединение с вашим VPS, а вы заходите в Hub-панель по HTTPS и открываете нужный роутер, его LuCI или SSH-терминал прямо в браузере.

## Зачем это владельцу VPS + OpenWrt

- Открываете **LuCI** роутера удалённо, не публикуя его в интернете.
- Заходите в **SSH** через веб-терминал без отдельного клиента.
- Видите статус роутеров (online/offline) в одной панели.
- Весь трафик идёт по **HTTPS** через ваш собственный VPS.
- Домашняя сеть и порты роутера не светятся наружу.

## Из чего состоит

| Компонент | Что делает |
| --------- | ---------- |
| VPS Hub-панель | единая панель управления роутерами |
| OpenWrt-агент | устанавливается на роутер, держит исходящий туннель |
| Xray reverse-туннели | роутер сам подключается к VPS |
| nginx HTTPS-прокси | терминация TLS и раздача панели |
| Веб-терминал | SSH к роутеру прямо в браузере |

## Начать

[Установить](install.md){ .md-button .md-button--primary }
[Обновиться](update-rollback.md){ .md-button }
[Скачать](download.md){ .md-button }

## Схема работы

Роутер сам устанавливает исходящее соединение с VPS, поэтому порты LuCI и SSH не нужно открывать наружу.

<figure markdown>
  ![Схема работы OWRT Hub](assets/scheme.svg)
  <figcaption>Браузер → nginx на VPS → Hub-панель → OpenWrt роутер → LuCI / SSH</figcaption>
</figure>

## Панель

Скриншоты панели Hub (архивная версия **v125**).

<figure markdown>
  ![Дашборд Hub-панели](assets/v125-hub-dashboard.jpg)
  <figcaption>Дашборд Hub-панели — архив: v125</figcaption>
</figure>

<figure markdown>
  ![Панель роутера](assets/v125-router-panel.jpg)
  <figcaption>Панель роутера — архив: v125</figcaption>
</figure>

[Установить](install.md){ .md-button .md-button--primary }
[Скачать](download.md){ .md-button }
