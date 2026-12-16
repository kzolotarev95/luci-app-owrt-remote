# OWRT Hub v202-r10

- `sni-mux`: распределение трафика `443/tcp` по доменам панели и Reality в едином установщике (`vps/install.sh`, `vps/enable-https.sh`). Чужой SNI и подключения без SNI сохраняют прежний маршрут — legacy backend `10443` при наличии прежних сайтов либо камуфляж `9443` на чистой установке; панель всегда доступна по своему SNI.
- Чистка меню Veil в Hub: удалены `VEIL_COMMANDS`/`initRouterVeilCommands` и связанный HTML-блок; пункт «Открыть через Veil» переименован в «Админка через Veil».
- Очистка бэкапов Tachyon: `cleanup_router_backups` удаляет только `/root/owrt-remote-backup-before-tachyon-*`; в панели добавлен пункт «Очистка бэк».
- SSH-авторизация: операция очистки бэкапов передаёт `ssh_password` из сохранённого пароля Wake-on-LAN (`loadWolPassword`).
- Ревизионные бампы r9→r10: `PKG_RELEASE`, `panel-version`, подписанный `router-update.manifest` и `hub-release-sequence`.
