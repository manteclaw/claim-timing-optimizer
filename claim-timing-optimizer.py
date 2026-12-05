#!/usr/bin/env python3
"""
Claim Timing Optimizer

Decide *when* to claim on-chain rewards instead of claiming on a fixed
schedule. For each claim in a config-driven registry it weighs:

  * the claimable amount against a minimum-worth-it threshold,
  * the current gas price against the recent gas-price history,
  * the estimated gas cost as a fraction of the claim's value, and
  * any claim/staking deadline (a near deadline overrides cheap-gas logic),

and emits a CLAIM NOW / WAIT verdict with the reasoning.

This tool only *decides and logs*. It never signs, never sends a
transaction, and never holds a key. Executing a claim stays a separate,
explicit step you take yourself.

Gas history is read from a JSONL log in the wallet-gas-monitor format
(one JSON object per line with at least {"timestamp": <unix>, "gas_gwei":
<number>}). The current gas price can come from the same log's newest
entry or from any keyless JSON-RPC endpoint via eth_gasPrice.

Usage:
    python3 claim-timing-optimizer.py --config config.json
    python3 claim-timing-optimizer.py --config config.json --json

Config: see config.example.json. Paths and the RPC URL may also be set
with CLAIM_OPTIMIZER_CONFIG / CLAIM_RPC_URL environment variables.
"""

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

DEFAULTS = {
    "cheap_factor": 0.8,        # gas at/below this fraction of the window average counts as cheap
    "history_hours": 24,        # gas-history window for the average
    "max_gas_fraction": 0.05,   # never claim when gas would eat more than this share of the value
    "urgent_window_hours": 48,  # a deadline inside this window overrides the gas logic
    "eth_price_usd": None,      # required to value gas in USD; set per config
}


# ---------------------------------------------------------------- gas data

def load_gas_history(path, hours, now_ts):
    """Return the gas prices (gwei) recorded in the last `hours` hours.

    Tolerates malformed lines and both `gas_gwei` and `price` keys.
    Returns [] when the file is missing or has no usable entries.
    """
    if not path or not os.path.exists(path):
        return []
    cutoff = now_ts - hours * 3600
    prices = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            ts = entry.get("timestamp", 0)
            if not isinstance(ts, (int, float)) or ts <= cutoff:
                continue
            price = entry.get("gas_gwei", entry.get("price"))
            if isinstance(price, (int, float)):
                prices.append(float(price))
    return prices


def latest_logged_gas(path):
    """Return the newest gas price in the log, or None."""
    if not path or not os.path.exists(path):
        return None
    newest_ts, newest_price = None, None
    with open(path) as f:
        for line in f:
            try:
                entry = json.loads(line.strip())
            except ValueError:
                continue
            ts = entry.get("timestamp", 0)
            price = entry.get("gas_gwei", entry.get("price"))
            if isinstance(ts, (int, float)) and isinstance(price, (int, float)):
                if newest_ts is None or ts > newest_ts:
                    newest_ts, newest_price = ts, float(price)
    return newest_price


def fetch_current_gas(rpc_url, timeout=10):
    """Fetch the current gas price (gwei) via eth_gasPrice. None on failure."""
    if not rpc_url:
        return None
    payload = json.dumps({
        "jsonrpc": "2.0", "method": "eth_gasPrice", "params": [], "id": 1,
    }).encode()
    req = urllib.request.Request(
        rpc_url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read())
        return int(result["result"], 16) / 1e9
    except Exception:
        return None


# ---------------------------------------------------------------- decision

def parse_deadline(value):
    """Parse an ISO-8601 deadline to a unix timestamp, or None."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def decide_claim(claim, current_gas, history, now_ts, settings):
    """Return (verdict, reasons) for one claim.

    verdict is "CLAIM NOW" or "WAIT". Pure function: all inputs explicit,
    so the logic is fully testable without network or clock access.
    """
    reasons = []
    name = claim.get("name", "<unnamed>")

    claimable = float(claim.get("claimable", 0))
    token_price = claim.get("token_price_usd")
    value_usd = None
    if token_price is not None:
        value_usd = claimable * float(token_price)

    if claimable <= 0:
        return "WAIT", [f"{name}: nothing claimable yet"]

    min_worth = claim.get("min_worth_usd", settings.get("min_worth_usd", 0))
    if value_usd is not None and value_usd < float(min_worth):
        return "WAIT", [
            f"{name}: claimable value ${value_usd:.2f} is below the "
            f"${float(min_worth):.2f} minimum-worth-it threshold"
        ]

    # Deadline override: never let cheap-gas logic miss a deadline.
    deadline_ts = parse_deadline(claim.get("deadline"))
    if deadline_ts is not None:
        hours_left = (deadline_ts - now_ts) / 3600
        if hours_left <= 0:
            return "CLAIM NOW", [
                f"{name}: deadline has passed — claim immediately or lose it"
            ]
        if hours_left <= float(settings["urgent_window_hours"]):
            return "CLAIM NOW", [
                f"{name}: deadline in {hours_left:.1f}h is inside the "
                f"{settings['urgent_window_hours']}h urgent window — gas logic overridden"
            ]
        reasons.append(f"deadline in {hours_left:.1f}h (outside urgent window)")

    if current_gas is None:
        return "WAIT", reasons + [f"{name}: current gas price unavailable"]

    # Gas-cost fraction guard: gas must not eat the reward.
    gas_limit = claim.get("gas_limit")
    eth_price = settings.get("eth_price_usd")
    if gas_limit and eth_price and value_usd:
        gas_cost_usd = float(gas_limit) * current_gas * 1e-9 * float(eth_price)
        fraction = gas_cost_usd / value_usd
        if fraction > float(settings["max_gas_fraction"]):
            return "WAIT", reasons + [
                f"{name}: estimated gas ${gas_cost_usd:.2f} is "
                f"{fraction:.1%} of the ${value_usd:.2f} claim "
                f"(limit {float(settings['max_gas_fraction']):.0%})"
            ]
        reasons.append(
            f"estimated gas ${gas_cost_usd:.2f} is {fraction:.1%} of claim value")

    max_gas = claim.get("max_gas_gwei", settings.get("max_gas_gwei"))
    if history:
        avg = sum(history) / len(history)
        cheap_line = avg * float(settings["cheap_factor"])
        if current_gas <= cheap_line:
            return "CLAIM NOW", reasons + [
                f"{name}: gas {current_gas:.4f} gwei is at/below "
                f"{settings['cheap_factor']:.0%} of the "
                f"{settings['history_hours']}h average ({avg:.4f} gwei)"
            ]
        if max_gas is not None and current_gas <= float(max_gas):
            return "CLAIM NOW", reasons + [
                f"{name}: gas {current_gas:.4f} gwei is above the cheap line "
                f"({cheap_line:.4f}) but within the {float(max_gas):.4f} gwei ceiling"
            ]
        return "WAIT", reasons + [
            f"{name}: gas {current_gas:.4f} gwei is above the cheap line "
            f"({cheap_line:.4f} gwei, {settings['history_hours']}h avg {avg:.4f})"
        ]

    if max_gas is not None:
        if current_gas <= float(max_gas):
            return "CLAIM NOW", reasons + [
                f"{name}: no gas history; gas {current_gas:.4f} gwei is within "
                f"the {float(max_gas):.4f} gwei ceiling"
            ]
        return "WAIT", reasons + [
            f"{name}: no gas history; gas {current_gas:.4f} gwei exceeds the "
            f"{float(max_gas):.4f} gwei ceiling"
        ]

    return "WAIT", reasons + [
        f"{name}: no gas history and no max_gas_gwei ceiling configured — "
        "not enough information to call it cheap"
    ]


# ------------------------------------------------------------------- main

def load_config(path):
    with open(path) as f:
        config = json.load(f)
    if not isinstance(config, dict):
        raise ValueError("config must be a JSON object")
    if not isinstance(config.get("claims", []), list):
        raise ValueError("config 'claims' must be a list")
    return config


def evaluate(config, now_ts=None, rpc_fetcher=fetch_current_gas):
    """Evaluate every claim in the config. Returns a list of result dicts."""
    now_ts = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    settings = dict(DEFAULTS)
    settings.update(config.get("settings", {}))

    gas_log = config.get("gas_log")
    history = load_gas_history(gas_log, float(settings["history_hours"]), now_ts)

    rpc_url = os.environ.get("CLAIM_RPC_URL") or config.get("rpc_url")
    current_gas = rpc_fetcher(rpc_url) if rpc_url else None
    if current_gas is None:
        current_gas = latest_logged_gas(gas_log)

    results = []
    for claim in config.get("claims", []):
        verdict, reasons = decide_claim(claim, current_gas, history, now_ts, settings)
        results.append({
            "name": claim.get("name", "<unnamed>"),
            "verdict": verdict,
            "reasons": reasons,
            "gas_gwei": current_gas,
            "history_avg_gwei": (sum(history) / len(history)) if history else None,
            "timestamp": datetime.fromtimestamp(now_ts, timezone.utc).isoformat(),
        })
    return results


def append_decision_log(path, results):
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "a") as f:
        for result in results:
            f.write(json.dumps(result) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Decide when to claim on-chain rewards (decision only — never executes).")
    parser.add_argument("--config",
                        default=os.environ.get("CLAIM_OPTIMIZER_CONFIG", "config.json"),
                        help="path to the claim registry config JSON")
    parser.add_argument("--json", action="store_true", help="print results as JSON")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except (OSError, ValueError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    results = evaluate(config)
    append_decision_log(config.get("decision_log", "claim-decisions.jsonl"), results)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for result in results:
            print(f"{result['name']}: {result['verdict']}")
            for reason in result["reasons"]:
                print(f"  - {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
