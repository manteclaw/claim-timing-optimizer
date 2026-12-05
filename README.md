# claim-timing-optimizer

Decide **when** to claim on-chain rewards instead of claiming on a fixed schedule — so a claim's gas never eats the reward, and a deadline is never missed.

For every claim in a config-driven registry the tool weighs:

- **Value** — the claimable amount (× token price) against a minimum-worth-it threshold. Dust waits.
- **Gas** — the current gas price against the recent gas-history average (claim when gas is at/below a configurable fraction of the average), plus an absolute gwei ceiling.
- **Gas-cost fraction** — the estimated transaction cost as a share of the claim's value; above the limit (default 5%), wait.
- **Deadline** — a claim/staking deadline inside the urgent window (default 48h) overrides the gas logic entirely. A passed deadline is an immediate CLAIM NOW.

…and emits a `CLAIM NOW` / `WAIT` verdict with the reasoning, appended to a JSONL decision log.

## What it is not

This tool **only decides and logs**. It never signs anything, never sends a transaction, and never holds a key — there is no executor. Executing a claim stays a separate, explicit step you take yourself. The claim registry describes claims (name, claimable amount, deadline); keeping the `claimable` figures fresh is your job or your own tooling's.

## Quick start

```bash
cp config.example.json config.json   # edit: your claims, thresholds, gas-log path
python3 claim-timing-optimizer.py --config config.json
python3 claim-timing-optimizer.py --config config.json --json   # machine-readable
```

No dependencies beyond the Python 3 standard library.

## Gas data

- **History**: a JSONL log with one object per line, at least `{"timestamp": <unix seconds>, "gas_gwei": <number>}` (a `price` key is also accepted). This is the format written by [wallet-gas-monitor](https://github.com/manteclaw/wallet-gas-monitor)-style gas logs; any logger that appends those two fields works.
- **Current price**: fetched with `eth_gasPrice` from `rpc_url` in the config (or the `CLAIM_RPC_URL` env var) — use any keyless public RPC. If no RPC is configured or it fails, the newest entry in the gas log is used.

## Config reference

Top level:

| key | meaning |
|---|---|
| `claims` | list of claim entries (below) |
| `gas_log` | path to the gas-history JSONL |
| `rpc_url` | JSON-RPC endpoint for `eth_gasPrice` (optional) |
| `decision_log` | path for the appended JSONL verdict log |
| `settings` | global defaults (below) |

Each claim:

| key | meaning |
|---|---|
| `name` | label used in verdicts and the log |
| `claimable` | amount currently claimable, in token units |
| `token_price_usd` | token price used to value the claim (optional; without it the value checks are skipped) |
| `min_worth_usd` | per-claim minimum-worth-it threshold (overrides the global) |
| `gas_limit` | estimated gas units for the claim transaction (enables the gas-cost-fraction guard) |
| `deadline` | ISO-8601 timestamp or unix seconds; `null` for none |
| `max_gas_gwei` | per-claim gas ceiling (overrides the global) |

Settings: `cheap_factor` (0.8), `history_hours` (24), `max_gas_fraction` (0.05), `urgent_window_hours` (48), `eth_price_usd` (needed for USD gas-cost math), `min_worth_usd`, `max_gas_gwei`.

## Tests

```bash
python3 -m unittest test_claim_timing_optimizer -v
```

The decision function is pure (clock, gas and history are inputs), so the whole verdict contract — threshold, deadline override, cheap-gas, ceiling and gas-fraction paths — is covered without any network access.

## Honest limits

- The verdict is only as good as the `claimable` figures and the gas log you feed it; it does not read claimable balances from contracts (every protocol exposes those differently).
- Gas history needs a few entries before the "cheap vs average" logic means anything; until then the absolute ceiling is the fallback.
- Prices are point-in-time inputs, not oracles.

## License

MIT — see LICENSE.
