"""Oura API v2 client: OAuth2 (authorization code + PKCE), token refresh, paging, retries."""

from __future__ import annotations

import base64
import email.utils
import hashlib
import http.server
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from . import USER_AGENT
from .config import TOKENS_PATH, Config, read_json, write_private_json

log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
TOKEN_URL = "https://api.ouraring.com/oauth/token"
API_BASE = "https://api.ouraring.com/v2/usercollection/"


class OuraError(Exception):
    pass


class AuthError(OuraError):
    pass


class HTTPStatusError(OuraError):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status} for {url}: {body[:300]}")
        self.status = status
        self.body = body


def _http(method: str, url: str, *, headers: dict | None = None, data: dict | None = None, timeout=60):
    h = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read().decode(errors="replace")


def _retry_after(value: str | None, default: int = 60) -> int:
    """Seconds to wait from a Retry-After header: delay-seconds or an HTTP date."""
    if not value:
        return default
    try:
        return max(0, int(value))
    except ValueError:
        pass
    try:
        return max(0, int(email.utils.parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- auth


def _token_request(cfg: Config, data: dict) -> dict:
    data = {**data, "client_id": cfg.client_id, "client_secret": cfg.client_secret}
    status, _, body = _http("POST", TOKEN_URL, data=data)
    if status != 200:
        raise AuthError(f"Token request failed (HTTP {status}): {body[:300]}")
    tok = json.loads(body)
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 0))
    return tok


def login(cfg: Config, open_browser: bool = True, timeout_s: int = 300) -> dict:
    """Interactive OAuth2 login. Starts a one-shot local server for the redirect."""
    redirect = urllib.parse.urlparse(cfg.redirect_uri)
    if redirect.hostname not in ("localhost", "127.0.0.1"):
        raise AuthError("redirect_uri must point to localhost for the built-in login helper")
    port = redirect.port or 80

    verifier = secrets.token_urlsafe(64)  # 86 chars, within 43..128
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if cfg.scopes.strip():
        params["scope"] = cfg.scopes.strip()
    url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if urllib.parse.urlparse(self.path).path != redirect.path:
                self.send_response(404)
                self.end_headers()
                return
            if q.get("state", [""])[0] != state:
                result["error"] = "state mismatch"
            elif "error" in q:
                result["error"] = q["error"][0]
            else:
                result["code"] = q.get("code", [""])[0]
            ok = "code" in result
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Oura authorization complete. You can close this tab." if ok else f"Authorization failed: {result.get('error')}"
            self.wfile.write(f"<html><body style='font-family:sans-serif'><h2>{msg}</h2></body></html>".encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 1
    print(f"\nOpen this URL to authorize (opening your browser now):\n\n  {url}\n")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    deadline = time.time() + timeout_s
    try:
        while not result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "code" not in result:
        raise AuthError(f"Authorization not completed: {result.get('error', 'timed out')}")

    tok = _token_request(
        cfg,
        {
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": cfg.redirect_uri,
            "code_verifier": verifier,
        },
    )
    write_private_json(TOKENS_PATH, tok)
    return tok


# --------------------------------------------------------------------------- client


class OuraClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tokens = read_json(TOKENS_PATH)
        if not self.tokens:
            raise AuthError("Not authorized yet. Run: oura-dl auth")
        self.requests = 0

    def _refresh(self) -> None:
        log.info("Refreshing access token")
        tok = _token_request(self.cfg, {"grant_type": "refresh_token", "refresh_token": self.tokens["refresh_token"]})
        # Refresh tokens are single-use: persist the new pair immediately.
        write_private_json(TOKENS_PATH, tok)
        self.tokens = tok

    def _access_token(self) -> str:
        if self.tokens.get("expires_at", 0) - 300 < time.time():
            self._refresh()
        return self.tokens["access_token"]

    def get(self, path: str, params: dict | None = None) -> dict:
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        refreshed = False
        for attempt in range(8):
            try:
                status, headers, body = _http("GET", url, headers={"Authorization": f"Bearer {self._access_token()}"})
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                wait = min(2**attempt, 60)
                log.warning("Network error (%s), retrying in %ss", e, wait)
                time.sleep(wait)
                continue
            self.requests += 1
            if status == 200:
                return json.loads(body)
            if status == 401 and not refreshed:
                self._refresh()
                refreshed = True
                continue
            if status == 401:
                raise AuthError("Access denied after token refresh. Run: oura-dl auth")
            if status == 429:
                hdr = {k.lower(): v for k, v in headers.items()}
                wait = _retry_after(hdr.get("retry-after"))
                log.warning("Rate limited (tier=%s); sleeping %ss", hdr.get("x-ratelimit-tier"), wait)
                time.sleep(min(wait, 900) + 1)
                continue
            if status >= 500:
                wait = min(2**attempt * 2, 120)
                log.warning("Server error %s, retrying in %ss", status, wait)
                time.sleep(wait)
                continue
            raise HTTPStatusError(status, body, url)
        raise OuraError(f"Giving up on {url}")

    def iter_documents(self, path: str, params: dict):
        """Yield all items across pages for a collection endpoint."""
        params = dict(params)
        while True:
            page = self.get(path, params)
            yield from page.get("data", [])
            token = page.get("next_token")
            if not token:
                return
            params["next_token"] = token
