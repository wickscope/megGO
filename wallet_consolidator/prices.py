"""USD prices from DefiLlama's free coins API (no key). Optional; failures => unpriced."""
from __future__ import annotations

import logging

log = logging.getLogger("wc.prices")

STABLE_HINTS = {"USDT", "USDC", "BUSD", "FDUSD", "DAI", "USDC.e", "RLUSD", "TUSD", "USDP"}


class Prices:
    def __init__(self, http, cfg):
        self.http = http
        self.cfg = cfg
        self.cache: dict[str, float | None] = {}
        self.symbols: dict[str, str] = {}

    def fetch(self, ids: set[str]):
        if not self.cfg.get("prices", True):
            return
        todo = [i for i in ids if i and i not in self.cache]
        base = self.cfg.get("price_source", "https://coins.llama.fi/prices/current/")
        for k in range(0, len(todo), 60):
            chunk = todo[k:k + 60]
            try:
                j = self.http.get_json(base + ",".join(chunk)) or {}
                coins = j.get("coins", {})
                for i in chunk:
                    c = coins.get(i) or coins.get(i.lower())
                    if c is None:
                        # llama keys are case-sensitive for some chains; try a case-insensitive match
                        c = next((v for kk, v in coins.items() if kk.lower() == i.lower()), None)
                    if c and c.get("symbol"):
                        self.symbols[i] = str(c["symbol"]).upper()
                    self.cache[i] = float(c["price"]) if c and c.get("price") is not None and c.get("confidence", 1) >= 0.5 else None
            except Exception as e:
                log.warning("price lookup failed: %s", e)
                for i in chunk:
                    self.cache.setdefault(i, None)

    def get(self, pid: str | None) -> float | None:
        if not pid:
            return None
        return self.cache.get(pid)

    def apply(self, holdings):
        self.fetch({h.price_id for h in holdings if h.price_id})
        for h in holdings:
            p = self.get(h.price_id)
            if p is None and h.symbol in STABLE_HINTS and h.extra.get("stable_ok"):
                p = 1.0
            h.usd = float(h.amount) * p if p is not None else None
            if h.symbol.endswith("…") and h.price_id in self.symbols:
                h.symbol = self.symbols[h.price_id]
