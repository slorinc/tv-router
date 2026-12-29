"""Router state machine: desired state (direct / VPN region) is reconciled by a single worker thread."""
import json
import logging
import os
import random
import subprocess
import threading
import time

import net
import pia

log = logging.getLogger("tvrouter")

CONF_DIR = os.environ.get("TVROUTER_CONF", "/etc/tvrouter")
STATE_FILE = f"{CONF_DIR}/state.json"
CREDS_FILE = f"{CONF_DIR}/pia.json"

TOKEN_TTL = 12 * 3600
REGIONS_TTL = 3600
HANDSHAKE_STALE = 180
CHECK_INTERVAL = 15
MAX_BACKOFF = 300
ALERT_BIN = "/usr/local/bin/tvrouter-alert"
ALERT_AFTER = 120  # seconds of continuous fallback before alerting (ignores short blips)
ALERT_REMIND = 3600
AUTH_ALERT_REPEAT = 3600
FAULT_CHECKS = 2  # consecutive failed TV-side checks before alerting


def alert(message: str) -> None:
    log.warning("ALERT: %s", message)
    try:
        subprocess.Popen([ALERT_BIN, message], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        log.exception("could not run %s", ALERT_BIN)


def _read_json(path: str) -> dict | None:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _write_json(path: str, data: dict, mode: int = 0o644) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


class Router:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self._cache_lock = threading.Lock()
        st = _read_json(STATE_FILE) or {}
        self.desired_region: str | None = st.get("region_id")
        self.phase = "connecting" if self.desired_region else "direct"  # direct | connecting | connected | fallback
        self.message = ""
        self.conn: dict | None = None  # {region_id, region_name, server_cn, peer_ip, dns, since}
        self.bypass_baseline: dict[str, int] | None = None
        self.failures = 0
        self.next_attempt = 0.0
        self._token: tuple[str, float] | None = None
        self._regions: tuple[list[dict], float] | None = None
        self.ip_info: dict | None = None
        self.ip_info_at = 0.0
        self.fail_reason = ""
        self.dns_failures = 0
        self.fb_since: float | None = None
        self.fb_alerted_at: float | None = None
        self.auth_alert_at = 0.0
        self.fault: str | None = None
        self.fault_count = 0
        self.fault_alerted = False

    # ---------- public API (called from HTTP handlers) ----------
    def start(self) -> None:
        net.ensure_policy_rule()
        net.apply_lan_allow()
        net.wg_down()
        net.set_tv_dns(net.direct_dns_servers())
        self.wake.set()
        self._boot_alert()
        threading.Thread(target=self._loop, daemon=True, name="reconcile").start()

    def _boot_alert(self) -> None:
        try:
            with open("/proc/uptime") as f:
                uptime = float(f.read().split()[0])
        except (OSError, ValueError):
            return
        flag = f"{net.RUN_DIR}/boot-alerted"  # /run is cleared on reboot, so this fires once per boot
        if uptime < 600 and not os.path.exists(flag):
            os.makedirs(net.RUN_DIR, exist_ok=True)
            open(flag, "w").close()
            vpn = self.desired_region or "direct"
            alert(f"🔌 TV router – Pi (re)booted, possible power loss. Selected: {vpn}")

    def has_credentials(self) -> bool:
        c = _read_json(CREDS_FILE)
        return bool(c and c.get("username") and c.get("password"))

    def set_credentials(self, username: str, password: str) -> None:
        token = pia.get_token(username, password)  # validates
        _write_json(CREDS_FILE, {"username": username, "password": password}, 0o600)
        with self.lock:
            self._token = (token, time.time())
        self.wake.set()

    def select(self, region_id: str | None) -> None:
        if region_id is not None:
            self._find_region(region_id)  # raises if unknown
        with self.lock:
            self.desired_region = region_id
            self.failures = 0
            self.next_attempt = 0
            _write_json(STATE_FILE, {"region_id": region_id})
            if region_id is not None:
                self.phase = "connecting"
                self.message = ""
        self.wake.set()

    def regions(self) -> list[dict]:
        out = []
        for r in self._get_regions():
            if r.get("offline") or not r.get("servers", {}).get("wg"):
                continue
            out.append({"id": r["id"], "name": r["name"], "country": r["country"],
                        "geo": r.get("geo", False)})
        return sorted(out, key=lambda r: r["name"])

    def status(self) -> dict:
        phase = self.phase
        stats = net.wg_stats()
        traffic = stats if phase == "connected" else net.tv_stats()
        bypass = None
        baseline = self.bypass_baseline
        if phase == "connected" and baseline is not None:
            counters = net.bypass_stats()
            if counters is not None and all(counters[k] >= baseline[k] for k in ("rx", "tx")):
                bypass = {k: counters[k] - baseline[k] for k in ("rx", "tx")}
            elif counters is not None and self.bypass_baseline is baseline:
                log.warning("bypass counters reset during VPN connection")
                self.bypass_baseline = None
        hs_age = None
        if stats and stats["latest_handshake"]:
            hs_age = int(time.time() - stats["latest_handshake"])
        return {
            "phase": phase,
            "message": self.message,
            "desired_region": self.desired_region,
            "connection": self.conn,
            "handshake_age": hs_age,
            "rx": traffic["rx"] if traffic is not None else 0,
            "tx": traffic["tx"] if traffic is not None else 0,
            "traffic_available": traffic is not None,
            "bypass": bypass,
            "tv_link": net.lan_link_up(),
            "credentials": self.has_credentials(),
            "public_ip": self.ip_info,
            "retry_in": max(0, int(self.next_attempt - time.time())) if phase == "fallback" else None,
        }

    def refresh_public_ip(self) -> dict | None:
        with self._cache_lock:
            src = self.conn["peer_ip"] if self.phase == "connected" and self.conn else None
        info = net.public_ip_info(src)
        with self._cache_lock:
            self.ip_info = info
            self.ip_info_at = time.time()
        return info

    # ---------- internals ----------
    def _get_regions(self) -> list[dict]:
        with self._cache_lock:
            if self._regions and time.time() - self._regions[1] < REGIONS_TTL:
                return self._regions[0]
        regions = pia.get_regions()
        with self._cache_lock:
            self._regions = (regions, time.time())
        return regions

    def _find_region(self, region_id: str) -> dict:
        for r in self._get_regions():
            if r["id"] == region_id:
                return r
        raise ValueError(f"Unknown region {region_id}")

    def _get_token(self, force: bool = False) -> str:
        if not force and self._token and time.time() - self._token[1] < TOKEN_TTL:
            return self._token[0]
        creds = _read_json(CREDS_FILE)
        if not creds:
            raise pia.AuthError("PIA credentials not set")
        token = pia.get_token(creds["username"], creds["password"])
        self._token = (token, time.time())
        return token

    def _loop(self) -> None:
        while True:
            wait = CHECK_INTERVAL
            if self.phase == "fallback":
                wait = max(0.5, min(CHECK_INTERVAL, self.next_attempt - time.time()))
            self.wake.wait(timeout=wait)
            self.wake.clear()
            try:
                with self.lock:
                    self._reconcile()
            except Exception:
                log.exception("reconcile failed")

    def _go_direct(self, phase: str, message: str = "") -> None:
        net.wg_down()
        net.set_tv_dns(net.direct_dns_servers())
        self.conn = None
        self.bypass_baseline = None
        self.phase = phase
        self.message = message
        self.ip_info = None

    def _reconcile(self) -> None:
        self._check_tv_side()
        self._reconcile_vpn()
        self._check_vpn_alerts()

    def _check_tv_side(self) -> None:
        fault = net.tv_side_fault()
        if fault:
            net.heal_tv_side(fault)
            fault = net.tv_side_fault()
        if not fault:
            if self.fault_alerted:
                alert("📺✅ TV router – TV network is OK again")
            self.fault, self.fault_count, self.fault_alerted = None, 0, False
            return
        self.fault_count = self.fault_count + 1 if fault == self.fault else 1
        self.fault = fault
        if self.fault_count >= FAULT_CHECKS and not self.fault_alerted:
            alert(f"📺❌ TV router – TV network problem: {fault}")
            self.fault_alerted = True

    def _check_vpn_alerts(self) -> None:
        now = time.time()
        if self.phase == "fallback":
            if self.fb_since is None:
                self.fb_since = now
            down = now - self.fb_since
            if down >= ALERT_AFTER and (self.fb_alerted_at is None
                                        or now - self.fb_alerted_at >= ALERT_REMIND):
                first = self.fb_alerted_at is None
                head = "🚨 TV router – VPN down" if first else f"🚨 TV router – VPN STILL down ({int(down // 60)} min)"
                alert(f"{head}: {self.fail_reason}. TV is on DIRECT internet 🔓")
                self.fb_alerted_at = now
        elif self.phase in ("connected", "direct"):
            if self.fb_alerted_at is not None and self.phase == "connected":
                mins = int((now - (self.fb_since or now)) // 60)
                name = self.conn["region_name"] if self.conn else "VPN"
                alert(f"✅ TV router – VPN restored 🔒 ({name}) after {mins} min")
            self.fb_since = None
            self.fb_alerted_at = None

    def _reconcile_vpn(self) -> None:
        if self.desired_region is None:
            if self.phase != "direct" or net.wg_exists():
                log.info("switching to direct")
                self._go_direct("direct")
            return

        connected_ok = (
            self.phase == "connected"
            and self.conn
            and self.conn["region_id"] == self.desired_region
            and net.wg_exists()
        )
        if connected_ok:
            stats = net.wg_stats()
            age = time.time() - (stats["latest_handshake"] if stats else 0)
            if stats and stats["latest_handshake"] and age < HANDSHAKE_STALE:
                if not self._check_tunnel_dns():
                    log.warning("no DNS through the tunnel, falling back to direct")
                    self._fail("DNS stopped working through the VPN")
                return
            log.warning("handshake stale (%ss), falling back to direct", int(age))
            self._fail("VPN tunnel stopped responding")
            return

        if time.time() < self.next_attempt:
            return
        self._connect(self.desired_region)

    @staticmethod
    def _working_dns(candidates: list[str]) -> list[str]:
        return [d for d in candidates if net.dns_probe(d)][:2]

    def _check_tunnel_dns(self) -> bool:
        """False if DNS through the tunnel has been dead for two consecutive checks."""
        if any(net.dns_probe(d) for d in self.conn["dns"]):
            self.dns_failures = 0
            return True
        working = self._working_dns(self.conn["dns_all"])
        if working:
            log.warning("tunnel DNS switched to %s", working)
            self.conn["dns"] = working
            net.set_tv_dns(working)
            self.dns_failures = 0
            return True
        self.dns_failures += 1
        return self.dns_failures < 2

    def _fail(self, message: str) -> None:
        self.fail_reason = message
        self.failures += 1
        backoff = min(MAX_BACKOFF, 10 * 2 ** (self.failures - 1))
        self.next_attempt = time.time() + backoff
        self._go_direct("fallback", f"{message} — using direct internet, retrying in {backoff}s")

    def _connect(self, region_id: str) -> None:
        self.phase = "connecting"
        self.message = ""
        try:
            region = self._find_region(region_id)
            servers = list(region["servers"]["wg"])
            random.shuffle(servers)
            priv, pub = pia.gen_keypair()
            info, server, last_err = None, None, None
            for server in servers[:3]:
                try:
                    try:
                        info = pia.add_key(server["ip"], server["cn"], self._get_token(), pub)
                    except pia.AuthError:
                        info = pia.add_key(server["ip"], server["cn"], self._get_token(force=True), pub)
                    break
                except pia.PIAError as e:
                    log.warning("server %s failed: %s", server["cn"], e)
                    last_err = e
            if not info:
                raise last_err or pia.PIAError("no servers available")

            pia_dns = info.get("dns_servers") or ["10.0.0.243"]
            tunnel_dns = pia_dns + [d for d in net.TUNNEL_FALLBACK_DNS if d not in pia_dns]
            net.wg_up(priv, info["peer_ip"], info["server_key"], info["server_ip"],
                      int(info["server_port"]), tunnel_dns)
            for _ in range(5):
                if net.ping_via_wg(pia_dns[0]):
                    break
            stats = net.wg_stats()
            if not stats or not stats["latest_handshake"]:
                raise pia.PIAError(f"no WireGuard handshake with {server['cn']}")

            dns = self._working_dns(tunnel_dns)
            if not dns:
                raise pia.PIAError(f"no DNS server answers through the tunnel ({server['cn']})")
            if dns[0] not in pia_dns:
                log.warning("PIA DNS of %s not answering, using %s through the tunnel", server["cn"], dns)
            net.route_tv_via_vpn()
            net.set_tv_dns(dns)
            self.bypass_baseline = net.bypass_stats()
            self.conn = {
                "region_id": region_id,
                "region_name": region["name"],
                "country": region["country"],
                "server_cn": server["cn"],
                "peer_ip": info["peer_ip"],
                "dns": dns,
                "dns_all": tunnel_dns,
                "since": int(time.time()),
            }
            self.phase = "connected"
            self.message = ""
            self.failures = 0
            self.dns_failures = 0
            self.ip_info = None
            log.info("connected to %s via %s", region["name"], server["cn"])
            threading.Thread(target=self.refresh_public_ip, daemon=True).start()
        except Exception as e:  # noqa: BLE001 - any failure → fallback
            log.error("connect to %s failed: %s", region_id, e)
            if isinstance(e, pia.AuthError) and time.time() - self.auth_alert_at >= AUTH_ALERT_REPEAT:
                self.auth_alert_at = time.time()
                alert("🔑 TV router – PIA login rejected. Run: ssh -t <user>@<host> tvrouter-login")
            self._fail(str(e))
