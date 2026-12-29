"""Linux networking helpers (ip / wg / dnsmasq). Must run as root."""
import ipaddress
import json
import logging
import os
import socket
import struct
import subprocess

log = logging.getLogger("tvrouter.net")
WAN_IF = os.environ.get("WAN_IF", "wan0")
LAN_IF = os.environ.get("LAN_IF", "tv0")
TV_NET = os.environ.get("TV_NET", "10.42.0.0/24")
LAN_ALLOW_FILE = os.environ.get("LAN_ALLOW_FILE", "/etc/tvrouter/lan-allow.conf")
WG_IF = "wg0"
TV_TABLE = "100"
SVT_RULE_PRIO = "990"
SVT_MARK = "0x535654"
TV_RULE_PRIO = "1000"
WG_SRC_RULE_PRIO = "1001"
RUN_DIR = "/run/tvrouter"
DNS_FILE = f"{RUN_DIR}/dns-servers.conf"
FALLBACK_DNS = ["1.1.1.1", "9.9.9.9"]
# Public resolvers used through the tunnel when PIA's own DNS server doesn't answer
TUNNEL_FALLBACK_DNS = ["1.1.1.1", "9.9.9.9"]
SVT_DOMAINS = ("svt.se", "svtplay.se", "svtstatic.se",
               "svt-vod-3n.akamaized.net", "svt-vod-10t.akamaized.net")


def run(*cmd: str, check: bool = True, input: str | None = None) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, input=input)
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {res.stderr.strip()}")
    return res.stdout


def ensure_policy_rule() -> None:
    """Forwarded TV traffic consults table 100 first; empty table falls through to main (direct)."""
    os.makedirs(RUN_DIR, exist_ok=True)
    rules = run("ip", "-4", "rule", "show", "priority", SVT_RULE_PRIO)
    if not rules.strip():
        run("ip", "-4", "rule", "add", "priority", SVT_RULE_PRIO,
            "from", TV_NET, "iif", LAN_IF, "fwmark", SVT_MARK, "lookup", "main")
    elif not all(part in rules for part in
                 (f"from {TV_NET}", f"iif {LAN_IF}", f"fwmark {SVT_MARK}", "lookup main")):
        raise RuntimeError(f"routing priority {SVT_RULE_PRIO} is already in use: {rules.strip()}")
    rules = run("ip", "-4", "rule", "show", "priority", TV_RULE_PRIO)
    if "lookup" not in rules:
        run("ip", "-4", "rule", "add", "priority", TV_RULE_PRIO,
            "from", TV_NET, "iif", LAN_IF, "lookup", TV_TABLE)


def wg_exists() -> bool:
    return subprocess.run(["ip", "link", "show", WG_IF], capture_output=True).returncode == 0


def wg_up(private_key: str, peer_ip: str, server_key: str, server_ip: str,
          server_port: int, dns: list[str]) -> None:
    wg_down()
    os.makedirs(RUN_DIR, exist_ok=True)
    key_path = f"{RUN_DIR}/wg.key"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(private_key)
    run("ip", "link", "add", WG_IF, "type", "wireguard")
    run("wg", "set", WG_IF, "private-key", key_path,
        "peer", server_key, "endpoint", f"{server_ip}:{server_port}",
        "allowed-ips", "0.0.0.0/0", "persistent-keepalive", "25")
    run("ip", "addr", "add", f"{peer_ip}/32", "dev", WG_IF)
    run("ip", "link", "set", "mtu", "1420", "up", "dev", WG_IF)
    for d in dns:
        run("ip", "route", "replace", f"{d}/32", "dev", WG_IF)
    # Lets the Pi itself send traffic through the tunnel by binding to peer_ip (public IP checks).
    run("ip", "-4", "rule", "add", "priority", WG_SRC_RULE_PRIO, "from", peer_ip, "lookup", TV_TABLE)


def lan_allow_hosts() -> list[ipaddress.IPv4Network]:
    """Home-LAN hosts/subnets the TV may reach directly. One IPv4 address or CIDR per line."""
    nets: list[ipaddress.IPv4Network] = []
    try:
        with open(LAN_ALLOW_FILE) as f:
            lines = [ln.split("#", 1)[0].strip() for ln in f]
    except OSError:
        return nets
    for ln in filter(None, lines):
        try:
            net = ipaddress.ip_network(ln, strict=False)
        except ValueError:
            log.error("lan-allow: ignoring invalid entry %r", ln)
            continue
        if net.version != 4 or not net.is_private or net.prefixlen < 16:
            log.error("lan-allow: ignoring %r (must be a private IPv4 address or a /16-/32 subnet)", ln)
            continue
        nets.append(net)
    return nets


def lan_routes() -> None:
    """Send allowed LAN hosts out the WAN port, whatever the VPN state, via table 100."""
    gateway, subnet = None, None
    for line in run("ip", "-4", "route", "show", "dev", WAN_IF, check=False).splitlines():
        parts = line.split()
        if parts[:1] == ["default"] and "via" in parts:
            gateway = parts[parts.index("via") + 1]
        elif "scope" in parts and "link" in parts:
            subnet = ipaddress.ip_network(parts[0], strict=False)
    for target in lan_allow_hosts():
        cmd = ["ip", "route", "replace", str(target), "table", TV_TABLE, "dev", WAN_IF]
        if gateway and not (subnet and target.subnet_of(subnet)):
            cmd[6:6] = ["via", gateway]
            cmd += ["onlink"]
        run(*cmd, check=False)


def apply_lan_allow() -> None:
    targets = lan_allow_hosts()
    run("nft", "flush", "set", "inet", "tvrouter", "lan_allow", check=False)
    if targets:
        run("nft", "add", "element", "inet", "tvrouter", "lan_allow",
            "{ " + ", ".join(str(t) for t in targets) + " }", check=False)
    lan_routes()


def wg_down() -> None:
    run("ip", "route", "flush", "table", TV_TABLE, check=False)
    lan_routes()
    while subprocess.run(["ip", "-4", "rule", "del", "priority", WG_SRC_RULE_PRIO],
                         capture_output=True).returncode == 0:
        pass
    if wg_exists():
        run("ip", "link", "del", WG_IF, check=False)


def route_tv_via_vpn() -> None:
    run("ip", "route", "replace", "default", "dev", WG_IF, "table", TV_TABLE)


def wg_stats() -> dict | None:
    if not wg_exists():
        return None
    lines = run("wg", "show", WG_IF, "dump", check=False).strip().splitlines()
    if len(lines) < 2:
        return None
    f = lines[1].split("\t")
    return {"endpoint": f[2], "latest_handshake": int(f[4]), "rx": int(f[5]), "tx": int(f[6])}


def tv_stats() -> dict[str, int] | None:
    """TV download is transmitted by the Pi; upload is received from the TV."""
    try:
        with open(f"/sys/class/net/{LAN_IF}/statistics/tx_bytes") as f:
            rx = int(f.read())
        with open(f"/sys/class/net/{LAN_IF}/statistics/rx_bytes") as f:
            tx = int(f.read())
    except (OSError, ValueError):
        log.warning("could not read %s traffic counters", LAN_IF, exc_info=True)
        return None
    return {"rx": rx, "tx": tx}


def bypass_stats() -> dict[str, int] | None:
    """Bytes forwarded directly between the TV and WAN, including allowed LAN hosts."""
    try:
        data = json.loads(run("nft", "-j", "list", "counters", "table", "inet", "tvrouter"))
        counters = {entry["counter"]["name"]: entry["counter"]["bytes"]
                    for entry in data["nftables"] if "counter" in entry}
        rx, tx = counters["bypass_rx"], counters["bypass_tx"]
        if type(rx) is not int or type(tx) is not int or rx < 0 or tx < 0:
            raise ValueError("invalid bypass counter values")
        return {"rx": rx, "tx": tx}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        log.warning("could not read bypass traffic counters", exc_info=True)
        return None


def ping_via_wg(host: str) -> bool:
    return subprocess.run(["ping", "-c", "1", "-W", "2", "-I", WG_IF, host],
                          capture_output=True).returncode == 0


def direct_dns_servers() -> list[str]:
    servers = []
    try:
        with open("/etc/resolv.conf") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver" and ":" not in parts[1] \
                        and not parts[1].startswith("127."):
                    servers.append(parts[1])
    except OSError:
        pass
    return servers or FALLBACK_DNS


def dns_probe(server: str, timeout: float = 2.0) -> bool:
    """True if `server` answers an A query for example.com with at least one record."""
    query = struct.pack(">HHHHHH", 0x5442, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00\x00\x01\x00\x01"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(query, (server, 53))
        data, _ = sock.recvfrom(512)
    except OSError:
        return False
    finally:
        sock.close()
    return (len(data) >= 12 and data[:2] == query[:2] and data[3] & 15 == 0
            and struct.unpack(">H", data[6:8])[0] > 0)


def set_tv_dns(servers: list[str]) -> None:
    os.makedirs(RUN_DIR, exist_ok=True)
    content = "".join(f"server={s}\n" for s in servers)
    domains = "/".join(SVT_DOMAINS)
    content += "".join(f"server=/{domains}/{s}@{WAN_IF}\n" for s in direct_dns_servers())
    try:
        with open(DNS_FILE) as f:
            if f.read() == content:
                return
    except OSError:
        pass
    with open(DNS_FILE, "w") as f:
        f.write(content)
    # SIGHUP makes dnsmasq re-read servers-file and flush its cache.
    run("systemctl", "kill", "-s", "HUP", "dnsmasq", check=False)


def _fetch_json(url: str, source_ip: str | None) -> dict | None:
    cmd = ["curl", "-s", "--max-time", "8"]
    if source_ip:
        cmd += ["--interface", source_ip]
    res = subprocess.run(cmd + [url], capture_output=True, text=True)
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def public_ip_info(source_ip: str | None = None) -> dict | None:
    """Public IP + location. ipinfo.io rate-limits shared VPN exits, so ipwho.is is the fallback."""
    d = _fetch_json("https://ipinfo.io/json", source_ip)
    if d and d.get("ip"):
        return {k: d.get(k) for k in ("ip", "city", "region", "country", "org")}
    d = _fetch_json("https://ipwho.is/", source_ip)
    if d and d.get("success") and d.get("ip"):
        return {"ip": d["ip"], "city": d.get("city"), "region": d.get("region"),
                "country": d.get("country_code"), "org": (d.get("connection") or {}).get("org")}
    return None


def tv_side_fault() -> str | None:
    """Returns a description if DHCP/DNS for the TV can't work right now, else None."""
    if not os.path.exists(f"/sys/class/net/{LAN_IF}"):
        return f"USB dongle ({LAN_IF}) not found"
    if "10.42.0.1/" not in run("ip", "-4", "-o", "addr", "show", "dev", LAN_IF, check=False):
        return f"{LAN_IF} has no 10.42.0.1 address"
    if subprocess.run(["systemctl", "is-active", "--quiet", "dnsmasq"]).returncode != 0:
        return "dnsmasq (DHCP/DNS) is not running"
    return None


def heal_tv_side(fault: str) -> None:
    if "no 10.42.0.1" in fault:
        run("nmcli", "con", "up", "tv-lan", check=False)
    elif "dnsmasq" in fault:
        run("systemctl", "restart", "dnsmasq", check=False)


def lan_link_up() -> bool:
    try:
        with open(f"/sys/class/net/{LAN_IF}/carrier") as f:
            return f.read().strip() == "1"
    except OSError:
        return False
