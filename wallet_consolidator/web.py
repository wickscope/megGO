"""megGO - a tiny local web dashboard on top of the consolidation engine.

Binds to 127.0.0.1 only. Every request needs a random session token and a matching Host/Origin.
Secrets are read by the server from the path you give it and never sent to the browser.
There are no settings: the engine runs with its built-in defaults.
"""
from __future__ import annotations

import argparse
import hmac
import io
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml
from rich.text import Text

from . import __version__
from .cli import PROJECT_DIR, save_plan, save_scan, setup
from .config import EVM_CHAINS
from .report import write_csv, write_json
from .runner import Runner

APP = "megGO"
HOME = Path(os.environ.get("MEGGO_DIR") or PROJECT_DIR)          # where state/ and reports/ live
UI = Path(__file__).parent / "webui" / "index.html"
SPENDING_KINDS = ("native", "token", "btc_sweep", "trustline", "account_delete", "stake_withdraw")

EXPLORERS = {
    "mainnet": {"bsc": "https://bscscan.com/tx/{}", "eth": "https://etherscan.io/tx/{}",
                "base": "https://basescan.org/tx/{}", "arbitrum": "https://arbiscan.io/tx/{}",
                "polygon": "https://polygonscan.com/tx/{}", "optimism": "https://optimistic.etherscan.io/tx/{}",
                "sol": "https://solscan.io/tx/{}", "xrp": "https://livenet.xrpl.org/transactions/{}",
                "btc": "https://mempool.space/tx/{}"},
    "testnet": {"bsc": "https://testnet.bscscan.com/tx/{}", "sol": "https://solscan.io/tx/{}?cluster=devnet",
                "xrp": "https://testnet.xrpl.org/transactions/{}", "btc": "https://mempool.space/signet/tx/{}"},
}
CHAIN_NAMES = {"bsc": "BNB Chain", "eth": "Ethereum", "base": "Base", "arbitrum": "Arbitrum", "polygon": "Polygon",
               "optimism": "Optimism", "sol": "Solana", "xrp": "XRP Ledger", "btc": "Bitcoin"}
KIND_TEXT = {"test": "Test send", "fund_gas": "Gas top-up", "native": "Send", "token": "Send token",
             "close_accounts": "Reclaim rent", "stake_deactivate": "Start stake unlock",
             "stake_withdraw": "Withdraw stake", "trustline": "Send token", "trustline_remove": "Remove trust line",
             "account_delete": "Close account", "btc_sweep": "Send"}


class EventConsole:
    """Stands in for the rich console: collects the engine's progress lines for the page."""

    def __init__(self, sink):
        self.sink = sink

    def print(self, *a, **k):
        for obj in a:
            txt = Text.from_markup(str(obj)).plain if isinstance(obj, str) else str(obj)
            for line in txt.splitlines():
                if line.strip():
                    self.sink(line.strip())


def friendly_error(e: BaseException) -> str:
    m = str(e) or e.__class__.__name__
    low = m.lower()
    if isinstance(e, SystemExit):
        if "secrets file not found" in low:
            return "I can't find that secrets file. Check the path (it is read on this computer)."
        if "gpg" in low or "age" in low:
            return m[:200]
        return m[:300]
    if "connection" in low or "timed out" in low or "max retries" in low or "request failed after retries" in low:
        return "I couldn't reach the network. Check your internet connection and try again."
    return "Something went wrong: " + m[:250]


class Store:
    """Saved destinations/path (no secrets)."""

    def __init__(self):
        self.path = HOME / "state" / "meggo.json"

    def load(self):
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {}

    def save(self, d):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(d, indent=2))
        os.chmod(self.path, 0o600)


class App:
    def __init__(self, port: int, token: str):
        self.port, self.token = port, token
        self.store = Store()
        self.lock = threading.Lock()
        self.reset()
        self.base_cfg_path = os.environ.get("MEGGO_CONFIG")   # developer/testing hook, not shown in the UI

    def reset(self):
        self.phase = "idle"          # idle scanning scanned sweeping done error
        self.events: list = []
        self.error = ""
        self.scan_result = None
        self.summary = None
        self.runner = None
        self.plans = None
        self.rdir = None
        self.finished_chains: set = set()
        self.planned_counts: dict = {}
        self.symbols: dict = {}
        self.network = "mainnet"
        self.cfg = None

    def log(self, msg):
        self.events.append({"t": time.strftime("%H:%M:%S"), "msg": msg})

    # ----------------------------------------------------------------- scan
    def start_scan(self, body):
        with self.lock:
            if self.phase in ("scanning", "sweeping"):
                return {"error": "Something is already running."}, 409
            path = (body.get("secrets_path") or "").strip()
            dests = {k: (body.get("destinations", {}).get(k) or "").strip() for k in ("evm", "sol", "xrp", "btc")}
            tag = (body.get("destinations", {}).get("xrp_tag") or "").strip()
            if not path:
                return {"error": "Enter the path to your secrets file first."}, 400
            if not any(dests.values()):
                return {"error": "Enter at least one destination address."}, 400
            if tag and not tag.isdigit():
                return {"error": "The XRP tag must be a number (or leave it empty)."}, 400
            self.reset()
            self.phase = "scanning"
            self.store.save({"secrets_path": path, "destinations": dict(dests, xrp_tag=tag)})
        threading.Thread(target=self._scan, args=(path, dests, tag), daemon=True).start()
        return {"ok": True}, 200

    def _config_file(self, dests, tag) -> str:
        base = {}
        if self.base_cfg_path:
            base = yaml.safe_load(Path(self.base_cfg_path).read_text()) or {}
        d = {}
        for c in EVM_CHAINS:
            if dests["evm"]:
                d[c] = dests["evm"]
        for k in ("sol", "xrp", "btc"):
            if dests[k]:
                d[k] = dests[k]
        base["destinations"] = d
        if tag:
            base["xrp_destination_tag"] = int(tag)
        base.setdefault("gas_funder", {"default": "auto"})
        p = HOME / "state" / "meggo-run-config.yaml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump(base))
        os.chmod(p, 0o600)
        return str(p)

    def _scan(self, path, dests, tag):
        try:
            args = argparse.Namespace(
                secrets=path, config=self._config_file(dests, tag), network=None, chains=None, min_usd=None,
                include_unpriced=None, gap_limit=None, max_index=None, reports_dir=str(HOME / "reports"),
                state_dir=str(HOME / "state"), no_prices=False, verbose=False, xrp_delete=None)
            con = EventConsole(self.log)
            cfg, ctx, runner, parsed, rdir = setup(args, "web", out=con)
            self.cfg, self.runner, self.rdir, self.network = cfg, runner, rdir, cfg["network"]
            self.parsed = parsed
            if not parsed.secrets:
                raise SystemExit("I couldn't find any keys or seed phrases in that file. "
                                 "Is it the right file? (Unreadable lines are never shown, only counted.)")
            problems = []
            labels = {"evm": "BNB / EVM", "sol": "Solana", "xrp": "XRP", "btc": "Bitcoin"}
            for c in runner.chain_names:
                d = (cfg.get("destinations") or {}).get(c, "")
                if d and not runner.chains[c].validate_destination(d):
                    problems.append(CHAIN_NAMES[c])
            if problems:
                raise SystemExit("These destination addresses don't look right for their chain: "
                                 + ", ".join(sorted(set(problems))) + ". Please check them.")
            self.log("Scanning your wallets…")
            runner.scan()
            plans = runner.plan()
            self.plans = plans
            save_scan(runner, parsed, self.rdir)
            save_plan(plans, self.rdir)
            self._build_scan_result()
            self.phase = "scanned"
        except BaseException as e:  # noqa
            logging.getLogger("wc.web").exception("scan failed")
            self.error, self.phase = friendly_error(e), "error"

    def _build_scan_result(self):
        cfg, runner, plans = self.cfg, self.runner, self.plans
        min_usd = float(cfg.get("min_usd", 1.0))
        chains, rows = {}, []
        for c in runner.chain_names:
            cs = runner.scans.get(c)
            if cs is None:
                continue
            dest = (cfg.get("destinations") or {}).get(c, "")
            shown = [h for h in cs.holdings if not (h.kind in ("token", "trustline") and h.amount == 0)
                     and h.usd is not None and h.usd >= min_usd]
            small = [h for h in cs.holdings if h not in shown and h.amount != 0]
            pl = plans.get(c)
            move = sum(a.usd or 0 for a in (pl.actions if pl else []) if a.kind in SPENDING_KINDS)
            chains[c] = dict(name=CHAIN_NAMES[c], destination=dest, wallets=len({h.address for h in shown}),
                             usd=round(sum(h.usd for h in shown), 2), move_usd=round(move, 2),
                             actions=len(pl.actions) if pl else 0, empty=len(cs.empty), small=len(small),
                             errors=len(cs.errors), notes=(pl.notes if pl else []))
            for h in sorted(shown, key=lambda h: -(h.usd or 0)):
                rows.append(dict(chain=c, address=h.address, asset=h.symbol, amount=_fmt_amt(h.amount),
                                 usd=round(h.usd, 2)))
            for h in cs.holdings:
                self.symbols[(c, h.asset)] = h.symbol
            self.planned_counts[c] = (len(pl.actions) if pl else 0)
        self.scan_result = dict(
            chains=chains, rows=rows, total_usd=round(sum(v["usd"] for v in chains.values()), 2),
            move_usd=round(sum(v["move_usd"] for v in chains.values()), 2),
            skipped_small=sum(v["small"] for v in chains.values()),
            skipped_empty=sum(v["empty"] for v in chains.values()),
            unreadable_lines=len(self.parsed.unknown_lines),
            can_sweep=any(v["actions"] and v["destination"] for v in chains.values()),
            no_destination=[v["name"] for v in chains.values() if not v["destination"] and v["usd"] > 0],
            priced=bool(cfg.get("prices", True)))

    # ----------------------------------------------------------------- sweep
    def start_sweep(self, body):
        with self.lock:
            if self.phase != "scanned":
                return {"error": "Run a scan first."}, 409
            if not body.get("confirm"):
                return {"error": "Not confirmed."}, 400
            self.phase = "sweeping"
            self.finished_chains = set()
            self.log("Starting: a small test send on each chain first, then the full sweep.")
        threading.Thread(target=self._sweep, daemon=True).start()
        return {"ok": True}, 200

    def _sweep(self):
        try:
            from .cli import summarize
            plans = {c: p for c, p in self.plans.items() if p.actions}
            for c in self.plans:
                if c not in plans:
                    self.finished_chains.add(c)
            results = self.runner.execute(plans, True, int(self.cfg.get("retry_rounds", 3)),
                                          on_done=lambda c: self.finished_chains.add(c))
            allres = [a for r in results.values() for a in r]
            write_json(self.rdir / "results.json", [a.row() for a in allres])
            write_csv(self.rdir / "results.csv", [dict(a.row(), params="") for a in allres])
            summarize(self.cfg, self.runner, self.plans, results, None, self.rdir, self.parsed)
            self._build_summary()
            self.phase = "done"
        except BaseException as e:  # noqa
            logging.getLogger("wc.web").exception("sweep failed")
            self.error, self.phase = friendly_error(e), "error"

    def txs(self):
        if not self.runner:
            return []
        rows = self.runner.ctx.journal.all_rows(self.runner.ctx.run_id)
        out = []
        for r in sorted(rows, key=lambda r: r["created"]):
            c = r["chain"]
            sym = self.cfg["chains"][c].get("symbol", "") if r["asset"] == "native" else \
                self.symbols.get((c, r["asset"]), r["asset"][:8])
            tmpl = EXPLORERS.get("mainnet" if self.network == "mainnet" else "testnet", {}).get(c)
            if r["kind"] in ("close_accounts",):
                sym = "SOL"
            out.append(dict(chain=c, chain_name=CHAIN_NAMES[c], what=KIND_TEXT.get(r["kind"], r["kind"]),
                            amount=_fmt_amt(r["amount"]) if r["kind"] not in ("close_accounts", "trustline_remove") else "",
                            symbol=sym, status=r["status"], txid=r["txid"], error=r["error"],
                            url=tmpl.format(r["txid"]) if tmpl and r["txid"] else ""))
        return out

    def _build_summary(self):
        js = json.loads((self.rdir / "summary.json").read_text())
        chains, txs = {}, self.txs()
        for c, v in js["chains"].items():
            mine = [t for t in txs if t["chain"] == c]
            chains[c] = dict(name=CHAIN_NAMES[c], moved_usd=round(v.get("moved_usd") or 0, 2),
                             confirmed=sum(1 for t in mine if t["status"] == "confirmed"),
                             problems=[t for t in mine if t["status"] in ("failed",)],
                             pending=sum(1 for t in mine if t["status"] == "sent"),
                             notes=[n for n in v.get("notes", []) if "gas funder:" not in n and "fee payer" not in n])
        self.summary = dict(chains=chains, moved_usd=round(sum(v["moved_usd"] for v in chains.values()), 2),
                            txs=txs, report_name=self.rdir.name)

    # ----------------------------------------------------------------- status
    def status(self, since: int):
        d = dict(phase=self.phase, error=self.error, events=self.events[since:], next=len(self.events),
                 scan=self.scan_result, summary=self.summary, network=self.network)
        if self.phase in ("sweeping", "done"):
            txs = self.txs()
            d["txs"] = txs
            prog = {}
            for c, n in self.planned_counts.items():
                if not n:
                    continue
                mine = [t for t in txs if t["chain"] == c]
                bad = any(t["status"] == "failed" for t in mine)
                prog[c] = dict(name=CHAIN_NAMES[c], planned=n + 1, done=sum(1 for t in mine if t["status"] == "confirmed"),
                               finished=c in self.finished_chains or self.phase == "done", failed=bad)
            d["progress"] = prog
        return d


def _fmt_amt(v) -> str:
    try:
        s = f"{float(v):,.8f}".rstrip("0").rstrip(".")
        return s or "0"
    except Exception:
        return str(v)


class Handler(BaseHTTPRequestHandler):
    server_version = "megGO"
    app: App = None

    def log_message(self, *a):
        pass

    # --- security: Host + Origin + token
    def _allowed(self) -> bool:
        a = self.app
        hosts = {f"127.0.0.1:{a.port}", f"localhost:{a.port}"}
        if self.headers.get("Host", "") not in hosts:
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{h}" for h in hosts}:
            return False
        q = parse_qs(urlparse(self.path).query)
        tok = self.headers.get("X-Meggo-Token") or (q.get("t") or [""])[0]
        return hmac.compare_digest(tok.encode(), a.token.encode())

    def _send(self, code, body, ctype="application/json", extra=None):
        b = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                                    "img-src 'self' data:; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._allowed():
            return self._send(403, "Forbidden. Open the exact link megGO printed in the terminal.", "text/plain")
        u = urlparse(self.path)
        a = self.app
        if u.path == "/":
            html = UI.read_text().replace("__VERSION__", __version__)
            return self._send(200, html, "text/html; charset=utf-8")
        if u.path == "/api/state":
            st = a.store.load()
            return self._send(200, dict(saved=st, version=__version__))
        if u.path == "/api/job":
            since = int((parse_qs(u.query).get("since") or ["0"])[0])
            return self._send(200, a.status(since))
        if u.path == "/api/report" and a.rdir and a.phase in ("done", "scanned", "error"):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for f in sorted(a.rdir.iterdir()):
                    if f.is_file():
                        z.write(f, f"{a.rdir.name}/{f.name}")
            return self._send(200, buf.getvalue(), "application/zip",
                              {"Content-Disposition": f'attachment; filename="meggo-report-{a.rdir.name}.zip"'})
        self._send(404, "Not found", "text/plain")

    def do_POST(self):
        if not self._allowed() or not (self.headers.get("Content-Type", "").startswith("application/json")):
            return self._send(403, {"error": "Forbidden"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(min(n, 100_000)) or b"{}")
        except Exception:
            return self._send(400, {"error": "Bad request"})
        path = urlparse(self.path).path
        if path == "/api/scan":
            r, code = self.app.start_scan(body)
        elif path == "/api/sweep":
            r, code = self.app.start_sweep(body)
        else:
            r, code = {"error": "Not found"}, 404
        self._send(code, r)


def pick_port(preferred=8787) -> int:
    for p in (preferred, 0):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            port = s.getsockname()[1]
            s.close()
            return port
        except OSError:
            s.close()
    raise SystemExit("no free port")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="meggo", description=f"{APP}: local dashboard for wallet-consolidator")
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    ap.add_argument("--version", action="version", version=f"{APP} {__version__}")
    args = ap.parse_args(argv)
    port = pick_port()
    token = secrets.token_urlsafe(24)
    Handler.app = App(port, token)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/?t={token}"
    print(f"\n  {APP} {__version__} is running (only on this computer).\n\n  Open:  {url}\n\n"
          f"  Keep this terminal open while you use the dashboard. Press Ctrl+C to stop.\n", flush=True)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
