"""Solana: SOL, SPL tokens (Token + Token-2022), empty token-account rent, stake accounts."""
from __future__ import annotations

import base64
import struct
from decimal import Decimal

from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction

from ..models import Action, Holding
from ..netutil import RpcError
from .base import Chain, PlanResult, SkipAction

LAMPORTS = Decimal(10) ** 9
TOKEN = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN22 = Pubkey.from_string("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
ATA_PROG = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
SYS = Pubkey.from_string("11111111111111111111111111111111")
STAKE = Pubkey.from_string("Stake11111111111111111111111111111111111111")
CLOCK = Pubkey.from_string("SysvarC1ock11111111111111111111111111111111")
STAKE_HIST = Pubkey.from_string("SysvarStakeHistory1111111111111111111111111")
TOKEN_ACCT_RENT = 2039280
KEEP_FOR_STAKE = 1_000_000   # > rent-exempt minimum (890,880) so the account stays valid
U64MAX = 2 ** 64 - 1


def ata(owner: Pubkey, mint: Pubkey, prog: Pubkey) -> Pubkey:
    return Pubkey.find_program_address([bytes(owner), bytes(prog), bytes(mint)], ATA_PROG)[0]


def ix_create_ata_idempotent(payer, owner, mint, prog):
    a = ata(owner, mint, prog)
    return Instruction(ATA_PROG, bytes([1]), [
        AccountMeta(payer, True, True), AccountMeta(a, False, True), AccountMeta(owner, False, False),
        AccountMeta(mint, False, False), AccountMeta(SYS, False, False), AccountMeta(prog, False, False)])


def ix_transfer_checked(src, mint, dst, owner, amount, decimals, prog):
    return Instruction(prog, bytes([12]) + struct.pack("<QB", amount, decimals), [
        AccountMeta(src, False, True), AccountMeta(mint, False, False), AccountMeta(dst, False, True),
        AccountMeta(owner, True, False)])


def ix_close(account, dest, owner, prog):
    return Instruction(prog, bytes([9]), [AccountMeta(account, False, True), AccountMeta(dest, False, True),
                                          AccountMeta(owner, True, False)])


def ix_stake_deactivate(stake, authority):
    return Instruction(STAKE, struct.pack("<I", 5), [AccountMeta(stake, False, True), AccountMeta(CLOCK, False, False),
                                                     AccountMeta(authority, True, False)])


def ix_stake_withdraw(stake, to, authority, lamports):
    return Instruction(STAKE, struct.pack("<IQ", 4, lamports), [
        AccountMeta(stake, False, True), AccountMeta(to, False, True), AccountMeta(CLOCK, False, False),
        AccountMeta(STAKE_HIST, False, False), AccountMeta(authority, True, False)])


class SolanaChain(Chain):
    family = "sol"

    def __init__(self, name, ctx):
        super().__init__(name, ctx)
        self.rpcs = list(self.ccfg["rpc"])
        self._stake_rpc_ok = True

    def rpc(self, method, params=None):
        last = None
        for url in self.rpcs:
            try:
                return self.http.jsonrpc(url, method, params or [])
            except RpcError as e:
                last = e
                if e.code is not None and e.code not in (-32005, -32603, 429):
                    raise
        raise last

    def validate_destination(self, addr):
        try:
            Pubkey.from_string(addr)
            return True
        except Exception:
            return False

    def balance(self, addr) -> int:
        return int(self.rpc("getBalance", [addr, {"commitment": "confirmed"}])["value"])

    def token_accounts(self, owner):
        out = []
        for prog in (TOKEN, TOKEN22):
            r = self.rpc("getTokenAccountsByOwner", [owner, {"programId": str(prog)},
                                                     {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for it in r["value"]:
                info = it["account"]["data"]["parsed"]["info"]
                ta = info["tokenAmount"]
                out.append(dict(pubkey=it["pubkey"], mint=info["mint"], program=str(prog), raw=int(ta["amount"]),
                                decimals=int(ta["decimals"]), state=info.get("state"),
                                lamports=int(it["account"]["lamports"]),
                                close_authority=info.get("closeAuthority"),
                                extensions=[e.get("extension") for e in info.get("extensions", [])]))
        return out

    def stake_accounts(self, owner):
        if not self._stake_rpc_ok:
            return None
        try:
            r = self.rpc("getProgramAccounts", [str(STAKE), {"encoding": "jsonParsed", "commitment": "confirmed",
                                                             "filters": [{"memcmp": {"offset": 44, "bytes": owner}}]}])
        except RpcError as e:
            self.log.warning("stake lookup unavailable on this RPC: %s", e)
            self._stake_rpc_ok = False
            return None
        out = []
        for it in r:
            p = it["account"]["data"]["parsed"]
            info = p.get("info", {})
            deleg = (info.get("stake") or {}).get("delegation") or {}
            out.append(dict(pubkey=it["pubkey"], lamports=int(it["account"]["lamports"]), type=p.get("type"),
                            staker=info.get("meta", {}).get("authorized", {}).get("staker"),
                            withdrawer=info.get("meta", {}).get("authorized", {}).get("withdrawer"),
                            activation=int(deleg.get("activationEpoch", U64MAX)),
                            deactivation=int(deleg.get("deactivationEpoch", U64MAX)),
                            lockup=info.get("meta", {}).get("lockup", {})))
        return out

    # ------------------------------------------------------------------ scan
    def probe(self, acct):
        bal = self.balance(acct.address)
        if bal > 0:
            return dict(balance=bal)
        sigs = self.rpc("getSignaturesForAddress", [acct.address, {"limit": 1}])
        if not sigs:
            return None
        return dict(balance=0)

    def scan_account(self, acct, info):
        out = []
        pid = self.ccfg.get("price_id")
        if info["balance"] > 0:
            out.append(Holding(self.name, acct.address, acct.line, acct.source, "native", "native", "SOL",
                               Decimal(info["balance"]) / LAMPORTS, info["balance"], 9, price_id=pid))
        plat = self.ccfg.get("llama_platform")
        for ta in self.token_accounts(acct.address):
            out.append(Holding(self.name, acct.address, acct.line, acct.source, "token", ta["mint"],
                               ta["mint"][:6] + "…", Decimal(ta["raw"]) / (Decimal(10) ** ta["decimals"]), ta["raw"],
                               ta["decimals"], price_id=f"{plat}:{ta['mint']}" if plat and ta["raw"] else None,
                               extra=dict(token_account=ta["pubkey"], program=ta["program"], rent=ta["lamports"],
                                          state=ta["state"], extensions=ta["extensions"])))
        st = self.stake_accounts(acct.address)
        for s in st or []:
            out.append(Holding(self.name, acct.address, acct.line, acct.source, "stake", s["pubkey"], "SOL(stake)",
                               Decimal(s["lamports"]) / LAMPORTS, s["lamports"], 9, price_id=pid, extra=s))
        return out

    # ------------------------------------------------------------------ trace
    KNOWN = {str(SYS), str(TOKEN), str(TOKEN22), str(ATA_PROG), "ComputeBudget111111111111111111111111111111",
             "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr", "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
             str(STAKE), "Vote111111111111111111111111111111111111111"}

    def trace(self, accounts, own):
        limit = min(int(self.cfg.get("trace_history_limit", 20)), 15)
        edges, programs = [], {}
        for acct in accounts:
            try:
                sigs = self.rpc("getSignaturesForAddress", [acct.address, {"limit": limit}])
            except RpcError:
                continue
            for s in sigs[:limit]:
                try:
                    tx = self.rpc("getTransaction", [s["signature"], {"encoding": "jsonParsed",
                                                                      "maxSupportedTransactionVersion": 0}])
                except RpcError:
                    continue
                if not tx:
                    continue
                for ix in tx["transaction"]["message"]["instructions"]:
                    pid = ix.get("programId")
                    p = ix.get("parsed")
                    if pid == str(SYS) and isinstance(p, dict) and p.get("type") == "transfer":
                        i = p["info"]
                        if i["source"] in own and i["destination"] in own:
                            edges.append(dict(chain="sol", frm=i["source"], to=i["destination"],
                                              amount=str(Decimal(i["lamports"]) / LAMPORTS), tx=s["signature"]))
                    elif pid not in self.KNOWN:
                        c = programs.setdefault(pid, dict(chain="sol", contract=pid, interactions=0, from_addrs=set(),
                                                          methods=[]))
                        c["interactions"] += 1
                        c["from_addrs"].add(acct.address)
        for c in programs.values():
            c["from_addrs"] = sorted(c["from_addrs"])
        return dict(edges=edges, contracts=list(programs.values()), history_unavailable=[])

    # ------------------------------------------------------------------ plan
    def plan(self, holdings, accounts, scan_info):
        res = PlanResult()
        dest = self.destination()
        if not dest or not self.validate_destination(dest):
            res.notes.append("no valid Solana destination configured")
            return res
        price = self.native_price()
        epoch = int(self.rpc("getEpochInfo")["epoch"])
        by_addr = {}
        for h in holdings:
            by_addr.setdefault(h.address, []).append(h)
        # funder for fees on token-only wallets
        spec = self.funder_spec()
        funder = None
        if spec != "auto":
            fa = scan_info.get("funder_accounts", {}).get(self.name)
            if fa:
                funder = fa.address
                res.extra_accounts[fa.address] = fa
        else:
            nat = [(h.raw, h.address) for h in holdings if h.kind == "native" and h.address != dest]
            if nat:
                funder = max(nat)[1]
        sweeps = []
        for addr, hs in by_addr.items():
            if addr == dest:
                continue
            bal = next((h.raw for h in hs if h.kind == "native"), 0)
            reclaim = 0
            closes = []
            keep = 0     # lamports left behind to pay a later stake withdrawal
            for h in hs:
                if h.kind == "token":
                    ext = set(h.extra.get("extensions") or [])
                    if h.raw == 0:
                        if h.extra.get("state") == "frozen":
                            continue
                        closes.append(h)
                        reclaim += h.extra.get("rent", TOKEN_ACCT_RENT)
                        continue
                    if not self.worth(h.usd):
                        res.skipped.append(self.skip(h, "unpriced token (use --include-unpriced)" if h.usd is None
                                                     else f"worth < ${self.min_usd}"))
                        continue
                    if h.extra.get("state") == "frozen":
                        res.skipped.append(self.skip(h, "token account is frozen by the issuer"))
                        continue
                    if ext & {"transferFeeAmount", "transferHookAccount", "nonTransferableAccount"}:
                        res.skipped.append(self.skip(h, f"Token-2022 extension needs manual handling: {sorted(ext)}"))
                        continue
                    payer = addr if bal >= 5000 + TOKEN_ACCT_RENT + 10000 else funder
                    if payer is None:
                        res.skipped.append(self.skip(h, "no SOL for fees and no funder"))
                        continue
                    reclaim += h.extra.get("rent", TOKEN_ACCT_RENT) if payer == addr else 0
                    res.actions.append(Action("sol", "token", addr, dest, h.asset, h.symbol, h.amount, h.usd, h.line,
                                              params=dict(token_account=h.extra["token_account"],
                                                          program=h.extra["program"], decimals=h.decimals,
                                                          payer=payer)))
                elif h.kind == "stake":
                    s = h.extra
                    if s.get("withdrawer") != addr:
                        res.notes.append(f"stake {h.asset}: withdraw authority is a different key; manual review")
                        continue
                    lk = s.get("lockup") or {}
                    if int(lk.get("epoch", 0) or 0) > epoch:
                        res.skipped.append(self.skip(h, "stake is under lockup"))
                        continue
                    usd = None if price is None else float(h.amount) * price
                    if not self.worth(usd):
                        res.skipped.append(self.skip(h, f"worth < ${self.min_usd}"))
                        continue
                    inactive = s["type"] == "initialized" or s["activation"] == U64MAX or s["deactivation"] < epoch
                    payer = addr if bal >= 10000 else funder
                    if payer is None:
                        res.skipped.append(self.skip(h, "wallet has no SOL for the fee and no funder: send it ~0.001 SOL "
                                                        "or set gas_funder.sol, then rerun"))
                        continue
                    if inactive:
                        res.actions.append(Action("sol", "stake_withdraw", addr, dest, h.asset, "SOL(stake)", h.amount,
                                                  usd, h.line, params=dict(stake=h.asset, payer=payer)))
                    else:
                        keep = KEEP_FOR_STAKE
                    if inactive:
                        pass
                    elif s["deactivation"] == U64MAX:
                        res.actions.append(Action("sol", "stake_deactivate", addr, h.asset, h.asset, "SOL(stake)",
                                                  h.amount, usd, h.line, params=dict(stake=h.asset, payer=payer),
                                                  note="unlocks next epoch (~2 days); rerun to withdraw"))
                    else:
                        res.notes.append(f"stake {h.asset} is cooling down; withdrawable after epoch {s['deactivation']}")
            if closes:
                res.actions.append(Action("sol", "close_accounts", addr, addr, "rent", "SOL(rent)",
                                          Decimal(reclaim) / LAMPORTS, self.usd(Decimal(reclaim) / LAMPORTS), hs[0].line,
                                          params=dict(accounts=[(c.extra["token_account"], c.extra["program"]) for c in closes],
                                                      payer=addr if bal >= 10000 else funder)))
            total = bal + reclaim - 10000 - keep
            amt = Decimal(max(total, 0)) / LAMPORTS
            usd = None if price is None else float(amt) * price
            if total > 0 and self.worth(usd):
                note = "fee payer (swept last)" if addr == funder else ""
                if keep:
                    note += " keeps 0.001 SOL to pay for the stake withdrawal on a later run"
                sweeps.append(Action("sol", "native", addr, dest, "native", "SOL", amt, usd, hs[0].line,
                                     params=dict(keep=keep), note=note.strip()))
            elif bal:
                nh = next(h for h in hs if h.kind == "native")
                res.skipped.append(self.skip(nh, f"worth < ${self.min_usd}"))
        sweeps.sort(key=lambda a: a.from_addr == funder)
        res.actions.extend(sweeps)
        # drop close actions whose payer is missing
        res.actions = [a for a in res.actions if not (a.kind == "close_accounts" and not a.params.get("payer"))]
        if funder:
            res.notes.append(f"fee payer for token-only wallets: {funder}")
        return res

    def test_action(self, holdings, accounts):
        dest = self.destination()
        if not dest:
            return None
        amt = Decimal(str((self.cfg.get("test_amounts") or {}).get("sol", "0.001")))
        lam = int(amt * LAMPORTS)
        nat = sorted([h for h in holdings if h.kind == "native" and h.address != dest], key=lambda h: -h.raw)
        if not nat or nat[0].raw < lam + 10000:
            return None
        return Action("sol", "test", nat[0].address, dest, "native", "SOL", amt, self.usd(amt), nat[0].line,
                      params=dict(value=lam))

    # ------------------------------------------------------------------ execute
    def _send(self, a, ixs, payer_kp: Keypair, signers):
        cu_price = int(self.cfg.get("solana_priority_micro_lamports", 0) or 0)
        if cu_price:
            ixs = [set_compute_unit_limit(200_000), set_compute_unit_price(cu_price)] + ixs
        bh = self.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]
        blockhash = Hash.from_string(bh["blockhash"])
        msg = Message.new_with_blockhash(ixs, payer_kp.pubkey(), blockhash)
        uniq = {str(k.pubkey()): k for k in [payer_kp] + signers}
        tx = Transaction(list(uniq.values()), msg, blockhash)
        raw = base64.b64encode(bytes(tx)).decode()
        sig = str(tx.signatures[0])
        self.ctx.journal.record_sent(a, sig, raw, dict(lvbh=int(bh["lastValidBlockHeight"])), self.ctx.run_id)
        try:
            self.rpc("sendTransaction", [raw, {"encoding": "base64", "preflightCommitment": "confirmed"}])
        except RpcError as e:
            self.ctx.journal.update(sig, "failed", str(e))
            raise
        a.txid, a.status = sig, "sent"
        st = self._wait_sig(sig, int(bh["lastValidBlockHeight"]))
        if st is not None:
            a.status = "confirmed" if st is True else "failed"
            a.error = "" if st is True else str(st)
            self.ctx.journal.update(sig, a.status, a.error)
        return a

    def _fee(self, ixs, payer: Pubkey) -> int:
        bh = self.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]
        msg = Message.new_with_blockhash(ixs, payer, Hash.from_string(bh))
        r = self.rpc("getFeeForMessage", [base64.b64encode(bytes(msg)).decode(), {"commitment": "confirmed"}])
        return int(r["value"] or 5000)

    def _wait_sig(self, sig, lvbh):
        def chk():
            r = self.rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])["value"][0]
            if r and r.get("confirmationStatus") in ("confirmed", "finalized"):
                return True if r.get("err") is None else (r.get("err") or "failed")
            if r is None:
                h = int(self.rpc("getBlockHeight", [{"commitment": "confirmed"}]))
                if h > lvbh:
                    return "expired (blockhash too old)"
            return None
        return self.wait_until(chk, every=2.0)

    def resolve_pending(self, addr):
        for p in self.ctx.journal.pending_for(self.name, addr):
            st = self._wait_sig(p["txid"], int(p["meta"].get("lvbh", 0)))
            if st is None:
                return False
            self.ctx.journal.update(p["txid"], "confirmed" if st is True else "failed", "" if st is True else str(st))
        return True

    def execute(self, a, accounts):
        kp = Keypair.from_bytes(accounts[a.from_addr].key.get())
        owner = kp.pubkey()
        dest = Pubkey.from_string(a.to_addr) if a.kind not in ("close_accounts", "stake_deactivate") else None

        def payer_kp(addr):
            return Keypair.from_bytes(accounts[addr].key.get())

        if a.kind == "test":
            return self._send(a, [transfer(TransferParams(from_pubkey=owner, to_pubkey=dest,
                                                          lamports=int(a.params["value"])))], kp, [])
        if a.kind == "token":
            src = Pubkey.from_string(a.params["token_account"])
            prog = Pubkey.from_string(a.params["program"])
            mint = Pubkey.from_string(a.asset)
            r = self.rpc("getTokenAccountBalance", [str(src), {"commitment": "confirmed"}])
            amount = int(r["value"]["amount"])
            if amount == 0:
                raise SkipAction("token account already empty")
            pk = payer_kp(a.params["payer"])
            ixs = [ix_create_ata_idempotent(pk.pubkey(), dest, mint, prog),
                   ix_transfer_checked(src, mint, ata(dest, mint, prog), owner, amount, int(a.params["decimals"]), prog),
                   ix_close(src, pk.pubkey(), owner, prog)]
            a.amount = Decimal(amount) / (Decimal(10) ** int(a.params["decimals"]))
            return self._send(a, ixs, pk, [kp])
        if a.kind == "close_accounts":
            pk = payer_kp(a.params["payer"])
            todo = []
            for acc, prog in a.params["accounts"]:
                try:
                    r = self.rpc("getTokenAccountBalance", [acc, {"commitment": "confirmed"}])
                    if int(r["value"]["amount"]) == 0:
                        todo.append((acc, prog))
                except RpcError:
                    continue   # already closed
            if not todo:
                raise SkipAction("no empty token accounts left")
            last = a
            for k in range(0, len(todo), 8):
                ixs = [ix_close(Pubkey.from_string(acc), owner, owner, Pubkey.from_string(prog))
                       for acc, prog in todo[k:k + 8]]
                last = self._send(a, ixs, pk, [kp])
                if last.status == "failed":
                    break
            return last
        if a.kind == "stake_deactivate":
            pk = payer_kp(a.params.get("payer") or a.from_addr)
            return self._send(a, [ix_stake_deactivate(Pubkey.from_string(a.params["stake"]), owner)], pk, [kp])
        if a.kind == "stake_withdraw":
            stake = Pubkey.from_string(a.params["stake"])
            lam = self.balance(str(stake))
            if lam == 0:
                raise SkipAction("stake account empty")
            pk = payer_kp(a.params.get("payer") or a.from_addr)
            a.amount = Decimal(lam) / LAMPORTS
            return self._send(a, [ix_stake_withdraw(stake, dest, owner, lam)], pk, [kp])
        if a.kind == "native":
            bal = self.balance(a.from_addr)
            ixs = [transfer(TransferParams(from_pubkey=owner, to_pubkey=dest, lamports=max(bal - 5000, 1)))]
            fee = self._fee(ixs, owner)
            cu_price = int(self.cfg.get("solana_priority_micro_lamports", 0) or 0)
            fee += (200_000 * cu_price) // 1_000_000 + (1 if cu_price else 0)
            amt = bal - fee - int(a.params.get("keep", 0))
            usd = self.usd(Decimal(max(amt, 0)) / LAMPORTS)
            if amt <= 0 or not self.worth(usd):
                raise SkipAction("nothing worth sweeping after fees")
            a.amount, a.usd = Decimal(amt) / LAMPORTS, usd
            ixs = [transfer(TransferParams(from_pubkey=owner, to_pubkey=dest, lamports=amt))]
            return self._send(a, ixs, kp, [])
        raise ValueError(a.kind)
