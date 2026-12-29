"""Deliver alerts independently to Homey and the optional Discord webhook."""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import syslog
import time
import urllib.error
import urllib.parse
import urllib.request

DISCORD_FILE = Path("/etc/tvrouter/discord-webhook")
RUN_DIR = Path("/run/tvrouter-alert")
DISCORD_URL = re.compile(r"https://(?:discord\.com|discordapp\.com)/api/webhooks/[0-9]+/[A-Za-z0-9._-]+")


def valid_discord_url(url: str) -> bool:
    return DISCORD_URL.fullmatch(url) is not None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def network_error(error: Exception) -> str:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, socket.gaierror):
        return "DNS lookup failed"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "connection timed out"
    if isinstance(reason, ssl.SSLError):
        return "TLS error"
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    return "network error"


def deliver(name: str, request: urllib.request.Request, message: str, rate: int,
            attempts: int = 6, verbose: bool = False) -> bool:
    RUN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256(message.encode()).hexdigest()
    stamp = RUN_DIR / f"{name}-{digest}"
    if verbose:
        print(f"{name}: sending...", flush=True)
    with open(str(stamp) + ".lock", "a") if rate else nullcontext() as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        if rate and stamp.exists() and time.time() - stamp.stat().st_mtime < rate:
            return True
        opener = urllib.request.build_opener(NoRedirect)
        for attempt in range(attempts):
            try:
                with opener.open(request, timeout=10) as response:
                    if 200 <= response.status < 300:
                        if rate:
                            stamp.touch()
                        syslog.syslog(syslog.LOG_INFO, f"{name} sent: {message}")
                        if verbose:
                            print(f"{name}: sent", flush=True)
                        return True
                    status = f"HTTP {response.status}"
            except urllib.error.HTTPError as error:
                status = f"HTTP {error.code}"
            except (urllib.error.URLError, OSError, TimeoutError) as error:
                status = network_error(error)
            except ValueError:
                status = "invalid request"
                break
            if attempt < attempts - 1:
                time.sleep(10)
        syslog.syslog(syslog.LOG_ERR, f"{name} FAILED to send ({status}): {message}")
        if verbose:
            print(f"{name}: FAILED ({status})", flush=True)
        return False


def main(args: list[str]) -> int:
    syslog.openlog("tvrouter-alert")
    test = args == ["--test"]
    message = ("🧪 TV router – test alert (please ignore)" if test
               else " ".join(args) or "📺 TV router – no message")[:300]
    rate = 0 if test else int(os.environ.get("DEDUPE_SECONDS", "300"))
    requests = []
    config_ok = True
    homey = os.environ.get("WEBHOOK_URL", "")
    if homey:
        query = urllib.parse.urlencode({"event": os.environ.get("WEBHOOK_EVENT", "rbpi_notification"),
                                        "tag": message})
        try:
            requests.append(("Homey", urllib.request.Request(homey + ("&" if "?" in homey else "?") + query)))
        except ValueError:
            syslog.syslog(syslog.LOG_ERR, "Invalid Homey webhook configuration")
            if test:
                print("Homey: invalid configuration", flush=True)
            config_ok = False
    elif test:
        print("Homey: not configured", flush=True)
    try:
        url = DISCORD_FILE.read_text().strip()
    except FileNotFoundError:
        url = None
    except OSError:
        syslog.syslog(syslog.LOG_ERR, "Could not read Discord webhook configuration")
        if test:
            print("Discord: could not read configuration", flush=True)
        url, config_ok = None, False
    if url is not None:
        if valid_discord_url(url):
            body = json.dumps({"content": message, "allowed_mentions": {"parse": []}}).encode()
            requests.append(("Discord", urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json",
                                         "User-Agent": "tvrouter-alert/1.0"}, method="POST")))
        else:
            syslog.syslog(syslog.LOG_ERR, "Invalid Discord webhook configuration")
            if test:
                print("Discord: invalid configuration", flush=True)
            config_ok = False
    elif test:
        print("Discord: not configured", flush=True)
    if not requests:
        return 1 if test or not config_ok else 0
    with ThreadPoolExecutor(max_workers=len(requests)) as executor:
        futures = [executor.submit(deliver, name, request, message, rate,
                                   attempts=1 if test else 6, verbose=test)
                   for name, request in requests]
        results = [future.result() for future in futures]
    return 0 if config_ok and all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
