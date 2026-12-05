from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Optional


@dataclass
class Holding:
    chain: str
    address: str
    line: int
    source: str
    kind: str                 # native | token | stake | trustline | utxo
    asset: str                # 'native', contract / mint / 'CUR.issuer' / 'txid:vout'
    symbol: str
    amount: Decimal
    raw: int = 0              # smallest units (wei, lamports, drops, sats); 0 for IOUs
    decimals: int = 0
    usd: Optional[float] = None
    price_id: Optional[str] = None
    extra: dict = field(default_factory=dict)

    def row(self):
        d = asdict(self)
        d["amount"] = str(self.amount)
        d["usd"] = None if self.usd is None else round(self.usd, 2)
        d["extra"] = json.dumps(self.extra, default=str) if self.extra else ""
        return d


@dataclass
class Action:
    chain: str
    kind: str                 # test | fund_gas | token | native | close_accounts | stake_deactivate |
                              # stake_withdraw | trustline | trustline_remove | account_delete | btc_sweep
    from_addr: str
    to_addr: str
    asset: str
    symbol: str
    amount: Decimal           # planned (re-checked live just before signing)
    usd: Optional[float] = None
    line: int = 0
    params: dict = field(default_factory=dict)
    note: str = ""
    status: str = "planned"   # planned | sent | confirmed | failed | skipped
    txid: str = ""
    error: str = ""

    @property
    def id(self) -> str:
        key = json.dumps([self.chain, self.kind, self.from_addr, self.to_addr, self.asset,
                          self.params.get("idkey", "")], sort_keys=True)
        return hashlib.sha256(key.encode()).hexdigest()[:20]

    def row(self):
        d = asdict(self)
        d["amount"] = str(self.amount)
        d["id"] = self.id
        d["params"] = {k: v for k, v in self.params.items() if not k.startswith("_")}
        return d


@dataclass
class Skipped:
    chain: str
    address: str
    line: int
    asset: str
    symbol: str
    amount: str
    usd: Optional[float]
    reason: str
