"""XRP Ledger: XRP above reserve, trust-line tokens (IOUs), trust-line cleanup, AccountDelete."""
from __future__ import annotations

from decimal import Decimal

from xrpl.clients import JsonRpcClient
from xrpl.core.addresscodec import is_valid_classic_address
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.transactions import AccountDelete, Payment, PaymentFlag, TrustSet, TrustSetFlag
from xrpl.transaction import autofill_and_sign

from ..models import Action, Holding
from .base import Chain, PlanResult, SkipAction

DROPS = Decimal(10) ** 6
RLUSD = ("524C555344000000000000000000000000000000", "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De")
LOCKING_OBJECTS = {"Escrow", "Offer", "Check", "PayChannel", "NFTokenPage", "NFTokenOffer", "AMM", "Ticket",
                   "SignerList", "DepositPreauth", "Oracle", "DID", "Vault", "MPToken"}


def cur_name(code: str) -> str:
    if len(code) == 40:
        try:
            s = bytes.fromhex(code).rstrip(b"\0").decode("ascii")
            if s.isprintable() and s:
                return s
        except Exception:
            pass
    return code


class XrpChain(Chain):
    family = "xrp"

    def __init__(self, name, ctx):
        super().__init__(name, ctx)
        self.rpcs = list(self.ccfg["rpc"])
        self._reserves = None

    def q(self, method, **params):
        last = None
        for url in self.rpcs:
            try:
                return self.http.xrpl(url, method, params)
            except Exception as e:
                last = e
        raise last

    def client(self):
        return JsonRpcClient(self.rpcs[0])

    def reserves(self):
        if self._reserves is None:
            info = self.q("server_info")["info"]
            vl = info.get("validated_ledger") or {}
            self._reserves = (Decimal(str(vl.get("reserve_base_xrp", 1))), Decimal(str(vl.get("reserve_inc_xrp", 0.2))))
        return self._reserves

    def ledger_index(self) -> int:
        return int(self.q("ledger", ledger_index="validated")["ledger_index"])

    def validate_destination(self, addr):
        return is_valid_classic_address(addr)

    def account_info(self, addr):
        r = self.q("account_info", account=addr, ledger_index="validated")
        if r.get("error") == "actNotFound":
            return None
        if r.get("error"):
            raise RuntimeError(r.get("error_message") or r["error"])
        return r["account_data"]

    def lines(self, addr):
        out, marker = [], None
        while True:
            p = dict(account=addr, ledger_index="validated", limit=400)
            if marker:
                p["marker"] = marker
            r = self.q("account_lines", **p)
            out.extend(r.get("lines", []))
            marker = r.get("marker")
            if not marker:
                return out

    def objects(self, addr):
        r = self.q("account_objects", account=addr, ledger_index="validated", limit=400)
        return r.get("account_objects", [])

    def iou_price_xrp(self, currency, issuer):
        """Best bid in XRP for 1 unit of the IOU from the DEX order book (approximate)."""
        try:
            r = self.q("book_offers", taker_gets={"currency": "XRP"},
                       taker_pays={"currency": currency, "issuer": issuer}, limit=1)
            off = (r.get("offers") or [None])[0]
            if not off:
                return None
            gets = Decimal(off["TakerGets"]) / DROPS
            pays = Decimal(off["TakerPays"]["value"])
            return gets / pays if pays else None
        except Exception:
            return None

    # ------------------------------------------------------------------ scan
    def probe(self, acct):
        ai = self.account_info(acct.address)
        if ai is None:
            return None
        return dict(info=ai)

    def scan_account(self, acct, info):
        ai = info["info"]
        base, inc = self.reserves()
        owner_count = int(ai.get("OwnerCount", 0))
        bal = Decimal(ai["Balance"]) / DROPS
        reserve = base + inc * owner_count
        objs = self.objects(acct.address)
        kinds = {}
        for o in objs:
            kinds[o["LedgerEntryType"]] = kinds.get(o["LedgerEntryType"], 0) + 1
        out = [Holding(self.name, acct.address, acct.line, acct.source, "native", "native", "XRP", bal,
                       int(ai["Balance"]), 6, price_id=self.ccfg.get("price_id"),
                       extra=dict(reserve=str(reserve), owner_count=owner_count, sequence=int(ai["Sequence"]),
                                  objects=kinds, regular_key=ai.get("RegularKey"),
                                  flags=int(ai.get("Flags", 0))))]
        xp = self.native_price()
        for ln in self.lines(acct.address):
            v = Decimal(ln["balance"])
            if v < 0:
                continue   # we are the issuer side
            asset = f"{ln['currency']}.{ln['account']}"
            h = Holding(self.name, acct.address, acct.line, acct.source, "trustline", asset, cur_name(ln["currency"]),
                        v, 0, 0, extra=dict(currency=ln["currency"], issuer=ln["account"], limit=ln.get("limit"),
                                            no_ripple=ln.get("no_ripple"), freeze=ln.get("freeze_peer")))
            if v > 0:
                if (ln["currency"], ln["account"]) == RLUSD:
                    h.usd = float(v)
                elif xp is not None:
                    p = self.iou_price_xrp(ln["currency"], ln["account"])
                    h.usd = float(v * p) * xp if p is not None else None
                h.extra["priced_by"] = "dex" if h.usd is not None else None
            out.append(h)
        return out

    # ------------------------------------------------------------------ trace
    def trace(self, accounts, own):
        edges, contracts = [], {}
        limit = int(self.cfg.get("trace_history_limit", 50))
        for acct in accounts:
            r = self.q("account_tx", account=acct.address, limit=limit)
            for t in r.get("transactions", []):
                tx = t.get("tx") or t.get("tx_json") or {}
                tt = tx.get("TransactionType")
                if tt == "Payment" and tx.get("Account") in own and tx.get("Destination") in own:
                    amt = tx.get("DeliverMax") or tx.get("Amount")
                    edges.append(dict(chain="xrp", frm=tx["Account"], to=tx["Destination"],
                                      amount=str(Decimal(amt) / DROPS) if isinstance(amt, str) else str(amt),
                                      tx=tx.get("hash") or t.get("hash")))
                if tt in ("EscrowCreate", "OfferCreate", "AMMDeposit", "CheckCreate", "PaymentChannelCreate",
                          "NFTokenCreateOffer") and tx.get("Account") == acct.address:
                    c = contracts.setdefault((acct.address, tt), dict(chain="xrp", contract=f"{tt} objects",
                                                                      interactions=0, from_addrs=[acct.address],
                                                                      methods=[tt]))
                    c["interactions"] += 1
        return dict(edges=edges, contracts=list(contracts.values()), history_unavailable=[])

    # ------------------------------------------------------------------ plan
    def plan(self, holdings, accounts, scan_info):
        res = PlanResult()
        dest = self.destination()
        if not dest or not self.validate_destination(dest):
            res.notes.append("no valid XRP destination configured")
            return res
        base, inc = self.reserves()
        price = self.native_price()
        dest_info = self.account_info(dest)
        dest_lines = {(l["currency"], l["account"]) for l in self.lines(dest)} if dest_info else set()
        if dest_info is None:
            res.notes.append(f"destination {dest} is not activated yet; the first payment must be ≥ {base} XRP")
        delete = bool(self.cfg.get("xrp_account_delete"))
        cur_ledger = self.ledger_index() if delete else 0
        by_addr = {}
        for h in holdings:
            by_addr.setdefault(h.address, []).append(h)
        for addr, hs in by_addr.items():
            if addr == dest:
                continue
            nat = next(h for h in hs if h.kind == "native")
            ex = nat.extra
            removable = 0
            for h in hs:
                if h.kind != "trustline":
                    continue
                if h.amount > 0:
                    if not self.worth(h.usd):
                        res.skipped.append(self.skip(h, "unpriced token (use --include-unpriced)" if h.usd is None
                                                     else f"worth < ${self.min_usd}"))
                        continue
                    key = (h.extra["currency"], h.extra["issuer"])
                    if key not in dest_lines and key[1] != dest:
                        res.skipped.append(self.skip(h, f"destination has no trust line for {h.symbol} "
                                                        f"(issuer {key[1]}); add it in the destination wallet, then rerun"))
                        continue
                    res.actions.append(Action("xrp", "trustline", addr, dest, h.asset, h.symbol, h.amount, h.usd,
                                              h.line, params=dict(currency=key[0], issuer=key[1])))
                    res.actions.append(Action("xrp", "trustline_remove", addr, key[1], h.asset, h.symbol, Decimal(0),
                                              None, h.line, params=dict(currency=key[0], issuer=key[1])))
                    removable += 1
                else:
                    res.actions.append(Action("xrp", "trustline_remove", addr, h.extra["issuer"], h.asset, h.symbol,
                                              Decimal(0), None, h.line,
                                              params=dict(currency=h.extra["currency"], issuer=h.extra["issuer"])))
                    removable += 1
            other = {k: v for k, v in (ex.get("objects") or {}).items() if k != "RippleState"}
            locking = {k: v for k, v in other.items() if k in LOCKING_OBJECTS}
            if locking:
                res.notes.append(f"{addr} (line {nat.line}) owns {locking}: may lock XRP/tokens; review manually")
            owner_after = max(int(ex.get("owner_count", 0)) - removable, 0)
            spendable = nat.amount - base - inc * owner_after - Decimal("0.00002")
            can_delete = delete and owner_after == 0 and not other and \
                int(ex.get("sequence", 0)) + 256 <= cur_ledger
            if can_delete:
                amt = nat.amount - inc  # AccountDelete burns one owner reserve as fee
                usd = None if price is None else float(amt) * price
                if self.worth(usd):
                    res.actions.append(Action("xrp", "account_delete", addr, dest, "native", "XRP", amt, usd, nat.line,
                                              note=f"deletes the account, fee {inc} XRP, recovers the {base} XRP reserve"))
                    continue
            elif delete and owner_after == 0 and not other:
                res.notes.append(f"{addr}: too new for AccountDelete (needs Sequence+256 ≤ ledger); payment instead")
            usd = None if price is None else float(spendable) * price
            if spendable > 0 and self.worth(usd):
                res.actions.append(Action("xrp", "native", addr, dest, "native", "XRP", spendable, usd, nat.line,
                                          note=f"keeps {base + inc * owner_after} XRP reserve"
                                               + ("" if delete else " (enable xrp_account_delete to recover it)")))
            else:
                res.skipped.append(self.skip(nat, "nothing spendable above the reserve" if spendable <= 0
                                             else f"spendable above reserve worth < ${self.min_usd}"))
        return res

    def test_action(self, holdings, accounts):
        dest = self.destination()
        if not dest:
            return None
        amt = Decimal(str((self.cfg.get("test_amounts") or {}).get("xrp", "1.2")))
        base, inc = self.reserves()
        best = None
        for h in holdings:
            if h.kind == "native" and h.address != dest:
                spend = h.amount - base - inc * int(h.extra.get("owner_count", 0))
                if spend > amt + Decimal("0.001") and (best is None or spend > best[0]):
                    best = (spend, h)
        if not best:
            return None
        h = best[1]
        return Action("xrp", "test", h.address, dest, "native", "XRP", amt, self.usd(amt), h.line)

    # ------------------------------------------------------------------ execute
    def _submit(self, a, tx, wallet):
        signed = autofill_and_sign(tx, self.client(), wallet)
        h = signed.get_hash()
        blob = signed.blob()
        self.ctx.journal.record_sent(a, h, blob, dict(sequence=signed.sequence,
                                                      lls=signed.last_ledger_sequence), self.ctx.run_id)
        r = self.q("submit", tx_blob=blob)
        er = r.get("engine_result", r.get("error", "?"))
        if er not in ("tesSUCCESS", "terQUEUED") and not er.startswith("tec") and er != "tefPAST_SEQ":
            # tel/tem/tef: not applied, definitively failed
            self.ctx.journal.update(h, "failed", f"{er}: {r.get('engine_result_message', '')}")
            a.status, a.error, a.txid = "failed", er, h
            return a
        a.txid, a.status = h, "sent"
        st = self._wait(h, signed.last_ledger_sequence)
        if st is not None:
            a.status = "confirmed" if st == "tesSUCCESS" else "failed"
            a.error = "" if st == "tesSUCCESS" else st
            self.ctx.journal.update(h, a.status, a.error)
        return a

    def _wait(self, h, lls):
        def chk():
            r = self.q("tx", transaction=h)
            if r.get("validated"):
                return (r.get("meta") or {}).get("TransactionResult", "unknown")
            if lls and self.ledger_index() > int(lls):
                return "expired (LastLedgerSequence passed)"
            return None
        return self.wait_until(chk, every=3.0)

    def resolve_pending(self, addr):
        for p in self.ctx.journal.pending_for(self.name, addr):
            st = self._wait(p["txid"], p["meta"].get("lls"))
            if st is None:
                return False
            self.ctx.journal.update(p["txid"], "confirmed" if st == "tesSUCCESS" else "failed",
                                    "" if st == "tesSUCCESS" else st)
        return True

    def execute(self, a, accounts):
        w = accounts[a.from_addr].key.get()
        tag = self.cfg.get("xrp_destination_tag")
        kw = dict(destination_tag=int(tag)) if tag not in (None, "") and a.kind in ("test", "native", "trustline",
                                                                                     "account_delete") else {}
        if a.kind == "test":
            return self._submit(a, Payment(account=a.from_addr, destination=a.to_addr,
                                           amount=str(int(a.amount * DROPS)), **kw), w)
        if a.kind == "native":
            ai = self.account_info(a.from_addr)
            if ai is None:
                raise SkipAction("account no longer exists")
            base, inc = self.reserves()
            fee = Decimal(str(self.ccfg.get("fee_xrp", "0.00002")))
            spend = Decimal(ai["Balance"]) / DROPS - base - inc * int(ai.get("OwnerCount", 0)) - fee
            usd = self.usd(spend)
            if spend <= 0 or not self.worth(usd):
                raise SkipAction("nothing above reserve worth sweeping")
            a.amount, a.usd = spend, usd
            return self._submit(a, Payment(account=a.from_addr, destination=a.to_addr,
                                           amount=str(int(spend * DROPS)), **kw), w)
        if a.kind == "trustline":
            cur, iss = a.params["currency"], a.params["issuer"]
            line = next((l for l in self.lines(a.from_addr) if l["currency"] == cur and l["account"] == iss), None)
            if not line or Decimal(line["balance"]) <= 0:
                raise SkipAction("trust line already empty")
            v = line["balance"]
            amt = IssuedCurrencyAmount(currency=cur, issuer=iss, value=v)
            a.amount = Decimal(v)
            return self._submit(a, Payment(account=a.from_addr, destination=a.to_addr, amount=amt, send_max=amt,
                                           flags=PaymentFlag.TF_PARTIAL_PAYMENT, **kw), w)
        if a.kind == "trustline_remove":
            cur, iss = a.params["currency"], a.params["issuer"]
            line = next((l for l in self.lines(a.from_addr) if l["currency"] == cur and l["account"] == iss), None)
            if not line:
                raise SkipAction("trust line already removed")
            if Decimal(line["balance"]) != 0:
                raise SkipAction("trust line still has a balance; not removing")
            return self._submit(a, TrustSet(account=a.from_addr,
                                            limit_amount=IssuedCurrencyAmount(currency=cur, issuer=iss, value="0"),
                                            flags=TrustSetFlag.TF_SET_NO_RIPPLE), w)
        if a.kind == "account_delete":
            ai = self.account_info(a.from_addr)
            if ai is None:
                raise SkipAction("account already deleted")
            return self._submit(a, AccountDelete(account=a.from_addr, destination=a.to_addr, **kw), w)
        raise ValueError(a.kind)
