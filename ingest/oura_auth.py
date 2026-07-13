"""One-time Oura OAuth2 setup. Run this ONCE (on the Mac, with a browser) to authorize.

Since Oura retired Personal Access Tokens (Dec 2025), read access now requires OAuth2.
This does the browser handshake, exchanges the code for a refresh token, and saves it to
config/oura_token.json. After that, ingest/sync_oura.py refreshes access tokens on its own
forever (no browser needed) — so this file is only ever run at setup, or if the refresh
token is ever revoked.

SETUP (only you can do these — they log into your Oura account):
  1. Go to  https://cloud.ouraring.com/oauth/applications  and "Create New Application".
     - Add a Redirect URI EXACTLY:  http://localhost:8123/callback
     - Copy the Client ID and Client Secret it gives you.
  2. Run:   venv/bin/python ingest/oura_auth.py
     Paste the Client ID and Secret when asked. A browser opens; log in and click Allow.
     Done — the refresh token is saved and syncing can begin.
"""
import os
import sys
import json
import time
import base64
import webbrowser
import urllib.parse
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

HERE = os.path.dirname(__file__)
TOKEN_PATH = os.path.join(HERE, "..", "config", "oura_token.json")
ENV_PATH = os.path.join(HERE, "..", "config", ".env")

REDIRECT_URI = "http://localhost:8123/callback"
AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
# New-portal apps (moi.ouraring.com issuer) exchange codes here, NOT the legacy
# api.ouraring.com/oauth/token — that older server returns "invalid_client" for new apps.
# (Endpoint confirmed from the moi OIDC discovery document.)
TOKEN_URL = "https://moi.ouraring.com/oauth/v2/ext/oauth-token"
# Scopes for full personal history. 'daily' covers sleep/readiness/activity summaries.
SCOPES = "email personal daily heartrate workout tag session spo2"

_auth_code = {}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(q.query)
        _auth_code["code"] = params.get("code", [None])[0]
        _auth_code["error"] = params.get("error", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        msg = "Oura authorized — you can close this tab and return to the terminal."
        if _auth_code.get("error"):
            msg = f"Authorization failed: {_auth_code['error']}"
        self.wfile.write(f"<html><body><h2>{msg}</h2></body></html>".encode())

    def log_message(self, *a):
        pass  # keep the terminal clean


def _post_form(url, data, basic=None):
    """POST form data. `basic` = (id, secret) tuple to send as HTTP Basic auth header."""
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if basic:
        cred = base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        req.add_header("Authorization", f"Basic {cred}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def exchange_code(code, client_id, client_secret):
    """Exchange an auth code for tokens. Tries body creds, then HTTP Basic, and on
    failure prints the server's actual error body so we can see WHY it 401'd."""
    base = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
    }
    attempts = [
        ("client creds in body", {**base, "client_id": client_id, "client_secret": client_secret}, None),
        ("client creds via HTTP Basic", {**base, "client_id": client_id}, (client_id, client_secret)),
    ]
    last_err = None
    for label, payload, basic in attempts:
        try:
            return _post_form(TOKEN_URL, payload, basic=basic)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            last_err = f"[{label}] HTTP {e.code}: {detail}"
            print("  token exchange failed " + last_err)
    sys.exit("\nToken exchange failed both ways.\n" + (last_err or "") +
             "\n\nMost likely: the Redirect URI on the Oura app doesn't EXACTLY equal\n"
             f"  {REDIRECT_URI}\n"
             "or the Client ID/Secret in config/.env don't match the app. Fix and re-run.")


def _creds():
    """Get client_id/secret from env or config/.env; fall back to interactive prompt."""
    if load_dotenv:
        load_dotenv(ENV_PATH)
    cid = os.environ.get("OURA_CLIENT_ID", "").strip()
    secret = os.environ.get("OURA_CLIENT_SECRET", "").strip()
    if cid and secret:
        print("Using OURA_CLIENT_ID / OURA_CLIENT_SECRET from config/.env")
        return cid, secret
    # no creds in env — ask, but only if we actually have an interactive terminal
    if not sys.stdin.isatty():
        sys.exit(
            "No OURA_CLIENT_ID / OURA_CLIENT_SECRET found in config/.env, and this isn't an\n"
            "interactive terminal so I can't prompt. Add them to config/.env, then re-run."
        )
    return input("Oura Client ID: ").strip(), input("Oura Client Secret: ").strip()


def main():
    client_id, client_secret = _creds()
    if not client_id or not client_secret:
        sys.exit("Need both Client ID and Client Secret.")

    # 1. Send the user to Oura to log in and consent.
    auth_params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": "setup",
    }
    url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(auth_params)
    print("\nOpening your browser to authorize Oura...")
    print("If it doesn't open, paste this URL into a browser:\n" + url + "\n")

    # 2. Catch the redirect on localhost:8123 to grab the ?code=...
    server = HTTPServer(("localhost", 8123), _Handler)
    webbrowser.open(url)
    print("Waiting for you to click Allow...")
    while "code" not in _auth_code:
        server.handle_request()
    if _auth_code.get("error") or not _auth_code.get("code"):
        sys.exit(f"Authorization failed: {_auth_code.get('error')}")

    # 3. Exchange the code for access + refresh tokens.
    tok = exchange_code(_auth_code["code"], client_id, client_secret)
    if "refresh_token" not in tok:
        sys.exit(f"No refresh token returned: {tok}")

    store = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": tok["refresh_token"],
        "access_token": tok.get("access_token"),
        "expires_at": int(time.time()) + int(tok.get("expires_in", 0)),
    }
    with open(TOKEN_PATH, "w") as f:
        json.dump(store, f, indent=2)
    os.chmod(TOKEN_PATH, 0o600)
    print(f"\nSaved credentials to {os.path.relpath(TOKEN_PATH)}")
    print("You can now run:  venv/bin/python ingest/sync_oura.py")


if __name__ == "__main__":
    main()
