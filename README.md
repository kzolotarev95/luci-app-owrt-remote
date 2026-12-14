<div align="center">

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:00A3E0,45:7C3AED,100:F97316&height=210&section=header&text=OWRT%20Hub&fontSize=42&fontColor=ffffff&animation=fadeIn&fontAlignY=36&desc=Remote%20LuCI%20%2B%20SSH%20access%20through%20your%20own%20VPS&descAlignY=58&descSize=16" alt="OWRT Hub" width="100%" />

<p>
  <a href="#-быстрый-старт"><img alt="Quick start" src="https://img.shields.io/badge/QUICK%20START-ONE%20COMMAND-22C55E?style=for-the-badge&labelColor=111827"></a>
  <a href="#-схема-работы"><img alt="Reverse access" src="https://img.shields.io/badge/REVERSE-ACCESS-7C3AED?style=for-the-badge&labelColor=111827"></a>
  <a href="#-подробная-установка"><img alt="HTTPS" src="https://img.shields.io/badge/HTTPS-NGINX-00A3E0?style=for-the-badge&labelColor=111827"></a>
  <a href="#-частые-проблемы"><img alt="Troubleshooting" src="https://img.shields.io/badge/TROUBLESHOOTING-READY-F97316?style=for-the-badge&labelColor=111827"></a>
</p>

<p>
  <img alt="OpenWrt" src="https://img.shields.io/badge/OpenWrt-24.10.x-00A3E0?style=flat-square&logo=openwrt&logoColor=white">
  <img alt="LuCI" src="https://img.shields.io/badge/LuCI-supported-44CC11?style=flat-square">
  <img alt="VPS" src="https://img.shields.io/badge/VPS-hub-7C3AED?style=flat-square">
  <img alt="Xray" src="https://img.shields.io/badge/Xray-reverse-F97316?style=flat-square">
  <img alt="Nginx" src="https://img.shields.io/badge/Nginx-HTTPS-22C55E?style=flat-square&logo=nginx&logoColor=white">
  <img alt="Build" src="https://img.shields.io/badge/Build-v202--r7-A855F7?style=flat-square">
  <img alt="License" src="https://img.shields.io/badge/License-MIT-22C55E?style=flat-square">
</p>

<h3>Удалённый доступ к OpenWrt через свой VPS</h3>

<p>Сказать спасибо ❤️ — <a href="https://donate.zks95.ugnss.ru">donate.zks95.ugnss.ru</a></p>

</div>

---

<div align="center">

## 🖥️ Что это такое

**OWRT Hub** - это связка из VPS-панели и OpenWrt-агента, которая даёт удобный удалённый доступ к роутерам без проброса LuCI и SSH наружу.
Роутер сам подключается к VPS изнутри сети, а ты заходишь в Hub-панель и открываешь нужный роутер, LuCI или SSH Web Terminal.

</div>

> [!NOTE]
> <div align="center">
>
> Наружу открыт только ваш VPS: LuCI и SSH роутера не публикуются в интернет. Роутер сам держит исходящее подключение к VPS, поэтому домашняя сеть не видна снаружи.
>
> </div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center">

<h3>Для чего</h3>

• удалённо открыть LuCI<br>
• зайти в SSH через браузер<br>
• видеть Online/Offline роутеров<br>
• держать всё за HTTPS<br>
• не светить домашнюю сеть наружу

</td>
<td width="50%" align="center">

<h3>Из чего состоит</h3>

• VPS Hub-панель<br>
• OpenWrt агент<br>
• Xray reverse-туннели<br>
• nginx HTTPS proxy<br>
• firewall automation<br>
• web terminal

</td>
</tr>
</table>

</div>

---

<div align="center">

## 🧰 Tech Stack

### Router / Network / OpenWrt

</div>

<p align="center">
  <img alt="OpenWrt" src="https://img.shields.io/badge/OpenWrt-00A3E0?style=for-the-badge&logo=openwrt&logoColor=white">
  <img alt="LuCI" src="https://img.shields.io/badge/LuCI-44CC11?style=for-the-badge&logo=lua&logoColor=white">
  <img alt="Dropbear" src="https://img.shields.io/badge/Dropbear-SSH-64748B?style=for-the-badge">
  <img alt="CGI" src="https://img.shields.io/badge/CGI-Web%20Panel-A855F7?style=for-the-badge">
</p>

<div align="center">

### VPS / Reverse / HTTPS

</div>

<p align="center">
  <img alt="Linux" src="https://img.shields.io/badge/Linux-VPS-FCC624?style=for-the-badge&logo=linux&logoColor=111111">
  <img alt="Python" src="https://img.shields.io/badge/Python-Hub-3776AB?style=for-the-badge&logo=python&logoColor=white">
  <img alt="Shell" src="https://img.shields.io/badge/Shell-Installer-4EAA25?style=for-the-badge&logo=gnu-bash&logoColor=white">
  <img alt="Xray" src="https://img.shields.io/badge/Xray-Reverse-F97316?style=for-the-badge">
  <img alt="nginx" src="https://img.shields.io/badge/nginx-HTTPS-009639?style=for-the-badge&logo=nginx&logoColor=white">
</p>

---

<div align="center">

## 🚀 Быстрый старт

После установки в конце появится вход:

</div>

```text
login:    admin
password: <случайный пароль из вывода установщика>
```

<div align="center">

Пароль создаётся автоматически и показывается в конце установки. По умолчанию
это 24 случайных символа.

</div>

> [!IMPORTANT]
> <div align="center">
>
> Сохраните выданный пароль для входа в Hub. Он показывается один раз - в конце установки.
>
> </div>

<div align="center">

### VPS: поставить Hub, Xray, firewall и HTTPS одной командой

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install-vps.sh?v=$(date +%s)" | sudo sh
```

> [!TIP]
> <div align="center">
>
> Для первой установки рекомендуем выбрать в мастере **2. HTTPS и Reality** (`sni-mux`). Подготовьте два домена, указывающих на ваш VPS: один открывает панель Hub, второй используется для Reality и сайта камуфляжа.
>
> </div>

> [!WARNING]
> <div align="center">
>
> Заранее откройте порты в firewall VPS-провайдера, иначе панель и сертификат не поднимутся: `80/tcp` — для выдачи сертификата Let's Encrypt, `443/tcp` — для панели и подключения роутеров, `8445/tcp` — для Xray/reverse endpoint в режиме `managed`.
>
> </div>

<div align="center">

**Домен или IP панели** — адрес, по которому вы открываете Hub в браузере.
Домен должен иметь **A-запись на IP этого VPS**. Можно вставить домен:

</div>

```text
hub.example.com
```

<div align="center">

Или нажать **Enter**, чтобы взять найденный IP сервера.

**Домен камуфляжа (маскировки)** — **второй** домен, под который прячется
Reality-трафик. Он должен **отличаться** от домена панели и тоже указывать
(A-запись) на этот же IP VPS. Снаружи именно он выглядит как обычный сайт, а
панель доступна только по домену панели.

Схема для `sni-mux`:

</div>

```text
домен панели      hub.example.com      -> панель (TLS)
домен маскировки  status.example.com   -> камуфляжный сайт (Reality)
```

> [!NOTE]
> <div align="center">
>
> Оба домена указывают на один IP VPS и должны быть разными: один обслуживает панель Hub, второй — сайт камуфляжа для Reality.
>
> </div>

<div align="center">

### OpenWrt: поставить Remote Hub на роутер

</div>

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/install.sh?v=$(date +%s)" | sh
```

<div align="center">

Проверка на роутере:

</div>

```sh
owrt-remote doctor
owrt-remote status
owrt-remote heartbeat
```

### OWRT Veil - резервный транспорт (OpenWrt)

OWRT Veil держит SSH и LuCI доступными через ваш VPS, когда основной Xray
недоступен. Ставится нативный клиент (пакет `owrt-veil-c`, около 0,32 МиБ с libsodium

Установка или обновление Veil (идемпотентно, ключи и регистрация сохраняются):

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/files/usr/lib/owrt-remote/veil.sh?v=$(date +%s)" | sh -s install
```

Удаление Veil (основной пакет панели и общие зависимости libsodium/libgcc сохраняются):

```sh
sh /usr/lib/owrt-remote/veil.sh remove
```

Полное удаление вместе с ключами и регистрацией:

```sh
OWRT_VEIL_REMOVE_PURGE=1 sh /usr/lib/owrt-remote/veil.sh remove
```

Проверка состояния:

```sh
owrt-veil status
owrt-veil device-pub
```

При удалении без `OWRT_VEIL_REMOVE_PURGE=1` ключи (`/etc/owrt-veil/device.key`,
`device.pub`, `hub.pub`) и регистрация (`/etc/config/owrtveil`) сохраняются —
повторная установка подхватит их без новой регистрации на гейтвее. При миграции
со старого Python-клиента ключи и регистрация также переносятся автоматически.

<div align="center">

### 📱 Android-приложение OWRT Hub

OWRT Hub для Android 8.0+. Версия приложения — **0.3.21-v202**. [Скачать APK из GitHub Releases](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v202-r6/OWRT-Hub-Android-0.3.21-v202.apk).

</div>

---

<div align="center">

## 🌐 Схема работы

</div>

<p align="center">
  <img src="assets/screenshots/scheme.svg" alt="Схема работы OWRT Hub" width="900">
</p>

---

<div align="center">

## 📸 Скриншоты интерфейса

</div>

<p align="center"><sub>Архив снимков OWRT Hub v125 · Android 0.3.12-v125. Снимки прежних интерфейсов с демонстрационными данными. Нажмите на изображение, чтобы открыть его в полном размере.</sub></p>

<div align="center">

<table align="center">
<tr><td align="center">
<a href="assets/screenshots/v125-hub-dashboard.jpg"><img src="assets/screenshots/v125-hub-dashboard.jpg" alt="OWRT Hub v125 — новый дашборд VPS с картой подключений и фотографиями моделей" width="100%" /></a>
<br><b>Дашборд VPS</b><br>
<sub>Статистика с мини-графиками, карта подключений, доступность за 6/12/24 часа, диск VPS и фотографии роутеров.</sub>
</td></tr>
</table>

</div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-router-card.jpg"><img src="assets/screenshots/v125-router-card.jpg" alt="OWRT Hub v125 — полное содержимое раскрытой карточки роутера" width="360" /></a>
<br><b>Карточка роутера</b><br>
<sub>Фото модели, показатели устройства, Tachyon и кнопки управления. Полное содержимое карточки с прокруткой.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-hub-access.jpg"><img src="assets/screenshots/v125-hub-access.jpg" alt="OWRT Hub v125 — настройки доступа и безопасности" width="460" /></a>
<br><b>Доступ к Hub</b><br>
<sub>Безопасность, сервисы, сессии, пользователи, уведомления и резервные копии.</sub>
</td>
</tr>
</table>

</div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-hub-login.jpg"><img src="assets/screenshots/v125-hub-login.jpg" alt="OWRT Hub v125 — экран авторизации в новом дизайне" width="400" /></a>
<br><b>Вход в Hub</b><br>
<sub>Парольный и быстрый вход. Поле 2FA показывается при включённой защите.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-hub-effects.jpg"><img src="assets/screenshots/v125-hub-effects.jpg" alt="OWRT Hub v125 — дизайн и эффекты" width="310" /></a>
<br><b>Дизайн и эффекты</b><br>
<sub>Обычный и зимний дизайн, облегчённый режим, снег, потоки и другие эффекты.</sub>
</td>
</tr>
</table>

</div>

<div align="center">

<table align="center">
<tr><td align="center">
<a href="assets/screenshots/v125-router-panel.jpg"><img src="assets/screenshots/v125-router-panel.jpg" alt="OWRT Hub v125 — текущая панель роутера OpenWrt" width="100%" /></a>
<br><b>Панель роутера OpenWrt</b><br>
<sub>Состояние Remote и Xray, схема подключения, настройки и боковое меню. Обновление панели из GitHub с проверкой SHA256 и резервной копией. <a href="docs/ROUTER_PANEL_UPDATE.md">Обновление и откат</a>.</sub>
</td></tr>
</table>

</div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-hub-mobile.jpg"><img src="assets/screenshots/v125-hub-mobile.jpg" alt="OWRT Hub v125 — мобильный веб-интерфейс VPS" width="330" /></a>
<br><b>Hub на телефоне</b><br>
<sub>Мобильный дашборд VPS: статистика, фотографии устройств, карта и график доступности.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-router-mobile.jpg"><img src="assets/screenshots/v125-router-mobile.jpg" alt="OWRT Hub v125 — мобильная панель роутера" width="330" /></a>
<br><b>Панель роутера на телефоне</b><br>
<sub>Состояние сервиса и Xray, схема подключения и настройки в мобильной раскладке.</sub>
</td>
</tr>
</table>

</div>

<a id="android-screenshots"></a>

<div align="center">

### 📱 Android-приложение

</div>

<p align="center"><sub>APK приложение.

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-connect.jpg"><img src="assets/screenshots/v125-android-connect.jpg" alt="OWRT Hub Android 0.3.12-v125 — Подключение к своему Hub" width="300" /></a>
<br><b>Подключение к своему Hub</b><br>
<sub>Введите адрес своего Hub и порт подключения.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-login.jpg"><img src="assets/screenshots/v125-android-login.jpg" alt="OWRT Hub Android 0.3.12-v125 — Авторизация" width="300" /></a>
<br><b>Авторизация</b><br>
<sub>Нативный вход с капчей и двухфакторной защитой.</sub>
</td>
</tr>
</table>

</div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-dashboard.jpg"><img src="assets/screenshots/v125-android-dashboard.jpg" alt="OWRT Hub Android 0.3.12-v125 — Дашборд Android" width="300" /></a>
<br><b>Дашборд Android</b><br>
<sub>Количество роутеров, состояние Xray, ресурсы VPS и карта подключений.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-map.jpg"><img src="assets/screenshots/v125-android-map.jpg" alt="OWRT Hub Android 0.3.12-v125 — Карта подключений" width="300" /></a>
<br><b>Карта подключений</b><br>
<sub>Фотографии моделей, онлайн/офлайн и раскрытие полного списка.</sub>
</td>
</tr>
</table>

</div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-routers.jpg"><img src="assets/screenshots/v125-android-routers.jpg" alt="OWRT Hub Android 0.3.12-v125 — Роутеры" width="300" /></a>
<br><b>Роутеры</b><br>
<sub>Группы, заметки, фотографии, показатели и изменение порядка карточек.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-router.jpg"><img src="assets/screenshots/v125-android-router.jpg" alt="OWRT Hub Android 0.3.12-v125 — Состояние устройства" width="300" /></a>
<br><b>Состояние устройства</b><br>
<sub>Данные выбранного роутера, настройки Xray, админка и SSH.</sub>
</td>
</tr>
</table>

</div>

<div align="center">

<table width="100%" align="center">
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-settings.jpg"><img src="assets/screenshots/v125-android-settings.jpg" alt="OWRT Hub Android 0.3.12-v125 — Настройки приложения" width="300" /></a>
<br><b>Настройки приложения</b><br>
<sub>Рабочее пространство, инструменты управления и параметры Hub.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v125-android-menu.jpg"><img src="assets/screenshots/v125-android-menu.jpg" alt="OWRT Hub Android 0.3.12-v125 — Боковое меню" width="300" /></a>
<br><b>Боковое меню</b><br>
<sub>Быстрый переход между разделами, управление, настройки и сообщество.</sub>
</td>
</tr>
</table>

</div>

---

<div align="center">

## 🎬 Обзор панели и настройка

</div>

<div align="center">

<sub>Открытие Hub с ПК: статус роутера, LuCI и SSH Web Terminal.</sub>

<a href="https://www.youtube.com/watch?v=x_jX1hKkee0" target="_blank">
  <img src="https://img.youtube.com/vi/x_jX1hKkee0/maxresdefault.jpg"
       alt="OWRT Hub Demo"
       width="720">
</a>

<a href="https://www.youtube.com/watch?v=x_jX1hKkee0">
  <img alt="Watch on YouTube"
       src="https://img.shields.io/badge/%20Watch%20Demo%20on-YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white">
</a>

</div>

---

<div align="center">

## 🎞️ Интро

</div>

<div align="center">

<a href="https://www.youtube.com/watch?v=QLBEj4KeOkM" target="_blank">
  <img src="https://img.youtube.com/vi/QLBEj4KeOkM/maxresdefault.jpg"
       alt="OWRT Hub — Интро"
       width="720">
</a>

<a href="https://www.youtube.com/watch?v=QLBEj4KeOkM">
  <img alt="Смотреть интро на YouTube"
       src="https://img.shields.io/badge/Смотреть-Интро%20на%20YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white">
</a>

</div>

---

<div align="center">

## ✨ Возможности

</div>

<div align="center">

<table align="center">
<tr>
<th align="center">Возможность</th>
<th align="center">Описание</th>
</tr>
<tr>
<td align="center"> <b>Router Cards</b></td>
<td align="center">Карточки роутеров в Hub-панели</td>
</tr>
<tr>
<td align="center"> <b>Online / Offline</b></td>
<td align="center">Быстрая проверка состояния роутеров</td>
</tr>
<tr>
<td align="center"> <b>LuCI через VPS</b></td>
<td align="center">Доступ к LuCI без прямого проброса портов</td>
</tr>
<tr>
<td align="center"> <b>SSH Web Terminal</b></td>
<td align="center">SSH в браузере, удобно даже с телефона</td>
</tr>
<tr>
<td align="center"> <b>Xray Reverse</b></td>
<td align="center">Роутер подключается к VPS сам</td>
</tr>
<tr>
<td align="center"> <b>HTTPS через nginx</b></td>
<td align="center">TLS-точка входа на <code>443/tcp</code></td>
</tr>
<tr>
<td align="center"> <b>Firewall automation</b></td>
<td align="center">Скрипты помогают открыть нужные порты</td>
</tr>
<tr>
<td align="center"> <b>Doctor / Status</b></td>
<td align="center">Команды диагностики на OpenWrt</td>
</tr>
</table>

</div>

---

<div align="center">

## 📦 Подробная установка

</div>

<div align="center">

<details>
<summary align="center"><b>📦 Установка VPS подробно</b></summary>

Если хочешь поставить повторно, но не сбрасывать текущий пароль:

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install-vps.sh?v=$(date +%s)" | sudo env RESET_LOGIN=0 sh
```

</div>

Если HTTPS не включился автоматически, HTTP-панель всё равно остаётся рабочей. После проверки firewall можно запустить:

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo sh -s -- YOUR_VPS_IP
```

</div>

</details>

</div>

<div align="center">

<details>
<summary align="center"><b>🔐 HTTPS / SSL</b></summary>

Установщик пытается включить HTTPS сам. Схема такая:

<div align="left">

```text
Internet -> 443/nginx -> Hub -> Xray reverse -> OpenWrt
```

</div>

Hub работает внутри на `80` и `8088`, а HTTPS на `443` принимает nginx и прокидывает запросы в Hub.

Для установки должны быть открыты порты:

<div align="left">

```text
80/tcp    - HTTP-панель и проверка Let's Encrypt
443/tcp   - HTTPS-панель через nginx
8088/tcp  - прямой HTTP-порт Hub, можно закрыть позже в firewall провайдера
8445/tcp  - Xray / reverse endpoint
```

</div>

Включить HTTPS вручную на IP:

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo sh -s -- YOUR_VPS_IP
```

</div>

Включить HTTPS вручную на домен:

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo EMAIL="you@example.com" sh -s -- hub.example.com
```

</div>

Проверка на VPS:

<div align="left">

```sh
sudo ss -lntp | grep -E ':(80|443|8088)\b'
curl -sS http://127.0.0.1:8088/health
curl -k https://127.0.0.1/health
sudo nginx -t
```

</div>

Нормальная картина:

• `443` слушает `nginx`<br>
• `80` и `8088` слушает `python3` Hub<br>
• certbot ставит auto-renew<br>
• скрипт добавляет hook для перезагрузки nginx после обновления сертификата

</details>

</div>

<div align="center">

<details>
<summary align="center"><b>🔔 Уведомления и мини-лог VPS</b></summary>

В панели Hub открой кнопку с логином, блок `Уведомления`, и нажми `Включить`.

Что пишет Hub:

• вход в панель: устройство, браузер и IP<br>
• запуск Hub<br>
• запуск VPS после перезагрузки<br>
• короткую причину прошлого выключения/ребута по журналу VPS

</details>

</div>

> [!NOTE]
> <div align="center">
>
> Если VPS полностью выключился или пропал интернет, сам VPS не сможет отправить уведомление в момент падения. Событие появится после следующего запуска, когда Hub снова поднимется.
>
> </div>

<div align="center">

<details>
<summary align="center"><b>✅ Проверка после установки</b></summary>

На VPS:

<div align="left">

```sh
sudo systemctl status owrt-remote --no-pager -l
sudo systemctl status owrt-remote-xray --no-pager -l
sudo ss -lntp | grep -E ':(80|443|8088|8445|18080|18090|19080|19090)\b'
curl -sS http://127.0.0.1:8088/health
curl -k https://127.0.0.1/health
```

</div>

Должно быть:

• `owrt-remote` active/running<br>
• `owrt-remote-xray` active/running<br>
• `*:80`, `*:443`, `*:8088`, `*:8445`<br>
• `127.0.0.1:18080` для LuCI первого роутера<br>
• `127.0.0.1:19080` для SSH первого роутера

На OpenWrt:

<div align="left">

```sh
owrt-remote doctor
owrt-remote status
owrt-remote heartbeat
```

</div>

</details>

</div>

---

<div align="center">

## 🧯 Частые проблемы

</div>

> [!WARNING]
> <div align="center">
>
> Если на VPS `curl -sS http://127.0.0.1:8088/health` отвечает `{"ok":true}`, а снаружи панель не открывается, проблема почти всегда в firewall VPS-провайдера. Откройте `80/tcp`, `443/tcp`, `8088/tcp` и `8445/tcp` в личном кабинете.
>
> </div>

<div align="center">

<details>
<summary align="center"><b>🚪 Панель VPS не открывается</b></summary>

Проверь сервисы и порты:

<div align="left">

```sh
sudo systemctl status owrt-remote --no-pager -l
sudo journalctl -u owrt-remote -n 100 --no-pager
sudo ss -lntp | grep -E ':(80|443|8088)\b'
curl -sS http://127.0.0.1:8088/health
```

</div>

Если на VPS `curl` отвечает `{"ok":true}`, но снаружи сайт не открывается, проблема почти всегда в firewall VPS-провайдера.

Открой в личном кабинете VPS:

<div align="left">

```text
80/tcp
443/tcp
8088/tcp
8445/tcp
```

</div>

</details>

</div>

<div align="center">

<details>
<summary align="center"><b>🔌 Админка пишет <code>proxy error: [Errno 111] Connection refused</code></b></summary>

Пересобери Xray config:

<div align="left">

```sh
sudo /opt/owrt-remote/owrt-remote-hub.py render-xray --out /etc/xray/owrt-remote.json
sudo systemctl restart owrt-remote-xray
sudo ss -lntp | grep -E ':(18080|18090|19080|19090)\b'
```

</div>

</details>

</div>

<div align="center">

<details>
<summary align="center"><b>⌨️ SSH web-terminal просит пароль и молчит</b></summary>

Проверь Dropbear на OpenWrt:

<div align="left">

```sh
/etc/init.d/dropbear status
owrt-remote heartbeat
```

</div>

В телефоне используй поле снизу терминала:

• **Вставить** — вставить текст<br>
• **Enter** — отправить Enter<br>
• **Отправить** — отправить команду или пароль

</details>

</div>

<div align="center">

<details>
<summary align="center"><b>📶 С мобильного интернета не открывается</b></summary>

Пробуй:

<div align="left">

```text
https://YOUR_VPS_IP/
http://YOUR_VPS_IP/
http://YOUR_VPS_IP:8088/
```

</div>

Если по Wi-Fi работает, а через мобильный интернет нет, открой порты в firewall VPS-провайдера и проверь:

<div align="left">

```sh
sudo ss -lntp | grep -E ':(80|443|8088)'
```

</div>

</details>

</div>

---

<div align="center">

## 🗑️ Удаление

</div>

> [!CAUTION]
> <div align="center">
>
> Удаление необратимо: с VPS сносятся сервисы, конфиг Xray, данные Hub и правила firewall, с роутера — агент, веб-панель, пункт меню LuCI и ACL rpcd. Перед запуском сделайте резервную копию Hub.
>
> </div>

<div align="center">

<details>
<summary align="center"><b>🗑️ Удалить Hub с VPS полностью</b></summary>

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo sh
```

</div>

Удалится:

• `owrt-remote`<br>
• `owrt-remote-xray`<br>
• `/opt/owrt-remote`<br>
• `/etc/xray/owrt-remote.json`<br>
• `/var/lib/owrt-remote`<br>
• nginx-конфиг HTTPS, certbot renewal hook и старые TLS override-файлы<br>
• правила `ufw` для `80/tcp`, `443/tcp`, `8088/tcp`, `8443/tcp` и `8445/tcp`

Удалить Hub, но оставить базу роутеров:

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo env PURGE=0 sh
```

</div>

Удалить дополнительно сам Xray binary:

<div align="left">

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo env REMOVE_XRAY=1 sh
```

</div>

</details>

</div>

<div align="center">

<details>
<summary align="center"><b>🗑️ Удалить агент с OpenWrt полностью</b></summary>

<div align="left">

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/uninstall.sh?v=$(date +%s)" | PURGE=1 sh
```

</div>

Удалится:

• `/usr/sbin/owrt-remote`<br>
• `/etc/init.d/owrt-remote`<br>
• `/www/cgi-bin/owrt-remote`<br>
• пункт меню LuCI<br>
• rpcd ACL<br>
• `/etc/config/owrtremote`<br>
• `/etc/owrt-remote/web.key`<br>
• `/etc/xray/owrt-remote-client.json`

Удалить только файлы панели, но оставить конфиг:

<div align="left">

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/uninstall.sh?v=$(date +%s)" | sh
```

</div>

</details>

</div>

> [!TIP]
> <div align="center">
>
> Нужно снести Hub, но сохранить базу роутеров и учётные записи? Запускайте удаление VPS с `PURGE=0` — данные останутся на месте.
>
> </div>

---

<div align="center">

## 🌳 Дерево проекта

</div>

<div align="center">

<details>
<summary align="center"><b>🌳 Открыть дерево файлов</b></summary>

<div align="left">

```text
.
├── install.sh
│   └── установка агента на OpenWrt
├── uninstall.sh
│   └── удаление агента с OpenWrt
├── files/
│   ├── usr/sbin/owrt-remote
│   │   └── CLI-агент, heartbeat, render-client, doctor
│   ├── etc/init.d/owrt-remote
│   │   └── procd-сервис OpenWrt
│   ├── www/cgi-bin/owrt-remote
│   │   └── веб-панель на роутере
│   ├── usr/share/luci/menu.d/luci-app-owrt-remote.json
│   │   └── пункт меню LuCI: Службы -> OpenWrt Remote
│   └── usr/share/rpcd/acl.d/luci-app-owrt-remote.json
│       └── права LuCI/rpcd
└── vps/
    ├── install-vps.sh
    │   └── установка Hub, Xray, firewall и HTTPS через nginx
    ├── enable-https.sh
    │   └── включение HTTPS/443 через nginx вручную
    ├── uninstall-vps.sh
    │   └── удаление Hub с VPS
    ├── owrt-remote-hub.py
    │   └── веб-панель VPS, карточки, proxy, SSH terminal
    └── owrt-remote.service
        └── systemd-сервис Hub
```

</div>

</details>

</div>

---

<div align="center">

## 📄 Лицензия

Этот проект распространяется под лицензией **MIT**.
Можно использовать, копировать, изменять, публиковать и распространять проект при сохранении текста лицензии.

</div>

<p align="center">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-22C55E?style=for-the-badge&labelColor=111827"></a>
</p>

---

<div align="center">

<img src="https://readme-typing-svg.demolab.com?font=JetBrains+Mono&weight=600&size=20&duration=2800&pause=800&color=00A3E0&center=true&vCenter=true&width=760&lines=OpenWrt+Remote+Hub;LuCI+%2B+SSH+through+your+own+VPS;No+direct+router+ports+exposed;Built+for+remote+router+control" alt="Typing SVG" />

<br>

<b>OWRT Hub</b> — свой VPS, свой доступ, свои роутеры под контролем.

<br><br>

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:F97316,45:7C3AED,100:00A3E0&height=120&section=footer" alt="Footer" width="100%" />

</div>
> Обновление прошивки через панель и интеграция `owut` не входят в v202-r7. [Что входит в релиз](docs/FIRMWARE-NOT-IN-RELEASE.md).

### Восстановление штатного обновления панели

Если установленная сборка v202-r7 сообщает «неподдерживаемый или повреждённый манифест», выполните на роутере по SSH:

```sh
wget -O /tmp/repair-router-update.sh https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/repair-router-update.sh && sh /tmp/repair-router-update.sh
```

Скрипт проверяет подпись манифеста встроенным публичным ключом роутера, сверяет хеш обновляющего скрипта и сохраняет старую копию. Затем он запускает штатное обновление. Для v202-r6 сначала используйте обычную команду `sh /usr/lib/owrt-remote/upgrade.sh`.

### Veil Gateway на VPS

Новая установка Hub из `main` автоматически ставит Veil Gateway и, при
включённом UFW, добавляет правило `ufw allow 8446/tcp` (текущий режим UFW и
существующие правила сохраняются). Чтобы пропустить этот шаг при установке,
задайте `OWRT_REMOTE_INSTALL_VEIL=0`.

Установщик идемпотентен: повторный запуск сохраняет ключи (`/var/lib/owrt-veil/`)
и конфигурацию (`/etc/owrt-veil/gateway.env`).

Если Hub уже установлен (например, после обновления с v202-r8), установите или
обновите Gateway одной из команд по SSH на VPS:

```sh
curl -fsSL https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install.sh -o /tmp/owrt-install.sh && sudo sh /tmp/owrt-install.sh veil
# или эквивалент без Hub-установщика:
curl -fsSL https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install-veil-gateway.sh -o /tmp/install-veil-gateway.sh && sudo sh /tmp/install-veil-gateway.sh
```

Проверка после установки (на VPS):

```sh
sudo systemctl status owrt-veil-gateway --no-pager -l
sudo ss -lntp | grep ':8446'
curl -sS http://127.0.0.1:8098/health
sudo ufw status | grep 8446
```

Подключение Veil-клиента проверяется из карточки роутера: кнопка
«Подключить Veil» выдаёт одноразовую команду для первого соединения роутера.

Откат: перед обновлением сделайте резервную копию, после сбоя восстановите её:

```sh
sudo /opt/owrt-veil/owrt-veil-backup.sh /root/veil-backup-$(date +%Y%m%d).tar.gz
sudo /opt/owrt-veil/owrt-veil-rollback.sh /root/veil-backup-YYYYMMDD.tar.gz
```

Разрешите входящий TCP 8446, если его фильтрует VPS или провайдер. API Gateway
слушает только локальный адрес. Затем откройте карточку роутера и нажмите
«Подключить Veil».
