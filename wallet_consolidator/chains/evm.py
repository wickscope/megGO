"""EVM chains (BNB Chain, Ethereum, Base, Arbitrum, Polygon, Optimism, ... via config)."""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Optional

from eth_abi import decode as abi_decode, encode as abi_encode
from eth_account import Account as EthAccount
from eth_utils import is_address, to_checksum_address

from ..models import Action, Holding
from ..netutil import RpcError
from .base import Chain, PlanResult, SkipAction

MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
OP_GAS_ORACLE = "0x420000000000000000000000000000000000000F"
SEL_BALANCEOF = bytes.fromhex("70a08231")
SEL_TRANSFER = bytes.fromhex("a9059cbb")
SEL_DECIMALS = bytes.fromhex("313ce567")
SEL_SYMBOL = bytes.fromhex("95d89b41")
SEL_AGGREGATE3 = bytes.fromhex("82ad56cb")
SEL_GETL1FEE = bytes.fromhex("49948e0e")
WEI = Decimal(10) ** 18


class EvmChain(Chain):
    family = "evm"

    def __init__(self, name, ctx):
        super().__init__(name, ctx)
        self.rpcs = list(self.ccfg["rpc"])
        self.chain_id = int(self.ccfg["chain_id"])
        self.tokens = {sym: to_checksum_address(a) for sym, a in (self.ccfg.get("tokens") or {}).items()}
        self._meta: dict[str, tuple[str, int]] = {}
        self._multicall_ok = None
        self._chain_checked = False

    # ------------------------------------------------------------------ rpc
    def rpc(self, method, params=None):
        last = None
        for url in self.rpcs:
            try:
                return self.http.jsonrpc(url, method, params or [])
            except RpcError as e:
                if e.code is not None and e.code not in (-32005, -32603):
                    raise
                last = e
        raise last or RpcError("no rpc")

    def check_chain(self):
        if self._chain_checked:
            return
        cid = int(self.rpc("eth_chainId"), 16)
        if cid != self.chain_id:
            raise SystemExit(f"[{self.name}] RPC chain id {cid} != configured {self.chain_id}; refusing to continue")
        self._chain_checked = True

    def eth_call(self, to, data: bytes, frm=None):
        p = {"to": to, "data": "0x" + data.hex()}
        if frm:
            p["from"] = frm
        r = self.rpc("eth_call", [p, "latest"])
        return bytes.fromhex(r[2:]) if r and r != "0x" else b""

    def balance(self, addr) -> int:
        return int(self.rpc("eth_getBalance", [addr, "latest"]), 16)

    def nonce(self, addr, block="pending") -> int:
        return int(self.rpc("eth_getTransactionCount", [addr, block]), 16)

    def gas_price(self) -> int:
        gp = int(self.rpc("eth_gasPrice"), 16)
        return int(gp * float(self.ccfg.get("gas_price_multiplier", 1.15))) + 1

    def token_balances(self, addr, tokens: list[str]) -> dict[str, int]:
        if not tokens:
            return {}
        calls = [(t, True, SEL_BALANCEOF + abi_encode(["address"], [addr])) for t in tokens]
        if self._multicall_ok is not False:
            try:
                data = SEL_AGGREGATE3 + abi_encode(["(address,bool,bytes)[]"], [calls])
                out = self.eth_call(MULTICALL3, data)
                if out:
                    res = abi_decode(["(bool,bytes)[]"], out)[0]
                    self._multicall_ok = True
                    return {t: (int.from_bytes(r[1][:32], "big") if r[0] and len(r[1]) >= 32 else 0)
                            for t, r in zip(tokens, res)}
            except Exception:
                pass
            self._multicall_ok = False
        out = {}
        for t, _, d in calls:
            try:
                r = self.eth_call(t, d)
                out[t] = int.from_bytes(r[:32], "big") if len(r) >= 32 else 0
            except Exception:
                out[t] = 0
        return out

    def token_meta(self, token) -> tuple[str, int]:
        if token in self._meta:
            return self._meta[token]
        sym = next((s for s, a in self.tokens.items() if a == token), None)
        try:
            dec = int.from_bytes(self.eth_call(token, SEL_DECIMALS)[:32], "big")
        except Exception:
            dec = 18
        if not sym:
            try:
                r = self.eth_call(token, SEL_SYMBOL)
                try:
                    sym = abi_decode(["string"], r)[0]
                except Exception:
                    sym = r[:32].rstrip(b"\0").decode("utf-8", "replace")
            except Exception:
                sym = token[:8]
            sym = "".join(ch for ch in sym if ch.isprintable())[:16] or token[:8]
        self._meta[token] = (sym, dec)
        return sym, dec

    # ------------------------------------------------------------------ explorer
    def _explorer_tokens(self, addr) -> list[str]:
        ex = self.ccfg.get("explorer")
        found = []
        if ex:
            try:
                j = self.http.get_json(f"{ex}/api/v2/addresses/{addr}/token-balances") or []
                for it in j:
                    tok = it.get("token") or {}
                    if (tok.get("type") or "").upper() not in ("ERC-20", "BEP-20"):
                        continue
                    a = tok.get("address_hash") or tok.get("address")
                    if a and int(it.get("value") or 0) > 0:
                        found.append(to_checksum_address(a))
            except Exception as e:
                self.log.debug("explorer token list failed: %s", e)
        key = self.cfg.get("evm_etherscan_api_key")
        if key:
            try:
                j = self.http.get_json("https://api.etherscan.io/v2/api", params=dict(
                    chainid=self.chain_id, module="account", action="tokentx", address=addr,
                    page=1, offset=200, sort="desc", apikey=key)) or {}
                if isinstance(j.get("result"), list):
                    for t in j["result"]:
                        found.append(to_checksum_address(t["contractAddress"]))
            except Exception as e:
                self.log.debug("etherscan tokentx failed: %s", e)
        return list(dict.fromkeys(found))

    def history(self, addr, limit) -> Optional[list[dict]]:
        """Normalized recent txs: {hash, from, to, value, is_contract, method, ok}. None if unavailable."""
        ex = self.ccfg.get("explorer")
        key = self.cfg.get("evm_etherscan_api_key")
        if key:
            try:
                j = self.http.get_json("https://api.etherscan.io/v2/api", params=dict(
                    chainid=self.chain_id, module="account", action="txlist", address=addr,
                    page=1, offset=limit, sort="desc", apikey=key)) or {}
                if isinstance(j.get("result"), list):
                    return [dict(hash=t["hash"], frm=t["from"], to=t.get("to") or t.get("contractAddress"),
                                 value=int(t["value"]), is_contract=None if t.get("input", "0x") == "0x" else True,
                                 method=t.get("functionName") or t.get("input", "")[:10], ok=t.get("isError") == "0",
                                 time=t.get("timeStamp")) for t in j["result"]]
            except Exception as e:
                self.log.debug("etherscan txlist failed: %s", e)
        if ex:
            try:
                j = self.http.get_json(f"{ex}/api/v2/addresses/{addr}/transactions") or {}
                out = []
                for t in (j.get("items") or [])[:limit]:
                    to = t.get("to") or {}
                    out.append(dict(hash=t.get("hash"), frm=(t.get("from") or {}).get("hash"), to=to.get("hash"),
                                    value=int(t.get("value") or 0), is_contract=bool(to.get("is_contract")),
                                    method=t.get("method") or "", ok=t.get("status") == "ok", time=t.get("timestamp")))
                return out
            except Exception as e:
                self.log.debug("blockscout txs failed: %s", e)
        return None

    # ------------------------------------------------------------------ scan
    def validate_destination(self, addr):
        return is_address(addr)

    def probe(self, acct):
        self.check_chain()
        bal = self.balance(acct.address)
        n = self.nonce(acct.address, "latest")
        toks = self.token_balances(acct.address, list(self.tokens.values()))
        nz = {t: v for t, v in toks.items() if v > 0}
        if bal == 0 and n == 0 and not nz:
            return None
        return dict(balance=bal, nonce=n, tokens=nz)

    def scan_account(self, acct, info):
        out = []
        pid = self.ccfg.get("price_id")
        plat = self.ccfg.get("llama_platform")
        if info["balance"] > 0:
            out.append(Holding(self.name, acct.address, acct.line, acct.source, "native", "native", self.symbol,
                               Decimal(info["balance"]) / WEI, info["balance"], 18, price_id=pid))
        toks = dict(info["tokens"])
        # deeper discovery only for addresses that were actually used
        extra = [t for t in self._explorer_tokens(acct.address) if t not in toks]
        if extra:
            toks.update({t: v for t, v in self.token_balances(acct.address, extra).items() if v > 0})
        for t, v in toks.items():
            sym, dec = self.token_meta(t)
            out.append(Holding(self.name, acct.address, acct.line, acct.source, "token", t, sym,
                               Decimal(v) / (Decimal(10) ** dec), v, dec,
                               price_id=f"{plat}:{t}" if plat else None,
                               extra={"curated": t in self.tokens.values()}))
        return out

    # ------------------------------------------------------------------ trace
    def trace(self, accounts, own):
        own_l = {a.lower() for a in own}
        edges, contracts, unavailable = [], {}, []
        limit = int(self.cfg.get("trace_history_limit", 50))
        for acct in accounts:
            h = self.history(acct.address, limit)
            if h is None:
                unavailable.append(acct.address)
                continue
            for t in h:
                frm, to = (t["frm"] or "").lower(), (t["to"] or "").lower()
                if frm in own_l and to in own_l and t["value"] > 0:
                    edges.append(dict(chain=self.name, frm=t["frm"], to=t["to"], amount=str(Decimal(t["value"]) / WEI),
                                      tx=t["hash"]))
                if frm == acct.address.lower() and to and to not in own_l and t["is_contract"]:
                    c = contracts.setdefault(to, dict(chain=self.name, contract=t["to"], interactions=0, methods=set(),
                                                      from_addrs=set()))
                    c["interactions"] += 1
                    if t["method"]:
                        c["methods"].add(t["method"])
                    c["from_addrs"].add(acct.address)
        for c in contracts.values():
            c["methods"] = sorted(c["methods"])
            c["from_addrs"] = sorted(c["from_addrs"])
        return dict(edges=edges, contracts=list(contracts.values()), history_unavailable=unavailable)

    # ------------------------------------------------------------------ fees
    def l1_fee(self, raw: bytes) -> int:
        if not self.ccfg.get("op_stack"):
            return 0
        try:
            r = self.eth_call(OP_GAS_ORACLE, SEL_GETL1FEE + abi_encode(["bytes"], [raw]))
            return int(int.from_bytes(r[:32], "big") * 1.3) + 1
        except Exception:
            return 0

    def estimate(self, frm, to, value=0, data=b"") -> int:
        p = {"from": frm, "to": to, "value": hex(value)}
        if data:
            p["data"] = "0x" + data.hex()
        return int(self.rpc("eth_estimateGas", [p]), 16)

    def _sign(self, priv, nonce, to, value, gas, gp, data=b""):
        tx = dict(nonce=nonce, gasPrice=gp, gas=gas, to=to, value=value, data=data, chainId=self.chain_id)
        s = EthAccount.sign_transaction(tx, priv)
        raw = bytes(s.raw_transaction)
        return raw, "0x" + bytes(s.hash).hex()

    def native_sweep_amount(self, addr, priv_for_l1=None, dest=None):
        bal = self.balance(addr)
        if bal == 0:
            return 0, 0, 0, bal
        gp = self.gas_price()
        try:
            gas = self.estimate(addr, dest, 1)
        except Exception:
            gas = 21000
        gas = gas if gas == 21000 else int(gas * 1.1)
        l1 = 0
        if self.ccfg.get("op_stack") and priv_for_l1:
            raw, _ = self._sign(priv_for_l1, 0, dest, max(bal - gas * gp, 0), gas, gp)
            l1 = self.l1_fee(raw)
        return bal - gas * gp - l1, gas, gp, bal

    # ------------------------------------------------------------------ plan
    def plan(self, holdings, accounts, scan_info):
        res = PlanResult()
        dest = self.destination()
        if not dest or not self.validate_destination(dest):
            res.notes.append(f"no valid destination configured for {self.name}; nothing will be planned")
            return res
        dest = to_checksum_address(dest)
        self.check_chain()
        gp = self.gas_price()
        price = self.native_price()
        by_addr: dict[str, list[Holding]] = {}
        for h in holdings:
            by_addr.setdefault(h.address, []).append(h)
        wallets = {}
        for addr, hs in by_addr.items():
            if addr.lower() == dest.lower():
                continue
            native = next((h for h in hs if h.kind == "native"), None)
            bal = native.raw if native else 0
            tok_actions, gas_tokens = [], 0
            for h in hs:
                if h.kind != "token":
                    continue
                unp_ok = bool(self.cfg.get("include_unpriced"))
                if not self.worth(h.usd, unp_ok):
                    res.skipped.append(self.skip(h, "unpriced token (use --include-unpriced)" if h.usd is None
                                                 else f"worth < ${self.min_usd}"))
                    continue
                data = SEL_TRANSFER + abi_encode(["address", "uint256"], [dest, h.raw])
                try:
                    g = int(self.estimate(addr, h.asset, 0, data) * 1.3)
                except Exception as e:
                    if bal > 0:
                        res.skipped.append(self.skip(h, f"transfer would fail: {str(e)[:80]}"))
                        continue
                    g = 100000   # can't estimate without gas on some nodes; assume
                gas_tokens += g * gp
                tok_actions.append(Action(self.name, "token", addr, dest, h.asset, h.symbol, h.amount, h.usd, h.line,
                                          params=dict(gas=g, decimals=h.decimals)))
            l1_each = 0
            if self.ccfg.get("op_stack"):
                l1_each = int(Decimal(self.cfg.get("op_l1_fee_guess_wei", 3 * 10 ** 12)))
            need = gas_tokens + l1_each * len(tok_actions)
            wallets[addr] = dict(hs=hs, bal=bal, tok=tok_actions, need=need, line=hs[0].line)
        # --- gas funder
        spec = self.funder_spec()
        funder_addr = None
        if spec != "auto":
            fa = scan_info.get("funder_accounts", {}).get(self.name)
            if fa is None:
                res.notes.append(f"gas funder '{spec}' could not be loaded for {self.name}")
            else:
                funder_addr = fa.address
                res.extra_accounts[fa.address] = fa
                if fa.address not in wallets and fa.address.lower() != dest.lower():
                    wallets[fa.address] = dict(hs=[], bal=self.balance(fa.address), tok=[], need=0, line=fa.line,
                                               external=True)
        else:
            cands = [(w["bal"] - w["need"], a) for a, w in wallets.items()]
            if cands:
                best = max(cands)
                if best[0] > 0:
                    funder_addr = best[1]
        fund_actions = []
        funder_budget = (wallets[funder_addr]["bal"] - wallets[funder_addr]["need"] - 21000 * gp * 2) if funder_addr else 0
        for addr, w in wallets.items():
            if not w["tok"]:
                continue
            if w["bal"] >= w["need"]:
                continue
            shortfall = int((w["need"] - w["bal"]) * 1.25) + 1
            tok_usd = sum(a.usd or 0 for a in w["tok"])
            cost_usd = None if price is None else float(Decimal(shortfall + 21000 * gp) / WEI) * price
            if addr == funder_addr or not funder_addr:
                for a in w["tok"]:
                    res.skipped.append(self._skip_a(a, "no gas and no gas funder available"))
                w["tok"] = []
                continue
            if cost_usd is not None and tok_usd and tok_usd < cost_usd + self.min_usd:
                for a in w["tok"]:
                    res.skipped.append(self._skip_a(a, f"gas funding (${cost_usd:.2f}) would cost more than it recovers"))
                w["tok"] = []
                continue
            if funder_budget < shortfall + 21000 * gp:
                for a in w["tok"]:
                    res.skipped.append(self._skip_a(a, "gas funder has too little native coin left"))
                w["tok"] = []
                continue
            funder_budget -= shortfall + 21000 * gp
            fund_actions.append(Action(self.name, "fund_gas", funder_addr, addr, "native", self.symbol,
                                       Decimal(shortfall) / WEI,
                                       None if price is None else float(Decimal(shortfall) / WEI) * price,
                                       wallets[funder_addr]["line"], params=dict(value=shortfall, idkey=addr),
                                       note=f"gas for {len(w['tok'])} token transfer(s)"))
            w["funded"] = shortfall
        # --- assemble
        actions = list(fund_actions)
        for addr, w in wallets.items():
            actions.extend(w["tok"])
        order = sorted(wallets, key=lambda a: a == funder_addr)   # funder swept last
        for addr in order:
            w = wallets[addr]
            if w.get("external"):
                continue   # a separately configured gas funder is never swept
            remaining = w["bal"] + w.get("funded", 0) - w["need"]
            if addr == funder_addr:
                remaining -= sum(int(a.params["value"]) + 21000 * gp for a in fund_actions)
            remaining -= 21000 * gp
            amt = Decimal(max(remaining, 0)) / WEI
            usd = None if price is None else float(amt) * price
            nat = next((h for h in w["hs"] if h.kind == "native"), None)
            if remaining <= 0 or not self.worth(usd):
                if nat:
                    res.skipped.append(self.skip(nat, "left after fees is < $%s" % self.min_usd if remaining > 0
                                                 else "balance only covers gas"))
                continue
            actions.append(Action(self.name, "native", addr, dest, "native", self.symbol, amt, usd, w["line"],
                                  note="gas funder (swept last)" if addr == funder_addr else ""))
        if funder_addr:
            res.notes.append(f"gas funder: {funder_addr} ({'configured' if spec != 'auto' else 'auto: richest wallet'})")
        res.actions = actions
        return res

    def _skip_a(self, a: Action, reason):
        from ..models import Skipped
        return Skipped(self.name, a.from_addr, a.line, a.asset, a.symbol, str(a.amount), a.usd, reason)

    def test_action(self, holdings, accounts):
        dest = self.destination()
        if not dest:
            return None
        amt = Decimal(str((self.cfg.get("test_amounts") or {}).get("evm", "0.0002")))
        wei = int(amt * WEI)
        natives = sorted([h for h in holdings if h.kind == "native" and h.address.lower() != dest.lower()],
                         key=lambda h: -h.raw)
        if not natives or natives[0].raw < wei + 21000 * self.gas_price() * 2:
            return None
        h = natives[0]
        return Action(self.name, "test", h.address, to_checksum_address(dest), "native", self.symbol, amt,
                      self.usd(amt), h.line, params=dict(value=wei))

    # ------------------------------------------------------------------ execute
    def resolve_pending(self, addr):
        pend = self.ctx.journal.pending_for(self.name, addr)
        if not pend:
            return True
        ok = True
        for p in pend:
            st = self._wait_receipt(p["txid"], timeout=20)
            if st is None:
                n_latest = self.nonce(addr, "latest")
                if n_latest > int(p["meta"].get("nonce", -1)):
                    self.ctx.journal.update(p["txid"], "replaced", "nonce used by another tx")
                    continue
                try:
                    self.rpc("eth_sendRawTransaction", [p["raw"]])
                except RpcError:
                    pass
                st = self._wait_receipt(p["txid"])
            if st is None:
                ok = False
            else:
                self.ctx.journal.update(p["txid"], "confirmed" if st else "failed", "" if st else "reverted")
        return ok

    def _wait_receipt(self, txh, timeout=None):
        def chk():
            r = self.rpc("eth_getTransactionReceipt", [txh])
            if r:
                return int(r.get("status", "0x1"), 16) == 1
            return None
        r = self.wait_until(chk, timeout=timeout, every=2.0)
        return r

    def execute(self, a: Action, accounts):
        acct = accounts[a.from_addr]
        priv = acct.key.get()
        gp = self.gas_price()
        nonce = self.nonce(a.from_addr, "pending")
        if a.kind in ("test", "fund_gas"):
            value = int(a.params["value"])
            if a.kind == "fund_gas":
                # re-check: does the target still need gas?
                need_bal = self.balance(a.to_addr)
                if need_bal >= value:
                    raise SkipAction("target already has gas")
            gas = 21000
            try:
                gas = self.estimate(a.from_addr, a.to_addr, value)
            except Exception:
                pass
            raw, txh = self._sign(priv, nonce, a.to_addr, value, gas, gp)
        elif a.kind == "token":
            bal = self.token_balances(a.from_addr, [a.asset]).get(a.asset, 0)
            if bal == 0:
                raise SkipAction("token balance is already 0")
            data = SEL_TRANSFER + abi_encode(["address", "uint256"], [a.to_addr, bal])
            gas = int(self.estimate(a.from_addr, a.asset, 0, data) * 1.3)
            raw, txh = self._sign(priv, nonce, a.asset, 0, gas, gp, data)
            a.amount = Decimal(bal) / (Decimal(10) ** int(a.params.get("decimals", 18)))
        elif a.kind == "native":
            amt, gas, gp, bal = self.native_sweep_amount(a.from_addr, priv, a.to_addr)
            usd = self.usd(Decimal(max(amt, 0)) / WEI)
            if amt <= 0 or not self.worth(usd):
                raise SkipAction("nothing worth sweeping after gas")
            raw, txh = self._sign(priv, nonce, a.to_addr, amt, gas, gp)
            a.amount, a.usd = Decimal(amt) / WEI, usd
        else:
            raise ValueError(a.kind)
        self.ctx.journal.record_sent(a, txh, "0x" + raw.hex(), dict(nonce=nonce), self.ctx.run_id)
        try:
            self.rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
        except RpcError as e:
            msg = str(e).lower()
            if "already known" not in msg and "known transaction" not in msg:
                self.ctx.journal.update(txh, "failed", str(e))
                raise
        a.txid, a.status = txh, "sent"
        st = self._wait_receipt(txh)
        if st is None:
            return a
        a.status = "confirmed" if st else "failed"
        if not st:
            a.error = "reverted"
        self.ctx.journal.update(txh, a.status, a.error)
        return a
