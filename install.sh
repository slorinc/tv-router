#!/bin/bash
# Idempotent installer. Run on the Pi from the project dir: sudo ./install.sh
set -euo pipefail
cd "$(dirname "$0")"

[ "$(id -u)" = 0 ] || { echo "run as root (sudo ./install.sh)"; exit 1; }

echo "==> packages"
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  wireguard-tools nftables dnsmasq python3-fastapi python3-uvicorn curl avahi-daemon >/dev/null

echo "==> files"
install -d -m 755 /opt/tvrouter /opt/tvrouter/app /opt/tvrouter/app/static /opt/tvrouter/system
install -d -m 700 /etc/tvrouter
install -m 644 app/*.py /opt/tvrouter/app/
install -m 644 app/static/* /opt/tvrouter/app/static/
install -m 644 system/tvrouter.nft system/pia-ca.rsa.4096.crt /opt/tvrouter/system/
install -m 644 system/99-tvrouter.conf /etc/sysctl.d/99-tvrouter.conf
install -m 644 system/dnsmasq-tvrouter.conf /etc/dnsmasq.d/tvrouter.conf
install -m 644 system/tvrouter-net.service system/tvrouter-web.service system/tvrouter-resources.service /etc/systemd/system/
install -m 755 tvrouter-login tvrouter-alert tvrouter-discord /usr/local/bin/
for config in lan-allow.conf alerts.env; do
  if [ ! -e "/etc/tvrouter/$config" ]; then
    source="system/$config"
    [ -f "$source" ] || source="$source.example"
    [ -f "$source" ] || { echo "missing configuration template: $source" >&2; exit 1; }
    install -m 644 "$source" "/etc/tvrouter/$config"
  fi
done
install -d /etc/systemd/system/dnsmasq.service.d
cat > /etc/systemd/system/dnsmasq.service.d/tvrouter.conf <<'UNIT'
[Unit]
After=tvrouter-net.service
Wants=tvrouter-net.service

[Service]
Restart=on-failure
RestartSec=5
ExecStopPost=/bin/sh -c '[ "$$SERVICE_RESULT" = success ] || systemd-run -q --no-block /usr/local/bin/tvrouter-alert "💥 TV router – dnsmasq (TV DHCP/DNS) stopped unexpectedly ($$SERVICE_RESULT), restarting 🔄"'
UNIT

echo "==> stable interface names (built-in -> wan0, USB dongle -> tv0)"
install -m 644 system/10-tvrouter-wan.link system/11-tvrouter-tv.link /etc/systemd/network/
install -d /etc/NetworkManager/conf.d
install -m 644 system/90-tvrouter-nm.conf /etc/NetworkManager/conf.d/90-tvrouter.conf
command -v update-initramfs >/dev/null && update-initramfs -u >/dev/null 2>&1 || true

echo "==> persistent journal"
install -d -m 2755 -g systemd-journal /var/log/journal
systemctl restart systemd-journald

echo "==> NetworkManager profiles"
WAN_MAC=$(for i in /sys/class/net/*; do
  if [ "$(basename "$(readlink -f "$i/device/driver" 2>/dev/null)")" = lan78xx ]; then cat "$i/address"; fi
done | head -1)
[ -n "$WAN_MAC" ] || { echo "built-in lan78xx NIC not found"; exit 1; }
# WAN is matched by MAC (not name) so SSH keeps working whatever the interface is called.
if ! nmcli -t -f NAME con show | grep -qx wan; then
  nmcli con add type ethernet con-name wan >/dev/null
fi
nmcli con modify wan connection.interface-name "" 802-3-ethernet.mac-address "$WAN_MAC" \
  connection.autoconnect yes connection.autoconnect-priority 100 ipv4.method auto ipv6.method auto
if ! nmcli -t -f NAME con show | grep -qx tv-lan; then
  nmcli con add type ethernet con-name tv-lan ifname tv0 >/dev/null
fi
nmcli con modify tv-lan connection.interface-name tv0 802-3-ethernet.mac-address "" \
  connection.autoconnect yes connection.autoconnect-priority 100 \
  ipv4.method manual ipv4.addresses 10.42.0.1/24 ipv4.never-default yes ipv4.gateway "" \
  ipv6.method disabled
# Drop other auto-generated ethernet profiles (e.g. "Wired connection 1") once wan is active.
if nmcli -t -f NAME con show --active | grep -qx wan; then
  nmcli -t -f NAME,TYPE con show | while IFS=: read -r name type; do
    if [ "$type" = 802-3-ethernet ] && [ "$name" != wan ] && [ "$name" != tv-lan ]; then
      nmcli con delete "$name" >/dev/null
    fi
  done
fi
nmcli general reload conf >/dev/null 2>&1 || true
nmcli con up tv-lan >/dev/null 2>&1 || echo "   (tv-lan activates when the dongle is present as tv0)"
if ! ip link show wan0 >/dev/null 2>&1; then
  echo "   NOTE: reboot required to apply interface names (wan0/tv0)"
fi

echo "==> services"
systemctl daemon-reload
systemctl enable tvrouter-net.service tvrouter-web.service tvrouter-resources.service dnsmasq.service >/dev/null
systemctl restart tvrouter-net.service
systemctl restart dnsmasq.service
systemctl restart tvrouter-web.service
systemctl restart tvrouter-resources.service

if [ ! -e /etc/tvrouter/discord-webhook ]; then
  if [ -t 0 ]; then
    /usr/local/bin/tvrouter-discord
  else
    echo "==> Discord not configured; run: ssh -t <user>@<host> 'sudo tvrouter-discord'"
  fi
fi

echo "==> done. Open http://$(hostname).local/ (or http://$(hostname -I | awk '{print $1}')/) on your phone."
