# wallet-consolidator + megGO dashboard

## Easiest way: the megGO dashboard

```bash
./install.sh          # one time
meggo                 # starts the dashboard and opens your browser
```

(If `meggo` isn't found, run `export PATH="$HOME/.local/bin:$PATH"` or use `.venv/bin/meggo`.)
Keep the terminal open while you use it; press Ctrl+C there to stop.

1. Type the path to your secrets file (it's read on your computer; the page never sees its contents).
2. Enter one destination address per chain (BNB/EVM, Solana, XRP with an optional tag, Bitcoin). They're saved for next time.
3. Press **Scan my wallets**. You get totals per chain, a table of funded wallets, and how many empty or tiny items were skipped.
4. Press **Sweep everything**, check the confirmation (total and destination per chain), and confirm.
   It sends a small test first on each chain, then the full sweep, with live progress and explorer links.
5. At the end you get a summary with explorer links and a **Download report** button.

There are no settings. The dashboard always uses: richest wallet pays gas, skip empty wallets and anything under $1,
a test send first, automatic retries, no XRP account deletion, no unpriced tokens.
(Want different behaviour? Use the command line below.)

How it's locked down: it listens on `127.0.0.1` only, the URL contains a random one-time token, and requests with a
wrong Host/Origin or token are rejected. Nothing leaves your computer except normal blockchain/price lookups and signed transactions.
The dashboard skips the slow contract "trace" step; run `consolidate trace -s FILE` if you want that list.
Reports go to `reports/`, and the no-double-send journal and saved addresses to `state/` (both inside the project folder).

---

# Command line: wallet-consolidator

Finds every wallet that your secrets file controls and moves the funds into **one wallet per chain**.

Chains covered: **BNB Chain, XRP Ledger, Solana, Bitcoin**, plus Ethereum, Base, Arbitrum, Polygon and Optimism.
You can add more EVM chains in `config.yaml`.

Your keys never leave your machine. They are only used to sign transactions locally. They are never printed,
never logged, and never written into the reports. Unreadable lines are reported by **line number only**.

---

## 1. Install (Debian 12/13, e.g. on megalodon)

```bash
cd ~/wallet-consolidator            # wherever you copied this folder
./install.sh                        # makes .venv, installs deps, runs the offline self-test
nano config.yaml                    # put in your destination address for each chain
```

`install.sh` asks for sudo only if `python3-venv` is missing. It links the `consolidate` command into `~/.local/bin`.
Optional: `sudo apt install gnupg age` if your secrets file is encrypted (`.gpg` / `.age`).

Lock down the secrets file: `chmod 600 ~/secrets.txt`

## 2. Use it

Run every command **from the project folder**. Reports go to `./reports/` and the send journal goes to `./state/`.

| Step | Command | Sends money? |
|---|---|---|
| See what you have | `consolidate scan -s ~/secrets.txt` | no |
| Also map transfers between your wallets and the contracts they used | `consolidate trace -s ~/secrets.txt` | no |
| Full plan (dry run) | `consolidate plan -s ~/secrets.txt` | no |
| **Everything, one command** | `consolidate run -s ~/secrets.txt` | yes, after you type `SEND` |
| Fully unattended | `consolidate run -s ~/secrets.txt --yes` | yes, no prompt |

`consolidate run` does all of this in order: scan → trace → plan → **one confirmation** → one small test send
per chain → gas funding → full sweep on all chains in parallel → re-scan and retry (up to 3 rounds) →
summary report (`reports/<time>-run/summary.md`).

Useful flags:
- `--chains bsc,sol,xrp,btc` limits the run to those chains
- `--min-usd 1` is the default: anything worth under $1, and every empty wallet, is skipped and listed in the summary
- `--include-unpriced` also sweeps tokens with no known USD price (these are often scam airdrops, so it's off by default)
- `--no-test` skips the test sends, `--no-trace` skips history lookups (faster), `--dry-run` stops after the plan
- `--xrp-delete` deletes emptied XRP accounts to recover the ~1 XRP base reserve each (costs 0.2 XRP each)
- `--gap-limit 5 --max-index 50` set how far each seed phrase is scanned
- `consolidate addresses -s FILE` lists the public addresses that were derived (offline)
- `consolidate journal` shows every transaction it has sent

The older step-by-step commands still work: `consolidate sweep -s FILE` is a dry run,
`--execute` sends (you type `SEND`), `--test` adds the test sends, and `--yes` skips the prompt.

## 3. What it understands in the secrets file

It checks the file line by line. Labels like `wallet 3: <key>` are fine, and so are comments that start with `#`.

- EVM private keys (64 hex, with or without `0x`). By default these are also tried as BTC, XRP and SOL keys.
- Solana secret keys (base58, or a `[12,34,...]` byte array like `id.json`, even across several lines)
- XRP family seeds (`s...`, both secp256k1 and ed25519)
- Bitcoin WIF keys (compressed keys are checked as legacy, nested-segwit, segwit and taproot addresses), plus xprv/yprv/zprv/tprv
- BIP39 seed phrases (12–24 words), derived on these paths:
  - EVM `m/44'/60'/0'/0/i` (MetaMask/Trust) and `m/44'/60'/i'/0/0` (Ledger Live)
  - SOL `m/44'/501'/i'/0'` (Phantom/Solflare), `m/44'/501'/i'` (Ledger), `m/44'/501'`, and solana-keygen with no path
  - XRP `m/44'/144'/0'/0/i`
  - BTC BIP44/49/84/86, both receive and change chains
  - Scanning uses a gap limit. A BIP39 passphrase can be set with `WC_BIP39_PASSPHRASE` or in the config.

## 4. How each chain is swept

- **EVM:** tokens are sent first, then the native coin minus gas, so the balance ends at exactly 0. If a wallet holds
  tokens but has no gas, the **gas funder** sends it just enough, but only when the tokens are worth more than the cost.
  The default funder is the wallet with the most native coin (by USD) on that chain, and it is swept last.
  You can pick a specific one with `gas_funder: {bsc: "line:12"}` or `"file:/path/key.txt"`. A funder loaded from a
  separate file is never swept. On OP-stack chains (Base, Optimism) the L1 data fee is accounted for.
- **Solana:** each SPL token goes to the destination (its token account is created if needed) and the emptied
  account is closed to get the rent back. Empty token accounts are closed too. SOL is sent last, down to 0.
  Wallets with no SOL get their fees paid by the richest wallet. Stake accounts: inactive ones are withdrawn
  straight to the destination. Active ones are deactivated first, and the wallet keeps 0.001 SOL so a rerun after
  the next epoch (~2 days) can withdraw them.
- **XRP:** sends everything above the reserve. Trust-line tokens are sent with partial-payment, which handles
  issuer transfer fees, and the empty trust lines are then removed to free 0.2 XRP of reserve each.
  The destination must already have a trust line for each token; if it doesn't, the plan tells you which ones to add.
  AccountDelete is opt-in: the account must be at least 256 ledgers old and own no objects, and it costs 0.2 XRP.
  Set `xrp_destination_tag` if the destination is an exchange.
- **Bitcoin:** sweeps all UTXOs from all address types in one transaction (split every 400 inputs).
  The fee rate comes from mempool.space (`btc_fee: halfHourFee`, or a fixed sat/vB number).
  It skips any UTXO that would cost more in fees than it holds.

**Smart contracts:** `trace` lists every contract or program your wallets called, so you can check by hand
whether funds are stuck inside one. The tool never withdraws from arbitrary contracts automatically.

## 5. Safety model

- `scan`, `trace` and `plan` are read-only. `run` and `sweep --execute` show the destinations and require you to type `SEND`.
- Before signing anything, it re-reads the live balance. It also checks the local journal (`state/journal-*.sqlite`):
  an earlier transaction from the same wallet that is still pending gets confirmed or rebroadcast before anything new
  is sent. This means reruns never double-send, and failed sends are rebuilt safely with a fresh nonce, blockhash or sequence.
- Reports (`reports/…`) contain addresses and amounts, but no keys. Still keep them private, because they link your wallets together.
- After you consolidate, move the funds to a **fresh** wallet whose key was never stored in plain text.

## 6. Files

`reports/<time>-<cmd>/` contains `holdings.csv`, `scan.json`, `empty_addresses.csv`, `trace.json`, `own_transfers.csv/.dot`,
`contracts_to_review.csv`, `plan.json/csv`, `skipped.csv`, `results.csv`, `summary.md/json`, and `run.log`.

Self-test (offline, no keys needed): `consolidate selftest`
