#!/usr/bin/env python3
"""Live traffic monitor for the TV router. Run on the Pi: tests/monitor.py [seconds] [interval]"""
import json
import subprocess
import sys
import time
import urllib.request

DURATION = int(sys.argv[1]) if len(sys.argv) > 1 else 60
INTERVAL = int(sys.argv[2]) if len(sys.argv) > 2 else 5
IFACES = ["tv0", "wg0", "wan0"]


def rd(path):
    try:
        with open(path) as f:
            return int(f.read())
    except (OSError, ValueError):
        return 0


def counters(iface):
    base = f"/sys/class/net/{iface}/statistics"
    return rd(f"{base}/rx_bytes"), rd(f"{base}/tx_bytes"), rd(f"{base}/rx_errors")


def cpu():
    fields = list(map(int, open("/proc/stat").readline().split()[1:]))
    return fields[3] + fields[4], sum(fields)


def link_speed():
    out = subprocess.run(["ethtool", "tv0"], capture_output=True, text=True).stdout
    return next((l.split(":", 1)[1].strip() for l in out.splitlines() if l.strip().startswith("Speed")), "?")


prev = {i: counters(i) for i in IFACES}
prev_cpu, prev_t = cpu(), time.time()
print(f"{'state':12} {'toTV':>9} {'fromTV':>8} {'wg0 dn':>8} {'wg0 up':>7} {'wan dn':>8} {'wan up':>7} {'rxerr':>7} {'cpu':>5}  link")
for _ in range(DURATION // INTERVAL):
    time.sleep(INTERVAL)
    now = {i: counters(i) for i in IFACES}
    c, t = cpu(), time.time()
    dt = t - prev_t
    mbit = lambda i, k: (now[i][k] - prev[i][k]) * 8 / 1e6 / dt
    busy = 100 * (1 - (c[0] - prev_cpu[0]) / max(1, c[1] - prev_cpu[1]))
    st = json.load(urllib.request.urlopen("http://127.0.0.1/api/status"))
    state = f"{st['phase']}/{st['handshake_age']}s"
    print(f"{state:12} {mbit('tv0', 1):7.1f}Mb {mbit('tv0', 0):6.1f}Mb {mbit('wg0', 0):6.1f}Mb {mbit('wg0', 1):5.1f}Mb "
          f"{mbit('wan0', 0):6.1f}Mb {mbit('wan0', 1):5.1f}Mb {now['tv0'][2]:7d} {busy:4.0f}%  {link_speed()}", flush=True)
    prev, prev_cpu, prev_t = now, c, t
