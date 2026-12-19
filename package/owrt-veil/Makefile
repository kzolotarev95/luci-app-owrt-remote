include $(TOPDIR)/rules.mk

PKG_NAME:=owrt-veil
PKG_VERSION:=1
PKG_RELEASE:=4
PKG_LICENSE:=MIT
PKG_MAINTAINER:=kzolotarev95
PKGARCH:=all

include $(INCLUDE_DIR)/package.mk

define Package/owrt-veil
  PKGARCH:=all
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=OWRT Veil backup management transport client
  URL:=https://github.com/kzolotarev95/luci-app-owrt-remote
  DEPENDS:=+python3-light +python3-pynacl
endef

define Package/owrt-veil/description
  Device-side daemon of the OWRT Veil reserve management transport. Keeps SSH
  and LuCI reachable through the Veil gateway when the primary Xray transport
  is unavailable. Uses only X25519, Ed25519 and ChaCha20-Poly1305 (AEAD) via
  python3-pynacl (libsodium); HKDF-SHA256 is composed from stdlib HMAC-SHA256.
  No custom cryptography. Xray is never modified by this package except for the
  authenticated restart-xray command.
endef

define Package/owrt-veil/conffiles
/etc/config/owrtveil
endef

# The package is self-contained under root/ (scripts plus the bundled veil
# Python module). There are no separately maintained runtime copies.
define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
endef

define Build/Configure
endef

define Build/Compile
endef

define Package/owrt-veil/install
	$(CP) ./root/. $(1)/
endef

define Package/owrt-veil/postinst
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || /bin/sh /usr/lib/owrt-veil/package.sh configure
endef

define Package/owrt-veil/postrm
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || { \
	rm -rf /tmp/owrt-veil; \
}
exit 0
endef

$(eval $(call BuildPackage,owrt-veil))
