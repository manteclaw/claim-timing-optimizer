#!/usr/bin/env python3
"""Tests for claim-timing-optimizer. Run: python3 -m pytest test_claim_timing_optimizer.py
(or plain unittest: python3 -m unittest test_claim_timing_optimizer)"""

import importlib.util
import json
import os
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "claim_timing_optimizer",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "claim-timing-optimizer.py"),
)
cto = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cto)

NOW = 1_800_000_000.0  # fixed "now" for deterministic tests

SETTINGS = dict(cto.DEFAULTS, eth_price_usd=3000.0, min_worth_usd=5.0, max_gas_gwei=0.5)


def claim(**overrides):
    base = {"name": "test-claim", "claimable": 100.0, "token_price_usd": 1.0}
    base.update(overrides)
    return base


class TestDecideClaim(unittest.TestCase):
    def test_nothing_claimable_waits(self):
        verdict, reasons = cto.decide_claim(claim(claimable=0), 0.01, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "WAIT")
        self.assertIn("nothing claimable", reasons[0])

    def test_below_min_worth_waits(self):
        verdict, reasons = cto.decide_claim(
            claim(claimable=2.0), 0.01, [0.02], NOW, SETTINGS)  # $2 < $5 minimum
        self.assertEqual(verdict, "WAIT")
        self.assertIn("below", reasons[0])

    def test_deadline_passed_claims_now_even_with_expensive_gas(self):
        verdict, reasons = cto.decide_claim(
            claim(deadline=NOW - 3600), 9.9, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "CLAIM NOW")
        self.assertIn("deadline has passed", reasons[0])

    def test_deadline_inside_urgent_window_overrides_gas(self):
        verdict, _ = cto.decide_claim(
            claim(deadline=NOW + 10 * 3600), 9.9, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "CLAIM NOW")

    def test_deadline_outside_urgent_window_falls_through_to_gas_logic(self):
        verdict, reasons = cto.decide_claim(
            claim(deadline=NOW + 30 * 24 * 3600), 9.9, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "WAIT")
        self.assertTrue(any("outside urgent window" in r for r in reasons))

    def test_cheap_gas_claims_now(self):
        # current 0.01 <= 80% of 0.02 average
        verdict, reasons = cto.decide_claim(claim(), 0.01, [0.02, 0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "CLAIM NOW")
        self.assertTrue(any("average" in r for r in reasons))

    def test_expensive_gas_waits(self):
        verdict, _ = cto.decide_claim(claim(), 0.9, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "WAIT")

    def test_gas_within_ceiling_claims_despite_not_cheap(self):
        # 0.4 gwei: above the cheap line (0.016) but under the 0.5 ceiling
        verdict, reasons = cto.decide_claim(claim(), 0.4, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "CLAIM NOW")
        self.assertTrue(any("ceiling" in r for r in reasons))

    def test_gas_cost_fraction_guard(self):
        # 1,000,000 gas at 10 gwei and $3000 ETH = $30 gas on a $10 claim
        verdict, reasons = cto.decide_claim(
            claim(claimable=10.0, gas_limit=1_000_000), 10.0, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "WAIT")
        self.assertTrue(any("of the" in r and "claim" in r for r in reasons))

    def test_no_gas_available_waits(self):
        verdict, reasons = cto.decide_claim(claim(), None, [0.02], NOW, SETTINGS)
        self.assertEqual(verdict, "WAIT")
        self.assertTrue(any("unavailable" in r for r in reasons))

    def test_no_history_no_ceiling_waits(self):
        settings = dict(SETTINGS)
        settings.pop("max_gas_gwei", None)
        verdict, _ = cto.decide_claim(claim(), 0.01, [], NOW, settings)
        self.assertEqual(verdict, "WAIT")

    def test_no_history_with_ceiling(self):
        verdict, _ = cto.decide_claim(claim(), 0.4, [], NOW, SETTINGS)
        self.assertEqual(verdict, "CLAIM NOW")
        verdict, _ = cto.decide_claim(claim(), 0.6, [], NOW, SETTINGS)
        self.assertEqual(verdict, "WAIT")


class TestGasHistory(unittest.TestCase):
    def _write_log(self, entries):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            for entry in entries:
                f.write(entry + "\n" if isinstance(entry, str) else json.dumps(entry) + "\n")
        self.addCleanup(os.unlink, path)
        return path

    def test_window_filter_and_malformed_lines(self):
        path = self._write_log([
            {"timestamp": NOW - 3600, "gas_gwei": 0.02},
            {"timestamp": NOW - 90000, "gas_gwei": 9.9},   # outside 24h window
            "not json at all",
            {"timestamp": NOW - 60, "price": 0.03},          # alternate key
            {"timestamp": "soon", "gas_gwei": 5.0},          # bad timestamp
        ])
        prices = cto.load_gas_history(path, 24, NOW)
        self.assertEqual(sorted(prices), [0.02, 0.03])

    def test_missing_file_returns_empty(self):
        self.assertEqual(cto.load_gas_history("/nonexistent/gas.jsonl", 24, NOW), [])

    def test_latest_logged_gas_picks_newest(self):
        path = self._write_log([
            {"timestamp": NOW - 100, "gas_gwei": 0.05},
            {"timestamp": NOW - 10, "gas_gwei": 0.01},
            {"timestamp": NOW - 500, "gas_gwei": 0.09},
        ])
        self.assertEqual(cto.latest_logged_gas(path), 0.01)


class TestEvaluate(unittest.TestCase):
    def test_evaluate_uses_log_when_no_rpc(self):
        with tempfile.TemporaryDirectory() as tmp:
            gas_log = os.path.join(tmp, "gas.jsonl")
            with open(gas_log, "w") as f:
                f.write(json.dumps({"timestamp": NOW - 60, "gas_gwei": 0.01}) + "\n")
                f.write(json.dumps({"timestamp": NOW - 120, "gas_gwei": 0.02}) + "\n")
            config = {
                "gas_log": gas_log,
                "settings": {"eth_price_usd": 3000.0, "min_worth_usd": 5.0},
                "claims": [{"name": "c1", "claimable": 50.0, "token_price_usd": 1.0}],
            }
            results = cto.evaluate(config, now_ts=NOW, rpc_fetcher=lambda url: None)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["verdict"], "CLAIM NOW")  # 0.01 <= 80% of 0.015 avg
        self.assertAlmostEqual(results[0]["history_avg_gwei"], 0.015)

    def test_bad_config_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write('{"claims": {"not": "a list"}}')
            path = f.name
        self.addCleanup(os.unlink, path)
        with self.assertRaises(ValueError):
            cto.load_config(path)


if __name__ == "__main__":
    unittest.main()
