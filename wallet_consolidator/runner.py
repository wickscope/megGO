"""Orchestration: scan -> trace -> plan -> (test) -> execute -> retry -> summary."""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from .chains import make_chain
from .chains.base import Ctx, PlanResult, SkipAction
from .config import ALL_CHAINS, EVM_CHAINS
from .keys import load_gas_funder_key
from .models import Action, Skipped

log = logging.getLogger("wc.run")


def family_of(chain: str) -> str:
    return "evm" if chain in EVM_CHAINS else chain


@dataclass
class ChainScan:
    chain: str
    holdings: list = field(default_factory=list)
    active: list = field(default_factory=list)       # Account objects with activity
    empty: list = field(default_factory=list)        # (address, line, source)
    errors: list = field(default_factory=list)       # (address, line, message)
    probed: int = 0


class Runner:
    def __init__(self, cfg, ctx: Ctx, groups, parsed, chains: list[str], console):
        self.cfg = cfg
        self.ctx = ctx
        self.groups = groups
        self.parsed = parsed
        self.chain_names = chains
        self.console = console
        self.chains = {c: make_chain(c, ctx) for c in chains}
        self.scans: dict[str, ChainScan] = {}
        self.accounts: dict[str, dict] = {c: {} for c in chains}   # chain -> address -> Account
        self.lock = threading.Lock()
        self.initial: dict[str, dict] = {}     # first-scan stats, kept for the summary
        self.scanned: dict[str, set] = {}       # addresses with activity found in the first scan

    # ------------------------------------------------------------------ scan
    def _probe(self, ch, acct, cs: ChainScan, seen: set):
        with self.lock:
            if acct.address in seen:
                return "dup"
            seen.add(acct.address)
            cs.probed += 1
        try:
            info = ch.probe(acct)
        except SystemExit:
            raise
        except Exception as e:
            with self.lock:
                cs.errors.append((acct.address, acct.line, str(e)[:200]))
            return "error"
        if info is None:
            with self.lock:
                cs.empty.append((acct.address, acct.line, acct.source))
            return "empty"
        try:
            hs = ch.scan_account(acct, info)
        except Exception as e:
            with self.lock:
                cs.errors.append((acct.address, acct.line, "deep scan: " + str(e)[:200]))
            hs = []
        with self.lock:
            cs.active.append(acct)
            cs.holdings.extend(hs)
            self.accounts[ch.name][acct.address] = acct
        return "active"

    def _scan_group(self, ch, g, cs, seen):
        if not g.is_hd:
            for a in g.fixed:
                self._probe(ch, a, cs, seen)
            return
        gap_limit = int(self.cfg.get("gap_limit", 5))
        max_index = int(self.cfg.get("max_index", 50))
        min_index = int(self.cfg.get("min_index", 1))
        gap, i = 0, 0
        while i <= max_index:
            r = self._probe(ch, g.derive(i), cs, seen)
            gap = 0 if r == "active" else gap + (0 if r == "dup" else 1)
            i += 1
            if gap >= gap_limit and i >= min_index:
                break

    def scan(self):
        def one(chain):
            t0 = time.time()
            ch = self.chains[chain]
            cs = ChainScan(chain)
            seen: set = set()
            fam = family_of(chain)
            groups = self.groups.get(fam, [])
            # fixed keys first (cheap), then HD groups in parallel
            with ThreadPoolExecutor(max_workers=int(self.cfg.get("workers", 4))) as ex:
                futs = [ex.submit(self._scan_group, ch, g, cs, seen) for g in groups]
                for f in futs:
                    f.result()
            self.ctx.prices.apply(cs.holdings)
            cs.seconds = time.time() - t0
            return cs

        with ThreadPoolExecutor(max_workers=len(self.chain_names) or 1) as ex:
            futs = {ex.submit(one, c): c for c in self.chain_names}
            for f in as_completed(futs):
                c = futs[f]
                try:
                    self.scans[c] = f.result()
                except SystemExit as e:
                    self.console.print(f"[red]{e}[/red]")
                    self.scans[c] = ChainScan(c, errors=[("-", 0, str(e))])
                except Exception as e:
                    self.console.print(f"[red]\\[{c}] scan failed: {e}[/red]")
                    self.scans[c] = ChainScan(c, errors=[("-", 0, str(e)[:300])])
                cs = self.scans[c]
                usd = sum(h.usd or 0 for h in cs.holdings)
                self.scanned[c] = {a.address for a in cs.active}
                self.initial[c] = dict(probed=cs.probed, active=len(cs.active), empty=len(cs.empty),
                                       errors=len(cs.errors), usd=usd)
                self.console.print(f"\\[{c}] checked {cs.probed} addresses: {len(cs.active)} with activity, "
                                   f"{len(cs.empty)} empty/unused, {len(cs.errors)} errors, ≈ ${usd:,.2f} "
                                   f"({getattr(cs, 'seconds', 0):.0f}s)")
        return self.scans

    def all_holdings(self):
        return [h for c in self.chain_names for h in self.scans.get(c, ChainScan(c)).holdings]

    # ------------------------------------------------------------------ trace
    def trace(self):
        out = {"edges": [], "contracts": [], "history_unavailable": {}}
        for c in self.chain_names:
            cs = self.scans.get(c)
            if not cs or not cs.active:
                continue
            own = set(self.accounts[c].keys())
            t0 = time.time()
            try:
                r = self.chains[c].trace(cs.active, own)
                self.console.print(f"\\[{c}] traced {len(cs.active)} wallets ({time.time() - t0:.0f}s)")
            except Exception as e:
                self.console.print(f"[yellow]\\[{c}] trace failed: {e}[/yellow]")
                continue
            out["edges"].extend(r["edges"])
            out["contracts"].extend(r["contracts"])
            if r.get("history_unavailable"):
                out["history_unavailable"][c] = r["history_unavailable"]
        return out

    # ------------------------------------------------------------------ plan
    def plan(self) -> dict[str, PlanResult]:
        plans = {}
        for c in self.chain_names:
            ch = self.chains[c]
            cs = self.scans.get(c)
            if cs is None:
                continue
            scan_info = {"funder_accounts": {}}
            spec = ch.funder_spec()
            if spec != "auto":
                try:
                    fa = load_gas_funder_key(spec, self.parsed, family_of(c), self.cfg)
                    if fa:
                        scan_info["funder_accounts"][c] = fa
                except SystemExit as e:
                    self.console.print(f"[red]{e}[/red]")
            try:
                pr = ch.plan(cs.holdings, self.accounts[c], scan_info)
            except Exception as e:
                pr = PlanResult(notes=[f"planning failed: {e}"])
            for addr, acct in pr.extra_accounts.items():
                self.accounts[c].setdefault(addr, acct)
            plans[c] = pr
        return plans

    # ------------------------------------------------------------------ execute
    def _exec_one(self, ch, a: Action, attempts=3):
        accounts = self.accounts[ch.name]
        if a.from_addr not in accounts and a.kind != "btc_sweep":
            a.status, a.error = "failed", "no key for source address"
            return a
        for k in range(attempts):
            try:
                if not ch.resolve_pending(a.from_addr):
                    a.status, a.error = "skipped", "an earlier tx from this address is still pending; rerun later"
                    return a
                a.status, a.error = "planned", ""
                ch.execute(a, accounts)
                if a.status in ("confirmed", "sent", "skipped"):
                    return a
                # failed on-chain: retry only if it can be rebuilt safely (fresh nonce/blockhash/sequence)
                log.warning("[%s] %s failed on-chain (%s), attempt %d", ch.name, a.kind, a.error, k + 1)
            except SkipAction as e:
                a.status, a.error = "skipped", str(e)
                return a
            except Exception as e:
                a.status, a.error = "failed", str(e)[:300]
                log.warning("[%s] %s error: %s (attempt %d)", ch.name, a.kind, e, k + 1)
            time.sleep(min(20, 3 * 2 ** k))
        return a

    def execute_chain(self, chain, actions: list[Action], test: Action | None):
        ch = self.chains[chain]
        done = []
        if test is not None:
            ch.say(f"test send: {test.amount} {test.symbol} {test.from_addr} -> {test.to_addr}")
            self._exec_one(ch, test, attempts=2)
            done.append(test)
            if test.status not in ("confirmed", "sent"):
                ch.say(f"test send did not succeed ({test.status}: {test.error}); stopping this chain")
                for a in actions:
                    a.status, a.error = "skipped", "test send failed"
                return done + actions
            ch.say(f"test send {test.status}: {test.txid}")
        failed_funding = set()
        for a in actions:
            if a.kind == "token" and a.from_addr in failed_funding:
                a.status, a.error = "skipped", "gas funding failed"
                done.append(a)
                continue
            self._exec_one(ch, a)
            if a.kind == "fund_gas" and a.status not in ("confirmed", "skipped"):
                failed_funding.add(a.to_addr)
            ch.say(f"{a.kind} {a.symbol} from {a.from_addr}: {a.status} {a.txid or a.error}")
            done.append(a)
        return done

    def rescan_chain(self, chain):
        ch = self.chains[chain]
        cs = ChainScan(chain)
        seen: set = set()
        # only wallets from the secrets file; an external gas-funder key is never swept
        own = self.scanned.get(chain, set())
        for acct in list(self.accounts[chain].values()):
            if acct.address in own:
                self._probe(ch, acct, cs, seen)
        self.ctx.prices.apply(cs.holdings)
        self.scans[chain] = cs

    def execute(self, plans: dict[str, PlanResult], do_test: bool, rounds: int, on_done=None):
        results: dict[str, list[Action]] = {}

        def run_chain(c):
            pr = plans[c]
            out = []
            test = self.chains[c].test_action(self.scans[c].holdings, self.accounts[c]) if do_test and pr.actions else None
            if do_test and pr.actions and test is None:
                self.chains[c].say("no wallet can cover a test send; skipping the test for this chain")
            actions = pr.actions
            if test is not None:
                out.extend(self.execute_chain(c, [], test))
                if test.status not in ("confirmed", "sent"):
                    for a in actions:
                        a.status, a.error = "skipped", "test send failed"
                    return out + actions
                # re-plan from live balances so the test's change/fees are included in the main sweep
                time.sleep(2)
                self.rescan_chain(c)
                actions = self.chains[c].plan(self.scans[c].holdings, self.accounts[c],
                                              {"funder_accounts": {c: a for a in pr.extra_accounts.values()}}).actions
            out.extend(self.execute_chain(c, actions, None))
            for r in range(rounds):
                time.sleep(3)
                self.rescan_chain(c)
                p2 = self.chains[c].plan(self.scans[c].holdings, self.accounts[c],
                                         {"funder_accounts": {c: a for a in plans[c].extra_accounts.values()}})
                todo = [a for a in p2.actions if a.kind not in ("stake_deactivate",)]
                if not todo:
                    break
                self.chains[c].say(f"retry round {r + 1}: {len(todo)} action(s) left")
                out.extend(self.execute_chain(c, todo, None))
            return out

        with ThreadPoolExecutor(max_workers=len(plans) or 1) as ex:
            futs = {ex.submit(run_chain, c): c for c, p in plans.items() if p.actions}
            for f in as_completed(futs):
                c = futs[f]
                try:
                    results[c] = f.result()
                except Exception as e:
                    self.console.print(f"[red]\\[{c}] execution error: {e}[/red]")
                    results[c] = []
                if on_done:
                    on_done(c)
        return results
