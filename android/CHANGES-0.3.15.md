# Android 0.3.15-v126

- Приложение выпущено для OWRT Hub v126; название панели и запасные подписи версии обновлены до v126.
- `versionCode=25`, имя пакета `ru.owrthub.app` и прежняя подпись сохранены. Установка поверх 0.3.14 не требует удаления приложения.
- Сохранены нативные дашборд, карточки, карта, управление Xray, SSH-консоль, заметки, Wake-on-LAN, уведомления, защита входа и зашифрованное хранение сессии.
- Выпуск не изменяет сервер, настройки роутеров, TLS и ключи Reverse Tunnel. Для работы с текущей панелью используется опубликованный Hub v126-r10.

APK Android 8.0+ публикуется отдельно от одноимённого формата пакетов OpenWrt 25.12. Это существующая тестовая линия приложения с прежней локальной debug-подписью, не выпуск Google Play. Ключ подписи не публикуется.

Установка на подключённый по USB телефон с разрешённой отладкой, PowerShell Windows 11:

```powershell
$Repo = Join-Path $env:USERPROFILE 'Documents\openwrt overlay'
$Adb = Join-Path $Repo '.test-output\android-build-tools\sdk\platform-tools\adb.exe'
Invoke-WebRequest 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v130-r2/OWRT-Hub-Android-0.3.15-v126.apk' -OutFile (Join-Path $Repo 'android\apk\OWRT-Hub-Android-0.3.15-v126.apk')
& $Adb -d install -r (Join-Path $Repo 'android\apk\OWRT-Hub-Android-0.3.15-v126.apk')
```

Откат тестовой APK с сохранением данных:

```powershell
Invoke-WebRequest 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v125-r9/OWRT-Hub-Android-0.3.14-v125.apk' -OutFile (Join-Path $Repo 'android\apk\OWRT-Hub-Android-0.3.14-v125.apk')
& $Adb -d install -r -d (Join-Path $Repo 'android\apk\OWRT-Hub-Android-0.3.14-v125.apk')
```

Сборка и проверки: Gradle assembleDebug, lintDebug, URL/TLS policy, тесты API-клиента и изолированного сервера, запуск в Android-эмуляторе. Контрольная сумма опубликованной APK находится в `android/apk/SHA256SUMS`.
