#!/bin/bash
# Simulates a TV with a network namespace and checks routing, DNS and isolation.
# Run on the Pi as root: sudo tests/simulate-tv.sh
# Sends the fake TV through the same policy-routing path as the real one (table 100),
# so it shows the VPN country when connected and the home IP when direct.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }

NS=tvtest
PI_TV_IP=10.42.0.1
FAKE_NET=10.42.0.128/25
PASS=0; FAIL=0

cleanup() {
  ip rule del priority 999 2>/dev/null
  ip link del vt0 2>/dev/null
  ip netns del $NS 2>/dev/null
  rm -rf /etc/netns/$NS
}
trap cleanup EXIT
cleanup

ip netns add $NS
ip link add vt0 type veth peer name vt1
ip link set vt1 netns $NS
ip addr add 10.42.0.129/25 dev vt0; ip link set vt0 up
ip -n $NS addr add 10.42.0.130/25 dev vt1
ip -n $NS link set vt1 up; ip -n $NS link set lo up
ip -n $NS route add default via 10.42.0.129
ip rule add priority 999 from $FAKE_NET iif vt0 lookup 100
mkdir -p /etc/netns/$NS; echo "nameserver 8.8.8.8" > /etc/netns/$NS/resolv.conf
sleep 2

in_tv() { ip netns exec $NS "$@"; }
check() { # check "description" command...
  local d="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "PASS  $d"; PASS=$((PASS+1)); else echo "FAIL  $d"; FAIL=$((FAIL+1)); fi
}

TV_IP=$(in_tv curl -s --max-time 10 https://ipinfo.io/ip)
PI_IP=$(curl -s --max-time 10 https://ipinfo.io/ip)
echo "TV public IP: $TV_IP"
echo "Pi public IP: $PI_IP"
STATE=$(curl -s http://127.0.0.1/api/status | python3 -c 'import json,sys;print(json.load(sys.stdin)["phase"])')
echo "Router phase: $STATE"

check "TV has internet" test -n "$TV_IP"
if [ "$STATE" = connected ]; then
  check "TV exits via VPN (differs from the Pi's home IP)" test "$TV_IP" != "$PI_IP"
else
  check "TV exits direct (same as the Pi's home IP)" test "$TV_IP" = "$PI_IP"
fi
check "TV DNS works even with hardcoded 8.8.8.8 (hijacked to the Pi)" in_tv getent hosts example.com
check "TV cannot reach the home LAN" bash -c "! ip netns exec $NS ping -c1 -W2 192.168.50.1"
check "TV cannot reach the Pi's SSH" bash -c "! ip netns exec $NS timeout 3 bash -c '</dev/tcp/$PI_TV_IP/22'"
# Hosts from /etc/tvrouter/lan-allow.conf must be reachable directly (never via wg0)
for host in $(sed 's/#.*//' /etc/tvrouter/lan-allow.conf 2>/dev/null | awk 'NF{print $1}' | grep -vE '/' ); do
  check "$host is routed directly via wan0 (not the VPN)" bash -c "ip route get $host from 10.42.0.130 iif vt0 | grep -q 'dev wan0'"
  check "TV can open $host:32400 (Plex)" in_tv bash -c "timeout 4 bash -c '</dev/tcp/$host/32400'"
done
check "No IPv6 forwarding" test "$(cat /proc/sys/net/ipv6/conf/all/forwarding)" = 0

echo "---- $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
