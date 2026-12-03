# OWRT Hub v130-r2

Пакетная ревизия v130 (интерфейс и панель остаются v130). Исправляет публикацию подписанных релизных артефактов.

## Причина ревизии

Тег `v130` был создан на коммите, где `vps/hub-release-sequence = 1260017`. Гейт `scripts/check-security-publication.py` требует для пакета 130-1 значение sequence не ниже `1300001`, поэтому оба релизных workflow — «OpenWrt IPK and APK» и «Signed Hub release» — завершались ошибкой ещё до сборки артефактов. Тег `v130` не переносился и остаётся на исходном коммите.

## Изменения

- `vps/hub-release-sequence`: `1260017` → `1300002` (покрывает пакетную ревизию 130-2).
- `package/luci-app-owrt-remote/Makefile`: `PKG_RELEASE` → `2`.
- `vps/owrt-remote-hub.py`: `HUB_PACKAGE_RELEASE` → `2`.
- `files/usr/share/owrt-remote/panel-version`: «130 2».
- Пересобран `router-update.manifest` (25 файлов) и обновлён пин `HUB_ROUTER_MANIFEST_SHA256`.
- Синхронизированы проверки версий (`tests/test_v126_tls_default.py`).

## Проверки

Перед публикацией подтверждаются: подпись `router-update.manifest.sig` доверенным ключом канала, все 25 хешей манифеста, совпадение SHA256 манифеста с пином Hub, `check-security-publication.py` и релизные проверки (`tls-defaults`). Полный прогон сборки IPK/APK и подпись Hub выполняются релизными workflow после создания тега `v130-r2`.
