# TV Router: Raspberry Pi 3 B+ with PIA WireGuard and a phone web UI

Turns a Raspberry Pi into a small router for a TV. The TV's traffic goes through a PIA WireGuard tunnel to the country you pick on your phone. Everything else on your network is unaffected.

```mermaid
flowchart LR
    TV["TV"]
    Phone["Phone on home LAN"]
    Home["Home router<br/>192.168.50.0/24 (example)"]
    Internet["Internet"]
    PIA["PIA WireGuard server"]

    subgraph Pi["Raspberry Pi 3 B+"]
        TVPort["tv0: USB Ethernet<br/>10.42.0.1/24, DHCP server"]
        Routing["Policy routing"]
        Tunnel["wg0: WireGuard"]
        WAN["wan0: built-in Ethernet<br/>DHCP client"]
        UI["Web UI<br/>pi-hostname.local"]
    end

    TV --> TVPort --> Routing
    Routing -->|Direct / fallback| WAN
    Routing -->|VPN| Tunnel -->|Encrypted traffic| WAN
    WAN --> Home --> Internet
    Internet -.->|WireGuard tunnel| PIA
    Phone -->|HTTP over home LAN| UI
```

A true layer-2 bridge can't send traffic through a VPN. So the TV side is its own small routed subnet (`10.42.0.0/24`) with NAT, and the TV just sees "a router".

**Contents:** [Environment](#environment) · [Usage](#usage) · [Local network access (Plex)](#local-network-access-plex) · [Alerts](#alerts) · [Install](#install-and-update) · [How it works](#how-it-works) · [Repo layout](#repo-layout) · [Files on the Pi](#files-on-the-pi) · [HTTP API](#http-api) · [Testing](#testing) · [Operations](#operations) · [Troubleshooting](#troubleshooting) · [Security](#security-notes) · [Limitations](#limitations)

## Environment

| | |
|---|---|
| Raspberry Pi | Raspberry Pi 3 B+ or equivalent hardware |
| TV-side adapter | Amazon Basics USB 3.0 to 10/100/1000 Gigabit Ethernet Internet Adapter |
| Tested TV | LG OLED55B7V |
| OS | Raspberry Pi OS Lite (64-bit) installed (Debian 13 "trixie"), NetworkManager, systemd 257 |
| Access | SSH as the user configured for your Pi (with sudo access) |
| Software | Python 3.13 with the Debian packages `python3-fastapi` and `python3-uvicorn` (no pip/venv), `wireguard-tools`, `nftables`, `dnsmasq`, `avahi-daemon`, `curl` |

The installer currently identifies the Raspberry Pi 3 B+'s built-in WAN interface by its `lan78xx` driver; other Pi models may need interface-rule adjustments.

## Usage

Open **http://<pi-hostname>.local/** (or `http://<pi-ip>/`) on your phone, on the home Wi-Fi.

- Tap a location to connect. The search box matches country or city. ★ marks favorites, which are stored in the phone's browser.
- **Direct (no VPN)** sends the TV straight to the internet.
- **Check IP** shows the public IP and location the Pi sees through the tunnel, which confirms the VPN is working.
- The status card shows the state, server, handshake age and traffic. It also says "TV cable not connected" when the dongle has no link.
- Download/upload totals are shown in every mode. With VPN connected they remain WireGuard tunnel totals;
  direct, connecting and fallback modes show **TV link totals** from `tv0`, not all Pi/WAN traffic.
  TV link totals are since interface activation, include local/Plex traffic and earlier VPN traffic, and are not
  reset on a mode change. Current download/upload throughput is calculated from successive samples about three
  seconds apart, using the same traffic source as the totals; it appears after the second sample. VPN throughput
  excludes traffic bypassing the tunnel. While connected, parenthesized bypass totals and rates show TV traffic
  forwarded directly through `wan0`, including allowed LAN hosts such as Plex; totals start at the current VPN
  connection. TV link throughput in other modes includes local traffic. Missing counters show "Traffic unavailable"
  or "bypass unavailable" rather than a measured zero.
- "Change PIA login" updates the stored credentials.
- Tip: "Add to Home Screen" on the phone makes it behave like an app.

On the TV, set the network to **automatic (DHCP)**. The Pi hands out an address, gateway and DNS, so nothing needs to be configured by hand.

### Behavior you should know

- **Fallback to direct (by design):** if the VPN can't connect, or the tunnel stops responding, the TV is switched to direct internet and the UI shows an orange "VPN down – direct internet" status. The router keeps retrying in the background (10 s, 20 s, 40 s… up to 5 min between attempts). When a retry succeeds, the TV goes back through the VPN.
- **Brief direct window while connecting:** while a connection is being established, for example after a reboot or when switching countries, the TV uses the normal connection. Streaming services could see your real IP during these few seconds.
- **Persistence:** the selected location survives reboots and reconnects automatically at boot.
- **Only the TV uses the VPN.** The Pi itself (SSH, web UI, PIA API calls) always uses the home network, so it stays reachable.
- **SVT bypass:** SVT domains observed on the TV are resolved through the home DNS and their IPv4 addresses are routed via the home connection. This requires a Swedish home IP for Sweden-only content. CDN addresses may be shared, so some unrelated traffic to the same IPs may also bypass the VPN; new SVT CDN hostnames may need to be added. Restart SVT (or the TV if necessary) after installing or restarting the firewall so cached addresses are looked up again.
- **Exit IPs vary:** PIA uses a pool, so the public IP can change between checks in the same country.

## Local network access (Plex)

The TV can reach selected devices on your home LAN **directly, never through the VPN**. Add only the devices it needs to the allowlist; everything else on the home LAN stays blocked for the TV.

- The allowlist is `/etc/tvrouter/lan-allow.conf` (example: `system/lan-allow.conf.example`), one private IPv4 address or CIDR (`/16` or smaller) per line, `#` comments allowed. For example, replace this sample address with your Plex server's reserved LAN address:
  ```
  192.168.50.20   # Plex server
  ```
  Apply changes with `sudo systemctl restart tvrouter-web` (reconnects the VPN in a few seconds). The installer only creates this file if it doesn't exist, so your edits survive updates. A local `system/lan-allow.conf` overrides the generic example during a fresh install and is ignored by Git.
- How it works: the controller loads the list into the nftables set `lan_allow` (an accept rule that sits before the "drop private ranges" rule) and adds a host route per entry in routing table 100 (for example, `192.168.50.20 dev wan0`). That route stays in place in every state (VPN up, direct, fallback). NAT makes the Plex server see the Pi's home-LAN address as the client, so the Plex machine needs no routing changes.
- **Plex specifics:**
  - Automatic server discovery (GDM broadcast) doesn't cross subnets. Sign in to the Plex app with your account instead: it learns the server's LAN address from plex.tv (reached through the VPN) and connects to it directly. If the TV app can't find the server, add it manually by IP (for example, `192.168.50.20:32400`).
  - Plex sees the client as coming from the Pi's home-LAN address, which is on its own LAN, so it should be treated as a local stream (no remote bandwidth limits). If you see "remote" or forced transcoding, add the Pi's home-LAN address to Plex's *Settings → Network → LAN Networks*.
  - Use a fixed/reserved address for the Plex server in your home router, so `lan-allow.conf` stays valid.
- To allow a whole subnet (not recommended, since the TV could then reach your router admin page, NAS and so on), put your LAN subnet (for example, `192.168.50.0/24`) in the file. To limit the Plex hole to one port, change the rule in `system/tvrouter.nft` to `ip daddr @lan_allow tcp dport 32400 accept` and redeploy.

## Alerts

Alerts can be sent to an HTTP webhook (for example, Homey) and, when configured, Discord. The webhook receives a request to the configured URL with `event` and `tag` query parameters; the message (emoji included) is in `tag`.

| Alert | When it fires |
|---|---|
| 🚨 **VPN down** … TV is on DIRECT internet 🔓 | the VPN has been in fallback for 2 minutes in a row (shorter blips are ignored). Repeats as "VPN STILL down (N min)" every hour |
| ✅ **VPN restored** 🔒 | the tunnel is back after a "VPN down" alert |
| 🔑 **PIA login rejected** | PIA refuses the stored username/password. Sent immediately, at most once an hour |
| 📺❌ **TV network problem** / 📺✅ **OK again** | the dongle (`tv0`) is missing, has lost `10.42.0.1`, or dnsmasq is down, and the controller's self-heal (re-activating the profile, restarting dnsmasq) didn't fix it within about 30 s |
| 💥 **service stopped unexpectedly** | `tvrouter-web`, `tvrouter-net` or `dnsmasq` died or failed. systemd restarts them where applicable |
| 🔌 **Pi (re)booted** | once per boot, which usually means a power loss |
| ⚠️ **High CPU or memory** / ✅ **recovered** | CPU at least 80% or memory at least 90% for 5 minutes. Recovery is sent after CPU stays at or below 75%, or memory at or below 85%, for 1 minute |

How it works:
- **`tvrouter-alert`** sends each message concurrently to both configured destinations, retries failures up to six times, and suppresses identical messages per destination for 5 minutes. Failures for one destination do not delay the other. See `journalctl -t tvrouter-alert`.
- The controller (`app/core.py`) calls it for the VPN, PIA login, TV network and boot alerts. The services call it from an `ExecStopPost=` line that only fires on a non-clean stop (a deploy or `systemctl restart` doesn't alert).
- **Resource monitor:** `tvrouter-resources.service` samples overall CPU usage and memory used excluding reclaimable memory (`MemAvailable`) every 10 seconds, independently of the web controller. A service restart resets the sustained-usage timers.
- **Config:** `/etc/tvrouter/alerts.env` (`WEBHOOK_URL`, `WEBHOOK_EVENT`, `DEDUPE_SECONDS`) is preserved across updates. A local `system/alerts.env` can override the generic tracked example `system/alerts.env.example` during installation; the local file is ignored by Git. An empty `WEBHOOK_URL` disables webhook alerts. Configure Discord using the hidden prompt below; its URL is stored separately in `/etc/tvrouter/discord-webhook` (root-only, mode 0600) and survives updates. Remove that file to disable Discord.
- **Test:** `ssh your-user@your-pi 'sudo tvrouter-alert --test'` sends a "🧪 test alert" to each configured destination, reporting the result of one attempt per destination. You can also send any message by hand: `sudo tvrouter-alert "🚨 something"`.

**What can't be alerted from the Pi:** if the Pi loses power or the network is totally down, it can't send anything. For that, configure an external monitor to ping the Pi or check `http://<pi-hostname>.local/api/status`, and notify you when it stops answering.

## Install and update

Prerequisites: the Pi is reachable over SSH with sudo access and has internet access. Set `TVROUTER_HOST`, create `deploy.local` from `deploy.local.example`, or pass `user@host` to `deploy.sh` to select the target.

```sh
./deploy.sh                          # rsync this folder to the Pi and run install.sh (idempotent)
ssh -t your-user@your-pi tvrouter-login  # one-time: PIA username + password (hidden input)
ssh -t your-user@your-pi 'sudo tvrouter-discord' # set or change Discord webhook (hidden input)
```

Interactive installation prompts for Discord if it is not configured; leaving it blank skips setup. The separate command can be used later or to change the URL. Non-interactive installs skip the prompt.

Then plug the USB dongle into the Pi and the TV into the dongle. On a **fresh** Pi, reboot once after the first install so the stable interface names (`wan0` / `tv0`) apply.

`./deploy.sh [user@host]` is `rsync` plus SSH to run the installer, with a terminal allocated for an interactive install.

### PIA credentials
- Use your PIA **p-number** username (like `p1234567`), **not** your email address. Your normal PIA account password is used.
- 2FA on the account does not interfere: the VPN API token endpoint only needs username and password.
- `tvrouter-login` prompts without echoing the password and sends it only to `127.0.0.1` on the Pi. It is stored in `/etc/tvrouter/pia.json` (root-only, mode 0600). The "Change PIA login" form in the web UI does the same thing.
- Nothing credential-related lives in this repo.

### What `install.sh` does
1. Installs packages (`wireguard-tools nftables dnsmasq python3-fastapi python3-uvicorn curl avahi-daemon`).
2. Copies `app/` and `system/` to `/opt/tvrouter`, and the configs, units and `tvrouter-login` to their system locations.
3. Installs the interface naming rules and rebuilds the initramfs so they apply at boot. It also installs a NetworkManager drop-in (`ignore-carrier` for `tv0`) so `10.42.0.1` and DHCP are up even with no TV cable attached.
4. Enables a persistent journal (`/var/log/journal`) so logs survive reboots.
5. Creates the NetworkManager profiles `wan` (built-in port, DHCP, matched by MAC) and `tv-lan` (`tv0`, static `10.42.0.1/24`, IPv6 off, never a default route). It also removes auto-generated ethernet profiles such as "Wired connection 1".
6. Enables and starts `tvrouter-net`, `dnsmasq` and `tvrouter-web`.

## How it works

### Interface names
The Pi 3 B+'s built-in Ethernet and any USB dongle are both USB devices, so their `eth0`/`eth1` names could swap between boots. Two systemd `.link` files pin them:
- `10-tvrouter-wan.link`: driver `lan78xx` (the built-in port) → `wan0`
- `11-tvrouter-tv.link`: any other USB Ethernet adapter → `tv0`

The `wan` NetworkManager profile is additionally matched by the built-in port's **MAC address**, so SSH keeps working even if naming ever goes wrong.

### Routing (policy routing)
- `ip rule 990: from 10.42.0.0/24 iif tv0 fwmark 0x535654 lookup main` sends TV packets marked for SVT out through the home connection before the VPN rule.
- `ip rule 1000: from 10.42.0.0/24 iif tv0 lookup 100` sends forwarded TV packets to routing table **100**.
- When the VPN is healthy, table 100 contains `default dev wg0`. The TV goes through the tunnel.
- When table 100 has no default route (direct, connecting or fallback), the lookup falls through to the main table, which is the home router. The TV goes direct.
- Table 100 also holds a host route per `lan-allow.conf` entry (for example, `192.168.50.20 dev wan0`), so those destinations always go out the WAN port, never into the tunnel.
- `ip rule 1001: from <wg peer IP> lookup 100` lets the Pi itself use the tunnel when a program binds to the tunnel address. This is only used for the "Check IP" feature, so the Pi's own traffic otherwise stays on the home network.
- `rp_filter` is set to loose mode (2), because replies for the TV arrive on `wg0` while the main table points to `wan0`.

### Firewall (`system/tvrouter.nft`, table `inet tvrouter`)
- **input:** from the TV subnet, only DNS (53), DHCP (67) and ping to the Pi are allowed. Everything else, including SSH and the web UI, is dropped. All IPv6 arriving on `tv0` is dropped.
- **forward (policy drop):** TV → `wan0` or `wg0` only. TV → private ranges (`10/8`, `172.16/12`, `192.168/16`, `169.254/16`, `100.64/10`) is dropped, so the TV can't touch your home LAN, **except** the hosts in the `lan_allow` set (see [Local network access](#local-network-access-plex)). TCP MSS is clamped to the path MTU.
- **NAT:** masquerade out of `wan0` and `wg0`. **All TV DNS** (UDP/TCP 53) to any server is redirected to the Pi, so hardcoded resolvers like `8.8.8.8` can't leak.
- **SVT:** dnsmasq adds IPv4 answers for the configured SVT domains to `svt_bypass`; a prerouting rule marks matching TV traffic. Entries expire after one day, so a very long-lived connection or a TV-cached address may need a fresh DNS lookup. The set is IP-based, not app-based, and the two Akamai video hostnames are those observed during playback.
- `tvrouter-net.service` loads this at boot and applies the sysctl settings (`ip_forward=1`, IPv6 forwarding off).
- Debian's own `nftables.service` is deliberately **not** enabled, because its default config flushes the whole ruleset.

### DHCP and DNS (dnsmasq)
`/etc/dnsmasq.d/tvrouter.conf` listens only on `10.42.0.1`:
- DHCP range `10.42.0.50`–`10.42.0.150`, 12 h leases, router and DNS option = the Pi.
- Upstream DNS comes from `/run/tvrouter/dns-servers.conf`, which the controller rewrites on every state change and then sends dnsmasq a SIGHUP:
  - VPN up → PIA DNS (`10.0.0.243`, `10.0.0.242`), reached through the tunnel. If a PIA server's DNS doesn't answer (it happens: some servers time out or answer REFUSED), the controller switches to `1.1.1.1` / `9.9.9.9`, which are also routed **through the tunnel**, so nothing leaks to your ISP. DNS is probed after every connect and on each health check.
  - direct or fallback → the home router's DNS from `/etc/resolv.conf` (or `1.1.1.1`/`9.9.9.9` if none).
  - SVT domains → home DNS via `wan0` even while connected to the VPN, so the video CDN receives a home-network DNS query.

### PIA WireGuard flow (`app/pia.py`)
Follows PIA's official [manual-connections](https://github.com/pia-foss/manual-connections) method:
1. **Token:** `POST https://www.privateinternetaccess.com/api/client/v2/token` with username and password as a multipart form. The result is cached for 12 h. If that endpoint rejects the login, an authv3 request to a PIA meta server is tried as a fallback. Secrets are passed to curl via stdin, never as command arguments.
2. **Regions:** `https://serverlist.piaservers.net/vpninfo/servers/v6`, cached for 1 h. Regions without WireGuard servers, or marked offline, are hidden.
3. **Key registration:** a fresh WireGuard keypair is generated per connection (`wg genkey`). The public key is registered with `https://<server-cn>:1337/addKey?pt=<token>&pubkey=<pub>`. TLS is verified against PIA's CA (`system/pia-ca.rsa.4096.crt`) with the connection pinned to the server's IP. The response gives the peer IP, server key, port and DNS servers. Up to 3 random servers of the region are tried.
4. **Tunnel:** `wg0` is created with `ip link add … type wireguard` and `wg set` (no `wg-quick`), `AllowedIPs 0.0.0.0/0`, keepalive 25 s, MTU 1420. The private key is written to `/run/tvrouter/wg.key` (tmpfs, 0600).
5. **Verification:** the tunnel counts as up only after a WireGuard handshake is seen (the controller pings the PIA DNS server through the tunnel to trigger one) and at least one DNS server answers through it. Only then is `default dev wg0` added to table 100 and DNS switched.

### Controller state machine (`app/core.py`)
A single worker thread reconciles the **desired state** (`null` = direct, or a region id) with the **actual state**. It wakes every 15 s, and immediately on any request.

| Phase | Meaning |
|---|---|
| `direct` | No VPN wanted. TV goes direct. |
| `connecting` | Establishing a tunnel. TV goes direct meanwhile. |
| `connected` | Tunnel healthy, TV routed through `wg0`. |
| `fallback` | A VPN is wanted but failed. TV goes direct, with retry/backoff. |

- **Watchdog:** a tunnel is considered dead when the last WireGuard handshake is older than 180 s (WireGuard re-handshakes about every 2 min while traffic flows), or when no DNS server answers through the tunnel for two consecutive checks (about 30 s). A dead tunnel triggers the fallback, then retries (with a different random server).
- **Backoff:** failed attempts are retried after 10 s, 20 s, 40 s… up to 300 s. Choosing a location in the UI resets the backoff.
- **Startup:** removes any stale `wg0`, installs the policy rule, seeds DNS, then immediately reconnects to the saved location.
- **Locking:** the status endpoint never waits for a connect in progress, so the UI stays responsive.

### Web UI (`app/main.py`, `app/static/index.html`)
FastAPI served by uvicorn on port 80. One static HTML page with no build step and no external dependencies. It polls `/api/status` every 3 s. The service runs as root (it manages interfaces, routes and DNS state) and listens on all interfaces. The firewall blocks the TV side from reaching it.

## Pi cleanup (packages removed)

The stock Raspberry Pi OS Lite image was slimmed down for this single job (664 → 450 packages, root filesystem use 2.8 GB → 1.9 GB). Removed with `apt purge` + `autoremove`:

| Group | Packages |
|---|---|
| Build / debug tools | `build-essential`, `gcc`/`g++`, `gdb`, `strace`, `pkg-config`, `manpages-dev`, `linux-headers-*`, `python3-venv`, `lua5.1`, `luajit`, `ncdu` |
| Pi 5 kernel | `linux-image-rpi-2712` and its versioned image (the Pi 3 B+ uses `rpi-v8`, which is kept) |
| Storage / media / archives | `mkvtoolnix`, `p7zip-full`, `zip`, `unzip`, `cifs-utils`, `ntfs-3g`, `udisks2`, `libmtp-runtime` |
| Bluetooth and unused firmware | `bluez`, `bluez-firmware`, `firmware-atheros`, `firmware-mediatek`, `firmware-libertas` |
| Camera / GPIO / hardware libs | `rpicam-apps-lite`, `v4l-utils`, `kms++-utils`, `gpiod`, `python3-gpiozero`, `python3-libgpiod`, `python3-rpi-lgpio`, `python3-smbus2`, `python3-spidev`, `fbset`, `usb-modeswitch`, `wireless-tools` |
| Raspberry Pi extras | `rpi-connect-lite` (remote desktop/shell service), `rpi-update`, `rpi-eeprom` (Pi 4/5 only), `rpi-keyboard-config`, `rpi-keyboard-fw-update`, `rpi-usb-gadget` |
| First-boot helpers | `cloud-init` (disabled via `/etc/cloud/cloud-init.disabled`), `rpi-cloud-init-mods`, `userconf-pi` |
| Misc | `apt-listchanges`, `bash-completion`, `ssh-import-id`, `debconf-utils`, `dmidecode`, `pciutils`, `net-tools`, `ed`, `openssl-provider-legacy` |

**Deliberately kept:** `network-manager`, `ssh`, `sudo`, `avahi-daemon` (for `<pi-hostname>.local`), `systemd-timesyncd` (WireGuard and TLS need correct time), `firmware-realtek` (the USB dongle's firmware), `firmware-brcm80211` and `wpasupplicant` (the Pi's own Wi-Fi, as an emergency way in), `rpi-swap` + `rpi-loop-utils` (zram swap on 1 GB RAM), `raspi-config`, `usbutils`, `ethtool`, `htop`, `nano`.

## Repo layout

```
.
├── README.md                    this file
├── LICENSE                      MIT
├── .gitignore                   local settings and generated files
├── deploy.sh                    rsync to the Pi + run install.sh
├── deploy.local.example         sample deploy target (copy to deploy.local)
├── install.sh                   idempotent installer (runs on the Pi as root)
├── tvrouter-login               CLI to store PIA credentials (installed to /usr/local/bin)
├── tvrouter-alert               sends webhook and Discord alerts
├── tvrouter-discord             securely prompts for the Discord webhook
├── app/
│   ├── main.py                  FastAPI app and HTTP API
│   ├── core.py                  Router state machine, watchdog, persistence
│   ├── pia.py                   PIA API client (token, regions, addKey)
│   ├── net.py                   ip / wg / dnsmasq / public-IP helpers
│   ├── alerts.py                shared alert delivery
│   ├── resources.py             sustained CPU and memory monitoring
│   └── static/index.html        mobile web UI
├── system/
│   ├── 10-tvrouter-wan.link     built-in NIC → wan0
│   ├── 11-tvrouter-tv.link      USB NIC → tv0
│   ├── 90-tvrouter-nm.conf      NetworkManager: keep tv0's address without carrier
│   ├── 99-tvrouter.conf         sysctl (forwarding, rp_filter, IPv6)
│   ├── tvrouter.nft             firewall / NAT
│   ├── dnsmasq-tvrouter.conf    DHCP + DNS for the TV
│   ├── alerts.env.example       generic webhook settings
│   ├── lan-allow.conf.example   sample home-LAN allowlist
│   ├── tvrouter-net.service     boot-time networking (sysctl, nft, DNS seed)
│   ├── tvrouter-web.service     controller + web UI
│   ├── tvrouter-resources.service  independent resource monitor
│   └── pia-ca.rsa.4096.crt      PIA CA (from pia-foss/manual-connections)
└── tests/
    ├── simulate-tv.sh           end-to-end test with a simulated TV (see Testing)
    └── monitor.py               live per-interface traffic/CPU/link-speed monitor: sudo tests/monitor.py [seconds] [interval]
```

The repo is the source of truth: edit here and run `./deploy.sh`, and don't edit files on the Pi directly. The local `deploy.local`, `system/alerts.env`, and `system/lan-allow.conf` files are ignored by Git; use them for machine-specific settings. Their `.example` counterparts are generic tracked templates. The deploy host can also be selected with `TVROUTER_HOST` or the `deploy.sh` argument. The NetworkManager profiles and the dnsmasq/systemd ordering drop-in are created by `install.sh`, so they're covered too.

## Files on the Pi

| Path | Source / purpose |
|---|---|
| `/opt/tvrouter/app/`, `/opt/tvrouter/system/` | copies of `app/` and the nft + CA files |
| `/etc/systemd/system/tvrouter-{net,web,resources}.service` | units |
| `/etc/systemd/system/dnsmasq.service.d/tvrouter.conf` | starts dnsmasq after `tvrouter-net` |
| `/etc/dnsmasq.d/tvrouter.conf` | DHCP/DNS config |
| `/etc/sysctl.d/99-tvrouter.conf` | sysctl |
| `/etc/NetworkManager/conf.d/90-tvrouter.conf` | keeps `tv0` configured without a cable |
| `/etc/systemd/network/1[01]-tvrouter-*.link` | interface naming (also in the initramfs) |
| NetworkManager profiles `wan`, `tv-lan` | WAN DHCP by MAC, TV static IP |
| `/etc/tvrouter/pia.json` | PIA credentials, root-only 0600 |
| `/etc/tvrouter/state.json` | selected location (`{"region_id": …}`) |
| `/run/tvrouter/` | runtime files: `dns-servers.conf`, `wg.key` (tmpfs) |
| `/usr/local/bin/tvrouter-login` | credentials CLI |
| `/usr/local/bin/tvrouter-alert` | alert sender |
| `/usr/local/bin/tvrouter-discord` | Discord webhook setup |
| `/etc/tvrouter/alerts.env` | alert webhook settings (kept across updates) |
| `/etc/tvrouter/discord-webhook` | Discord webhook URL, root-only 0600 |
| `/etc/tvrouter/lan-allow.conf` | home-LAN hosts the TV may reach directly (kept across updates) |
| `/var/lib/misc/dnsmasq.leases` | TV DHCP lease |
| `~/tv-router/` | last rsynced copy of this repo |

## HTTP API

All endpoints are JSON, no authentication (the firewall keeps the TV out, and the UI is meant for the home LAN).

| Method | Path | Body | Purpose |
|---|---|---|---|
| GET | `/` | | web UI |
| GET | `/api/status` | | phase, message, desired region, connection (region, server, peer IP, since), handshake age, rx/tx bytes, bypass rx/tx bytes when available, TV link state, credentials present, last public IP, retry countdown |
| GET | `/api/regions` | | locations that have WireGuard servers |
| POST | `/api/connect` | `{"region_id": "de-frankfurt"}` | select a location (persisted) |
| POST | `/api/disconnect` | `{}` | go direct (persisted) |
| POST | `/api/credentials` | `{"username", "password"}` | validate against PIA and store |
| POST | `/api/publicip` | | refresh and return the public IP (ipinfo.io, falling back to ipwho.is because ipinfo rate-limits shared VPN IPs) |

## Testing

Focused traffic-display and networking unit tests (no live routing changes):

```sh
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/test_traffic_ui.mjs
```

The Python tests cover TV download/upload direction, direct/fallback/connecting counter selection, unchanged
WireGuard totals and unavailable counters. The dependency-free Node tests execute the page renderer for each
mode and verify the displayed totals and throughput. `/api/status` keeps `rx`/`tx` and adds `traffic_available` to distinguish
unreadable counters from genuine zero traffic.

`tests/simulate-tv.sh` is an end-to-end check that needs no real TV. It creates a network namespace with a fake TV attached through a veth pair, routes it through the same policy-routing path as the real TV, and verifies:
- internet access, and that the exit IP is the VPN's (when connected) or the home IP (when direct)
- DNS works even with a hardcoded `8.8.8.8` (hijacked to the Pi)
- the TV can't reach the home LAN (for example, `192.168.50.1`) or the Pi's SSH
- every host in `lan-allow.conf` is routed directly via `wan0` and its Plex port (32400) is reachable from the TV
- IPv6 forwarding is off

```sh
ssh your-user@your-pi 'sudo ~/tv-router/tests/simulate-tv.sh'   # run it in both VPN and Direct mode
```

It cleans up after itself. What has been verified on the real Pi:

| Scenario | Result |
|---|---|
| Netherlands / UK / Germany: TV exit IP changes, DNS via PIA, no leaks | ✔ |
| Direct mode | ✔ |
| VPN blocked: fallback to direct after the 3 min watchdog, retries with backoff, recovers by itself when unblocked | ✔ |
| Reboot with a location selected: reconnects on its own | ✔ |
| Reboot with the dongle plugged in: stable `wan0`/`tv0` names, SSH up | ✔ |

Tested with an LG OLED55B7V. Set the TV to DHCP and check `cat /var/lib/misc/dnsmasq.leases`.

### Manual failure test (VPN down → fallback)
PIA's WireGuard servers use UDP port 1337, so blocking it simulates a dead tunnel:
```sh
sudo nft add table inet tvtest
sudo nft add chain inet tvtest out '{ type filter hook output priority 0; }'
sudo nft add rule inet tvtest out udp dport 1337 drop
# after about 3 min the UI shows "VPN down – direct internet" and retries with backoff
sudo nft delete table inet tvtest      # unblock: the next retry reconnects
```

## Operations

```sh
systemctl status tvrouter-net tvrouter-web tvrouter-resources dnsmasq
journalctl -u tvrouter-web -f            # connects, failures, fallbacks
journalctl -b -1                         # previous boot (persistent journal)
sudo wg show                             # tunnel + last handshake
ip rule; ip route show table 100         # TV routing (table 100 empty = direct)
sudo nft list table inet tvrouter        # firewall
cat /run/tvrouter/dns-servers.conf       # DNS currently used for the TV
cat /var/lib/misc/dnsmasq.leases         # TV DHCP lease
curl -s localhost/api/status             # what the UI sees
sudo systemctl restart tvrouter-web      # reconnects to the saved location in ~5 s
```

**Selecting a location from the command line:**
```sh
curl localhost/api/regions | python3 -m json.tool | less    # list ids
curl -X POST localhost/api/connect -H 'Content-Type: application/json' -d '{"region_id":"sweden"}'
curl -X POST localhost/api/disconnect -H 'Content-Type: application/json' -d '{}'
```

**Uninstall** (back to a plain Pi):
```sh
sudo systemctl disable --now tvrouter-web tvrouter-net tvrouter-resources dnsmasq
sudo rm -f /usr/local/bin/tvrouter-alert /usr/local/bin/tvrouter-discord /etc/systemd/system/tvrouter-*.service /etc/systemd/network/1[01]-tvrouter-*.link \
  /etc/dnsmasq.d/tvrouter.conf /etc/sysctl.d/99-tvrouter.conf /usr/local/bin/tvrouter-login
sudo rm -rf /opt/tvrouter /etc/tvrouter /etc/systemd/system/dnsmasq.service.d/tvrouter.conf
sudo nmcli con delete tv-lan
```

## Troubleshooting

| Symptom | Check / fix |
|---|---|
| "PIA rejected the username/password" | Use the p-number, not the email. Test with PIA's own `get_token.sh`. Re-run `tvrouter-login`. |
| UI says "Router unreachable" | `systemctl status tvrouter-web`, `journalctl -u tvrouter-web -n 50` |
| TV gets no IP | `ip -br link` should show `tv0` with `10.42.0.1/24`. Check the cable and `journalctl -u dnsmasq`. The TV must be set to DHCP. |
| TV has an IP but no internet | `curl localhost/api/status`. In `connected`, check `sudo wg show` for a recent handshake. Otherwise try **Direct** to see whether the WAN side works. |
| `tv0` has no `10.42.0.1` / dnsmasq not listening | `cat /etc/NetworkManager/conf.d/90-tvrouter.conf` should exist (installed by `install.sh`). Check `nmcli con show --active` for `tv-lan`. |
| Stuck in "VPN down – direct internet" | The log says why (`journalctl -u tvrouter-web`). Often PIA rejecting the token (re-login), a server problem (pick another location or wait for the retry), or no route to the internet. |
| Streaming service says "VPN detected" | PIA exit IPs are shared and well known. Try another location (or a "Streaming Optimized" one). Not fixable on the Pi. |
| SVT still uses the VPN | Restart SVT or the TV to clear cached addresses, then check `sudo nft list set inet tvrouter svt_bypass`. Only the configured SVT domains bypass the VPN; a new video CDN hostname may need to be added. |
| Can't reach the Pi after a reboot | Unplug the dongle and power-cycle. The `wan` profile is bound to the built-in port's MAC, so it should come up. Then check `nmcli con` and `ip -br link`. |
| New dongle isn't called `tv0` | Reboot after plugging it in. Any non-`lan78xx` USB Ethernet adapter is matched. |
| No alerts arrive | `sudo tvrouter-alert --test`, then `journalctl -t tvrouter-alert -n 20` (shows the destination and `sent:` or `FAILED to send`). Check `WEBHOOK_URL` and use `sudo tvrouter-discord` to update Discord. Check `journalctl -u tvrouter-resources` for resource-monitor errors. |
| Web pages don't load but the VPN shows connected | Check `cat /run/tvrouter/dns-servers.conf`. If it lists `1.1.1.1`/`9.9.9.9`, the server's own PIA DNS is down and the fallback is in use, which is fine. If DNS is dead everywhere the controller falls back to direct within about 30 s. See `journalctl -u tvrouter-web`. |
| TV can't reach Plex | `sudo nft list set inet tvrouter lan_allow` and `ip route show table 100` should both show the Plex server's address (for example, `192.168.50.20`). Check `/etc/tvrouter/lan-allow.conf` (invalid entries are logged by `journalctl -u tvrouter-web`), then restart `tvrouter-web`. The TV must be set to DHCP. |
| "Public IP" line is empty | The IP-lookup services may be rate-limiting. Retry with **Check IP**. |

## Security notes

- The web UI and API have **no authentication**. They're reachable from your home LAN (anyone on it can change the VPN location) but **not** from the TV side. If untrusted devices join your LAN, add authentication first.
- The PIA password is stored in plain text in `/etc/tvrouter/pia.json` (root-only). The controller needs it to renew tokens, so it can't be hashed.
- The controller runs as root. It runs only fixed commands with fixed argument lists, and secrets are passed to curl via stdin.
- The TV can't reach the home LAN (except the hosts in `lan-allow.conf`) or the Pi's services (except DNS/DHCP), and has no IPv6.
- WireGuard keys are generated per connection and kept only in `/run` (tmpfs).

## Performance and streaming

Measured on this Pi from the simulated TV (100 Mbit internet line, PIA Frankfurt):

| | Download | Pi CPU |
|---|---|---|
| Through the VPN | ~98 Mbit/s (the line is the limit) | ~67 % idle |
| Direct | ~102 Mbit/s | ~84 % idle |

So the Pi itself isn't the bottleneck at 100 Mbit. A 4K / Dolby Vision / Atmos Netflix stream needs roughly 15–25 Mbit/s (Atmos adds under 1 Mbit/s), well inside that. Local Plex traffic doesn't go through the VPN and is limited by the TV's port, not the Pi.

What can limit it instead:
- **TV link speed:** check `sudo ethtool tv0 | grep -E 'Speed|Link detected'`. It must show 100 Mb/s (most TV ports are 100 Mbit) or 1000 Mb/s. `10Mb/s` means a bad or unsuitable cable (check `sudo ethtool -S tv0 | grep -E 'rx_errors|align_errors'` for rising error counts). Use a short, good Cat5e/Cat6 cable.
- **A dongle that only links at 10 Mbit:** some Realtek RTL8153 adapters may negotiate only 10 Mb/s or report link errors, causing 4K streaming to buffer. Check the negotiated speed and error counters with `ethtool`; a different gigabit USB Ethernet adapter may resolve the issue. Any non-`lan78xx` USB Ethernet adapter is picked up as `tv0`. Don't change link settings with `ethtool` on a live TV: every renegotiation drops the cable and the TV shows "cable disconnected".
- **Netflix blocks VPN addresses:** Netflix detects many VPN exit IPs and shows an error or only its own originals. Use **Direct (no VPN)** for Netflix when you don't need another country's catalog, or try a different location (including the "Streaming Optimized" ones).
- **USB 2 bus:** both Ethernet ports share the Pi 3 B+'s USB 2 bus, so the combined LAN + WAN traffic tops out at roughly 200–300 Mbit/s. This only matters for very fast connections.

## Limitations

- **Throughput:** the Pi 3 B+ has USB 2 Ethernet (about 200–300 Mbps) and WireGuard runs on its CPU, so expect roughly 100–200 Mbps. That is plenty for 4K streaming (~25 Mbps).
- **IPv4 only on the TV side:** PIA's WireGuard is IPv4-only, so IPv6 is disabled for the TV to avoid leaks.
- **No kill switch, by design:** a failed VPN falls back to direct internet. For a strict kill switch, leave a `blackhole default` route in table 100 while a location is selected and the tunnel is down, instead of an empty table.
- **No PIA port forwarding or dedicated IP** support.
- **All devices on the dongle port share one VPN location.** The DHCP range allows up to 100 devices.
