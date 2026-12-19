include $(TOPDIR)/rules.mk

PKG_NAME:=owrt-veil-c
PKG_VERSION:=1
PKG_RELEASE:=5
PKG_LICENSE:=MIT
PKG_MAINTAINER:=kzolotarev95

PKG_BUILD_DIR:=$(BUILD_DIR)/$(PKG_NAME)-$(PKG_VERSION)

include $(INCLUDE_DIR)/package.mk

define Package/owrt-veil-c
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=OWRT Veil backup management transport client (native C)
  URL:=https://github.com/kzolotarev95/luci-app-owrt-remote
  DEPENDS:=+libsodium +libgcc
  PROVIDES:=owrt-veil
  CONFLICTS:=owrt-veil
endef

define Package/owrt-veil-c/description
  Native C device-side daemon of the OWRT Veil reserve management transport.
  Wire-compatible (byte-for-byte) with the Python reference client: same frame
  format, same X25519/Ed25519/ChaCha20-Poly1305 session handshake, same
  HKDF-SHA256 key derivation and the same stream multiplexing (LuCI 1..0x7FFF,
  SSH 0x8000..0xFFFE, Tachyon 0xFFFF -> 127.0.0.1:1680). Uses libsodium for all
  cryptography; no Python runtime, so the installed footprint drops from ~18 MiB
  (Python + PyNaCl) to well under 1 MiB. Xray is never modified except for the
  authenticated restart-xray command.
endef

define Package/owrt-veil-c/conffiles
/etc/config/owrtveil
endef

# The only filesystem artifact to compile is the single C daemon. Debug symbols
# are removed by the OpenWrt toolchain strip pass (-s plus the SDK's strip step),
# and size-optimized compilation uses -Os.
define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
	$(CP) ./src/owrt-veil.c $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CFLAGS) -Os -std=c99 -D_GNU_SOURCE -s \
		-o $(PKG_BUILD_DIR)/owrt-veil $(PKG_BUILD_DIR)/owrt-veil.c -lsodium
endef

define Package/owrt-veil-c/install
	$(INSTALL_DIR) $(1)/usr/sbin
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/owrt-veil $(1)/usr/sbin/owrt-veil
	$(INSTALL_DIR) $(1)/etc/init.d
	$(INSTALL_BIN) ./files/etc/init.d/owrt-veil $(1)/etc/init.d/owrt-veil
	$(INSTALL_DIR) $(1)/etc/config
	$(INSTALL_CONF) ./files/etc/config/owrtveil $(1)/etc/config/owrtveil
endef

define Package/owrt-veil-c/postinst
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || { \
	/usr/sbin/owrt-veil gen-keys >/dev/null 2>&1 || true; \
	[ -f /etc/owrt-veil/device.key ] && chmod 0600 /etc/owrt-veil/device.key; \
	[ -f /etc/owrt-veil/device.pub ] && chmod 0644 /etc/owrt-veil/device.pub; \
	[ -e /etc/owrt-veil/hub.pub ] || : >/etc/owrt-veil/hub.pub; \
	chmod 0644 /etc/owrt-veil/hub.pub; \
	[ -f /etc/config/owrtveil ] && chmod 0600 /etc/config/owrtveil; \
}
exit 0
endef

define Package/owrt-veil-c/postrm
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || rm -rf /tmp/owrt-veil
exit 0
endef

$(eval $(call BuildPackage,owrt-veil-c))
