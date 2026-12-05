"""consolidate - find and sweep funds from many wallets into one per chain.

Commands:
  init                 write a starter config.yaml
  scan   (default)     read-only: derive addresses, find balances, write reports
  trace                scan + transfer graph between your own wallets + contracts to review
  plan                 scan + full sweep plan (dry run, sends nothing)
  sweep                plan, and with --execute actually send (asks you to type SEND)
  run                  everything end-to-end: scan -> trace -> plan -> test sends -> sweep -> retry -> summary
  selftest             offline checks: derivation test vectors + signing (no network, no secrets)
  gen-test-secrets     write a throwaway secrets file for testing
  journal              show the local send journal
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import time
import uuid
from pathlib import Path

from rich.console import Console

from . import __version__
from .chains.base import Ctx
from .config import ALL_CHAINS, CONFIG_TEMPLATE, enabled_chains, load_config
from .journal import Journal
from .keys import build_groups, parse_secrets, read_secrets_text
from .netutil import Http
from .prices import Prices
from .report import (holdings_table, make_report_dir, plan_table, result_table, write_csv, write_json, fmt_usd)
from .runner import Runner

PROJECT_DIR = Path(__file__).resolve().parent.parent
_c = Console()
console = Console(width=max(140, _c.width), height=max(25, _c.height))


def common(p):
    p.add_argument("--secrets", "-s", help="path to your secrets file (.txt, .gpg, .age)")
    p.add_argument("--config", "-c", default=os.environ.get("WC_CONFIG", "config.yaml"), help="config file (default config.yaml)")
    p.add_argument("--network", choices=["mainnet", "testnet"], help="override network from config")
    p.add_argument("--chains", help="comma list, e.g. bsc,sol,xrp,btc (default: all enabled)")
    p.add_argument("--min-usd", type=float, help="skip anything worth less than this (default 1.0)")
    p.add_argument("--include-unpriced", action="store_true", default=None, help="also sweep tokens with no USD price")
    p.add_argument("--gap-limit", type=int, help="mnemonic gap limit (default 5)")
    p.add_argument("--max-index", type=int, help="mnemonic max index (default 50)")
    p.add_argument("--reports-dir", default=None, help="where reports go (default ./reports)")
    p.add_argument("--state-dir", default=None, help="where the send journal lives (default ./state)")
    p.add_argument("--no-prices", action="store_true", help="skip USD price lookups")
    p.add_argument("-v", "--verbose", action="store_true")


def build_parser():
    ap = argparse.ArgumentParser(prog="consolidate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("init", help="write a starter config.yaml")
    p.add_argument("--config", "-c", default="config.yaml")
    for name in ("scan", "trace", "plan"):
        common(sub.add_parser(name))
    p = sub.add_parser("sweep", help="plan and (with --execute) send")
    common(p)
    p.add_argument("--execute", action="store_true", help="actually send (otherwise dry run)")
    p.add_argument("--test", action="store_true", help="send one small test tx per chain first")
    p.add_argument("--yes", action="store_true", help="skip the typed confirmation (full automation)")
    p.add_argument("--xrp-delete", action="store_true", default=None, help="delete emptied XRP accounts to recover reserve")
    p = sub.add_parser("run", help="end-to-end: scan, trace, plan, test sends, sweep, retry, summary")
    common(p)
    p.add_argument("--yes", action="store_true", help="skip the single typed confirmation")
    p.add_argument("--dry-run", action="store_true", help="stop after the plan")
    p.add_argument("--no-test", action="store_true", help="skip the per-chain test sends")
    p.add_argument("--no-trace", action="store_true", help="skip history tracing (faster)")
    p.add_argument("--xrp-delete", action="store_true", default=None, help="delete emptied XRP accounts to recover reserve")
    p = sub.add_parser("addresses", help="list the public addresses derived from your secrets (index 0..N, offline)")
    p.add_argument("--secrets", "-s", required=True)
    p.add_argument("--config", "-c", default=os.environ.get("WC_CONFIG", "config.yaml"))
    p.add_argument("--network", choices=["mainnet", "testnet"])
    p.add_argument("--count", type=int, default=1, help="HD indexes per path (default 1)")
    sub.add_parser("selftest", help="offline derivation/signing checks")
    p = sub.add_parser("gen-test-secrets", help="write a throwaway secrets file (for testing only)")
    p.add_argument("out")
    p = sub.add_parser("journal", help="show the local send journal")
    p.add_argument("--network", choices=["mainnet", "testnet"], default="mainnet")
    p.add_argument("--state-dir", default=None)
    return ap


def setup(args, label, out=None):
    con = out or console
    overrides = dict(min_usd=args.min_usd, include_unpriced=args.include_unpriced, gap_limit=args.gap_limit,
                     max_index=args.max_index)
    if getattr(args, "xrp_delete", None):
        overrides["xrp_account_delete"] = True
    if args.no_prices:
        overrides["prices"] = False
    cfg = load_config(args.config, args.network, overrides)
    only = [c.strip() for c in args.chains.split(",")] if args.chains else None
    if only:
        bad = [c for c in only if c not in ALL_CHAINS]
        if bad:
            raise SystemExit(f"unknown chain(s): {bad}; choose from {list(ALL_CHAINS)}")
    chains = enabled_chains(cfg, only)
    rdir = make_report_dir(args.reports_dir or cfg.get("reports_dir") or str(Path.cwd() / "reports"), label)
    logging.basicConfig(filename=str(rdir / "run.log"), level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)
    for noisy in ("urllib3", "httpx", "httpcore", "websockets", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    http = Http(default_rps=float(cfg.get("rps", 4)), host_rps=cfg.get("host_rps"))
    state = Path(args.state_dir or cfg.get("state_dir") or (Path.cwd() / "state")).expanduser()
    journal = Journal(state / f"journal-{cfg['network']}.sqlite")
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    ctx = Ctx(cfg, http, Prices(http, cfg), journal, run_id, con)
    if not args.secrets:
        raise SystemExit("--secrets PATH is required")
    parsed = parse_secrets(read_secrets_text(args.secrets))
    groups = build_groups(parsed, cfg)
    counts = {}
    for s in parsed.secrets:
        counts[s.kind] = counts.get(s.kind, 0) + 1
    con.print(f"[bold]network:[/bold] {cfg['network']}   [bold]chains:[/bold] {', '.join(chains)}   "
                  f"[bold]min value:[/bold] ${cfg['min_usd']}")
    con.print(f"secrets file: {parsed.total_lines} lines -> {len(parsed.secrets)} keys/seeds {counts}")
    if parsed.unknown_lines:
        con.print(f"[yellow]unrecognized lines (by number only): {parsed.unknown_lines}[/yellow]")
    if parsed.address_only_lines:
        con.print(f"[dim]lines with only public addresses (no key): {parsed.address_only_lines}[/dim]")
    runner = Runner(cfg, ctx, groups, parsed, chains, con)
    return cfg, ctx, runner, parsed, rdir


def save_scan(runner, parsed, rdir):
    hs = runner.all_holdings()
    write_csv(rdir / "holdings.csv", [h.row() for h in hs])
    empty, errors = [], []
    for c, cs in runner.scans.items():
        empty += [dict(chain=c, address=a, line=l, source=s) for a, l, s in cs.empty]
        errors += [dict(chain=c, address=a, line=l, error=m) for a, l, m in cs.errors]
    write_csv(rdir / "empty_addresses.csv", empty)
    write_csv(rdir / "scan_errors.csv", errors)
    write_json(rdir / "scan.json", dict(holdings=[h.row() for h in hs], empty=empty, errors=errors,
                                        unknown_lines=parsed.unknown_lines,
                                        address_only_lines=parsed.address_only_lines))
    return hs


def save_trace(tr, rdir):
    write_json(rdir / "trace.json", tr)
    write_csv(rdir / "own_transfers.csv", tr["edges"])
    write_csv(rdir / "contracts_to_review.csv",
              [dict(c, from_addrs=" ".join(c.get("from_addrs", [])), methods=" ".join(c.get("methods", [])))
               for c in tr["contracts"]])
    lines = ["digraph wallets {", "  rankdir=LR;"]
    for e in tr["edges"]:
        lines.append(f'  "{e["frm"]}" -> "{e["to"]}" [label="{e["chain"]} {e["amount"]}"];')
    lines.append("}")
    (rdir / "own_transfers.dot").write_text("\n".join(lines))


def print_trace(tr):
    console.print(f"\n[bold]Trace:[/bold] {len(tr['edges'])} transfers between your own wallets; "
                  f"{len(tr['contracts'])} contracts/programs your wallets used")
    for c in sorted(tr["contracts"], key=lambda c: -c["interactions"])[:25]:
        console.print(f"  \\[{c['chain']}] {c['contract']}  used {c['interactions']}x by {len(c['from_addrs'])} wallet(s) "
                      f"{' '.join(c.get('methods', [])[:4])}")
    for c, addrs in tr.get("history_unavailable", {}).items():
        console.print(f"  [yellow]\\[{c}] no free history API for {len(addrs)} active wallet(s); "
                      f"set evm_etherscan_api_key for full tracing[/yellow]")


def save_plan(plans, rdir):
    acts = [a for p in plans.values() for a in p.actions]
    skipped = [s for p in plans.values() for s in p.skipped]
    write_json(rdir / "plan.json", dict(actions=[a.row() for a in acts],
                                        skipped=[s.__dict__ for s in skipped],
                                        notes={c: p.notes for c, p in plans.items()}))
    write_csv(rdir / "plan.csv", [dict(a.row(), params=json.dumps(a.row()["params"], default=str)) for a in acts])
    write_csv(rdir / "skipped.csv", [s.__dict__ for s in skipped])
    return acts, skipped


def print_plan(plans):
    acts = [a for p in plans.values() for a in p.actions]
    plan_table(console, acts)
    for c, p in plans.items():
        for n in p.notes:
            console.print(f"  [cyan]\\[{c}][/cyan] {n}")
    sk = [s for p in plans.values() for s in p.skipped]
    if sk:
        reasons = {}
        for s in sk:
            reasons[(s.chain, s.reason)] = reasons.get((s.chain, s.reason), 0) + 1
        console.print("[dim]skipped (details in skipped.csv):[/dim]")
        for (c, r), n in sorted(reasons.items()):
            console.print(f"  [dim]\\[{c}] {n} x {r}[/dim]")
    tot = sum(a.usd or 0 for a in acts if a.kind not in ("fund_gas", "test", "stake_deactivate", "trustline_remove"))
    console.print(f"[bold]Planned to consolidate ≈ {fmt_usd(tot)} in {len(acts)} actions[/bold]")
    return acts


def confirm(cfg, acts, yes):
    if yes:
        return True
    dests = {a.chain: a.to_addr for a in acts if a.kind in ("native", "token", "btc_sweep", "trustline")}
    console.print("\n[bold red]About to SEND real transactions[/bold red] on "
                  f"[bold]{cfg['network']}[/bold]. Destinations:")
    for c, d in dests.items():
        console.print(f"  {c}: [bold]{d}[/bold]")
    console.print("Double-check those addresses. Type [bold]SEND[/bold] to continue, anything else aborts.")
    try:
        ans = input("> ").strip()
    except EOFError:
        ans = ""
    return ans == "SEND"


def summarize(cfg, runner, plans, results, tr, rdir, parsed, dry=False):
    lines = [f"# Consolidation summary ({cfg['network']})", "",
             f"- run: {runner.ctx.run_id}", f"- reports: {rdir}", f"- min value: ${cfg['min_usd']}", ""]
    js = {"network": cfg["network"], "run_id": runner.ctx.run_id, "chains": {}}
    for c in runner.chain_names:
        cs = runner.scans.get(c)
        if cs is None:
            continue
        ini = runner.initial.get(c) or dict(probed=cs.probed, active=len(cs.active), empty=len(cs.empty),
                                            errors=len(cs.errors), usd=sum(h.usd or 0 for h in cs.holdings))
        found = ini["usd"]
        res = results.get(c, []) if results else []
        moved = sum(a.usd or 0 for a in res if a.status in ("confirmed", "sent") and a.kind in
                    ("native", "token", "btc_sweep", "trustline", "account_delete", "stake_withdraw"))
        st = {}
        for a in res:
            st[a.status] = st.get(a.status, 0) + 1
        p = plans.get(c)
        dest = (cfg.get("destinations") or {}).get(c, "")
        lines += [f"## {c}", f"- destination: {dest or '(not set)'}",
                  f"- addresses checked: {ini['probed']}, with activity: {ini['active']}, "
                  f"empty/unused (skipped): {ini['empty']}, errors: {ini['errors']}"]
        lines.append(f"- value found at start: {fmt_usd(found)}")
        if p:
            lines.append(f"- planned actions: {len(p.actions)}, skipped items: {len(p.skipped)}")
            for n in p.notes:
                lines.append(f"- note: {n}")
        if results:
            lines.append(f"- results: {st}  moved ≈ {fmt_usd(moved)}")
            for a in res:
                if a.status in ("failed",) or (a.status == "sent"):
                    lines.append(f"  - {a.kind} {a.symbol} from {a.from_addr}: {a.status} {a.txid} {a.error}")
        lines.append("")
        js["chains"][c] = dict(destination=dest, checked=ini["probed"], active=ini["active"], empty=ini["empty"],
                               errors=ini["errors"], found_usd=found, statuses=st, moved_usd=moved,
                               notes=p.notes if p else [], actions=[a.row() for a in res])
    if tr and tr.get("contracts"):
        lines += ["## Contracts / programs to review manually", ""]
        for ct in tr["contracts"]:
            lines.append(f"- [{ct['chain']}] {ct['contract']} (used {ct['interactions']}x by {', '.join(ct['from_addrs'][:5])})")
        lines.append("")
    if parsed.unknown_lines:
        lines += [f"## Unrecognized secrets-file lines: {parsed.unknown_lines}", ""]
    (rdir / "summary.md").write_text("\n".join(lines))
    write_json(rdir / "summary.json", js)
    return "\n".join(lines)


def cmd_scan(args, label="scan"):
    cfg, ctx, runner, parsed, rdir = setup(args, label)
    runner.scan()
    hs = save_scan(runner, parsed, rdir)
    holdings_table(console, hs)
    return cfg, ctx, runner, parsed, rdir


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cmd is None:
        ap.print_help()
        return 0
    if args.cmd == "init":
        p = Path(args.config)
        if p.exists():
            raise SystemExit(f"{p} already exists; not overwriting")
        p.write_text(CONFIG_TEMPLATE)
        os.chmod(p, 0o600)
        console.print(f"wrote {p} - fill in your destination addresses")
        return 0
    if args.cmd == "addresses":
        cfg = load_config(args.config, args.network)
        parsed = parse_secrets(read_secrets_text(args.secrets))
        groups = build_groups(parsed, cfg)
        for fam, gs in groups.items():
            for g in gs:
                accts = g.fixed or [g.derive(i) for i in range(args.count)]
                for a in accts:
                    console.print(f"{fam:4} line {a.line:<4} {a.address}  [dim]{a.source}[/dim]")
        if parsed.unknown_lines:
            console.print(f"[yellow]unrecognized lines: {parsed.unknown_lines}[/yellow]")
        return 0
    if args.cmd == "selftest":
        from .selftest import run_selftest
        return run_selftest(console)
    if args.cmd == "gen-test-secrets":
        from .selftest import gen_test_secrets
        gen_test_secrets(args.out, console)
        return 0
    if args.cmd == "journal":
        state = Path(args.state_dir or (Path.cwd() / "state"))
        j = Journal(state / f"journal-{args.network}.sqlite")
        for r in j.all_rows():
            console.print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['created']))} {r['chain']:8} {r['kind']:16} "
                          f"{r['status']:10} {r['amount']:>14} {r['from_addr']} {r['txid']} {r['error']}")
        return 0

    if args.cmd == "scan":
        cfg, ctx, runner, parsed, rdir = cmd_scan(args)
        summarize(cfg, runner, {}, {}, None, rdir, parsed)
        console.print(f"\nreports: {rdir}")
        return 0
    if args.cmd == "trace":
        cfg, ctx, runner, parsed, rdir = cmd_scan(args, "trace")
        tr = runner.trace()
        save_trace(tr, rdir)
        print_trace(tr)
        console.print(f"\nreports: {rdir}")
        return 0
    if args.cmd in ("plan", "sweep", "run"):
        cfg, ctx, runner, parsed, rdir = cmd_scan(args, args.cmd)
        tr = None
        if args.cmd == "run" and not args.no_trace:
            tr = runner.trace()
            save_trace(tr, rdir)
            print_trace(tr)
        plans = runner.plan()
        acts, _ = save_plan(plans, rdir)
        print_plan(plans)
        execute = (args.cmd == "sweep" and args.execute) or (args.cmd == "run" and not args.dry_run)
        if not execute or not acts:
            summarize(cfg, runner, plans, {}, tr, rdir, parsed, dry=True)
            if not acts:
                console.print("nothing to send.")
            else:
                console.print("\n[bold]Dry run only - nothing was sent.[/bold] "
                              + ("Add --execute to send." if args.cmd == "sweep" else ""))
            console.print(f"reports: {rdir}")
            return 0
        if not confirm(cfg, acts, args.yes):
            console.print("aborted; nothing sent.")
            return 1
        do_test = (args.cmd == "sweep" and args.test) or (args.cmd == "run" and not args.no_test)
        rounds = int(cfg.get("retry_rounds", 3)) if args.cmd == "run" else 1
        results = runner.execute(plans, do_test, rounds)
        allres = [a for r in results.values() for a in r]
        result_table(console, allres)
        write_json(rdir / "results.json", [a.row() for a in allres])
        write_csv(rdir / "results.csv", [dict(a.row(), params="") for a in allres])
        text = summarize(cfg, runner, plans, results, tr, rdir, parsed)
        console.print("\n" + text)
        console.print(f"reports: {rdir}")
        failed = [a for a in allres if a.status == "failed"]
        return 2 if failed else 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
