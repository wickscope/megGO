"""Local SQLite journal so reruns never double-send.

Each action id is deterministic. Before an address sends anything, all of its earlier
'sent' (unconfirmed) transactions are resolved first (confirmed / definitively failed /
rebroadcast). Amounts are always re-read from the chain right before signing, so a rerun
after a confirmed sweep finds nothing left and sends nothing.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class Journal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute("""CREATE TABLE IF NOT EXISTS tx (
            id TEXT, attempt INTEGER, chain TEXT, kind TEXT, from_addr TEXT, to_addr TEXT, asset TEXT,
            amount TEXT, status TEXT, txid TEXT, raw TEXT, meta TEXT, error TEXT, run_id TEXT,
            created REAL, updated REAL, PRIMARY KEY (id, attempt))""")
        self.db.commit()
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def record_sent(self, action, txid: str, raw: str, meta: dict, run_id: str):
        with self.lock:
            cur = self.db.execute("SELECT COALESCE(MAX(attempt),0) FROM tx WHERE id=?", (action.id,))
            attempt = cur.fetchone()[0] + 1
            now = time.time()
            self.db.execute("INSERT INTO tx VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (action.id, attempt, action.chain, action.kind, action.from_addr, action.to_addr,
                             action.asset, str(action.amount), "sent", txid, raw, json.dumps(meta), "", run_id,
                             now, now))
            self.db.commit()

    def update(self, txid: str, status: str, error: str = ""):
        with self.lock:
            self.db.execute("UPDATE tx SET status=?, error=?, updated=? WHERE txid=?",
                            (status, error[:500], time.time(), txid))
            self.db.commit()

    def pending_for(self, chain: str, from_addr: str):
        with self.lock:
            cur = self.db.execute("SELECT id, txid, raw, meta, kind FROM tx WHERE chain=? AND from_addr=? AND status='sent'",
                                  (chain, from_addr))
            return [dict(id=r[0], txid=r[1], raw=r[2], meta=json.loads(r[3] or "{}"), kind=r[4]) for r in cur.fetchall()]

    def confirmed(self, action_id: str):
        with self.lock:
            cur = self.db.execute("SELECT txid FROM tx WHERE id=? AND status='confirmed'", (action_id,))
            r = cur.fetchone()
            return r[0] if r else None

    def all_rows(self, run_id=None):
        with self.lock:
            q = "SELECT id, attempt, chain, kind, from_addr, to_addr, asset, amount, status, txid, error, run_id, created FROM tx"
            args = ()
            if run_id:
                q += " WHERE run_id=?"
                args = (run_id,)
            cols = ["id", "attempt", "chain", "kind", "from_addr", "to_addr", "asset", "amount", "status", "txid",
                    "error", "run_id", "created"]
            return [dict(zip(cols, r)) for r in self.db.execute(q, args).fetchall()]
