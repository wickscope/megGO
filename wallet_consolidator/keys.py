"""Secrets ingestion and address derivation.

SECURITY RULES (enforced by structure):
  * Secret material lives only in Secret objects whose repr/str are masked.
  * Nothing in this module prints or logs secret values. Parse errors are reported
    by line number only, and exceptions from crypto libraries are swallowed so their
    messages can never echo a key.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import base58
from bip_utils import (Bip32Slip10Ed25519, Bip32Slip10Secp256k1, Bip39MnemonicValidator,
                       Bip39SeedGenerator)
from eth_account import Account as EthAccount
from embit import bip32, script as btcscript
from embit.ec import PrivateKey as BtcPrivateKey
from embit.networks import NETWORKS as BTC_NETWORKS
from solders.keypair import Keypair
from xrpl.core import addresscodec
from xrpl.core.keypairs import derive_classic_address
from xrpl.wallet import Wallet as XrpWallet

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
FAMILIES = ("evm", "sol", "xrp", "btc")
BTC_TYPES = ("p2pkh", "p2sh-p2wpkh", "p2wpkh", "p2tr")
BTC_PURPOSE = {44: "p2pkh", 49: "p2sh-p2wpkh", 84: "p2wpkh", 86: "p2tr"}


class Secret:
    """Opaque holder. Never shows its contents."""
    __slots__ = ("_v",)

    def __init__(self, v):
        self._v = v

    def get(self):
        return self._v

    def __repr__(self):
        return "<secret>"

    __str__ = __repr__


@dataclass
class ParsedSecret:
    line: int
    kind: str          # evm_hex | hex32 | sol_secret | sol_seed | xrp_seed | wif | mnemonic | xprv
    data: Secret = field(repr=False)


@dataclass
class ParseResult:
    secrets: list[ParsedSecret]
    unknown_lines: list[int]
    address_only_lines: list[int]
    total_lines: int


@dataclass
class Account:
    family: str                 # evm | sol | xrp | btc
    address: str
    line: int
    source: str                 # human label, e.g. "mnemonic m/84'/0'/0'/0/3" (no secrets)
    key: Secret = field(repr=False)
    btc_type: Optional[str] = None

    @property
    def ref(self):
        return f"L{self.line}:{self.source}"


@dataclass
class Group:
    """A set of addresses from one secret. HD groups are scanned with a gap limit."""
    family: str
    line: int
    label: str
    fixed: list[Account] = field(default_factory=list)
    derive: Optional[Callable[[int], Account]] = None   # for HD groups

    @property
    def is_hd(self):
        return self.derive is not None


# ----------------------------------------------------------------------------- reading
def read_secrets_text(path: str) -> str:
    """Read a secrets file. Supports plain text, .gpg/.asc (gpg) and .age (age)."""
    p = Path(path).expanduser()
    if not p.exists():
        raise SystemExit(f"secrets file not found: {p}")
    mode = p.stat().st_mode & 0o777
    if mode & 0o077:
        print(f"[warn] {p} is readable by other users (mode {oct(mode)}). Consider: chmod 600 {p}")
    suffix = p.suffix.lower()
    if suffix in (".gpg", ".asc", ".pgp"):
        if not shutil.which("gpg"):
            raise SystemExit("gpg not installed: sudo apt install gnupg")
        r = subprocess.run(["gpg", "--quiet", "--decrypt", str(p)], stdout=subprocess.PIPE)
        if r.returncode != 0:
            raise SystemExit("gpg decryption failed")
        return r.stdout.decode("utf-8", "replace")
    if suffix == ".age":
        if not shutil.which("age"):
            raise SystemExit("age not installed: sudo apt install age")
        r = subprocess.run(["age", "--decrypt", str(p)], stdout=subprocess.PIPE)
        if r.returncode != 0:
            raise SystemExit("age decryption failed")
        return r.stdout.decode("utf-8", "replace")
    return p.read_text(encoding="utf-8", errors="replace")


_validator = Bip39MnemonicValidator()
_WORDS = None


def _bip39_words():
    global _WORDS
    if _WORDS is None:
        from mnemonic import Mnemonic
        _WORDS = set(Mnemonic("english").wordlist)
    return _WORDS


def _find_mnemonic(line: str) -> Optional[str]:
    words = re.findall(r"[a-z]+", line.lower())
    if len(words) < 12:
        return None
    wl = _bip39_words()
    for size in (24, 21, 18, 15, 12):
        for start in range(0, len(words) - size + 1):
            chunk = words[start:start + size]
            if all(w in wl for w in chunk):
                cand = " ".join(chunk)
                try:
                    if _validator.IsValid(cand):
                        return cand
                except Exception:
                    pass
    return None


_HEX = re.compile(r"^(0x)?[0-9a-fA-F]+$")


def _classify_token(tok: str) -> Optional[tuple[str, Any]]:
    t = tok.strip().strip("'\"`()[]{}<>")
    if len(t) < 20:
        return None
    # hex
    if _HEX.match(t):
        h = t[2:] if t.lower().startswith("0x") else t
        if len(h) == 64:
            v = int(h, 16)
            if 0 < v < SECP256K1_N:
                return ("hex32", bytes.fromhex(h))
            return None
        if len(h) == 128:
            b = bytes.fromhex(h)
            try:
                Keypair.from_bytes(b)
                return ("sol_secret", b)
            except Exception:
                return None
        if len(h) == 40 and t.lower().startswith("0x"):
            return ("address", None)
        return None
    # extended private keys
    if t[:4] in ("xprv", "yprv", "zprv", "tprv", "uprv", "vprv"):
        try:
            k = bip32.HDKey.from_string(t)
            if k.is_private:
                return ("xprv", t)
        except Exception:
            return None
    # XRP family seed
    if t.startswith("s") and 25 <= len(t) <= 35:
        try:
            addresscodec.decode_seed(t)
            return ("xrp_seed", t)
        except Exception:
            pass
    if t.startswith("r") and 25 <= len(t) <= 35:
        try:
            if addresscodec.is_valid_classic_address(t):
                return ("address", None)
        except Exception:
            pass
    # WIF
    if t[0] in "5KL9c" and 50 <= len(t) <= 52:
        try:
            raw = base58.b58decode_check(t)
            if raw[0] in (0x80, 0xEF) and (len(raw) == 33 or (len(raw) == 34 and raw[-1] == 1)):
                return ("wif", t)
        except Exception:
            pass
    if t.startswith(("bc1", "tb1")) or (t[0] in "123mn" and 26 <= len(t) <= 35 and _is_b58check(t)):
        return ("address", None)
    # Solana base58
    try:
        raw = base58.b58decode(t)
    except Exception:
        return None
    if len(raw) == 64:
        try:
            Keypair.from_bytes(raw)
            return ("sol_secret", raw)
        except Exception:
            return None
    if len(raw) == 32:
        return ("address", None)   # almost certainly a public address, not a key
    return None


def _is_b58check(t):
    try:
        base58.b58decode_check(t)
        return True
    except Exception:
        return False


def parse_secrets(text: str) -> ParseResult:
    secrets: list[ParsedSecret] = []
    unknown: list[int] = []
    addr_only: list[int] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        lineno = i + 1
        raw = lines[i].strip()
        i += 1
        if not raw or raw.startswith("#") or raw.startswith("//"):
            continue
        # JSON byte array keypair (Solana CLI id.json), possibly spanning lines
        if raw.startswith("[") or re.search(r"\[\s*\d+\s*,", raw):
            buf = raw[raw.index("["):]
            j = i
            while "]" not in buf and j < len(lines) and j - i < 80:
                buf += lines[j].strip()
                j += 1
            m = re.search(r"\[[\d,\s]+\]", buf)
            if m:
                try:
                    arr = json.loads(m.group(0))
                    if len(arr) == 64 and all(0 <= x <= 255 for x in arr):
                        b = bytes(arr)
                        Keypair.from_bytes(b)
                        secrets.append(ParsedSecret(lineno, "sol_secret", Secret(b)))
                        i = j
                        continue
                except Exception:
                    pass
        found = False
        mn = _find_mnemonic(raw)
        if mn:
            secrets.append(ParsedSecret(lineno, "mnemonic", Secret(mn)))
            found = True
        saw_address = False
        if not mn:
            for tok in re.split(r"[\s,;=|]+|(?<!:):(?!:)", raw):
                if not tok:
                    continue
                c = _classify_token(tok)
                if not c:
                    continue
                kind, val = c
                if kind == "address":
                    saw_address = True
                    continue
                secrets.append(ParsedSecret(lineno, kind, Secret(val)))
                found = True
        if not found:
            (addr_only if saw_address else unknown).append(lineno)
    return ParseResult(secrets, unknown, addr_only, len(lines))


# ----------------------------------------------------------------------------- derivation helpers
def evm_account(priv: bytes, line: int, source: str) -> Account:
    addr = EthAccount.from_key(priv).address
    return Account("evm", addr, line, source, Secret(priv))


def sol_account(kp: Keypair, line: int, source: str) -> Account:
    return Account("sol", str(kp.pubkey()), line, source, Secret(bytes(kp)))


def xrp_account_from_priv(priv: bytes, line: int, source: str) -> Account:
    pk = Bip32Slip10Secp256k1  # noqa (just to keep import used)
    from coincurve import PrivateKey as CC
    pub = CC(priv).public_key.format(compressed=True).hex().upper()
    w = XrpWallet(pub, "00" + priv.hex().upper())
    return Account("xrp", derive_classic_address(pub), line, source, Secret(w))


def xrp_account_from_seed(seed: str, line: int) -> Account:
    w = XrpWallet.from_seed(seed)
    algo = "ed25519" if seed.startswith("sEd") else "secp256k1"
    return Account("xrp", w.classic_address, line, f"xrp-seed ({algo})", Secret(w))


def btc_accounts_from_priv(pk: BtcPrivateKey, line: int, source: str, net: str,
                           types=BTC_TYPES) -> list[Account]:
    network = BTC_NETWORKS[net]
    pub = pk.get_public_key()
    out = []
    for t in types:
        if not pk.compressed and t != "p2pkh":
            continue
        sc = btc_script_for(pub, t)
        out.append(Account("btc", sc.address(network), line, f"{source} {t}", Secret(pk), btc_type=t))
    return out


def btc_script_for(pub, t):
    if t == "p2pkh":
        return btcscript.p2pkh(pub)
    if t == "p2sh-p2wpkh":
        return btcscript.p2sh(btcscript.p2wpkh(pub))
    if t == "p2wpkh":
        return btcscript.p2wpkh(pub)
    if t == "p2tr":
        return btcscript.p2tr(pub)
    raise ValueError(t)


def _wif_to_key(wif: str) -> BtcPrivateKey:
    raw = base58.b58decode_check(wif)
    compressed = len(raw) == 34
    return BtcPrivateKey(raw[1:33], compressed=compressed)


# ----------------------------------------------------------------------------- groups
def build_groups(parsed: ParseResult, cfg: dict) -> dict[str, list[Group]]:
    """Return {family: [Group, ...]} for every secret."""
    testnet = cfg["network"] != "mainnet"
    btc_net = cfg["chains"]["btc"].get("btc_network", "main") if "btc" in cfg["chains"] else "main"
    coin_btc = 1 if testnet else 0
    groups: dict[str, list[Group]] = {f: [] for f in FAMILIES}
    hex_all = cfg.get("hex_keys_all_chains", True)
    passphrase = cfg.get("bip39_passphrase", "") or ""

    for s in parsed.secrets:
        L = s.line
        v = s.data.get()
        try:
            if s.kind == "hex32":
                groups["evm"].append(Group("evm", L, "hex key", fixed=[evm_account(v, L, "hex key")]))
                if hex_all:
                    pk = BtcPrivateKey(v, compressed=True)
                    groups["btc"].append(Group("btc", L, "hex key", fixed=btc_accounts_from_priv(pk, L, "hex key", btc_net)))
                    groups["xrp"].append(Group("xrp", L, "hex key", fixed=[xrp_account_from_priv(v, L, "hex key (secp256k1)")]))
                    groups["sol"].append(Group("sol", L, "hex key", fixed=[sol_account(Keypair.from_seed(v), L, "hex key as ed25519 seed")]))
            elif s.kind == "sol_secret":
                groups["sol"].append(Group("sol", L, "solana secret", fixed=[sol_account(Keypair.from_bytes(v), L, "solana secret key")]))
            elif s.kind == "xrp_seed":
                groups["xrp"].append(Group("xrp", L, "xrp seed", fixed=[xrp_account_from_seed(v, L)]))
            elif s.kind == "wif":
                pk = _wif_to_key(v)
                groups["btc"].append(Group("btc", L, "WIF", fixed=btc_accounts_from_priv(pk, L, "WIF", btc_net)))
                if hex_all and pk.compressed:
                    groups["evm"].append(Group("evm", L, "WIF as EVM key", fixed=[evm_account(pk.secret, L, "WIF as EVM key")]))
            elif s.kind == "xprv":
                groups["btc"].extend(_xprv_groups(v, L, btc_net, coin_btc))
            elif s.kind == "mnemonic":
                seed = Bip39SeedGenerator(v).Generate(passphrase)
                groups["evm"].extend(_mnemonic_evm(seed, L, cfg))
                groups["sol"].extend(_mnemonic_sol(seed, L))
                groups["xrp"].append(_mnemonic_xrp(seed, L, testnet))
                groups["btc"].extend(_mnemonic_btc(seed, L, btc_net, coin_btc))
        except Exception:
            # never print the exception: it could include key material
            parsed.unknown_lines.append(L)
    parsed.unknown_lines.sort()
    return groups


def _mnemonic_evm(seed: bytes, L: int, cfg) -> list[Group]:
    root = Bip32Slip10Secp256k1.FromSeed(seed)
    base = root.DerivePath("m/44'/60'/0'/0")

    def std(i, base=base):
        p = base.ChildKey(i).PrivateKey().Raw().ToBytes()
        return evm_account(p, L, f"mnemonic m/44'/60'/0'/0/{i}")
    out = [Group("evm", L, "mnemonic EVM (MetaMask/Trust)", derive=std)]
    if "ledger_live" in (cfg.get("extra_evm_paths") or []):
        def ll(i, root=root):
            p = root.DerivePath(f"m/44'/60'/{i}'/0/0").PrivateKey().Raw().ToBytes()
            return evm_account(p, L, f"mnemonic m/44'/60'/{i}'/0/0")
        out.append(Group("evm", L, "mnemonic EVM (Ledger Live)", derive=ll))
    return out


def _mnemonic_sol(seed: bytes, L: int) -> list[Group]:
    root = Bip32Slip10Ed25519.FromSeed(seed)

    def phantom(i, root=root):
        p = root.DerivePath(f"m/44'/501'/{i}'/0'").PrivateKey().Raw().ToBytes()
        return sol_account(Keypair.from_seed(p), L, f"mnemonic m/44'/501'/{i}'/0'")

    def ledger(i, root=root):
        p = root.DerivePath(f"m/44'/501'/{i}'").PrivateKey().Raw().ToBytes()
        return sol_account(Keypair.from_seed(p), L, f"mnemonic m/44'/501'/{i}'")
    fixed = [
        sol_account(Keypair.from_seed(root.DerivePath("m/44'/501'").PrivateKey().Raw().ToBytes()), L, "mnemonic m/44'/501'"),
        sol_account(Keypair.from_seed(seed[:32]), L, "mnemonic solana-keygen (no path)"),
    ]
    return [Group("sol", L, "mnemonic SOL (Phantom/Solflare)", derive=phantom),
            Group("sol", L, "mnemonic SOL (Ledger)", derive=ledger),
            Group("sol", L, "mnemonic SOL (root/CLI)", fixed=fixed)]


def _mnemonic_xrp(seed: bytes, L: int, testnet: bool) -> Group:
    root = Bip32Slip10Secp256k1.FromSeed(seed)
    base = root.DerivePath("m/44'/144'/0'/0")

    def d(i, base=base):
        p = base.ChildKey(i).PrivateKey().Raw().ToBytes()
        return xrp_account_from_priv(p, L, f"mnemonic m/44'/144'/0'/0/{i}")
    return Group("xrp", L, "mnemonic XRP", derive=d)


def _mnemonic_btc(seed: bytes, L: int, net: str, coin: int) -> list[Group]:
    network = BTC_NETWORKS[net]
    root = bip32.HDKey.from_seed(seed, version=network["xprv"])
    out = []
    for purpose, t in BTC_PURPOSE.items():
        acct = root.derive(f"m/{purpose}h/{coin}h/0h")
        for change in (0, 1):
            chain_key = acct.derive([change])

            def d(i, chain_key=chain_key, t=t, purpose=purpose, change=change):
                child = chain_key.derive([i])
                pk = BtcPrivateKey(child.key.secret, compressed=True)
                return btc_accounts_from_priv(pk, L, f"mnemonic m/{purpose}'/{coin}'/0'/{change}/{i}", net, types=(t,))[0]
            out.append(Group("btc", L, f"mnemonic BTC {t} {'change' if change else 'receive'}", derive=d))
    return out


def _xprv_groups(xprv: str, L: int, net: str, coin: int) -> list[Group]:
    k = bip32.HDKey.from_string(xprv)
    prefix = xprv[:1]
    if k.depth == 0:
        # master key: behave like a seed
        out = []
        for purpose, t in BTC_PURPOSE.items():
            acct = k.derive(f"m/{purpose}h/{coin}h/0h")
            for change in (0, 1):
                ck = acct.derive([change])

                def d(i, ck=ck, t=t, purpose=purpose, change=change):
                    pk = BtcPrivateKey(ck.derive([i]).key.secret, compressed=True)
                    return btc_accounts_from_priv(pk, L, f"xprv m/{purpose}'/{coin}'/0'/{change}/{i}", net, types=(t,))[0]
                out.append(Group("btc", L, f"xprv {t}", derive=d))
        return out
    types = {"x": ("p2pkh", "p2wpkh", "p2tr"), "t": ("p2pkh", "p2wpkh", "p2tr"),
             "y": ("p2sh-p2wpkh",), "u": ("p2sh-p2wpkh",), "z": ("p2wpkh",), "v": ("p2wpkh",)}[prefix]
    out = []
    for t in types:
        for change in (0, 1):
            ck = k.derive([change])

            def d(i, ck=ck, t=t, change=change):
                pk = BtcPrivateKey(ck.derive([i]).key.secret, compressed=True)
                return btc_accounts_from_priv(pk, L, f"xprv .../{change}/{i}", net, types=(t,))[0]
            out.append(Group("btc", L, f"xprv {t}", derive=d))
    return out


def load_gas_funder_key(spec: str, parsed: ParseResult, family: str, cfg) -> Optional[Account]:
    """spec: 'line:N' or 'file:/path'. Returns the first account of `family` from it."""
    if not spec or spec == "auto":
        return None
    if spec.startswith("line:"):
        n = int(spec.split(":", 1)[1])
        sub = ParseResult([s for s in parsed.secrets if s.line == n], [], [], 0)
    elif spec.startswith("file:"):
        sub = parse_secrets(read_secrets_text(spec.split(":", 1)[1]))
    else:
        raise SystemExit(f"bad gas_funder spec {spec!r} (use auto, line:N or file:/path)")
    g = build_groups(sub, cfg).get(family) or []
    for grp in g:
        if grp.fixed:
            return grp.fixed[0]
        if grp.derive:
            return grp.derive(0)
    return None
