#!/usr/bin/env python3
"""One-time OAuth helpers (standard library only).

Links and prompts go to stderr. Only the refresh token is printed on stdout, so
it can go straight into Secret Manager without touching disk or shell history:

  python3 tools/oauth_bootstrap.py google      | ./deploy/add-secret.sh GOOGLE_REFRESH_TOKEN
  python3 tools/oauth_bootstrap.py tesla-login | ./deploy/add-secret.sh TESLA_REFRESH_TOKEN
  python3 tools/oauth_bootstrap.py tesla-register   # one-time Fleet API partner registration

Parameters come from flags or environment variables: GOOGLE_CLIENT_ID,
NEST_PROJECT_ID, GOOGLE_REDIRECT_URI, TESLA_CLIENT_ID, TESLA_REDIRECT_URI,
TESLA_DOMAIN. Client secrets are read from GOOGLE_CLIENT_SECRET or
TESLA_CLIENT_SECRET, or typed at a hidden prompt.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
NEST_AUTH_URL = "https://nestservices.google.com/partnerconnections/{project_id}/auth"
NEST_SCOPE = "https://www.googleapis.com/auth/sdm.service"
NEST_API_BASE = "https://smartdevicemanagement.googleapis.com/v1"
NEST_THERMOSTAT = "sdm.devices.types.THERMOSTAT"
TESLA_AUTH_URL = "https://auth.tesla.com/oauth2/v3/authorize"
TESLA_TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
TESLA_API_BASE = "https://fleet-api.prd.na.vn.cloud.tesla.com"
TESLA_USER_SCOPES = "openid offline_access vehicle_device_data vehicle_charging_cmds"
TESLA_PARTNER_SCOPES = "openid vehicle_device_data vehicle_charging_cmds"
KEY_PATH = "/.well-known/appspecific/com.tesla.3p.public-key.pem"
USER_AGENT = "hydroqc-wintercredit-bootstrap/0.1"


def say(*parts: object) -> None:
    print(*parts, file=sys.stderr, flush=True)


def need(value: str | None, flag: str, env: str) -> str:
    if not value:
        sys.exit(f"Missing {flag} (or set the {env} environment variable)")
    return value


def client_secret(env_name: str, label: str) -> str:
    return os.environ.get(env_name) or getpass.getpass(f"{label} client secret (hidden): ")


def http(method: str, url: str, *, form=None, json_body=None, bearer: str | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        sys.exit(f"{method} {url.split('?')[0]} failed: HTTP {exc.code} {detail}")
    return json.loads(body) if body else {}


def read_code(state: str) -> str:
    say("\nAfter you approve, the browser opens your redirect URI (an error page there is fine).")
    say("Paste the full address from the browser's address bar, then press Enter:")
    raw = sys.stdin.readline().strip()
    if raw.startswith("http"):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        if "error" in query:
            sys.exit(f"Authorization failed: {query['error'][0]}")
        if query.get("state", [state])[0] != state:
            sys.exit("State mismatch: start again and use the newest link.")
        raw = query.get("code", [""])[0]
    return need(raw, "an authorization code", "-")


def emit_refresh_token(tokens: dict) -> None:
    token = tokens.get("refresh_token")
    if not token:
        sys.exit("No refresh token returned. Revoke the app's access in your account settings and try again.")
    print(token)  # stdout only: meant to be piped into Secret Manager
    say("\nRefresh token written to stdout.")


def cmd_google(args: argparse.Namespace) -> None:
    client_id = need(args.client_id, "--client-id", "GOOGLE_CLIENT_ID")
    project_id = need(args.project_id, "--project-id", "NEST_PROJECT_ID")
    secret = client_secret("GOOGLE_CLIENT_SECRET", "Google OAuth")
    state = secrets.token_urlsafe(16)
    query = urllib.parse.urlencode(
        {
            "redirect_uri": args.redirect_uri,
            "access_type": "offline",
            "prompt": "consent",
            "client_id": client_id,
            "response_type": "code",
            "scope": NEST_SCOPE,
            "state": state,
        }
    )
    say("Open this link, sign in with the account that owns the Nest, and allow the thermostat.")
    say("If Google says it hasn't verified the app, choose Advanced > Go to the app (unsafe):\n")
    say(NEST_AUTH_URL.format(project_id=urllib.parse.quote(project_id)) + "?" + query)
    code = read_code(state)
    tokens = http(
        "POST",
        GOOGLE_TOKEN_URL,
        form={
            "client_id": client_id,
            "client_secret": secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": args.redirect_uri,
        },
    )
    emit_refresh_token(tokens)
    list_thermostats(project_id, tokens.get("access_token"))


def list_thermostats(project_id: str, access_token: str | None) -> None:
    """Make the first devices.list call, which completes the Device Access authorization,
    and show the thermostat IDs for NEST_DEVICE_ID. Never fails the run: the refresh
    token is already on stdout."""
    if not access_token:
        return
    base = os.environ.get("NEST_API_BASE", NEST_API_BASE).rstrip("/")
    try:
        data = http("GET", f"{base}/enterprises/{urllib.parse.quote(project_id)}/devices", bearer=access_token)
    except (SystemExit, OSError) as exc:
        say(f"\nCould not list the devices: {exc}")
        say("Enable the Smart Device Management API in the Google Cloud project that owns the OAuth client.")
        return
    thermostats = [d for d in data.get("devices", []) if d.get("type") == NEST_THERMOSTAT]
    say(f"\nDevice Access authorization complete. Thermostats: {len(thermostats)}")
    for device in thermostats:
        room = next((r.get("displayName") for r in device.get("parentRelations", []) if r.get("displayName")), "")
        say(f"  NEST_DEVICE_ID={device.get('name', '').rsplit('/', 1)[-1]}  {room}".rstrip())


def cmd_tesla_login(args: argparse.Namespace) -> None:
    client_id = need(args.client_id, "--client-id", "TESLA_CLIENT_ID")
    redirect_uri = need(args.redirect_uri, "--redirect-uri", "TESLA_REDIRECT_URI")
    secret = client_secret("TESLA_CLIENT_SECRET", "Tesla")
    state = secrets.token_urlsafe(16)
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": TESLA_USER_SCOPES,
            "state": state,
            # Without this the consent screen lets scopes be unticked, which would leave a
            # token that cannot stop charging.
            "require_requested_scopes": "true",
        }
    )
    say("Open this link, sign in to your Tesla account and approve the requested access:\n")
    say(f"{TESLA_AUTH_URL}?{query}")
    code = read_code(state)
    tokens = http(
        "POST",
        args.token_url,
        form={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": secret,
            "code": code,
            "audience": args.audience,
            "redirect_uri": redirect_uri,
        },
    )
    emit_refresh_token(tokens)


def cmd_tesla_register(args: argparse.Namespace) -> None:
    client_id = need(args.client_id, "--client-id", "TESLA_CLIENT_ID")
    # Tesla requires a lowercase domain that shares its root with an allowed origin of the app.
    domain = need(args.domain, "--domain", "TESLA_DOMAIN").strip().lower()
    domain = domain.removeprefix("https://").removeprefix("http://").strip("/")
    key_url = f"https://{domain}{KEY_PATH}"
    say(f"Checking {key_url} ...")
    try:
        request = urllib.request.Request(key_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=15) as response:
            if b"BEGIN PUBLIC KEY" not in response.read():
                sys.exit("That URL answers, but it does not serve a PEM public key.")
    except urllib.error.URLError as exc:
        sys.exit(f"Public key not reachable: {exc}")
    secret = client_secret("TESLA_CLIENT_SECRET", "Tesla")
    partner = http(
        "POST",
        args.token_url,
        form={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
            "scope": TESLA_PARTNER_SCOPES,
            "audience": args.audience,
        },
    )
    result = http(
        "POST",
        f"{args.audience}/api/1/partner_accounts",
        json_body={"domain": domain},
        bearer=partner["access_token"],
    )
    say("Partner registration:", json.dumps(result.get("response", result))[:500])
    try:  # free call that proves Tesla now knows the key for this domain
        check = http(
            "GET",
            f"{args.audience}/api/1/partner_accounts/public_key?domain={urllib.parse.quote(domain)}",
            bearer=partner["access_token"],
        )
        say("Registered public key:", json.dumps(check.get("response", check))[:300])
    except SystemExit as exc:
        say(f"Could not read the registration back: {exc}")
    say("\nNext: run tesla-login. Only after that, on a phone with the Tesla app, near the car, open:")
    say(f"  https://tesla.com/_ak/{domain}   (add ?vin=<VIN> if your account has several cars)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    google = sub.add_parser("google", help="get a Google Nest (SDM) refresh token")
    google.add_argument("--client-id", default=os.environ.get("GOOGLE_CLIENT_ID"))
    google.add_argument("--project-id", default=os.environ.get("NEST_PROJECT_ID"), help="Device Access project ID")
    google.add_argument(
        "--redirect-uri",
        default=os.environ.get("GOOGLE_REDIRECT_URI", "https://www.google.com"),
        help="must be an authorized redirect URI of your OAuth client",
    )
    google.set_defaults(func=cmd_google)

    for name, func, text in (
        ("tesla-login", cmd_tesla_login, "get a Tesla refresh token"),
        ("tesla-register", cmd_tesla_register, "register your key-hosting domain with the Fleet API"),
    ):
        tesla = sub.add_parser(name, help=text)
        tesla.add_argument("--client-id", default=os.environ.get("TESLA_CLIENT_ID"))
        tesla.add_argument("--audience", default=os.environ.get("TESLA_API_BASE", TESLA_API_BASE))
        tesla.add_argument("--token-url", default=os.environ.get("TESLA_TOKEN_URL", TESLA_TOKEN_URL))
        if name == "tesla-login":
            tesla.add_argument("--redirect-uri", default=os.environ.get("TESLA_REDIRECT_URI"))
        else:
            tesla.add_argument("--domain", default=os.environ.get("TESLA_DOMAIN"), help="domain hosting your public key")
        tesla.set_defaults(func=func)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
