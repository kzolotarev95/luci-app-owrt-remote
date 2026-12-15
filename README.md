<div align="center">

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:00A3E0,45:7C3AED,100:F97316&height=210&section=header&text=OWRT%20Hub&fontSize=42&fontColor=ffffff&animation=fadeIn&fontAlignY=36&desc=Remote%20LuCI%20%2B%20SSH%20access%20through%20your%20own%20VPS&descAlignY=58&descSize=16" alt="OWRT Hub" width="100%" />

<p>
  <a href="#-быстрый-старт"><img alt="Quick start" src="https://img.shields.io/badge/QUICK%20START-ONE%20COMMAND-22C55E?style=for-the-badge&labelColor=111827"></a>
  <a href="#-схема-работы"><img alt="Reverse access" src="https://img.shields.io/badge/REVERSE-ACCESS-7C3AED?style=for-the-badge&labelColor=111827"></a>
  <a href="#-https--ssl"><img alt="HTTPS" src="https://img.shields.io/badge/HTTPS-NGINX-00A3E0?style=for-the-badge&labelColor=111827"></a>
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


<h2>Спасибо за поддержку</h2>

<img src="docs/supporter-wall.svg" width="800" alt="Ники донатеров ZKS95. Текстовый список доступен по ссылке ниже." />

<p><a href="https://donate.zks95.ugnss.ru/donate#supporters"><img src="docs/all-supporters.svg" width="176" height="44" alt="Все донатеры" /></a></p>


<div align="center">

<h2> Что это такое</h2>

<p>
<b>OWRT Hub</b> — это связка из VPS-панели и OpenWrt-агента, которая даёт удобный удалённый доступ к роутерам без проброса LuCI и SSH наружу.<br>
Роутер сам подключается к VPS изнутри сети, а ты заходишь в Hub-панель и открываешь нужный роутер, LuCI или SSH Web Terminal.
</p>


<table>
<tr>
<td width="50%" align="center">

<h3> Для чего</h3>

удалённо открыть LuCI  
зайти в SSH через браузер  
видеть Online/Offline роутеров  
держать всё за HTTPS  
не светить домашнюю сеть наружу

</td>
<td width="50%" align="center">

<h3> Из чего состоит</h3>

VPS Hub-панель  
OpenWrt агент  
Xray reverse-туннели  
nginx HTTPS proxy  
firewall automation  
web terminal

</td>
</tr>
</table>

</div>

---

<div align="center">

<h2> Tech Stack</h2>

<h3> Router / Network / OpenWrt</h3>

<p>
  <img alt="OpenWrt" src="https://img.shields.io/badge/OpenWrt-00A3E0?style=for-the-badge&logo=openwrt&logoColor=white">
  <img alt="LuCI" src="https://img.shields.io/badge/LuCI-44CC11?style=for-the-badge&logo=lua&logoColor=white">
  <img alt="Dropbear" src="https://img.shields.io/badge/Dropbear-SSH-64748B?style=for-the-badge">
  <img alt="CGI" src="https://img.shields.io/badge/CGI-Web%20Panel-A855F7?style=for-the-badge">
</p>

<h3> VPS / Reverse / HTTPS</h3>

<p>
  <img alt="Linux" src="https://img.shields.io/badge/Linux-VPS-FCC624?style=for-the-badge&logo=linux&logoColor=111111">
  <img alt="Python" src="https://img.shields.io/badge/Python-Hub-3776AB?style=for-the-badge&logo=python&logoColor=white">
  <img alt="Shell" src="https://img.shields.io/badge/Shell-Installer-4EAA25?style=for-the-badge&logo=gnu-bash&logoColor=white">
  <img alt="Xray" src="https://img.shields.io/badge/Xray-Reverse-F97316?style=for-the-badge">
  <img alt="nginx" src="https://img.shields.io/badge/nginx-HTTPS-009639?style=for-the-badge&logo=nginx&logoColor=white">
</p>

</div>

---

<div align="center">

---

<div align="center">

<h2> Сообщество NetHaven VPN Обсуждение </h2>

Есть вопросы, идеи или нужна помощь с настройкой?

Присоединяйтесь к чату пользователей **OWRT Hub**, где можно:

 задать вопрос по установке  
 обсудить настройку VPS и OpenWrt  
 сообщить об ошибке  
 предложить новые функции  
 поделиться своим опытом использования

<br>

<a href="https://t.me/+LZDsQJhUfcNhYWEy">
  <img alt="Telegram Community"
       src="https://img.shields.io/badge/Telegram-Community-229ED9?style=for-the-badge&logo=telegram&logoColor=white">
</a>

<br><br>

<h2> Быстрый старт</h2>

После установки в конце появится вход:

```text
login:    admin
password: <случайный пароль из вывода установщика>
```

Пароль создаётся автоматически и показывается в конце установки. По умолчанию
это 24 случайных символа; минимальная допустимая длина — 12 символов.
Сохраните выданный пароль для входа в Hub.

<h3> VPS: поставить Hub, Xray, firewall и HTTPS одной командой</h3>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install-vps.sh?v=$(date +%s)" | sudo sh
```

Мастер предложит выбрать, как открывать панель. Для первой установки нажмите Enter, чтобы выбрать **1. HTTPS на этом VPS** (`managed`). В firewall провайдера заранее откройте TCP 80 и 443 для панели и выдачи сертификата, а также TCP 8445 для роутеров. Внутренние порты мастер подставит сам. Нестандартные порты можно задать переменными окружения установщика.

- **2. HTTPS и Reality** (`sni-mux`) использует общий TCP 443 для панели и роутеров. Нужны два домена. Для выдачи сертификата также откройте TCP 80.
- **3. Внешний прокси** (`external`) подходит, если HTTPS уже обслуживает ваш Nginx Proxy Manager, Caddy или Traefik. Сертификат для прямого подключения роутеров к Xray задаётся отдельно через `OWRT_REMOTE_REVERSE_TLS_CERT` и `OWRT_REMOTE_REVERSE_TLS_KEY`.
- **4. HTTP** (`none`) подходит для локальной проверки панели.

<b>Домен или IP панели</b> — адрес, по которому вы открываете Hub в браузере.
Домен должен иметь <b>A-запись на IP этого VPS</b>. Можно вставить домен:

```text
hub.example.com
```

Или нажать <b>Enter</b>, чтобы взять найденный IP сервера.

<b>Домен камуфляжа (маскировки)</b> — <b>второй</b> домен, под который прячется
Reality-трафик. Он должен <b>отличаться</b> от домена панели и тоже указывать
(A-запись) на этот же IP VPS. Снаружи именно он выглядит как обычный сайт, а
панель доступна только по домену панели.

Схема для <code>sni-mux</code>:

```text
домен панели      hub.example.com      -> панель (TLS)
домен маскировки  status.example.com   -> камуфляжный сайт (Reality)
```

Оба домена указывают на один IP VPS.

<h3> OpenWrt: поставить Remote Hub на роутер</h3>

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/install.sh?v=$(date +%s)" | sh
```

После установки агента войдите в Hub и нажмите **Добавить роутер**. В карточке откройте **OpenWrt config** и выполните весь блок команд на роутере по SSH. В Hub нажмите **Обновить Xray CFG**, затем откройте LuCI из карточки, чтобы проверить туннель.

Проверка на роутере:

```sh
owrt-remote doctor
owrt-remote status
owrt-remote heartbeat
```

### OWRT Veil — резервный транспорт (OpenWrt)

OWRT Veil держит SSH и LuCI доступными через ваш VPS, когда основной Xray
недоступен. Ставится нативный клиент (пакет `owrt-veil-c`, бинарник ~0.32 МиБ
вместо Python-стека ~18 МиБ). `install.sh` ставит или обновляет Veil
автоматически, если платформа поддерживается (OpenWrt 23.05/24.10/25.12,
opkg/apk) и хватает места в writable overlay и `/tmp`; при нехватке места или
неподдерживаемой платформе Veil пропускается, а панель всё равно ставится.

Команды ниже предназначены только для OpenWrt — запускайте их на роутере по SSH.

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

### Android-приложение OWRT Hub

OWRT Hub для Android 8.0+. Версия приложения — **0.3.21-v202**. [Скачать APK из GitHub Releases](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v202-r9/OWRT-Hub-Android-0.3.21-v202.apk).

<h2> Схема работы</h2>

</div>

<p align="center">
  <img src="assets/screenshots/scheme.svg" alt="Схема работы OWRT Hub" width="900">
</p>

<p align="center"><sub>SNI-mux использует один внешний TCP 443. Панель Hub выбирается по домену панели, а Xray Reality — по SNI домена маскировки. Роутер устанавливает исходящее соединение с VPS, поэтому входящие порты на роутере не открываются.</sub></p>

<div align="center">

</div>

---

<div align="center">

<h2> Скриншоты интерфейса</h2>

<p><sub>Архивные скриншоты веб-панели OWRT Hub v125 и актуальные экраны Android 0.3.21-v202. Демонстрационные данные. Нажмите на изображение, чтобы открыть его в полном размере.</sub></p>

<table>
<tr><td align="center">
<a href="assets/screenshots/v125-hub-dashboard.jpg"><img src="assets/screenshots/v125-hub-dashboard.jpg" alt="OWRT Hub v125 — новый дашборд VPS с картой подключений и фотографиями моделей" width="100%" /></a>
<br><b>Дашборд VPS</b><br>
<sub>Статистика с мини-графиками, карта подключений, доступность за 6/12/24 часа, диск VPS и фотографии роутеров.</sub>
</td></tr>
</table>

<table>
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

<table>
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

<table>
<tr><td align="center">
<a href="assets/screenshots/v125-router-panel.jpg"><img src="assets/screenshots/v125-router-panel.jpg" alt="OWRT Hub v125 — текущая панель роутера OpenWrt" width="100%" /></a>
<br><b>Панель роутера OpenWrt</b><br>
<sub>Состояние Remote и Xray, схема подключения, настройки и боковое меню. Обновление панели из GitHub с проверкой SHA256 и резервной копией. <a href="docs/ROUTER_PANEL_UPDATE.md">Обновление и откат</a>.</sub>
</td></tr>
</table>

<table>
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

<a id="android-screenshots"></a>
<h3>Android-приложение</h3>
<p><sub>Экраны Android 0.3.21-v202 сняты в эмуляторе с демонстрационными данными. <a href="android/README.md">Установка и возможности приложения</a>.</sub></p>

<table>
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-connect.png"><img src="assets/screenshots/v202-android-connect.png" alt="OWRT Hub Android 0.3.21-v202 — Подключение к своему Hub" width="300" /></a>
<br><b>Подключение к своему Hub</b><br>
<sub>Введите адрес своего Hub и порт подключения.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-login.png"><img src="assets/screenshots/v202-android-login.png" alt="OWRT Hub Android 0.3.21-v202 — Авторизация" width="300" /></a>
<br><b>Авторизация</b><br>
<sub>Нативный вход с капчей и двухфакторной защитой.</sub>
</td>
</tr>
</table>

<table>
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-dashboard.png"><img src="assets/screenshots/v202-android-dashboard.png" alt="OWRT Hub Android 0.3.21-v202 — Дашборд Android" width="300" /></a>
<br><b>Дашборд Android</b><br>
<sub>Количество роутеров, состояние Xray, ресурсы VPS и карта подключений.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-map.png"><img src="assets/screenshots/v202-android-map.png" alt="OWRT Hub Android 0.3.21-v202 — Карта подключений" width="300" /></a>
<br><b>Карта подключений</b><br>
<sub>Фотографии моделей, онлайн/офлайн и раскрытие полного списка.</sub>
</td>
</tr>
</table>

<table>
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-routers.png"><img src="assets/screenshots/v202-android-routers.png" alt="OWRT Hub Android 0.3.21-v202 — Роутеры" width="300" /></a>
<br><b>Роутеры</b><br>
<sub>Группы, заметки, фотографии, показатели и изменение порядка карточек.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-router.png"><img src="assets/screenshots/v202-android-router.png" alt="OWRT Hub Android 0.3.21-v202 — Состояние устройства" width="300" /></a>
<br><b>Состояние устройства</b><br>
<sub>Данные выбранного роутера, настройки Xray, админка и SSH.</sub>
</td>
</tr>
</table>

<table>
<tr>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-settings.png"><img src="assets/screenshots/v202-android-settings.png" alt="OWRT Hub Android 0.3.21-v202 — Настройки приложения" width="300" /></a>
<br><b>Настройки приложения</b><br>
<sub>Рабочее пространство, инструменты управления и параметры Hub.</sub>
</td>
<td width="50%" align="center" valign="top">
<a href="assets/screenshots/v202-android-menu.png"><img src="assets/screenshots/v202-android-menu.png" alt="OWRT Hub Android 0.3.21-v202 — Боковое меню" width="300" /></a>
<br><b>Боковое меню</b><br>
<sub>Быстрый переход между разделами, управление, настройки и сообщество.</sub>
</td>
</tr>
</table>


</div>

---

---

<div align="center">

<h2> Обзор панели и настройка</h2>

<b>Обзор панели и настройка</b><br>
<sub>Открытие Hub с ПК: статус роутера, LuCI и SSH Web Terminal.</sub>

<br><br>

<a href="https://www.youtube.com/watch?v=B8pPh8JvDOY" target="_blank">
  <img src="https://img.youtube.com/vi/B8pPh8JvDOY/maxresdefault.jpg"
       alt="OWRT Hub Demo"
       width="720">
</a>

<br><br>

<a href="https://www.youtube.com/watch?v=B8pPh8JvDOY">
  <img alt="Watch on YouTube"
       src="https://img.shields.io/badge/%20Watch%20Demo%20on-YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white">
</a>

<br><br>

</div>

---

<div align="center">

<h2> Интро</h2>

<a href="https://www.youtube.com/watch?v=QLBEj4KeOkM" target="_blank">
  <img src="https://img.youtube.com/vi/QLBEj4KeOkM/maxresdefault.jpg"
       alt="OWRT Hub — Интро"
       width="720">
</a>

<br><br>

<a href="https://www.youtube.com/watch?v=QLBEj4KeOkM">
  <img alt="Смотреть интро на YouTube"
       src="https://img.shields.io/badge/Смотреть-Интро%20на%20YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white">
</a>

</div>

---

<div align="center">

<h2> Возможности</h2>

<table>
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

<h2> Подробная установка</h2>

</div>

<details>
<summary align="center"><b> Установка VPS подробно</b></summary>

<div align="center">

Если хочешь поставить повторно, но не сбрасывать текущий пароль:

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/install-vps.sh?v=$(date +%s)" | sudo env RESET_LOGIN=0 sh
```

<div align="center">

Если HTTPS не включился автоматически, HTTP-панель всё равно остаётся рабочей. После проверки firewall можно запустить:

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo sh -s -- YOUR_VPS_IP
```

</details>

<details>
<summary align="center"><b> HTTPS / SSL</b></summary>

<div align="center">

Установщик пытается включить HTTPS сам.

<br><br>

Схема такая:

</div>

```text
Internet -> 443/nginx -> Hub -> Xray reverse -> OpenWrt
```

<div align="center">

Hub работает внутри на <code>80</code> и <code>8088</code>, а HTTPS на <code>443</code> принимает nginx и прокидывает запросы в Hub.

<br><br>

Для установки должны быть открыты порты:

</div>

```text
80/tcp    - HTTP-панель и проверка Let's Encrypt
443/tcp   - HTTPS-панель через nginx
8088/tcp  - прямой HTTP-порт Hub, можно закрыть позже в firewall провайдера
8445/tcp  - Xray / reverse endpoint
```

<div align="center">

Включить HTTPS вручную на IP:

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo sh -s -- YOUR_VPS_IP
```

<div align="center">

Включить HTTPS вручную на домен:

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/enable-https.sh?v=$(date +%s)" | sudo EMAIL="you@example.com" sh -s -- hub.example.com
```

<div align="center">

Проверка на VPS:

</div>

```sh
sudo ss -lntp | grep -E ':(80|443|8088)\b'
curl -sS http://127.0.0.1:8088/health
curl -k https://127.0.0.1/health
sudo nginx -t
```

<div align="center">

Нормальная картина:

<br><br>

<code>443</code> слушает <code>nginx</code><br>
<code>80</code> и <code>8088</code> слушает <code>python3</code> Hub<br>
certbot ставит auto-renew<br>
скрипт добавляет hook для перезагрузки nginx после обновления сертификата

</div>

</details>

<details>
<summary align="center"><b> Уведомления и мини-лог VPS</b></summary>

<div align="center">

В панели Hub открой кнопку с логином, блок <code>Уведомления</code>, и нажми <code>Включить</code>.

<br><br>

Что пишет Hub:

<br><br>

вход в панель: устройство, браузер и IP<br>
запуск Hub<br>
запуск VPS после перезагрузки<br>
короткую причину прошлого выключения/ребута по журналу VPS

<br><br>

Важно: если VPS полностью выключился или пропал интернет, сам VPS не сможет отправить уведомление в момент падения. Событие появится после следующего запуска, когда Hub снова поднимется.

</div>

</details>

<details>
<summary align="center"><b> Проверка после установки</b></summary>

<div align="center">

На VPS:

</div>

```sh
sudo systemctl status owrt-remote --no-pager -l
sudo systemctl status owrt-remote-xray --no-pager -l
sudo ss -lntp | grep -E ':(80|443|8088|8445|18080|18090|19080|19090)\b'
curl -sS http://127.0.0.1:8088/health
curl -k https://127.0.0.1/health
```

<div align="center">

Должно быть:

<br><br>

<code>owrt-remote</code> active/running<br>
<code>owrt-remote-xray</code> active/running<br>
<code>*:80</code>, <code>*:443</code>, <code>*:8088</code>, <code>*:8445</code><br>
<code>127.0.0.1:18080</code> для LuCI первого роутера<br>
<code>127.0.0.1:19080</code> для SSH первого роутера

<br><br>

На OpenWrt:

</div>

```sh
owrt-remote doctor
owrt-remote status
owrt-remote heartbeat
```

</details>

---

<div align="center">

<h2> Частые проблемы</h2>

</div>

<details>
<summary align="center"><b> Панель VPS не открывается</b></summary>

<div align="center">

Проверь сервисы и порты:

</div>

```sh
sudo systemctl status owrt-remote --no-pager -l
sudo journalctl -u owrt-remote -n 100 --no-pager
sudo ss -lntp | grep -E ':(80|443|8088)\b'
curl -sS http://127.0.0.1:8088/health
```

<div align="center">

Если на VPS <code>curl</code> отвечает <code>{"ok":true}</code>, но снаружи сайт не открывается, проблема почти всегда в firewall VPS-провайдера.

<br><br>

Открой в личном кабинете VPS:

</div>

```text
80/tcp
443/tcp
8088/tcp
8445/tcp
```

</details>

<details>
<summary align="center"><b> Админка пишет <code>proxy error: [Errno 111] Connection refused</code></b></summary>

<div align="center">

Пересобери Xray config:

</div>

```sh
sudo /opt/owrt-remote/owrt-remote-hub.py render-xray --out /etc/xray/owrt-remote.json
sudo systemctl restart owrt-remote-xray
sudo ss -lntp | grep -E ':(18080|18090|19080|19090)\b'
```

</details>

<details>
<summary align="center"><b> SSH web-terminal просит пароль и молчит</b></summary>

<div align="center">

Проверь Dropbear на OpenWrt:

</div>

```sh
/etc/init.d/dropbear status
owrt-remote heartbeat
```

<div align="center">

В телефоне используй поле снизу терминала:

<br><br>

<b>Вставить</b> — вставить текст<br>
<b>Enter</b> — отправить Enter<br>
<b>Отправить</b> — отправить команду или пароль

</div>

</details>

<details>
<summary align="center"><b> С мобильного интернета не открывается</b></summary>

<div align="center">

Пробуй:

</div>

```text
https://YOUR_VPS_IP/
http://YOUR_VPS_IP/
http://YOUR_VPS_IP:8088/
```

<div align="center">

Если по Wi-Fi работает, а через мобильный интернет нет, открой порты в firewall VPS-провайдера и проверь:

</div>

```sh
sudo ss -lntp | grep -E ':(80|443|8088)'
```

</details>

---

<div align="center">

<h2> Удаление</h2>

</div>

<details>
<summary align="center"><b> Удалить Hub с VPS полностью</b></summary>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo sh
```

<div align="center">

Удалится:

<br><br>

<code>owrt-remote</code><br>
<code>owrt-remote-xray</code><br>
<code>/opt/owrt-remote</code><br>
<code>/etc/xray/owrt-remote.json</code><br>
<code>/var/lib/owrt-remote</code><br>
nginx-конфиг HTTPS, certbot renewal hook и старые TLS override-файлы<br>
правила <code>ufw</code> для <code>80/tcp</code>, <code>443/tcp</code>, <code>8088/tcp</code>, <code>8443/tcp</code> и <code>8445/tcp</code>

<br><br>

Удалить Hub, но оставить базу роутеров:

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo env PURGE=0 sh
```

<div align="center">

Удалить дополнительно сам Xray binary:

</div>

```sh
curl -fsSL "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/vps/uninstall-vps.sh?v=$(date +%s)" | sudo env REMOVE_XRAY=1 sh
```

</details>

<details>
<summary align="center"><b> Удалить агент с OpenWrt полностью</b></summary>

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/uninstall.sh?v=$(date +%s)" | PURGE=1 sh
```

<div align="center">

Удалится:

<br><br>

<code>/usr/sbin/owrt-remote</code><br>
<code>/etc/init.d/owrt-remote</code><br>
<code>/www/cgi-bin/owrt-remote</code><br>
пункт меню LuCI<br>
rpcd ACL<br>
<code>/etc/config/owrtremote</code><br>
<code>/etc/owrt-remote/web.key</code><br>
<code>/etc/xray/owrt-remote-client.json</code>

<br><br>

Удалить только файлы панели, но оставить конфиг:

</div>

```sh
wget -O - "https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/main/uninstall.sh?v=$(date +%s)" | sh
```

</details>

---

<div align="center">

<h2> Дерево проекта</h2>

</div>

<details>
<summary align="center"><b>Открыть дерево файлов</b></summary>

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
├── package/
│   └── пакеты OpenWrt для агента и owrt-veil
├── scripts/
│   ├── router-update-manifest.py
│   │   └── генерация подписанного манифеста обновления роутера
│   └── xray-router-port-policy.py
│       └── проверка портов и транспортов Xray
└── vps/
    ├── install-vps.sh
    │   └── установка Hub, Xray, firewall и HTTPS/SNI-mux
    ├── enable-https.sh
    │   └── включение HTTPS или SNI-mux для панели и Xray
    ├── uninstall-vps.sh
    │   └── удаление Hub с VPS
    ├── owrt-remote-hub.py
    │   └── веб-панель VPS, карточки, proxy, SSH terminal
    └── owrt-remote.service
        └── systemd-сервис Hub
```

</details>

---

<div align="center">

---

<div align="center">

<h2> Лицензия</h2>

<p>
Этот проект распространяется под лицензией <b>MIT</b>.<br>
Можно использовать, копировать, изменять, публиковать и распространять проект при сохранении текста лицензии.
</p>

<a href="LICENSE">
  <img alt="MIT License" src="https://img.shields.io/badge/License-MIT-22C55E?style=for-the-badge&labelColor=111827">
</a>

</div>

---

<div align="center">

<img src="https://readme-typing-svg.demolab.com?font=JetBrains+Mono&weight=600&size=20&duration=2800&pause=800&color=00A3E0&center=true&vCenter=true&width=760&lines=OpenWrt+Remote+Hub;LuCI+%2B+SSH+through+your+own+VPS;No+direct+router+ports+exposed;Built+for+remote+router+control" alt="Typing SVG" />

<br>

<b>OWRT Hub</b> — свой VPS, свой доступ, свои роутеры под контролем.

<br><br>

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:F97316,45:7C3AED,100:00A3E0&height=120&section=footer" alt="Footer" width="100%" />

</div>

