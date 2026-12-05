"""Configuration: built-in defaults per network, overridden by a YAML file."""
from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml

EVM_CHAINS = ("bsc", "eth", "base", "arbitrum", "polygon", "optimism")
ALL_CHAINS = EVM_CHAINS + ("sol", "xrp", "btc")

# Curated token lists (checked with one Multicall3 call per address, very cheap).
# Add your own under chains.<name>.tokens in config.yaml.
MAINNET_TOKENS = {
    "bsc": {
        "USDT": "0x55d398326f99059fF775485246999027B3197955",
        "USDC": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
        "BUSD": "0xe9e7CEA3DedcA5984780Bafc599bD69ADd087D56",
        "FDUSD": "0xc5f0f7b66764F6ec8C8Dff7BA683102295E16409",
        "DAI": "0x1AF3F329e8BE154074D8769D1FFa4eE058B1DBc3",
        "WBNB": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
        "ETH": "0x2170Ed0880ac9A755fd29B2688956BD959F933F8",
        "BTCB": "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c",
        "XRP": "0x1D2F0da169ceB9fC7B3144628dB156f3F6c60dBE",
        "SOL": "0x570A5D26f7765Ecb712C0924E4De545B89fD43dF",
        "CAKE": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82",
        "DOGE": "0xbA2aE424d960c26247Dd6c32edC70B295c744C43",
        "ADA": "0x3EE2200Efb3400fAbB9AacF31297cBdD1d435D47",
        "LINK": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD",
    },
    "eth": {
        "USDT": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
        "USDC": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        "DAI": "0x6B175474E89094C44Da98b954EedeAC495271d0F",
        "WETH": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        "WBTC": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
        "LINK": "0x514910771AF9Ca656af840dff83E8264EcF986CA",
        "UNI": "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984",
        "SHIB": "0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE",
        "PEPE": "0x6982508145454Ce325dDbE47a25d4ec3d2311933",
    },
    "base": {
        "USDC": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "WETH": "0x4200000000000000000000000000000000000006",
    },
    "arbitrum": {
        "USDC": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        "USDT": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9",
        "WETH": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
        "ARB": "0x912CE59144191C1204E64559FE8253a0e49E6548",
    },
    "polygon": {
        "USDC": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        "USDC.e": "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174",
        "USDT": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
        "WETH": "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619",
        "WPOL": "0x0d500B1d8E8eF31E21C99d1Db9A6444d3ADf1270",
    },
    "optimism": {
        "USDC": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
        "OP": "0x4200000000000000000000000000000000000042",
        "WETH": "0x4200000000000000000000000000000000000006",
    },
}

NETWORKS = {
    "mainnet": {
        "bsc": dict(enabled=True, chain_id=56, symbol="BNB", price_id="coingecko:binancecoin",
                    llama_platform="bsc", rpc=["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.binance.org"],
                    explorer=None),
        "eth": dict(enabled=True, chain_id=1, symbol="ETH", price_id="coingecko:ethereum", llama_platform="ethereum",
                    rpc=["https://ethereum-rpc.publicnode.com"], explorer="https://eth.blockscout.com"),
        "base": dict(enabled=True, chain_id=8453, symbol="ETH", price_id="coingecko:ethereum", llama_platform="base",
                     rpc=["https://base-rpc.publicnode.com"], explorer="https://base.blockscout.com", op_stack=True),
        "arbitrum": dict(enabled=True, chain_id=42161, symbol="ETH", price_id="coingecko:ethereum",
                         llama_platform="arbitrum", rpc=["https://arbitrum-one-rpc.publicnode.com"],
                         explorer="https://arbitrum.blockscout.com"),
        "polygon": dict(enabled=True, chain_id=137, symbol="POL", price_id="coingecko:polygon-ecosystem-token",
                        llama_platform="polygon", rpc=["https://polygon-bor-rpc.publicnode.com"],
                        explorer="https://polygon.blockscout.com"),
        "optimism": dict(enabled=True, chain_id=10, symbol="ETH", price_id="coingecko:ethereum",
                         llama_platform="optimism", rpc=["https://optimism-rpc.publicnode.com"],
                         explorer="https://optimism.blockscout.com", op_stack=True),
        "sol": dict(enabled=True, symbol="SOL", price_id="coingecko:solana", llama_platform="solana",
                    rpc=["https://api.mainnet-beta.solana.com"]),
        "xrp": dict(enabled=True, symbol="XRP", price_id="coingecko:ripple",
                    rpc=["https://xrplcluster.com/", "https://xrpl.ws/"]),
        "btc": dict(enabled=True, symbol="BTC", price_id="coingecko:bitcoin", btc_network="main",
                    api=["https://mempool.space/api", "https://blockstream.info/api"]),
    },
    "testnet": {
        "bsc": dict(enabled=True, chain_id=97, symbol="tBNB", price_id="coingecko:binancecoin", llama_platform=None,
                    rpc=["https://bsc-testnet-rpc.publicnode.com"], explorer=None),
        "eth": dict(enabled=False, chain_id=11155111, symbol="SepoliaETH", price_id="coingecko:ethereum",
                    llama_platform=None, rpc=["https://ethereum-sepolia-rpc.publicnode.com"],
                    explorer="https://eth-sepolia.blockscout.com"),
        "base": dict(enabled=False, chain_id=84532, symbol="ETH", price_id="coingecko:ethereum", llama_platform=None,
                     rpc=["https://base-sepolia-rpc.publicnode.com"], explorer="https://base-sepolia.blockscout.com",
                     op_stack=True),
        "arbitrum": dict(enabled=False, chain_id=421614, symbol="ETH", price_id="coingecko:ethereum",
                         llama_platform=None, rpc=["https://arbitrum-sepolia-rpc.publicnode.com"],
                         explorer="https://arbitrum-sepolia.blockscout.com"),
        "polygon": dict(enabled=False, chain_id=80002, symbol="POL", price_id="coingecko:polygon-ecosystem-token",
                        llama_platform=None, rpc=["https://polygon-amoy-bor-rpc.publicnode.com"], explorer=None),
        "optimism": dict(enabled=False, chain_id=11155420, symbol="ETH", price_id="coingecko:ethereum",
                         llama_platform=None, rpc=["https://optimism-sepolia-rpc.publicnode.com"],
                         explorer="https://optimism-sepolia.blockscout.com", op_stack=True),
        "sol": dict(enabled=True, symbol="SOL", price_id="coingecko:solana", llama_platform=None,
                    rpc=["https://api.devnet.solana.com"]),
        "xrp": dict(enabled=True, symbol="XRP", price_id="coingecko:ripple", rpc=["https://testnet.xrpl-labs.com/"]),
        "btc": dict(enabled=True, symbol="sBTC", price_id="coingecko:bitcoin", btc_network="signet",
                    api=["https://mempool.space/signet/api"]),
    },
}

GENERAL_DEFAULTS = {
    "min_usd": 1.0,                 # skip anything worth less than this (per wallet/asset)
    "include_unpriced": False,      # sweep tokens with no known USD price? (often spam airdrops)
    "gap_limit": 5,                 # mnemonic: stop after this many unused indexes in a row
    "max_index": 50,                # mnemonic: never scan past this index
    "min_index": 1,                 # mnemonic: always scan at least this many indexes
    "hex_keys_all_chains": True,    # a 64-hex key: also try it as BTC/XRP (secp256k1) and SOL (ed25519) key
    "extra_evm_paths": ["ledger_live"],  # also scan m/44'/60'/i'/0/0
    "bip39_passphrase": "",         # optional 25th word; or set env WC_BIP39_PASSPHRASE
    "trace_history_limit": 20,      # per-address history items to read in `trace`
    "confirm_timeout_s": 300,
    "retry_rounds": 3,
    "price_source": "https://coins.llama.fi/prices/current/",
    "prices": True,
    "rps": 4.0,                     # default requests/second per host
    "host_rps": {"api.mainnet-beta.solana.com": 3, "api.devnet.solana.com": 3, "mempool.space": 3,
                 "xrplcluster.com": 4, "coins.llama.fi": 3},
    "evm_etherscan_api_key": "",    # optional Etherscan V2 key -> history/token discovery on more chains
    "solana_priority_micro_lamports": 0,
    "btc_fee": "halfHourFee",       # fastestFee|halfHourFee|hourFee|economyFee|minimumFee or a number (sat/vB)
    "btc_include_unconfirmed": False,
    "xrp_account_delete": False,    # after sweeping, delete XRP accounts to recover the base reserve
    "test_amounts": {"evm": "0.0002", "sol": "0.001", "xrp": "1.2", "btc_sats": 5000},
}

CONFIG_TEMPLATE = """\
# wallet-consolidator config. Only the destination addresses are required.
# Everything else has working defaults; uncomment to override.
network: mainnet            # mainnet | testnet

destinations:               # ONE wallet per chain where everything ends up
  bsc: ""                   # 0x... (BNB Chain)
  eth: ""                   # 0x... (Ethereum)  - same 0x address works on all EVM chains
  base: ""
  arbitrum: ""
  polygon: ""
  optimism: ""
  sol: ""                   # Solana address
  xrp: ""                   # r... address   (exchange deposit? also set xrp_destination_tag)
  btc: ""                   # bc1... recommended
# xrp_destination_tag: 12345

# Gas funder: wallet that pays gas for token-only wallets.
#   auto        = the wallet with the most native coin (by USD) on that chain (default)
#   line:N      = the key on line N of your secrets file
#   file:/path  = a separate file holding one private key
gas_funder:
  default: auto
  # bsc: line:12

# min_usd: 1.0
# include_unpriced: false
# gap_limit: 5
# max_index: 50
# btc_fee: halfHourFee
# xrp_account_delete: false
# evm_etherscan_api_key: ""

# chains:
#   bsc:
#     enabled: true
#     rpc: ["https://bsc-rpc.publicnode.com"]
#     tokens: {MYTOKEN: "0x..."}
#   eth: {enabled: false}
"""


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | None, network: str | None = None, overrides: dict | None = None) -> dict:
    user = {}
    if path:
        p = Path(path).expanduser()
        if p.exists():
            user = yaml.safe_load(p.read_text()) or {}
    net = network or user.get("network") or "mainnet"
    if net not in NETWORKS:
        raise SystemExit(f"unknown network {net!r}")
    cfg = copy.deepcopy(GENERAL_DEFAULTS)
    cfg["network"] = net
    chains = copy.deepcopy(NETWORKS[net])
    for c in EVM_CHAINS:
        chains[c].setdefault("tokens", dict(MAINNET_TOKENS.get(c, {})) if net == "mainnet" else {})
        chains[c].setdefault("op_stack", False)
        chains[c]["evm"] = True
    cfg["chains"] = chains
    cfg["destinations"] = {}
    cfg["gas_funder"] = {"default": "auto"}
    cfg = _merge(cfg, {k: v for k, v in user.items() if k != "network"})
    for k, v in (overrides or {}).items():
        if v is not None:
            cfg[k] = v
    if os.environ.get("WC_BIP39_PASSPHRASE"):
        cfg["bip39_passphrase"] = os.environ["WC_BIP39_PASSPHRASE"]
    if os.environ.get("ETHERSCAN_API_KEY") and not cfg.get("evm_etherscan_api_key"):
        cfg["evm_etherscan_api_key"] = os.environ["ETHERSCAN_API_KEY"]
    return cfg


def enabled_chains(cfg: dict, only: list[str] | None = None) -> list[str]:
    res = []
    for c in ALL_CHAINS:
        if only and c not in only:
            continue
        if cfg["chains"].get(c, {}).get("enabled", False) or (only and c in only):
            res.append(c)
    return res
