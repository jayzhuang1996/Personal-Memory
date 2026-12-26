"""Official X user OAuth, with refresh tokens stored locally at mode 600."""

from __future__ import annotations
import json
import time
from pathlib import Path
from requests_oauthlib import OAuth2Session

CONFIG = Path.home() / ".config/gbrain/x-client.json"
TOKEN = Path.home() / ".config/gbrain/x-token.json"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
SCOPES = ["tweet.read", "users.read", "bookmark.read", "offline.access"]


def store(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=0o600, exist_ok=True)
    tmp.chmod(0o600)
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def session() -> OAuth2Session:
    if not CONFIG.exists() or not TOKEN.exists():
        raise RuntimeError("X OAuth connection required")
    cfg = json.loads(CONFIG.read_text())
    token = json.loads(TOKEN.read_text())
    s = OAuth2Session(cfg["client_id"], token=token)
    if token.get("expires_at", 0) <= time.time() + 90:
        if not token.get("refresh_token"):
            raise RuntimeError("X offline authorization required")
        s.refresh_token(
            TOKEN_URL,
            refresh_token=token["refresh_token"],
            client_id=cfg["client_id"],
            auth=(cfg["client_id"], cfg["client_secret"])
            if cfg.get("client_secret")
            else None,
            timeout=20,
        )
        store(TOKEN, s.token)
    return s


def authorize(client_id: str, secret: str = "") -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlsplit

    callback = "http://127.0.0.1:8768/callback"
    s = OAuth2Session(client_id, redirect_uri=callback, scope=SCOPES, pkce="S256")
    url, state = s.authorization_url("https://x.com/i/oauth2/authorize")
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parts = urlsplit(self.path)
            q = parse_qs(parts.query)
            if parts.path != "/callback" or q.get("state", [""])[0] != state:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Invalid callback")
                return
            if "error" in q:
                result["error"] = True
            else:
                try:
                    # Pass only the code after the state has been checked. No insecure HTTP override.
                    token = s.fetch_token(
                        TOKEN_URL,
                        code=q["code"][0],
                        include_client_id=True,
                        auth=(client_id, secret) if secret else None,
                        timeout=20,
                    )
                    # Retain the successful consent even when API billing blocks verification.
                    store(
                        CONFIG,
                        dict(
                            client_id=client_id,
                            client_secret=secret,
                            redirect_uri=callback,
                        ),
                    )
                    store(TOKEN, token)
                    me = s.get("https://api.x.com/2/users/me", timeout=20)
                    me.raise_for_status()
                    if me.json()["data"]["username"].lower() != "jayzhuang1":
                        raise ValueError("Wrong X account")
                    store(
                        CONFIG,
                        dict(
                            client_id=client_id,
                            client_secret=secret,
                            redirect_uri=callback,
                        ),
                    )
                    store(TOKEN, token)
                    result["ok"] = True
                except Exception as error:
                    print(
                        "OAuth callback failed",
                        type(error).__name__,
                        "HTTP",
                        getattr(getattr(error, "response", None), "status_code", None),
                        flush=True,
                    )
                    response = getattr(error, "response", None)
                    if response is not None:
                        try:
                            info = response.json()
                            print(
                                "X API error",
                                {
                                    k: info[k]
                                    for k in ("title", "detail", "reason")
                                    if k in info
                                },
                                flush=True,
                            )
                        except ValueError:
                            pass
                    result["error"] = True
            self.send_response(200 if result.get("ok") else 400)
            self.end_headers()
            self.wfile.write(
                b"GBrain X authorization saved. You may close this tab."
                if result.get("ok")
                else b"Authorization failed. Check app permissions and account."
            )

    with HTTPServer(("127.0.0.1", 8768), Callback) as server:
        server.timeout = 10
        print(
            "Open this authorization URL and sign in as @jayzhuang1. The app callback must exactly match "
            + callback,
            flush=True,
        )
        import os

        if os.environ.get("GBRAIN_OPEN_OAUTH_BROWSER") == "1":
            import subprocess

            subprocess.run(["open", url], check=True)
            print("X consent page opened", flush=True)
        else:
            print(url, flush=True)
        expires = time.time() + 300
        while not result and time.time() < expires:
            server.handle_request()
    if not result.get("ok"):
        raise RuntimeError("Authorization incomplete")


if __name__ == "__main__":
    import argparse
    import getpass

    parser = argparse.ArgumentParser()
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--confidential", action="store_true")
    parser.add_argument("--secret-dialog", action="store_true")
    parser.add_argument("--open-browser", action="store_true")
    a = parser.parse_args()
    try:
        secret = ""
        if a.secret_dialog:
            import subprocess

            prompt = 'tell application "System Events" to display dialog "Enter the OAuth 2.0 Client Secret for your X app. It will be used locally to connect GBrain." default answer "" with hidden answer buttons {"Cancel", "Connect"} default button "Connect" with title "Connect GBrain to X"'
            script = (
                "set response to ("
                + prompt.replace('tell application "System Events" to ', "")
                + ")\nreturn text returned of response"
            )
            result = subprocess.run(
                ["osascript", "-e", script], capture_output=True, text=True, check=True
            )
            secret = result.stdout.rstrip("\n")
            if not secret:
                raise ValueError("Empty secret")
        elif a.confidential:
            secret = getpass.getpass("Client secret: ")
        if a.open_browser:
            import os

            os.environ["GBRAIN_OPEN_OAUTH_BROWSER"] = "1"
        authorize(a.client_id, secret)
    except Exception as error:
        raise SystemExit("X connection failed: " + type(error).__name__)
