"""Tests for rule X (R + IV) in the V7 scanner.

Self-contained: needs only stock_s3_bot.py. The fixtures are the real
metrics recorded for the four MAIN alerts of 30 Nov 2026.
"""

import math
import unittest
from unittest.mock import patch

import stock_s3_bot as b

# symbol -> recorded metrics and whether the model target was reached
REAL_30_NOV = {
    "ADANIGREEN": {
        "hit": False,
        "metrics": {
            "ask_lots": 1.0,
            "ask_upside_pct": 8.011584320487817,
            "bid_lots": 1.0,
            "delta": 0.5063,
            "depth_lots": 1.0,
            "gamma": 0.0029,
            "gap_pct": 7.855702906640176,
            "iv": 36.68,
            "minute": 783,
            "oi_lots": 492.0,
            "spread_pct": 0.760456273764256,
            "theta": -0.9477,
            "trade_age_s": 7.252,
            "vega": 1.5037,
            "vol_oi": 3.111788617886179,
            "volume_lots": 1531.0
        }
    },
    "BAJAJ-AUTO": {
        "hit": True,
        "metrics": {
            "ask_lots": 1.0,
            "ask_upside_pct": 6.589163544406781,
            "bid_lots": 1.0,
            "delta": 0.5231,
            "depth_lots": 1.0,
            "gamma": 0.0005,
            "gap_pct": 6.751517752817718,
            "iv": 26.18,
            "minute": 883,
            "oi_lots": 746.0,
            "spread_pct": 0.512656199935907,
            "theta": -5.2253,
            "trade_age_s": 22.544,
            "vega": 11.5874,
            "vol_oi": 3.189008042895442,
            "volume_lots": 2379.0
        }
    },
    "COFORGE": {
        "hit": True,
        "metrics": {
            "ask_lots": 2.0,
            "ask_upside_pct": 11.736975995487985,
            "bid_lots": 2.0,
            "delta": 0.5077,
            "depth_lots": 2.0,
            "gamma": 0.0019,
            "gap_pct": 11.635606293215751,
            "iv": 37.69,
            "minute": 740,
            "oi_lots": 503.0,
            "spread_pct": 0.8464328899637278,
            "theta": -1.4671,
            "trade_age_s": 60.666,
            "vega": 2.268,
            "vol_oi": 3.069582504970179,
            "volume_lots": 1544.0
        }
    },
    "LODHA": {
        "hit": False,
        "metrics": {
            "ask_lots": 1.0,
            "ask_upside_pct": 13.003613217014143,
            "bid_lots": 1.0,
            "delta": 0.501,
            "depth_lots": 1.0,
            "gamma": 0.0029,
            "gap_pct": 11.33756549734331,
            "iv": 38.15,
            "minute": 669,
            "oi_lots": 1012.0,
            "spread_pct": 0.6734006734006762,
            "theta": -0.9532,
            "trade_age_s": 26.378,
            "vega": 1.4583,
            "vol_oi": 3.052371541501976,
            "volume_lots": 3089.0
        }
    }
}


class RuleXTests(unittest.TestCase):
    def good(self):
        return {"vol_oi": 3.2, "minute": 11 * 60, "iv": 26.0}

    def test_rule_x_is_listed_last_and_r_is_kept(self):
        self.assertIn("R", b.RULE_ORDER)
        self.assertTrue(b.RULE_ORDER.endswith("XYZ"))
        self.assertEqual(len(set(b.RULE_ORDER)), len(b.RULE_ORDER))
        self.assertIn("X", b.RULE_TEXT)
        self.assertIn("IV", b.RULE_TEXT["X"])

    def test_r_is_unchanged_and_ignores_iv(self):
        self.assertEqual(b.research_failures(self.good()), [])
        high_iv = {**self.good(), "iv": 45.0}
        self.assertEqual(b.research_failures(high_iv), [])
        self.assertEqual(
            b.research_failures({**self.good(), "vol_oi": 2.99}),
            ["volume_oi_at_least_3"],
        )
        self.assertEqual(
            b.research_failures({**self.good(), "minute": 900}),
            ["entry_before_15_00_ist"],
        )

    def test_x_boundaries(self):
        good = self.good()
        self.assertEqual(b.research_iv_failures(good), [])

        for value in (0.01, 25.0, 30.0):
            with self.subTest(iv=value):
                self.assertEqual(
                    b.research_iv_failures({**good, "iv": value}), []
                )

        for value in (30.01, 36.7, 38.1, 0, -1, None, math.nan, math.inf):
            with self.subTest(iv=value):
                self.assertEqual(
                    b.research_iv_failures({**good, "iv": value}),
                    ["option_iv_up_to_30"],
                )

        missing = dict(good)
        missing.pop("iv")
        self.assertEqual(
            b.research_iv_failures(missing), ["option_iv_up_to_30"]
        )

    def test_x_keeps_the_r_conditions(self):
        good = self.good()
        self.assertEqual(
            b.research_iv_failures({**good, "vol_oi": 2.9}),
            ["volume_oi_at_least_3"],
        )
        self.assertEqual(
            b.research_iv_failures({**good, "minute": 900}),
            ["entry_before_15_00_ist"],
        )
        self.assertEqual(
            b.research_iv_failures({**good, "vol_oi": 2.9, "iv": 40}),
            ["volume_oi_at_least_3", "option_iv_up_to_30"],
        )

    def test_real_30_nov_alerts(self):
        # R accepted all four; X accepts only BAJAJ-AUTO (the hit).
        for symbol, item in REAL_30_NOV.items():
            with self.subTest(symbol=symbol):
                flags = b.evaluate_rules(item["metrics"])
                self.assertTrue(flags["R"])
                self.assertEqual(flags["X"], symbol == "BAJAJ-AUTO")
                self.assertEqual(
                    flags["X"],
                    not b.research_iv_failures(item["metrics"]),
                )

        accepted = [
            s for s, i in REAL_30_NOV.items()
            if not b.research_iv_failures(i["metrics"])
        ]
        self.assertEqual(accepted, ["BAJAJ-AUTO"])
        self.assertTrue(REAL_30_NOV["BAJAJ-AUTO"]["hit"])

    def test_header_and_channel_follow_x_when_x_is_main(self):
        flags = {key: True for key in b.RULE_ORDER}

        with patch.object(b, "MAIN_RULES", "X"):
            channel, header = b.rule_header(flags)
            self.assertEqual(channel, "MAIN")
            self.assertTrue(header.startswith("MAIN | "))
            self.assertTrue(
                header.endswith(f"{len(b.RULE_ORDER)}/{len(b.RULE_ORDER)} rules passed")
            )

            # R passing is not enough when X fails.
            flags["X"] = False
            channel, header = b.rule_header(flags)
            self.assertEqual(channel, "SILENT")

            # X passing is enough even if the comparison rules fail.
            flags = {key: False for key in b.RULE_ORDER}
            flags["X"] = True
            channel, _ = b.rule_header(flags)
            self.assertEqual(channel, "MAIN")

    def test_active_settings_describe_x(self):
        with patch.object(b, "MAIN_RULES", "X"):
            settings = b.active_filter_settings()

        self.assertEqual(settings["rule"], "R+IV")
        self.assertEqual(settings["max_option_iv_pct"], 30.0)
        self.assertEqual(settings["min_volume_oi_ratio"], 3.0)
        self.assertEqual(settings["entry_before_ist"], "15:00")

    def test_main_rules_can_still_be_switched_back_to_r(self):
        flags = {key: False for key in b.RULE_ORDER}
        flags["R"] = True

        with patch.object(b, "MAIN_RULES", "R"):
            channel, _ = b.rule_header(flags)
            self.assertEqual(channel, "MAIN")
            self.assertEqual(
                b.active_filter_settings(), dict(b.RESEARCH_SETTINGS)
            )


if __name__ == "__main__":
    unittest.main()
