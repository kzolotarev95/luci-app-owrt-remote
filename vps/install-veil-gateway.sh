#!/bin/sh
# Install the Gateway matching the v202-r8 enrollment API.
set -eu

[ "$(id -u)" -eq 0 ] || { echo 'Run as root.' >&2; exit 1; }
service=owrt-veil-gateway.service
endpoint=http://127.0.0.1:8098/api/enrollment
prefix=/opt/owrt-veil
unit=/etc/systemd/system/$service
state=/var/lib/owrt-veil
base=https://raw.githubusercontent.com/kzolotarev95/luci-app-owrt-remote/17c282a70ad2d883d9491f8dc2ed0a954415d855
if [ "$(systemctl show -p LoadState --value "$service")" != not-found ] || [ -e "$prefix" ]; then
    if systemctl is-active --quiet "$service" &&
        curl -fsS --max-time 5 "$endpoint" >/dev/null; then
        echo 'Veil Gateway already active.'
        exit 0
    fi
    echo 'Existing Gateway needs inspection. Check systemctl status owrt-veil-gateway.' >&2
    exit 1
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/veil"
for file in owrt-veil-gateway.py owrt-veil-run.sh owrt-veil-gateway.service; do
    curl -fsSL --max-time 60 "$base/vps/$file" -o "$tmp/$file"
done
for file in __init__.py crypto.py frames.py handshake.py session.py; do
    curl -fsSL --max-time 60 "$base/veil/$file" -o "$tmp/veil/$file"
done
if ! /usr/bin/python3 -c 'import cryptography' >/dev/null 2>&1; then
    apt-get update
    apt-get install -y python3-cryptography
fi
PYTHONPATH="$tmp" /usr/bin/python3 "$tmp/owrt-veil-gateway.py" --help >/dev/null

install -d -m 0755 "$prefix" "$prefix/veil"
install -d -m 0700 "$state"
install -m 0755 "$tmp/owrt-veil-gateway.py" "$tmp/owrt-veil-run.sh" "$prefix/"
install -m 0644 "$tmp"/veil/*.py "$prefix/veil/"
install -m 0644 "$tmp/$service" "$unit"
if systemctl daemon-reload && systemctl enable --now "$service" &&
    curl -fsS --retry 5 --retry-connrefused --retry-delay 1 --max-time 5 "$endpoint" >/dev/null; then
    echo 'Veil Gateway ready. Router transport: TCP 8446.'
else
    journalctl -u "$service" -n 25 --no-pager || true
    systemctl disable --now "$service" || true
    rm -f "$unit" "$prefix/owrt-veil-gateway.py" "$prefix/owrt-veil-run.sh" "$prefix/veil/"*.py
    rmdir "$prefix/veil" "$prefix" 2>/dev/null || true
    systemctl daemon-reload || true
    exit 1
fi
