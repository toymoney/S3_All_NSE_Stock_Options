"""Rule D (letter Y) and the market-context recording."""

import gzip
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import stock_s3_bot as b

T = datetime(2026, 12, 4, 10, 0, 30, tzinfo=b.IST)


def good():
    return {
        "is_call": 1,
        "target_vs_entry_pct": 8.0,
        "spread_pct": 0.8,
        "otm_pct": 0.5,
    }


class RuleDTests(unittest.TestCase):
    def test_good_metrics_pass(self):
        self.assertEqual(b.rule_d_failures(good()), [])

    def test_boundaries(self):
        for key, value in {
            "target_vs_entry_pct": 7.39,
            "spread_pct": 0.978,
            "otm_pct": 0.424,
        }.items():
            with self.subTest(pass_at=key):
                self.assertEqual(
                    b.rule_d_failures({**good(), key: value}), []
                )

        for key, value, name in (
            ("target_vs_entry_pct", 7.389, "target_vs_entry_at_least_7_39_pct"),
            ("spread_pct", 0.979, "spread_up_to_0_978_pct"),
            ("otm_pct", 0.423, "call_otm_at_least_0_424_pct"),
            ("is_call", 0, "call_only"),
        ):
            with self.subTest(fail_at=key):
                self.assertEqual(
                    b.rule_d_failures({**good(), key: value}), [name]
                )

    def test_itm_call_and_missing_inputs_fail(self):
        # An in-the-money call has negative otm_pct and must fail.
        self.assertIn(
            "call_otm_at_least_0_424_pct",
            b.rule_d_failures({**good(), "otm_pct": -0.5}),
        )

        for key in good():
            for bad in (None, float("nan"), float("inf"), True):
                with self.subTest(key=key, bad=bad):
                    self.assertTrue(
                        b.rule_d_failures({**good(), key: bad})
                    )

            missing = good()
            del missing[key]
            self.assertTrue(b.rule_d_failures(missing))

    def test_replay_of_real_alerts_3_dec_2026(self):
        # (target vs entry %, spread %, call OTM % of spot)
        passes = [
            ("25 Nov DMART 3600", 7.839, 0.697, 0.685),
            ("26 Nov ADANIGREEN 1360", 8.110, 0.880, 0.540),
            ("27 Nov COFORGE 2060", 8.988, 0.745, 0.468),
            ("27 Nov DIXON 13000", 15.923, 0.391, 0.495),
            ("30 Nov ADANIGREEN 1340", 10.016, 0.501, 0.525),
            ("1 Dec COFORGE 2080", 7.829, 0.450, 0.459),
            ("2 Dec SIEMENS 3750", 7.441, 0.888, 0.428),
            ("3 Dec DMART 3550", 7.519, 0.801, 0.569),
        ]
        # Watches with a big gap and a tight spread that were ITM calls
        # (the recorded losers) must be rejected.
        fails = [
            ("27 Nov ADANIGREEN 1360 ITM", 10.006, 0.611, -0.519),
            ("2 Dec LODHA 1300 ITM", 10.970, 0.885, -0.467),
        ]

        for name, te, spr, otm in passes:
            with self.subTest(name):
                self.assertEqual(
                    b.rule_d_failures(
                        {"is_call": 1, "target_vs_entry_pct": te,
                         "spread_pct": spr, "otm_pct": otm}
                    ),
                    [],
                )

        for name, te, spr, otm in fails:
            with self.subTest(name):
                self.assertTrue(
                    b.rule_d_failures(
                        {"is_call": 1, "target_vs_entry_pct": te,
                         "spread_pct": spr, "otm_pct": otm}
                    )
                )

    def test_y_is_a_rule_letter_and_routes_as_main_via_y(self):
        self.assertIn("Y", b.RULE_ORDER)
        self.assertIn("Rule D", b.RULE_TEXT["Y"])

        flags = {k: False for k in b.RULE_ORDER}
        flags["Y"] = True

        with patch.object(b, "MAIN_RULES", "X"), patch.object(
            b, "MAIN_ALSO_IF", "Y"
        ):
            channel, header = b.rule_header(flags)
            self.assertEqual(channel, "MAIN")
            self.assertTrue(header.startswith("MAIN via Y | "))
            self.assertIn("settings", "settings")
            self.assertIn(
                "also_alert_rule_d", b.active_filter_settings()
            )

        with patch.object(b, "MAIN_RULES", "X"), patch.object(
            b, "MAIN_ALSO_IF", ""
        ):
            self.assertEqual(b.rule_header(flags)[0], "SILENT")
            self.assertNotIn(
                "also_alert_rule_d", b.active_filter_settings()
            )

    def test_gate_stays_five_percent_on_ask_when_only_y_is_also_route(self):
        c = contract(T)
        c["market"].update(ltp=94, ask_price=95, bid_price=94.5)

        for also in ("", "Y"):
            with patch.object(b, "MAIN_RULES", "X"), patch.object(
                b, "MAIN_ALSO_IF", also
            ), patch.object(b, "peer_iv", return_value=0.25), patch.object(
                b, "bs", return_value=100
            ):
                value, reason = b.candidate(c, [c], 100, T)

            with self.subTest(also=also):
                self.assertIsNone(reason)
                self.assertGreaterEqual(
                    value["metrics"]["ask_upside_pct"], 5.0
                )

    def test_candidate_records_rule_d_inputs(self):
        c = contract(T)
        c["strike"] = 101  # call 1% out of the money; spot is 100

        with patch.object(b, "peer_iv", return_value=0.25), patch.object(
            b, "bs", return_value=101.5
        ):
            value, reason = b.candidate(c, [c], 100, T)

        self.assertIsNone(reason)
        m = value["metrics"]
        self.assertEqual(m["is_call"], 1)
        self.assertAlmostEqual(m["otm_pct"], 1.0)
        self.assertAlmostEqual(
            m["target_vs_entry_pct"], (101.5 / 94 - 1) * 100
        )
        self.assertIn("rule_d_failures", value)
        self.assertEqual(
            value["rules"]["Y"], not value["rule_d_failures"]
        )

    def test_snapshot_row_records_rule_d_failures(self):
        c = contract(T)
        row = b.snapshot_row(c, [c], 100, T, "non_atm")
        self.assertIn("rule_d_failures", row)
        self.assertIn("otm_pct", row["metrics"])
        json.dumps(row, allow_nan=False)


def contract(t):
    return {
        "key": "FO|100CE", "symbol": "KOTAKBANK", "underlying": "EQ|1",
        "expiry": "2026-12-29", "strike": 100, "side": "CE", "lot": 100,
        "spot": 100,
        "market": {
            "ltp": 94, "bid_price": 94.5, "ask_price": 95,
            "oi": 20000, "volume": 60000, "bid_qty": 100, "ask_qty": 100,
        },
        "greeks": {"iv": 25, "delta": 0.5, "gamma": 0.001},
        "quote_time": t.isoformat(),
        "last_trade_time": str(int(t.timestamp() * 1000)),
    }


def index_quote(key, ltp, net):
    return {
        "instrument_token": key,
        "last_price": ltp,
        "net_change": net,
        "ohlc": {"open": ltp - 5, "high": ltp + 5, "low": ltp - 9, "close": ltp - net},
        "volume": 0,
        "timestamp": "2026-12-04T10:00:00+05:30",
    }


class FakeAPI:
    def __init__(self):
        self.quote_calls = 0
        self.candle_calls = []

    def quotes(self, keys):
        self.quote_calls += 1
        return {
            k: index_quote(k, 20000 + i, 40 + i) for i, k in enumerate(keys)
        }

    def candles(self, key, date):
        self.candle_calls.append((key, date))

        if key == "FAIL":
            raise b.APIError("boom")

        return [
            ["2026-12-04T09:15:00+05:30", 1, 2, 0.5, 1.5, 10, 0],
            ["2026-12-04T09:16:00+05:30", 1.5, 2, 1, 1.8, 12, 0],
        ]


class ContextRecordingTests(unittest.TestCase):
    def scanner(self, directory):
        scanner = b.Scanner(FakeAPI(), directory)
        scanner.index_map = {
            "Nifty 50": {"name": "Nifty 50", "key": "NSE_INDEX|Nifty 50"},
            "Nifty Bank": {"name": "Nifty Bank", "key": "NSE_INDEX|Nifty Bank"},
            "India VIX": {"name": "India VIX", "key": "NSE_INDEX|India VIX"},
        }
        day = {"date": "2026-12-04", "counts": {}}
        scanner.state["days"][day["date"]] = day
        return scanner, day

    def stock_quote(self, ltp, volume=1_000_000):
        return {
            "instrument_token": "EQ|1", "symbol": "KOTAKBANK",
            "last_price": ltp, "net_change": 3.0, "volume": volume,
            "average_price": ltp - 1, "total_buy_quantity": 5000,
            "total_sell_quantity": 4000,
            "ohlc": {"open": ltp - 4, "high": ltp + 2, "low": ltp - 6, "close": 1},
            "depth": {
                "buy": [{"quantity": 100, "price": ltp - 0.05}],
                "sell": [{"quantity": 150, "price": ltp + 0.05}],
            },
            "timestamp": "2026-12-04T10:00:00+05:30",
        }

    def read_events(self, directory, date="2026-12-04"):
        path = Path(directory) / "observations" / f"{date}.events.jsonl.gz"
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            return [json.loads(x) for x in stream if x.strip()]

    def test_index_poll_records_raw_quotes_once_a_minute(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)
            scanner.poll_market_context(day, T)
            scanner.poll_market_context(day, T)  # inside the 60 s window

            self.assertEqual(scanner.api.quote_calls, 1)
            events = [e for e in self.read_events(directory)
                      if e["type"] == "index_quotes"]
            self.assertEqual(len(events), 1)
            self.assertEqual(
                set(events[0]["quotes"]),
                {"NSE_INDEX|Nifty 50", "NSE_INDEX|Nifty Bank", "NSE_INDEX|India VIX"},
            )
            self.assertIn("Nifty 50", scanner.index_last)
            self.assertEqual(day["counts"]["context_polls"], 1)

    def test_poll_without_indices_does_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)
            scanner.index_map = {}
            scanner.poll_market_context(day, T)
            self.assertEqual(scanner.api.quote_calls, 0)

    def test_resolve_context_indices_uses_master_names(self):
        rows = [
            {"segment": "NSE_INDEX", "name": "Nifty 50",
             "trading_symbol": "NIFTY", "instrument_key": "NSE_INDEX|Nifty 50"},
            {"segment": "NSE_INDEX", "name": "NIFTY MIDCAP 100",
             "instrument_key": "NSE_INDEX|NIFTY MIDCAP 100"},
            {"segment": "NSE_EQ", "name": "X", "instrument_key": "NSE_EQ|X"},
        ]
        found = b.resolve_context_indices(rows)
        self.assertEqual(found["Nifty 50"]["key"], "NSE_INDEX|Nifty 50")
        self.assertEqual(
            found["NIFTY MIDCAP 100"]["key"], "NSE_INDEX|NIFTY MIDCAP 100"
        )
        self.assertNotIn("Nifty Bank", found)
        self.assertEqual(b.resolve_context_indices(None), {})

    def test_every_sector_index_name_is_in_the_polled_list(self):
        wanted = {n.lower() for n in b.CONTEXT_INDEX_NAMES}
        for symbol, index in b.SECTOR_OF.items():
            with self.subTest(symbol=symbol):
                self.assertIn(index.lower(), wanted)

    def test_context_for_has_stock_sector_index_relative_and_breadth(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)
            scanner.poll_market_context(day, T)

            for i in range(35):  # 35 other stocks for breadth
                q = self.stock_quote(100 + i)
                q["ohlc"]["open"] = 100 + i - (1 if i % 2 else -1)
                scanner.note_stock(f"S{i}", q, T)

            scanner.note_stock("KOTAKBANK", self.stock_quote(2000), T)
            ctx = scanner.context_for(contract(T), T)

        self.assertEqual(ctx["sector_index"], "Nifty Bank")
        self.assertEqual(ctx["stock"]["ltp"], 2000)
        self.assertEqual(ctx["stock"]["turnover_cr"], round(1_000_000 * 2000 / 1e7, 3))
        self.assertAlmostEqual(ctx["stock"]["vs_vwap_pct"], round((2000 / 1999 - 1) * 100, 4))
        self.assertEqual(ctx["stock"]["depth_buy_qty"], 100)
        self.assertEqual(ctx["stock"]["depth_sell_qty"], 150)
        self.assertEqual(ctx["stock"]["total_buy_qty"], 5000)
        self.assertIsNotNone(ctx["sector"]["chg_prev_pct"])
        self.assertIsNotNone(ctx["nifty50"]["chg_open_pct"])
        self.assertIsNotNone(ctx["banknifty"]["ltp"])
        self.assertIsNotNone(ctx["vix"]["ltp"])
        self.assertIsNotNone(ctx["relative"]["vs_sector_prev_pct"])
        self.assertEqual(ctx["breadth"]["n_stocks"], 36)
        self.assertIn("share_up_from_open", ctx["breadth"])
        json.dumps(ctx, allow_nan=False)

    def test_context_without_any_data_is_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, _ = self.scanner(directory)
            ctx = scanner.context_for(contract(T), T)

        self.assertEqual(ctx["sector_index"], "Nifty Bank")
        self.assertNotIn("stock", ctx)
        self.assertNotIn("breadth", ctx)
        json.dumps(ctx, allow_nan=False)

    def test_change_over_needs_enough_history(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, _ = self.scanner(directory)
            scanner.note_history(("STK", "A"), 600.0, 100.0)
            scanner.note_history(("STK", "A"), 620.0, 102.0)
            scanner.note_history(("STK", "A"), 640.0, 105.0)
            self.assertIsNone(scanner.change_over(("STK", "A"), 640.0, 60))
            # Latest 105 against the last price at or before minute 610 (100).
            self.assertAlmostEqual(
                scanner.change_over(("STK", "A"), 640.0, 30), 5.0, places=3
            )

    def test_add_watch_stores_context_and_never_blocks_on_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)
            scanner.poll_market_context(day, T)
            scanner.note_stock("KOTAKBANK", self.stock_quote(2000), T)
            c = contract(T)

            with patch.object(b, "peer_iv", return_value=0.25), patch.object(
                b, "bs", return_value=100
            ):
                value, _ = b.candidate(c, [c], 100, T)

            watch = scanner.add_watch(c, value, T, day)
            self.assertEqual(watch["context"]["stock"]["ltp"], 2000)
            self.assertEqual(watch["context"]["sector_index"], "Nifty Bank")

            other = dict(c, key="FO|105CE", strike=105)

            with patch.object(
                scanner, "context_for", side_effect=RuntimeError("x")
            ):
                watch2 = scanner.add_watch(other, value, T, day)

            self.assertEqual(watch2["context"], {"error": "RuntimeError"})

    def test_day_candles_saved_for_watched_stocks_and_indices(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)
            scanner.state["watches"].append(
                {"day": "2026-12-04", "symbol": "KOTAKBANK", "underlying": "EQ|1"}
            )
            scanner.state["watches"].append(
                {"day": "2026-12-04", "symbol": "KOTAKBANK", "underlying": "EQ|1"}
            )
            scanner.state["watches"].append(
                {"day": "2026-12-03", "symbol": "OLD", "underlying": "EQ|OLD"}
            )
            scanner.record_day_candles(day)
            scanner.record_day_candles(day)  # second call is a no-op

            path = Path(directory) / "observations" / "2026-12-04.candles.jsonl.gz"
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                lines = [json.loads(x) for x in stream if x.strip()]

        kinds = sorted((x["kind"], x["name"]) for x in lines)
        self.assertEqual(
            kinds,
            [("index", "India VIX"), ("index", "Nifty 50"),
             ("index", "Nifty Bank"), ("stock", "KOTAKBANK")],
        )
        self.assertEqual(len(scanner.api.candle_calls), 4)
        self.assertEqual(len(lines[0]["candles"]), 2)
        self.assertEqual(lines[0]["columns"][-1], "oi")
        self.assertTrue(day["candles_recorded"])
        self.assertEqual(day["candles_saved"], 4)
        self.assertEqual(day["candles_failed"], 0)

    def test_day_candles_survive_one_failing_instrument(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)
            scanner.state["watches"].append(
                {"day": "2026-12-04", "symbol": "BAD", "underlying": "FAIL"}
            )
            scanner.record_day_candles(day)

        self.assertEqual(day["candles_saved"], 3)
        self.assertEqual(day["candles_failed"], 1)
        self.assertTrue(day["candles_recorded"])

    def test_report_saves_candles_before_reporting(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day = self.scanner(directory)

            with patch.object(
                scanner, "record_day_candles", side_effect=RuntimeError("x")
            ):
                try:
                    scanner.report(day, T)
                except Exception:
                    pass

            self.assertTrue(day["candles_recorded"])
            self.assertEqual(day["counts"].get("candle_record_error"), 1)


class RuleD12Tests(unittest.TestCase):
    def test_default_main_rule_is_z_and_it_is_a_letter(self):
        self.assertEqual(b.MAIN_RULES, "Z")
        self.assertEqual(b.MAIN_ALSO_IF, "")
        self.assertTrue(b.RULE_ORDER.endswith("XYZ"))
        self.assertIn("D12", b.RULE_TEXT["Z"])

    def test_cap_boundary_and_missing(self):
        m = {**good(), "target_vs_entry_pct": 12.0}
        self.assertEqual(b.rule_d12_failures(m), [])
        self.assertEqual(
            b.rule_d12_failures({**m, "target_vs_entry_pct": 12.01}),
            ["target_vs_entry_up_to_12_pct"],
        )

        for bad in (None, float("nan"), float("inf"), True):
            with self.subTest(bad=bad):
                self.assertTrue(
                    b.rule_d12_failures({**m, "target_vs_entry_pct": bad})
                )

        missing = dict(m)
        del missing["target_vs_entry_pct"]
        self.assertTrue(b.rule_d12_failures(missing))

    def test_d12_includes_every_rule_d_condition(self):
        for key, value in (
            ("is_call", 0), ("spread_pct", 1.0), ("otm_pct", 0.3),
            ("target_vs_entry_pct", 7.0),
        ):
            with self.subTest(key=key):
                self.assertTrue(
                    b.rule_d12_failures({**good(), key: value})
                )

    def test_replay_of_the_12_real_rule_d_alerts(self):
        # (name, target vs entry %, spread %, call OTM %, hit)
        alerts = [
            ("27 Nov COFORGE", 8.99, 0.745, 0.468, True),
            ("27 Nov DIXON", 15.92, 0.391, 0.495, True),
            ("30 Nov ADANIGREEN", 10.02, 0.501, 0.525, True),
            ("1 Dec COFORGE", 7.83, 0.450, 0.459, True),
            ("2 Dec SIEMENS", 7.44, 0.888, 0.428, True),
            ("3 Dec DMART", 7.52, 0.801, 0.569, True),
            ("4 Dec KOTAKBANK", 7.55, 0.930, 0.470, True),
            ("4 Dec LODHA", 13.25, 0.920, 0.490, False),
            ("7 Dec MPHASIS", 8.64, 0.890, 0.610, True),
            ("7 Dec DIXON", 10.42, 0.610, 0.650, True),
            ("7 Dec LODHA", 7.84, 0.680, 0.720, True),
            ("7 Dec MPHASIS", 9.61, 0.940, 0.620, True),
        ]
        passed = []

        for name, te, spr, otm, hit in alerts:
            m = {"is_call": 1, "target_vs_entry_pct": te,
                 "spread_pct": spr, "otm_pct": otm}
            self.assertEqual(b.rule_d_failures(m), [], name)

            if not b.rule_d12_failures(m):
                passed.append((name, hit))

        # D12 drops the two largest targets: DIXON 27 Nov (hit) and the
        # LODHA 4 Dec miss. Everything it keeps hit.
        self.assertEqual(len(passed), 10)
        self.assertTrue(all(h for _, h in passed))

    def test_z_routes_as_main_and_settings(self):
        flags = {k: False for k in b.RULE_ORDER}
        flags["Z"] = True

        with patch.object(b, "MAIN_RULES", "Z"), patch.object(
            b, "MAIN_ALSO_IF", ""
        ):
            self.assertEqual(b.rule_header(flags)[0], "MAIN")
            settings = b.active_filter_settings()
            self.assertEqual(settings["rule"], "D12")
            self.assertEqual(settings["max_target_vs_entry_pct"], 12.0)
            flags["Z"] = False
            flags["X"] = flags["Y"] = True
            self.assertEqual(b.rule_header(flags)[0], "SILENT")

    def test_candidate_and_rows_record_d12(self):
        c = contract(T)
        c["strike"] = 101

        with patch.object(b, "peer_iv", return_value=0.25), patch.object(
            b, "bs", return_value=101.5
        ):
            value, reason = b.candidate(c, [c], 100, T)

        self.assertIsNone(reason)
        self.assertIn("rule_d12_failures", value)
        self.assertEqual(
            value["rules"]["Z"], not value["rule_d12_failures"]
        )
        row = b.snapshot_row(c, [c], 100, T, "non_atm")
        self.assertIn("rule_d12_failures", row)
        json.dumps(row, allow_nan=False)

    def test_sector_map_now_covers_previously_missing_stocks(self):
        for sym in ("SBIN", "ICICIBANK", "ITC", "RELIANCE", "MPHASIS",
                    "WIPRO", "TATASTEEL", "SRF", "HEROMOTOCO", "LT"):
            with self.subTest(sym=sym):
                self.assertIn(sym, b.SECTOR_OF)

        self.assertGreaterEqual(len(b.SECTOR_OF), 135)
        self.assertEqual(b.SECTOR_OF["KOTAKBANK"], "Nifty Bank")


if __name__ == "__main__":
    unittest.main()


class AlertFormatAndExitTests(unittest.TestCase):
    def setup_scanner(self, directory, header="MAIN | Z✓", channel="MAIN", t=T):
        scanner = b.Scanner(FakeAPI(), directory)
        day = {"date": t.date().isoformat(), "counts": {}}
        scanner.state["days"][day["date"]] = day
        c = contract(t)

        with patch.object(b, "peer_iv", return_value=0.25), patch.object(
            b, "bs", return_value=100
        ):
            value, _ = b.candidate(c, [c], 100, t)

        value = {
            **value, "channel": channel, "policy": b.FILTER_POLICY,
            "header": header,
        }
        return scanner, day, c, value

    def test_exact_short_format(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day, c, value = self.setup_scanner(directory)
            watch = scanner.add_watch(c, value, T, day)
            text = scanner.state["outbox"][0]["text"].rstrip("\n")

        self.assertEqual(
            text,
            "BUY KOTAKBANK 100 CE AT 95.00 TARGET 100.00 "
            "STOPLOSS 80.75 | TIME EXIT 11:30\n"
            f"Rule D12 | 10:00:30 IST | ID {watch['id']}",
        )
        self.assertEqual(watch["stoploss_price"], 80.75)
        self.assertEqual(watch["exit_minutes"], 90)

    def test_rule_name_follows_the_alert_route(self):
        self.assertEqual(b.alert_rule_name("MAIN via Y | x"), "D")
        self.assertEqual(b.alert_rule_name("MAIN | x"), "D12")

        with patch.object(b, "MAIN_RULES", "X"):
            self.assertEqual(b.alert_rule_name("MAIN | x"), "R+IV")

    def test_time_exit_is_capped_before_the_close(self):
        late = datetime(2026, 12, 4, 14, 30, tzinfo=b.IST)
        plan = b.exit_plan(100.0, late)
        self.assertEqual(plan["exit_by"][11:16], "15:15")

        very_late = datetime(2026, 12, 4, 15, 20, tzinfo=b.IST)
        self.assertEqual(
            b.exit_plan(100.0, very_late)["exit_by"][11:16], "15:20"
        )

    def test_stoploss_price_rounds_down_to_a_tick(self):
        self.assertEqual(b.round_tick_down(80.78), 80.75)
        self.assertEqual(b.round_tick_down(80.75), 80.75)
        self.assertEqual(b.round_tick_down(7.999), 7.95)

    def test_switching_off_removes_the_fields(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            b, "STOPLOSS_PCT", 0
        ), patch.object(b, "EXIT_MINUTES", 0):
            scanner, day, c, value = self.setup_scanner(directory)
            watch = scanner.add_watch(c, value, T, day)
            text = scanner.state["outbox"][0]["text"]

        self.assertNotIn("STOPLOSS", text)
        self.assertNotIn("TIME EXIT", text)
        self.assertNotIn("stoploss_price", watch)
        self.assertNotIn("exit_by", watch)

    def quote(self, price, when):
        return {
            "last_price": price,
            "last_trade_time": str(int(when.timestamp() * 1000)),
        }

    def test_stoploss_alert_once(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day, c, value = self.setup_scanner(directory)
            watch = scanner.add_watch(c, value, T, day)
            when = datetime(2026, 12, 4, 10, 10, tzinfo=b.IST)
            scanner.exit_alerts(watch, self.quote(85, when), when, True)
            self.assertEqual(len(scanner.state["outbox"]), 1)
            scanner.exit_alerts(watch, self.quote(80.7, when), when, True)
            scanner.exit_alerts(watch, self.quote(70, when), when, True)

            texts = [m["text"] for m in scanner.state["outbox"]]
            events = [
                e for e in self.read(directory) if e["type"] == "stoploss_alert"
            ]

        self.assertEqual(len(texts), 2)
        self.assertTrue(
            texts[1].startswith("STOPLOSS HIT: SELL KOTAKBANK 100 CE | LTP 80.70")
        )
        self.assertEqual(watch["stoploss_alert"]["price"], 80.7)
        self.assertEqual(len(events), 1)

    def read(self, directory):
        path = Path(directory) / "observations" / "2026-12-04.events.jsonl.gz"
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            return [json.loads(x) for x in stream if x.strip()]

    def test_time_exit_alert_after_exit_by_even_with_stale_quote(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day, c, value = self.setup_scanner(directory)
            watch = scanner.add_watch(c, value, T, day)
            before = datetime(2026, 12, 4, 11, 29, tzinfo=b.IST)
            scanner.exit_alerts(watch, self.quote(96, before), before, True)
            self.assertEqual(len(scanner.state["outbox"]), 1)

            after = datetime(2026, 12, 4, 11, 31, tzinfo=b.IST)
            scanner.exit_alerts(watch, {}, after, False)
            scanner.exit_alerts(watch, self.quote(97, after), after, True)
            texts = [m["text"] for m in scanner.state["outbox"]]

        self.assertEqual(len(texts), 2)
        self.assertEqual(
            texts[1].splitlines()[0],
            "TIME EXIT: SELL KOTAKBANK 100 CE | target not reached in 90 min | LTP 94.00",
        )
        self.assertIn("time_exit_alert", watch)

    def test_hit_after_exit_alert_is_labelled(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day, c, value = self.setup_scanner(directory)
            watch = scanner.add_watch(c, value, T, day)
            when = datetime(2026, 12, 4, 11, 40, tzinfo=b.IST)
            scanner.exit_alerts(watch, {}, when, False)
            scanner.finish(watch, when, 100.5, "fixture")
            text = scanner.state["outbox"][-1]["text"]

        self.assertTrue(
            text.startswith(
                "TARGET HIT (after exit alert): SELL KOTAKBANK 100 CE AT 100.50 TARGET 100.00"
            ),
            text,
        )

    def test_silent_watch_records_plan_but_sends_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day, c, value = self.setup_scanner(
                directory, header="SILENT | Z✗", channel="SILENT"
            )
            watch = scanner.add_watch(c, value, T, day)

        self.assertEqual(scanner.state["outbox"], [])
        self.assertEqual(watch["stoploss_price"], 80.75)
        self.assertIn("exit_by", watch)

    def test_monitor_quotes_sends_exit_alerts_only_for_main(self):
        with tempfile.TemporaryDirectory() as directory:
            scanner, day, c, value = self.setup_scanner(directory)
            main = scanner.add_watch(c, value, T, day)
            other = dict(c, key="FO|105CE", strike=105)
            silent_value = {**value, "channel": "SILENT", "header": "SILENT | x"}
            silent = scanner.add_watch(other, silent_value, T, day)
            when = datetime(2026, 12, 4, 10, 20, tzinfo=b.IST)

            class QuoteAPI:
                def quotes(self, keys):
                    return {
                        k: {
                            "last_price": 70,
                            "last_trade_time": str(int(when.timestamp() * 1000)),
                        }
                        for k in keys
                    }

            scanner.api = QuoteAPI()
            scanner.last_quotes = float("-inf")

            with patch.object(b, "now", return_value=when):
                scanner.monitor_quotes(when)

            texts = [m["text"] for m in scanner.state["outbox"]]

        # texts[0] is the BUY alert of the MAIN watch itself.
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[0].startswith("BUY KOTAKBANK 100 CE"))
        self.assertTrue(texts[1].startswith("STOPLOSS HIT: SELL KOTAKBANK 100 CE"))
        self.assertIn("stoploss_alert", main)
        self.assertNotIn("stoploss_alert", silent)
