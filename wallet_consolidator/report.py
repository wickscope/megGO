"""Reports: terminal tables + CSV + JSON + Markdown summary. Never contains secrets."""
from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict
from pathlib import Path

from rich.console import Console
from rich.table import Table


def fmt_usd(v):
    return "?" if v is None else f"${v:,.2f}"


def write_csv(path: Path, rows: list[dict]):
    if not rows:
        path.write_text("")
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def write_json(path: Path, obj):
    path.write_text(json.dumps(obj, indent=2, default=str))


def holdings_table(console: Console, holdings, title="Funds found"):
    t = Table(title=title, show_lines=False)
    for c in ("chain", "line", "address", "asset", "amount", "USD", "path/source"):
        t.add_column(c, overflow="fold")
    for h in sorted(holdings, key=lambda h: (h.chain, -(h.usd or 0))):
        if h.kind == "trustline" and h.amount == 0:
            continue
        if h.kind == "token" and h.raw == 0:
            continue
        t.add_row(h.chain, str(h.line), h.address, h.symbol + ("" if h.kind in ("native", "utxo") else f" ({h.kind})"),
                  f"{h.amount:.8f}".rstrip("0").rstrip("."), fmt_usd(h.usd), h.source)
    console.print(t)


def plan_table(console: Console, actions, title="Sweep plan (dry run)"):
    t = Table(title=title)
    for c in ("#", "chain", "action", "from", "to", "asset", "amount", "USD", "note"):
        t.add_column(c, overflow="fold")
    for i, a in enumerate(actions, 1):
        t.add_row(str(i), a.chain, a.kind, a.from_addr, a.to_addr, a.symbol,
                  f"{a.amount:.8f}".rstrip("0").rstrip(".") if a.amount else "-", fmt_usd(a.usd), a.note)
    console.print(t)


def result_table(console: Console, actions, title="Results"):
    t = Table(title=title)
    for c in ("chain", "action", "from", "asset", "amount", "status", "txid / reason"):
        t.add_column(c, overflow="fold")
    for a in actions:
        color = {"confirmed": "green", "sent": "yellow", "failed": "red", "skipped": "dim"}.get(a.status, "")
        t.add_row(a.chain, a.kind, a.from_addr, a.symbol, f"{a.amount:.8f}".rstrip("0").rstrip(".") if a.amount else "-",
                  f"[{color}]{a.status}[/{color}]" if color else a.status, a.txid or a.error)
    console.print(t)


def make_report_dir(base: str, label: str) -> Path:
    from datetime import datetime
    d = Path(base).expanduser() / f"{datetime.now():%Y%m%d-%H%M%S}-{label}"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d
