# OWRT Hub для Android

Текущая сборка: **OWRT-Hub-Android-0.3.15-v126.apk**, Android 8.0+.

[Скачать Android APK](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v126-r10/OWRT-Hub-Android-0.3.15-v126.apk) · [Изменения 0.3.15](../CHANGES-0.3.15.md) · [Выпуск v126](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/tag/v126-r10)

Нативное приложение для своего HTTPS Hub v126. Установите поверх предыдущей
0.3.14: имя пакета, прежняя подпись и формат сохранённой сессии совместимы.
Сервер заранее не задан — укажите свой HTTPS-адрес и учётную запись Hub.

Сохранены дашборд, карта и история доступности, карточки и фотографии моделей,
управление Xray, построчная SSH-консоль, заметки, Wake-on-LAN, уведомления,
защита приложения и зашифрованное хранение сессии. Веб-интерфейсы устройств
открываются отдельным встроенным браузером инструментов.

APK Android и пакет APK для OpenWrt 25.12 — разные форматы. На телефон нужен
файл с именем `OWRT-Hub-Android-...apk`.

Это существующая тестовая линия с прежним локальным debug-ключом, не выпуск
Google Play. Ключ подписи в GitHub не публикуется. Контрольные суммы — в
[SHA256SUMS](SHA256SUMS); [0.3.14-v125](https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v125-r9/OWRT-Hub-Android-0.3.14-v125.apk)
сохраняется для отката.

```powershell
Get-FileHash .\OWRT-Hub-Android-0.3.15-v126.apk -Algorithm SHA256
```

Сборка, команды установки и ограничения — в [README Android](../README.md).
