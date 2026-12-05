"""Offline self-test: known derivation vectors + signing round-trips. No network, no real secrets."""
from __future__ import annotations

import json
import os
from pathlib import Path

ABANDON = "abandon " * 11 + "about"

VECTORS = [
    # (description, family, source-substring, expected address)
    ("BIP39 'abandon…about' EVM m/44'/60'/0'/0/0", "evm", "m/44'/60'/0'/0/0", "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"),
    ("BIP39 SOL m/44'/501'/0'/0' (Phantom)", "sol", "m/44'/501'/0'/0'", "HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk"),
    ("BIP39 XRP m/44'/144'/0'/0/0", "xrp", "m/44'/144'/0'/0/0", "rHsMGQEkVNJmpGWs8XUBoTBiAAbwxZN5v3"),
    ("BIP44 BTC legacy", "btc", "m/44'/0'/0'/0/0", "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA"),
    ("BIP49 BTC nested segwit", "btc", "m/49'/0'/0'/0/0", "37VucYSaXLCAsxYyAPfbSi9eh4iEcbShgf"),
    ("BIP84 BTC native segwit", "btc", "m/84'/0'/0'/0/0", "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"),
    ("BIP84 BTC change", "btc", "m/84'/0'/0'/1/0", "bc1q8c6fshw2dlwun7ekn9qwf37cu2rn755upcp6el"),
    ("BIP86 BTC taproot", "btc", "m/86'/0'/0'/0/0", "bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr"),
]

SINGLE = [
    ("EVM hex key (eth-account docs)", "0x4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318",
     "evm", "0x2c7536E3605D9C16a7a3D7b1898e529396a65c23"),
    ("BTC WIF uncompressed (Bitcoin wiki)", "5HueCGU8rMjxEXxiPuD5BDku4MkFqeZyd4dZ1jvhTVqvbTLvyTJ", "btc",
     "1GAehh7TsJAHuUAeKZcXf5CnwuGuGgyX2S"),
    ("BTC WIF compressed, key=1", "KwDiBf89QgGbjEhKnhXJuH7LrciVrZi3qYjgd9M7rFU73sVHnoWn", "btc",
     "1BgGZ9tcN4rm9KBzDn7KprQz87SZ26SAMH"),
    ("XRP family seed (genesis account)", "snoPBrXtMeMyMHUVTgbuqAfg1SUTb", "xrp", "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"),
]


def run_selftest(console) -> int:
    from .config import load_config
    from .keys import build_groups, parse_secrets
    cfg = load_config(None, "mainnet")
    ok = fail = 0

    def check(name, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
            console.print(f"[green]PASS[/green] {name}")
        else:
            fail += 1
            console.print(f"[red]FAIL[/red] {name}")

    # --- mnemonic vectors
    groups = build_groups(parse_secrets(ABANDON), cfg)
    addrs = {}
    for fam, gs in groups.items():
        for g in gs:
            accts = g.fixed or [g.derive(0)]
            for a in accts:
                addrs[(fam, a.source)] = a.address
    for name, fam, sub, exp in VECTORS:
        got = [v for (f, s), v in addrs.items() if f == fam and sub in s]
        check(name, exp in got)
    for name, secret, fam, exp in SINGLE:
        g = build_groups(parse_secrets(secret), cfg)
        got = [a.address for gr in g[fam] for a in gr.fixed]
        check(name, exp in got)

    # --- parser on a messy file
    from solders.keypair import Keypair
    kp = Keypair()
    messy = "\n".join([
        "# my wallets", "", "wallet A: 0x4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318",
        "seed for phantom = " + ABANDON, json.dumps(list(bytes(kp))), "random note line",
        "0x2c7536E3605D9C16a7a3D7b1898e529396a65c23", "xrp: snoPBrXtMeMyMHUVTgbuqAfg1SUTb",
        str(kp),  # base58 solana secret
    ])
    p = parse_secrets(messy)
    kinds = [(s.line, s.kind) for s in p.secrets]
    check("parser: labelled hex key", (3, "hex32") in kinds)
    check("parser: mnemonic after a label", (4, "mnemonic") in kinds)
    check("parser: JSON byte-array keypair", (5, "sol_secret") in kinds)
    check("parser: unknown line reported by number", p.unknown_lines == [6])
    check("parser: address-only line not treated as key", p.address_only_lines == [7])
    check("parser: labelled XRP seed", (8, "xrp_seed") in kinds)
    check("parser: base58 Solana secret", (9, "sol_secret") in kinds)
    check("secrets are masked in repr", "4c0883" not in repr(p.secrets) and "abandon" not in repr(p.secrets))

    # --- signing round trips (offline)
    from eth_account import Account as EA
    from .chains.evm import EvmChain
    priv = bytes.fromhex("4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318")
    s = EA.sign_transaction(dict(nonce=0, gasPrice=10**9, gas=21000, to="0x9858EfFD232B4033E47d90003D41EC34EcaEda94",
                                 value=1, data=b"", chainId=56), priv)
    check("EVM legacy tx signs & recovers sender", EA.recover_transaction(s.raw_transaction) ==
          "0x2c7536E3605D9C16a7a3D7b1898e529396a65c23")

    from solders.hash import Hash
    from solders.message import Message
    from solders.system_program import TransferParams, transfer
    from solders.transaction import Transaction
    msg = Message.new_with_blockhash([transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Keypair().pubkey(),
                                                              lamports=1000))], kp.pubkey(), Hash.default())
    tx = Transaction([kp], msg, Hash.default())
    check("Solana transfer signs & verifies", tx.verify_with_results() == [True] if hasattr(tx, "verify_with_results")
          else tx.signatures[0].verify(kp.pubkey(), bytes(msg)))
    from xrpl.core.binarycodec import encode_for_signing
    from xrpl.core.keypairs import is_valid_message
    from xrpl.models.transactions import Payment
    from xrpl.transaction import sign as xsign
    from xrpl.wallet import Wallet
    w = Wallet.from_seed("snoPBrXtMeMyMHUVTgbuqAfg1SUTb")
    pay = Payment(account=w.classic_address, destination="rHsMGQEkVNJmpGWs8XUBoTBiAAbwxZN5v3", amount="1000000",
                  fee="12", sequence=1, last_ledger_sequence=100)
    signed = xsign(pay, w)
    d = signed.to_xrpl()
    sig = d.pop("TxnSignature")
    check("XRP payment signs & verifies", is_valid_message(bytes.fromhex(encode_for_signing(d)), bytes.fromhex(sig),
                                                           d["SigningPubKey"]))

    # BTC: sign a 4-input tx (all address types) and verify every signature
    from embit import script as bs
    from embit.ec import PrivateKey
    from embit.transaction import SIGHASH
    from .chains.btc import BtcChain
    from .keys import Account, Secret
    pk = PrivateKey(bytes.fromhex("11" * 32))
    pub = pk.get_public_key()
    accts = [Account("btc", "x", 0, "t", Secret(pk), btc_type=t) for t in ("p2pkh", "p2sh-p2wpkh", "p2wpkh", "p2tr")]
    inputs = [("ab" * 32, i, 10000 + i, a) for i, a in enumerate(accts)]
    tx = BtcChain.build_and_sign(None, inputs, [(bs.address_to_scriptpubkey("bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"), 30000)])
    from embit.ec import Signature, SchnorrSig
    good = True
    spks = [bs.p2pkh(pub), bs.p2sh(bs.p2wpkh(pub)), bs.p2wpkh(pub), bs.p2tr(pub)]
    vals = [i[2] for i in inputs]
    # p2pkh
    sigb = tx.vin[0].script_sig.data
    der = sigb[1:1 + sigb[0] - 1]
    good &= pub.verify(Signature.parse(der), tx.sighash_legacy(0, bs.p2pkh(pub)))
    for i in (1, 2):
        der = tx.vin[i].witness.items[0][:-1]
        good &= pub.verify(Signature.parse(der), tx.sighash_segwit(i, bs.p2pkh(pub), vals[i]))
    tw = pub.taproot_tweak(b"")
    good &= tw.schnorr_verify(SchnorrSig.parse(tx.vin[3].witness.items[0]),
                              tx.sighash_taproot(3, script_pubkeys=spks, values=vals, sighash=SIGHASH.DEFAULT))
    check("BTC 4-type sweep tx: every input signature verifies", bool(good))
    vs = BtcChain.vsize(tx)
    check(f"BTC vsize estimate close to real ({vs} vB)", abs(vs - (10.5 + 148 + 91 + 68 + 57.5 + 31)) <= 6)

    console.print(f"\n{ok} passed, {fail} failed")
    return 0 if fail == 0 else 1


def gen_test_secrets(out: str, console):
    """Write a THROWAWAY secrets file in every supported format."""
    from bip_utils import Bip39MnemonicGenerator, Bip39WordsNum
    from eth_account import Account as EA
    from embit.ec import PrivateKey
    from embit.networks import NETWORKS
    from solders.keypair import Keypair
    from xrpl.wallet import Wallet
    p = Path(out)
    if p.exists():
        raise SystemExit(f"{p} exists; not overwriting")
    kp1, kp2 = Keypair(), Keypair()
    lines = [
        "# THROWAWAY TEST KEYS generated by `consolidate gen-test-secrets` - never fund on mainnet",
        str(Bip39MnemonicGenerator().FromWordsNumber(Bip39WordsNum.WORDS_NUM_12)),
        "evm: " + EA.create().key.hex(),
        "sol base58: " + str(kp1),
        json.dumps(list(bytes(kp2))),
        "xrp: " + Wallet.create().seed,
        "btc wif (testnet): " + PrivateKey(os.urandom(32)).wif(NETWORKS["test"]),
        "btc wif (mainnet): " + PrivateKey(os.urandom(32)).wif(NETWORKS["main"]),
        "this line is not a key",
    ]
    p.write_text("\n".join(lines) + "\n")
    os.chmod(p, 0o600)
    console.print(f"wrote {p} (mode 600) with {len(lines) - 2} throwaway secrets")
