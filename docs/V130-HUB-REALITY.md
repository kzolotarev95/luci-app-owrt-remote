# OWRT Hub с Reality (появилось в v130, входит в линию 201)

Транспорт Reality появился в релизе v130 и перенесён в текущую линию **201-2** без
изменений; имя файла сохранено, чтобы не ломать внешние ссылки. Актуальная
нумерация линии — [RELEASE-v201-r2.md](RELEASE-v201-r2.md).

Для новой установки нужны два DNS-имени, указывающих на VPS, и доступные извне TCP 80 и 443. В примерах панель использует `hub.example.net`, а Reality — `status.example.net`. Установщик получает сертификаты по HTTP-01.

В защищённом `/etc/owrt-remote/hub.env` задайте параметры до запуска Hub.

```dotenv
OWRT_REMOTE_BIND=127.0.0.1
OWRT_REMOTE_REVERSE_TRANSPORT=reality
OWRT_REMOTE_REALITY_SNI=status.example.net
OWRT_REMOTE_REALITY_PRIVATE_KEY=<private-key>
OWRT_REMOTE_REALITY_PUBLIC_KEY=<matching-public-key>
OWRT_REMOTE_REALITY_SHORT_ID=<hex-short-id>
```

Запустите установщик из рассматриваемой ревизии со значением `OWRT_REMOTE_REALITY_SNI` в окружении. Для ручной настройки HTTPS укажите оба имени.

```sh
sudo /opt/owrt-remote/enable-https.sh hub.example.net status.example.net
```

Панель доступна через nginx на 443, внутри VPS она слушает `127.0.0.1:8088`. nginx направляет SNI панели на `127.0.0.1:8444`. Как и на эталоне, передача PROXY protocol выключена. При прямом подключении через SNI-mux HTTP-сервер nginx получает loopback-адрес. Входящий `X-Forwarded-For` заменяется адресом, который видит nginx. Профили Reality подключаются к публичному порту 443. Xray слушает `127.0.0.1:8443`, а HTTPS-сайт статуса — `127.0.0.1:9443`.

Существующие профили сохраняют выбранный транспорт и порт. Для оставшихся профилей Reverse TLS сохраняйте правила доступа к их портам. Установка HTTPS без имени Reality использует обычный режим TLS.

При переходе с ручной конфигурации сохраните текущие конфиги nginx, systemd и Xray. Отключите прежние блоки nginx, которые используют этот же `stream` или эти же порты, перед запуском скрипта. Перед переключением проверьте, что действующий Reality-слушатель Xray принимает обычный TCP без PROXY protocol. Для отката восстановите конфиги и перезапустите соответствующие службы.
