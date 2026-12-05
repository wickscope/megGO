from .evm import EvmChain
from .solana import SolanaChain
from .xrp import XrpChain
from .btc import BtcChain


def make_chain(name, ctx):
    cfgc = ctx.cfg["chains"][name]
    if cfgc.get("evm"):
        return EvmChain(name, ctx)
    return {"sol": SolanaChain, "xrp": XrpChain, "btc": BtcChain}[name](name, ctx)
