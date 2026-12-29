"""Minimal PIA WireGuard API client (based on pia-foss/manual-connections)."""
import json
import os
import subprocess
import urllib.request

TOKEN_URL = "https://www.privateinternetaccess.com/api/client/v2/token"
SERVERLIST_URL = "https://serverlist.piaservers.net/vpninfo/servers/v6"
CA_CERT = os.environ.get("PIA_CA_CERT", "/opt/tvrouter/system/pia-ca.rsa.4096.crt")


class PIAError(Exception):
    pass


class AuthError(PIAError):
    pass


def _curl_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def get_token(username: str, password: str) -> str:
    try:
        return _get_token_v2(username, password)
    except AuthError as v2_err:
        try:
            return _get_token_meta(username, password)
        except PIAError:
            raise v2_err


def _get_token_meta(username: str, password: str) -> str:
    """Fallback: authv3 on a PIA meta server (Basic auth, TLS pinned to PIA CA)."""
    metas = [m for r in get_regions() if not r.get("offline")
             for m in r.get("servers", {}).get("meta", [])]
    last: PIAError = PIAError("no meta servers")
    for meta in metas[:3]:
        res = subprocess.run(
            ["curl", "-sS", "--max-time", "15", "-w", "\n%{http_code}",
             "--connect-to", f"{meta['cn']}::{meta['ip']}:", "--cacert", CA_CERT,
             "-K", "-", f"https://{meta['cn']}/authv3/generateToken"],
            input=f"user = {_curl_quote(username + ':' + password)}\n",
            capture_output=True, text=True,
        )
        body, _, code = res.stdout.rpartition("\n")
        if res.returncode != 0:
            last = PIAError(f"meta auth failed: {res.stderr.strip()}")
            continue
        if code in ("401", "403"):
            raise AuthError("PIA rejected the username/password")
        try:
            token = json.loads(body).get("token")
        except json.JSONDecodeError:
            token = None
        if token:
            return token
        last = PIAError(f"meta auth failed: HTTP {code}")
    raise last


def _get_token_v2(username: str, password: str) -> str:
    # Same request as pia-foss/manual-connections get_token.sh; secrets go via stdin, not argv.
    config = (f"form-string = {_curl_quote('username=' + username)}\n"
              f"form-string = {_curl_quote('password=' + password)}\n")
    res = subprocess.run(
        ["curl", "-sS", "--max-time", "15", "--location", "-X", "POST",
         "-w", "\n%{http_code}", "-K", "-", TOKEN_URL],
        input=config, capture_output=True, text=True,
    )
    if res.returncode != 0:
        raise PIAError(f"Token request failed: {res.stderr.strip()}")
    body, _, code = res.stdout.rpartition("\n")
    if code in ("400", "401", "403"):
        raise AuthError("PIA rejected the username/password")
    try:
        token = json.loads(body).get("token")
    except json.JSONDecodeError:
        raise PIAError(f"Token request failed: HTTP {code}")
    if not token:
        raise AuthError("PIA did not return a token")
    return token


def get_regions() -> list[dict]:
    try:
        with urllib.request.urlopen(SERVERLIST_URL, timeout=15) as resp:
            raw = resp.read().decode()
    except OSError as e:
        raise PIAError(f"Could not fetch PIA server list: {e}") from e
    # Body is JSON on the first line followed by a signature.
    return json.loads(raw.split("\n", 1)[0])["regions"]


def gen_keypair() -> tuple[str, str]:
    priv = subprocess.run(["wg", "genkey"], capture_output=True, text=True, check=True).stdout.strip()
    pub = subprocess.run(
        ["wg", "pubkey"], input=priv, capture_output=True, text=True, check=True
    ).stdout.strip()
    return priv, pub


def add_key(server_ip: str, server_cn: str, token: str, pubkey: str) -> dict:
    """Register our WG public key with a PIA server. TLS is pinned to PIA's CA + server CN."""
    # Pass secrets via a curl config on stdin so they don't show up in `ps`.
    config = f'data-urlencode = "pt={token}"\ndata-urlencode = "pubkey={pubkey}"\n'
    cmd = [
        "curl", "-sS", "--max-time", "15", "-G",
        "--connect-to", f"{server_cn}::{server_ip}:",
        "--cacert", CA_CERT,
        "-K", "-",
        f"https://{server_cn}:1337/addKey",
    ]
    res = subprocess.run(cmd, input=config, capture_output=True, text=True)
    if res.returncode != 0:
        raise PIAError(f"addKey to {server_cn} failed: {res.stderr.strip()}")
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError as e:
        raise PIAError(f"addKey returned invalid JSON: {res.stdout[:200]}") from e
    if data.get("status") != "OK":
        msg = data.get("message", data.get("status"))
        if any(w in str(msg).lower() for w in ("token", "auth", "login")):
            raise AuthError(f"addKey auth failure: {msg}")
        raise PIAError(f"addKey failed: {msg}")
    return data
