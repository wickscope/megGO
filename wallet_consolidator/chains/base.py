from __future__ import annotations

import logging
from rich.markup import escape
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from ..models import Action, Holding, Skipped


@dataclass
class Ctx:
    cfg: dict
    http: object
    prices: object
    journal: object
    run_id: str
    out: object = None           # console printer (rich Console)


@dataclass
class PlanResult:
    actions: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    notes: list = field(default_factory=list)       # human-readable warnings / manual review
    extra_accounts: dict = field(default_factory=dict)  # e.g. a configured gas funder key


class SkipAction(Exception):
    """Live re-check shows nothing to do (already swept / below threshold)."""


class Chain:
    family = ""

    def __init__(self, name: str, ctx: Ctx):
        self.name = name
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.ccfg = ctx.cfg["chains"][name]
        self.http = ctx.http
        self.log = logging.getLogger(f"wc.{name}")
        self.symbol = self.ccfg.get("symbol", name.upper())
        self.min_usd = float(self.cfg.get("min_usd", 1.0))

    # ---- helpers
    def say(self, msg):
        self.log.info(msg)
        if self.ctx.out:
            self.ctx.out.print(f"\\[{self.name}] " + escape(str(msg)), highlight=False)

    def native_price(self) -> Optional[float]:
        self.ctx.prices.fetch({self.ccfg.get("price_id")})
        return self.ctx.prices.get(self.ccfg.get("price_id"))

    def usd(self, amount_native: Decimal) -> Optional[float]:
        p = self.native_price()
        return None if p is None else float(amount_native) * p

    def worth(self, usd: Optional[float], unpriced_ok=False) -> bool:
        if usd is None:
            return unpriced_ok or bool(self.cfg.get("include_unpriced"))
        return usd >= self.min_usd

    def skip(self, h: Holding, reason: str) -> Skipped:
        return Skipped(self.name, h.address, h.line, h.asset, h.symbol, str(h.amount), h.usd, reason)

    def destination(self) -> str:
        return (self.cfg.get("destinations") or {}).get(self.name, "") or ""

    def funder_spec(self) -> str:
        gf = self.cfg.get("gas_funder") or {}
        if isinstance(gf, str):
            return gf
        return gf.get(self.name) or gf.get("default") or "auto"

    def wait_until(self, fn, timeout=None, every=3.0):
        timeout = timeout or float(self.cfg.get("confirm_timeout_s", 300))
        end = time.time() + timeout
        while time.time() < end:
            r = fn()
            if r is not None:
                return r
            time.sleep(every)
        return None

    # ---- interface (implemented by subclasses)
    def validate_destination(self, addr: str) -> bool: ...
    def probe(self, acct) -> Optional[dict]: ...
    def scan_account(self, acct, info) -> list[Holding]: ...
    def trace(self, accounts, own: set) -> dict: ...
    def plan(self, holdings, accounts, scan_info) -> PlanResult: ...
    def test_action(self, holdings, accounts) -> Optional[Action]: ...
    def execute(self, action: Action, accounts: dict) -> Action: ...
    def resolve_pending(self, addr: str) -> bool:
        """Return True if the address has no unresolved in-flight tx (safe to send)."""
        return True
