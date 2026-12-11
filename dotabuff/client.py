"""Dotabuff HTTP client.

Uses curl_cffi to impersonate a real browser TLS fingerprint (passes
Cloudflare). Optional cookies / user-agent can be supplied via a
session.json file in case Cloudflare tightens up:

    {
      "user_agent": "Mozilla/5.0 ...",          # must match the UA your
                                                 # browser used to obtain the
                                                 # cf_clearance cookie
      "cookies": {"cf_clearance": "...", "csrftoken": "..."}
    }
"""

import json
import random
import sys
import time
from pathlib import Path

from curl_cffi import requests as curl_requests

BASE = "https://www.dotabuff.com"

IMPERSONATIONS = ["chrome", "chrome124", "firefox", "safari"]

FORBIDDEN_HEADERS = {"user-agent", "cookie", "accept-encoding", "content-length"}


class NotFound(RuntimeError):
    """Dotabuff has no such page (HTTP 404). Retrying will not help."""


def load_session(path: Path | None) -> dict:
    if not path or not path.exists():
        return {}
    data = json.loads(path.read_text())
    return {"user_agent": data.get("user_agent"), "cookies": data.get("cookies") or {}}


class RateLimiter:
    def __init__(self, min_delay: float = 2.0, max_delay: float = 4.5):
        self.min_delay = min_delay
        self.max_delay = max_delay
        self._last = 0.0

    def wait(self):
        now = time.monotonic()
        delay = random.uniform(self.min_delay, self.max_delay)
        remaining = self._last + delay - now
        if remaining > 0:
            time.sleep(remaining)
        self._last = time.monotonic()


class DotabuffClient:
    def __init__(
        self,
        session_file: Path | None = None,
        impersonate: str = "chrome",
        min_delay: float = 2.0,
        max_delay: float = 4.5,
        verbose: bool = True,
    ):
        self.session = load_session(session_file)
        self.session.setdefault("cookies", {})
        self.impersonate = impersonate
        self.rate = RateLimiter(min_delay, max_delay)
        self.verbose = verbose
        # one HTTP session for the whole run: connections are reused and any
        # cookie Cloudflare refreshes mid-run is kept
        self.http = curl_requests.Session(impersonate=impersonate)
        for name, value in self.session["cookies"].items():
            self.http.cookies.set(name, value, domain="www.dotabuff.com", path="/")

    def get(self, path: str, params: dict | None = None, retries: int = 4) -> str:
        url = path if path.startswith("http") else BASE + path
        headers = {"accept": "text/html,application/xhtml+xml"}
        ua = self.session.get("user_agent")
        if ua:
            headers["user-agent"] = ua
        for attempt in range(retries + 1):
            self.rate.wait()
            try:
                resp = self.http.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=45,
                    allow_redirects=True,
                )
            except curl_requests.errors.RequestsError as e:  # noqa: SLF001
                if attempt < retries:
                    wait = 2 ** attempt * 5
                    self.log(f"network error {e}; retrying in {wait}s")
                    time.sleep(wait)
                    continue
                raise

            code = resp.status_code
            if code == 200:
                return resp.text
            if code in (403, 500, 502, 503, 504, 429):
                if attempt < retries:
                    wait = 2 ** attempt * 10
                    self.log(f"HTTP {code} on {url}; backing off {wait}s")
                    time.sleep(wait)
                    continue
                raise RuntimeError(
                    f"HTTP {code} on {url} after {retries + 1} attempts. "
                    "Cloudflare is likely challenging you: refresh cookies in your "
                    "browser, export to session.json (matching user-agent), or try "
                    "another --impersonate value."
                )
            # every failure leaves this method as a RuntimeError, so one bad
            # page can be skipped by callers without ending a long job
            if code == 404:
                raise NotFound(f"HTTP 404 on {url}")
            raise RuntimeError(f"HTTP {code} on {url}")
        raise RuntimeError("unreachable")

    def log(self, msg: str):
        if self.verbose:
            print(msg, file=sys.stderr, flush=True)
