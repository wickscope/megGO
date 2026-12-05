"""HTTP helpers: per-host rate limiting, retries with backoff, JSON-RPC.

Nothing secret ever goes through here except signed, public transactions.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from urllib.parse import urlparse

import requests

log = logging.getLogger("wc.net")


class RpcError(Exception):
    def __init__(self, message, code=None, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class Http:
    def __init__(self, default_rps: float = 4.0, host_rps: dict | None = None,
                 retries: int = 5, timeout: float = 25.0):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "wallet-consolidator/0.1"
        self.default_rps = default_rps
        self.host_rps = host_rps or {}
        self.retries = retries
        self.timeout = timeout
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def _wait(self, url: str):
        host = urlparse(url).netloc
        rps = float(self.host_rps.get(host, self.default_rps))
        gap = 1.0 / rps if rps > 0 else 0
        with self._lock:
            now = time.monotonic()
            t = max(now, self._next.get(host, 0))
            self._next[host] = t + gap
        if t > now:
            time.sleep(t - now)

    def request(self, method: str, url: str, **kw):
        kw.setdefault("timeout", self.timeout)
        last = None
        for attempt in range(self.retries + 1):
            self._wait(url)
            try:
                t0 = time.monotonic()
                r = self.s.request(method, url, **kw)
                log.debug("%s %s%s -> %s in %.0fms", method, urlparse(url).netloc, urlparse(url).path[:60],
                          r.status_code, (time.monotonic() - t0) * 1000)
                if r.status_code == 429 or r.status_code >= 500:
                    last = RpcError(f"HTTP {r.status_code} from {urlparse(url).netloc}")
                    ra = r.headers.get("Retry-After")
                    delay = float(ra) if ra and ra.isdigit() else min(30, 1.5 * 2 ** attempt)
                    time.sleep(delay + random.random())
                    continue
                return r
            except (requests.ConnectionError, requests.Timeout) as e:
                last = e
                time.sleep(min(30, 1.5 * 2 ** attempt) + random.random())
        raise RpcError(f"request failed after retries: {last}")

    def get_json(self, url: str, **kw):
        r = self.request("GET", url, **kw)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RpcError(f"HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def get_text(self, url: str, **kw):
        r = self.request("GET", url, **kw)
        if r.status_code >= 400:
            raise RpcError(f"HTTP {r.status_code}: {r.text[:200]}")
        return r.text

    def post_text(self, url: str, data: str, **kw):
        r = self.request("POST", url, data=data, **kw)
        if r.status_code >= 400:
            raise RpcError(f"HTTP {r.status_code}: {r.text[:300]}")
        return r.text

    def jsonrpc(self, url: str, method: str, params=None, *, raise_errors=True):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params if params is not None else []}
        for attempt in range(self.retries + 1):
            r = self.request("POST", url, json=body)
            try:
                j = r.json()
            except ValueError:
                raise RpcError(f"non-JSON reply from {urlparse(url).netloc}: HTTP {r.status_code}")
            if "error" in j and j["error"]:
                err = j["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                code = err.get("code") if isinstance(err, dict) else None
                # node-side rate limit messages: back off and retry
                if code in (-32005, 429, -32429) or "rate" in msg.lower() and "limit" in msg.lower():
                    time.sleep(min(30, 1.5 * 2 ** attempt))
                    continue
                if raise_errors:
                    raise RpcError(msg, code, err.get("data") if isinstance(err, dict) else None)
                return j
            return j.get("result")
        raise RpcError(f"{method}: rate limited after retries")

    def xrpl(self, url: str, method: str, params: dict):
        """rippled JSON-RPC (different envelope)."""
        body = {"method": method, "params": [params]}
        for attempt in range(self.retries + 1):
            r = self.request("POST", url, json=body)
            j = r.json()
            res = j.get("result", {})
            if res.get("status") == "error" and res.get("error") in ("slowDown", "tooBusy"):
                time.sleep(min(30, 1.5 * 2 ** attempt))
                continue
            return res
        raise RpcError(f"{method}: rippled busy after retries")
