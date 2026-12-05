"""Bitcoin: legacy / nested-segwit / native-segwit / taproot UTXOs, swept in one transaction."""
from __future__ import annotations

import math
from decimal import Decimal

from embit import script as bs
from embit.ec import PrivateKey
from embit.networks import NETWORKS
from embit.transaction import SIGHASH, Transaction, TransactionInput, TransactionOutput

from ..keys import btc_script_for
from ..models import Action, Holding
from .base import Chain, PlanResult, SkipAction

SATS = Decimal(10) ** 8
IN_VB = {"p2pkh": 148, "p2sh-p2wpkh": 91, "p2wpkh": 68, "p2tr": 57.5}
MAX_INPUTS = 400
ALL_INPUTS = "(all BTC inputs)"


def out_vbytes(spk) -> int:
    n = len(spk.data)
    return 9 + n  # 8 value + 1 len + script


class BtcChain(Chain):
    family = "btc"

    def __init__(self, name, ctx):
        super().__init__(name, ctx)
        self.apis = list(self.ccfg["api"])
        self.net = NETWORKS[self.ccfg.get("btc_network", "main")]

    def api(self, path, text=False):
        last = None
        for base in self.apis:
            try:
                return self.http.get_text(base + path) if text else self.http.get_json(base + path)
            except Exception as e:
                last = e
        raise last

    def broadcast(self, raw_hex):
        last = None
        for base in self.apis:
            try:
                return self.http.post_text(base + "/tx", raw_hex).strip()
            except Exception as e:
                last = e
        raise last

    def validate_destination(self, addr):
        try:
            spk = bs.address_to_scriptpubkey(addr)
            return spk.address(self.net) == addr
        except Exception:
            return False

    def fee_rate(self) -> float:
        f = self.cfg.get("btc_fee", "halfHourFee")
        try:
            return float(f)
        except (TypeError, ValueError):
            pass
        j = self.api("/v1/fees/recommended") or {}
        return float(j.get(f) or j.get("halfHourFee") or 2)

    def utxos(self, addr):
        inc_unconf = bool(self.cfg.get("btc_include_unconfirmed"))
        return [u for u in (self.api(f"/address/{addr}/utxo") or [])
                if inc_unconf or (u.get("status") or {}).get("confirmed")]

    # ------------------------------------------------------------------ scan
    def probe(self, acct):
        j = self.api(f"/address/{acct.address}")
        if not j:
            return None
        n = j["chain_stats"]["tx_count"] + j["mempool_stats"]["tx_count"]
        if n == 0:
            return None
        return dict(stats=j)

    def scan_account(self, acct, info):
        us = self.utxos(acct.address)
        out = []
        for u in us:
            out.append(Holding(self.name, acct.address, acct.line, acct.source, "utxo", f"{u['txid']}:{u['vout']}",
                               self.symbol, Decimal(u["value"]) / SATS, int(u["value"]), 8,
                               price_id=self.ccfg.get("price_id"),
                               extra=dict(type=acct.btc_type, confirmed=(u.get("status") or {}).get("confirmed"))))
        return out

    # ------------------------------------------------------------------ trace
    def trace(self, accounts, own):
        edges = []
        for acct in accounts:
            txs = self.api(f"/address/{acct.address}/txs") or []
            for t in txs[: int(self.cfg.get("trace_history_limit", 50))]:
                ins = {(v.get("prevout") or {}).get("scriptpubkey_address") for v in t["vin"]}
                if acct.address not in ins:
                    continue
                for o in t["vout"]:
                    a = o.get("scriptpubkey_address")
                    if a in own and a != acct.address:
                        edges.append(dict(chain="btc", frm=acct.address, to=a, amount=str(Decimal(o["value"]) / SATS),
                                          tx=t["txid"]))
        return dict(edges=edges, contracts=[], history_unavailable=[])

    # ------------------------------------------------------------------ plan
    def plan(self, holdings, accounts, scan_info):
        res = PlanResult()
        dest = self.destination()
        if not dest or not self.validate_destination(dest):
            res.notes.append("no valid Bitcoin destination configured (check mainnet vs testnet address)")
            return res
        rate = self.fee_rate()
        price = self.native_price()
        by_addr = {}
        for h in holdings:
            if h.kind == "utxo" and h.address != dest:
                by_addr.setdefault(h.address, []).append(h)
        picked = []
        for addr, us in by_addr.items():
            total = sum(u.raw for u in us)
            usd = None if price is None else float(Decimal(total) / SATS) * price
            if not self.worth(usd):
                for u in us:
                    res.skipped.append(self.skip(u, f"address total worth < ${self.min_usd}"))
                continue
            for u in us:
                cost = math.ceil(IN_VB[u.extra["type"]] * rate)
                if u.raw <= cost:
                    res.skipped.append(self.skip(u, f"dust: fee to spend ({cost} sats) ≥ value"))
                else:
                    picked.append(u)
        if not picked:
            return res
        spk = bs.address_to_scriptpubkey(dest)
        for k in range(0, len(picked), MAX_INPUTS):
            chunk = picked[k:k + MAX_INPUTS]
            vb = 10.5 + sum(IN_VB[u.extra["type"]] for u in chunk) + out_vbytes(spk)
            fee = math.ceil(vb * rate) + len(chunk)
            total = sum(u.raw for u in chunk)
            amt = Decimal(total - fee) / SATS
            usd = None if price is None else float(amt) * price
            res.actions.append(Action("btc", "btc_sweep", ALL_INPUTS,
                                      dest, "native", self.symbol, amt, usd, 0,
                                      params=dict(utxos=[(u.address, u.asset) for u in chunk], fee_rate=rate,
                                                  fee_sats=fee, idkey=",".join(sorted(u.asset for u in chunk))),
                                      note=f"{len(chunk)} inputs from {len({u.address for u in chunk})} addresses, "
                                           f"{rate} sat/vB, fee ≈ {fee} sats"))
        return res

    def test_action(self, holdings, accounts):
        dest = self.destination()
        sats = int((self.cfg.get("test_amounts") or {}).get("btc_sats", 5000))
        if not dest or sats <= 0:
            return None
        us = sorted([h for h in holdings if h.kind == "utxo" and h.address != dest], key=lambda h: -h.raw)
        rate = self.fee_rate()
        if not us or us[0].raw < sats + math.ceil(300 * rate) + 600:
            return None
        u = us[0]
        return Action("btc", "test", u.address, dest, "native", self.symbol, Decimal(sats) / SATS,
                      self.usd(Decimal(sats) / SATS), u.line, params=dict(sats=sats, utxo=u.asset, fee_rate=rate))

    # ------------------------------------------------------------------ build / sign
    def build_and_sign(self, inputs, outputs):
        """inputs: [(txid, vout, value, account)], outputs: [(scriptpubkey, value)] -> Transaction"""
        tx = Transaction(version=2, vin=[TransactionInput(bytes.fromhex(t), v, sequence=0xFFFFFFFD)
                                         for t, v, _, _ in inputs],
                         vout=[TransactionOutput(val, spk) for spk, val in outputs], locktime=0)
        spks, values = [], []
        for _, _, val, acct in inputs:
            pk: PrivateKey = acct.key.get()
            spks.append(btc_script_for(pk.get_public_key(), acct.btc_type))
            values.append(val)
        for i, (_, _, val, acct) in enumerate(inputs):
            pk: PrivateKey = acct.key.get()
            pub = pk.get_public_key()
            t = acct.btc_type
            if t == "p2pkh":
                h = tx.sighash_legacy(i, bs.p2pkh(pub))
                tx.vin[i].script_sig = bs.script_sig_p2pkh(pk.sign(h), pub)
            elif t == "p2wpkh":
                h = tx.sighash_segwit(i, bs.p2pkh(pub), val)
                tx.vin[i].witness = bs.witness_p2wpkh(pk.sign(h), pub)
            elif t == "p2sh-p2wpkh":
                redeem = bs.p2wpkh(pub)
                h = tx.sighash_segwit(i, bs.p2pkh(pub), val)
                tx.vin[i].script_sig = bs.script_sig_p2sh(redeem)
                tx.vin[i].witness = bs.witness_p2wpkh(pk.sign(h), pub)
            elif t == "p2tr":
                h = tx.sighash_taproot(i, script_pubkeys=spks, values=values, sighash=SIGHASH.DEFAULT)
                sig = pk.taproot_tweak(b"").schnorr_sign(h)
                from embit.script import Witness
                tx.vin[i].witness = Witness([sig.serialize()])
            else:
                raise ValueError(t)
        return tx

    @staticmethod
    def vsize(tx: Transaction) -> int:
        full = len(tx.serialize())
        tx_nw = Transaction(version=tx.version, locktime=tx.locktime,
                            vin=[TransactionInput(i.txid, i.vout, script_sig=i.script_sig, sequence=i.sequence)
                                 for i in tx.vin], vout=tx.vout)
        base = len(tx_nw.serialize())
        return math.ceil((base * 3 + full) / 4)

    # ------------------------------------------------------------------ execute
    def _wait_conf(self, txid, timeout=None):
        def chk():
            st = self.api(f"/tx/{txid}/status")
            if st and st.get("confirmed"):
                return True
            return None
        return self.wait_until(chk, timeout=timeout, every=15.0)

    def resolve_pending(self, addr):
        # BTC can't double-spend (inputs are fixed); a pending sweep just means "still in mempool".
        for p in self.ctx.journal.pending_for(self.name, addr):
            st = self.api(f"/tx/{p['txid']}/status")
            if st and st.get("confirmed"):
                self.ctx.journal.update(p["txid"], "confirmed")
            elif st is None:
                try:
                    self.broadcast(p["raw"])
                except Exception as e:
                    self.ctx.journal.update(p["txid"], "failed", str(e))
        return True

    def _fresh_inputs(self, wanted, accounts):
        """Re-fetch UTXOs so already-spent ones are dropped."""
        by_addr = {}
        for addr, asset in wanted:
            by_addr.setdefault(addr, set()).add(asset)
        inputs = []
        for addr, assets in by_addr.items():
            live = {f"{u['txid']}:{u['vout']}": u for u in self.api(f"/address/{addr}/utxo") or []}
            for a in assets:
                if a in live:
                    u = live[a]
                    inputs.append((u["txid"], int(u["vout"]), int(u["value"]), accounts[addr]))
        return inputs

    def execute(self, a, accounts):
        dest_spk = bs.address_to_scriptpubkey(a.to_addr)
        rate = self.fee_rate()
        if a.kind == "test":
            ins = self._fresh_inputs([(a.from_addr, a.params["utxo"])], accounts)
            if not ins:
                raise SkipAction("test UTXO already spent")
            change_spk = btc_script_for(accounts[a.from_addr].key.get().get_public_key(), accounts[a.from_addr].btc_type)
            vb = 10.5 + IN_VB[accounts[a.from_addr].btc_type] + out_vbytes(dest_spk) + out_vbytes(change_spk)
            fee = math.ceil(vb * rate) + 2
            change = ins[0][2] - int(a.params["sats"]) - fee
            if change < 546:
                raise SkipAction("UTXO too small for a test + change")
            tx = self.build_and_sign(ins, [(dest_spk, int(a.params["sats"])), (change_spk, change)])
        else:
            ins = self._fresh_inputs(a.params["utxos"], accounts)
            ins = [i for i in ins if i[2] > math.ceil(IN_VB[i[3].btc_type] * rate)]
            if not ins:
                raise SkipAction("UTXOs already spent")
            vb = 10.5 + sum(IN_VB[i[3].btc_type] for i in ins) + out_vbytes(dest_spk)
            fee = math.ceil(vb * rate) + len(ins)
            total = sum(i[2] for i in ins)
            amt = total - fee
            usd = self.usd(Decimal(amt) / SATS)
            if amt < 546 or not self.worth(usd):
                raise SkipAction("nothing worth sweeping after fee")
            tx = self.build_and_sign(ins, [(dest_spk, amt)])
            actual = self.vsize(tx)
            if actual * rate > fee:   # signature size variance: rebuild with exact size
                fee = math.ceil(actual * rate) + 1
                amt = total - fee
                tx = self.build_and_sign(ins, [(dest_spk, amt)])
            a.amount, a.usd = Decimal(amt) / SATS, self.usd(Decimal(amt) / SATS)
            a.note = f"{len(ins)} inputs, {self.vsize(tx)} vB, fee {fee} sats @ {rate} sat/vB"
        raw = tx.serialize().hex()
        txid = tx.txid().hex()
        # journal under every source address so reruns see it as in-flight
        self.ctx.journal.record_sent(a, txid, raw, dict(inputs=[f"{t}:{v}" for t, v, _, _ in ins]), self.ctx.run_id)
        try:
            got = self.broadcast(raw)
        except Exception as e:
            self.ctx.journal.update(txid, "failed", str(e))
            raise
        if got and got != txid:
            self.log.warning("broadcast returned %s, expected %s", got, txid)
        a.txid, a.status = txid, "sent"
        wait = float(self.ccfg.get("btc_confirm_wait_s", 60))
        if self._wait_conf(txid, timeout=wait):
            a.status = "confirmed"
            self.ctx.journal.update(txid, "confirmed")
        else:
            a.note += " (broadcast; waiting for a block — check the txid later)"
        return a
