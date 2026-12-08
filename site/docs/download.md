---
title: Скачать
description: Готовые пакеты OWRT Hub для OpenWrt (IPK 23.05/24.10, APK 25.12) и Android-приложение — прямые ссылки на GitHub Releases.
---

# Скачать

Готовые пакеты публикуются в GitHub Releases репозитория `kzolotarev95/luci-app-owrt-remote`. Ниже — точные имена файлов актуального релиза **v202** и прямые ссылки. Предыдущий подписанный релиз — **v130-r2** (для отката или исторической справки).

## Важно: не перепутайте «APK»

Расширение `.apk` встречается у двух **разных** файлов:

| Файл | Что это | Куда ставится |
| --- | --- | --- |
| `luci-app-owrt-remote_202-r1_openwrt-25.12_noarch.apk` | пакет **роутера** для OpenWrt 25.12 | на роутер, менеджером пакетов `apk` |
| `OWRT-Hub-Android-0.3.17-v202.apk` | **приложение для телефона** (Android 8.0+) | на Android-смартфон |

## Пакеты для роутера OpenWrt

OpenWrt 23.05 и 24.10 используют пакеты **IPK** (менеджер `opkg`), OpenWrt 25.12 — пакет **APK** (менеджер `apk`).

### Релиз v202 (актуальный)

| OpenWrt | Формат | Файл |
| --- | --- | --- |
| 23.05 | IPK | [`luci-app-owrt-remote_202-r1_openwrt-23.05_all.ipk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v202/luci-app-owrt-remote_202-r1_openwrt-23.05_all.ipk) |
| 24.10 | IPK | [`luci-app-owrt-remote_202-r1_openwrt-24.10_all.ipk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v202/luci-app-owrt-remote_202-r1_openwrt-24.10_all.ipk) |
| 25.12 | APK | [`luci-app-owrt-remote_202-r1_openwrt-25.12_noarch.apk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v202/luci-app-owrt-remote_202-r1_openwrt-25.12_noarch.apk) |

!!! note "Проще — через установщик"
    Ручная загрузка пакетов обычно не нужна: установщик агента ставит всё сам. Пакеты нужны, если вы собираете образ или ставите вручную:

    ```sh
    # Среда: роутер OpenWrt 23.05/24.10 (opkg)
    opkg install /tmp/luci-app-owrt-remote_202-r1_openwrt-23.05_all.ipk
    ```

    ```sh
    # Среда: роутер OpenWrt 25.12 (apk)
    apk add /tmp/luci-app-owrt-remote_202-r1_openwrt-25.12_noarch.apk
    ```

    **Ожидаемый результат:** пакет установлен; затем настройте устройство из карточки Hub.

### Релиз v130-r2 (предыдущий подписанный)

| OpenWrt | Формат | Файл |
| --- | --- | --- |
| 23.05 | IPK | [`luci-app-owrt-remote_130-r2_openwrt-23.05_all.ipk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v130-r2/luci-app-owrt-remote_130-r2_openwrt-23.05_all.ipk) |
| 24.10 | IPK | [`luci-app-owrt-remote_130-r2_openwrt-24.10_all.ipk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v130-r2/luci-app-owrt-remote_130-r2_openwrt-24.10_all.ipk) |
| 25.12 | APK | [`luci-app-owrt-remote_130-r2_openwrt-25.12_noarch.apk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v130-r2/luci-app-owrt-remote_130-r2_openwrt-25.12_noarch.apk) |

## Android-приложение (телефон)

Приложение OWRT Hub для **Android 8.0+** — отдельный APK, ставится на смартфон (не на роутер).

### Релиз v202 — приложение 0.3.17

[`OWRT-Hub-Android-0.3.17-v202.apk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v202/OWRT-Hub-Android-0.3.17-v202.apk)

SHA-256: `1b09b97da64b712d4077d79b12b3b5bdc83a43c869e99efcbc085a8b557f7315`

### Релиз v130-r2 — приложение 0.3.15

[`OWRT-Hub-Android-0.3.15-v126.apk`](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v130-r2/OWRT-Hub-Android-0.3.15-v126.apk)

SHA-256: `ac14c5619580347ac252874ea02b668362d821c5ee70caf0c9362ef8380f9dd0`

## Контрольные суммы

В каждом релизе публикуется файл `SHA256SUMS` с суммами всех артефактов. Сверяйте сумму скачанного файла:

```sh
# Среда: ПК (PowerShell — Get-FileHash, либо shell — sha256sum)
sha256sum <скачанный-файл>
```

**Ожидаемый результат:** сумма совпадает с `SHA256SUMS` из того же релиза (или со значением выше для Android-APK).

## Ссылки на релизы

- [Релиз v202](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/tag/v202)
- [Релиз v130-r2](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/tag/v130-r2)
- [Все релизы](https://github.com/kzolotarev95/luci-app-owrt-remote/releases)
