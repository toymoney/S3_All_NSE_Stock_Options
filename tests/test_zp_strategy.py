"""Offline tests for the Z+ / P alerts, follow-up messages and paper record."""
import importlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stock_s3_bot as bot
import zp_strategy as zp

T0 = datetime(2026, 12, 28, 10, 0, 12, tzinfo=bot.IST)


def value(**m):
    metrics = {"vol_oi": 1.0, "spread_pct": 0.8, "delta": -0.45}
    metrics.update(m)
    return {
        "metrics": metrics, "rules": {"Z": True},
        "entry_ask": 20.0, "target": 21.9,
    }


class Api:
    def __init__(self):
        self.option, self.stock, self.bars, self.clock = 10.0, 950.0, [], T0

    def quotes(self, keys):
        def q(price, book=False):
            return {
                "last_price": price,
                "timestamp": self.clock.isoformat(),
                "last_trade_time": str(int(self.clock.timestamp() * 1000)),
                "depth": {
                    "buy": [{"price": round(price - 0.05, 2)}],
                    "sell": [{"price": round(price + 0.05, 2)}],
                } if book else {},
            }
        return {"OPT": q(self.option, True), "STK": q(self.stock)}

    def candles(self, key, date):
        return self.bars


class ClassifyTests(unittest.TestCase):
    def test_z_plus_limits(self):
        self.assertEqual(zp.classify(value(), "CE", 950, 0.05, T0)[0], "Z+")
        self.assertIsNone(zp.classify(value(), "CE", 950, 0.051, T0)[0])
        self.assertIsNone(zp.classify(value(), "CE", 950, None, T0)[0])
        self.assertIsNone(zp.classify(value(vol_oi=3.01), "CE", 950, 0, T0)[0])
        v = value()
        v["rules"]["Z"] = False
        self.assertIsNone(zp.classify(v, "CE", 950, 0, T0)[0])

    def test_nothing_from_14_00(self):
        late = T0.replace(hour=14, minute=0, second=0)
        for side in ("CE", "PE"):
            self.assertIsNone(zp.classify(value(), side, 950, 0, late)[0])
            self.assertIsNotNone(
                zp.classify(value(), side, 950, 0, late - timedelta(seconds=1))[0]
            )

    def test_p_limits(self):
        # 0.45*950/20 = 21.4x; needs 1.9/(0.45*950) = 0.44% stock move
        self.assertEqual(zp.classify(value(), "PE", 950, None, T0)[0], "P")
        self.assertIsNone(zp.classify(value(spread_pct=1.01), "PE", 950, 0, T0)[0])
        self.assertIsNone(zp.classify(value(delta=-0.40), "PE", 950, 0, T0)[0])
        v = value()
        v["target"] = 21.0
        self.assertIsNone(zp.classify(v, "PE", 950, 0, T0)[0])
        self.assertIsNone(
            zp.classify(value(), "PE", 950, 0, T0, fresh_signal=False)[0]
        )

    def test_charges(self):
        self.assertAlmostEqual(zp.net_rupees(37.35, 40.94, 625), 2137, delta=4)


class DeskTests(unittest.TestCase):
    side = "CE"

    def setUp(self):
        self.api = Api()
        self.scanner = bot.Scanner(self.api, tempfile.mkdtemp())
        self.scanner.state["days"]["2026-12-28"] = {
            "date": "2026-12-28", "counts": {}, "strategy_on": True,
        }
        self.patch = mock.patch.object(bot, "now", lambda: self.api.clock)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        c = {
            "key": "OPT", "underlying": "STK", "symbol": "CIPLA",
            "strike": 950.0, "side": self.side, "lot": 375.0,
            "expiry": "2027-01-28", "market": {"ask_price": 10.0},
        }
        v = {
            "strategy": "Z+", "channel": "MAIN", "target": 11.0,
            "entry": 9.95, "entry_ask": 10.0, "direction": "UP",
            "spot": 950.0, "metrics": {"spread_pct": 1.0}, "header": "MAIN",
            "policy": bot.FILTER_POLICY,
        }
        self.w = self.scanner.add_watch(
            c, v, T0, self.scanner.state["days"]["2026-12-28"]
        )
        self.p = self.w["paper"]

    def step(self, seconds, option=None, stock=None):
        self.api.clock = T0 + timedelta(seconds=seconds)
        self.api.option = option or self.api.option
        self.api.stock = stock or self.api.stock
        self.scanner.desk.last_poll = float("-inf")
        self.scanner.desk.poll(self.api.clock)

    def texts(self, prefix):
        return [
            m["text"] for m in self.scanner.state["outbox"]
            if m["id"].startswith(prefix)
        ]

    def bar(self, minute, o, h, l, c):
        t = T0.replace(second=0) + timedelta(minutes=minute)
        self.api.bars.append([t.isoformat(), o, h, l, c, 100, 0])

    def test_alert_text(self):
        text = self.texts("entry-")[0]
        self.assertIn(
            "BUY CIPLA 950 CE AT 10.00 TARGET 11.00 STOPLOSS 8.50", text
        )
        self.assertIn("TIME EXIT 11:30", text)
        self.assertIn("target becomes 11.30", text)

    def test_confirmation_raises_target_once(self):
        self.step(60, 10.2, 950.5)          # +0.053%
        self.step(120, 10.3, 951.5)
        self.assertEqual(len(self.texts("confirm-")), 1)
        self.assertEqual(self.p["target"], 11.3)
        self.step(180, 11.1)
        self.assertEqual(self.p["status"], "OPEN")
        self.step(240, 11.35)
        self.assertEqual((self.p["status"], self.p["exit"]), ("TARGET", 11.3))
        self.assertEqual(len(self.texts("exit-")), 1)

    def test_no_confirmation_after_ten_minutes(self):
        self.step(700, 10.2, 952)
        self.assertIsNone(self.p["confirmed"])
        self.assertEqual(self.p["target"], 11.0)

    def test_two_warnings_each_once(self):
        self.step(30, 9.9, 949.0)           # -0.105%
        self.step(60, 9.9, 948.9)
        self.assertEqual(len(self.texts("warn1-")), 1)
        self.assertEqual(len(self.texts("warn2-")), 0)
        self.step(90, 9.6, 948.0)           # -0.21%
        self.step(120, 9.5, 947.0)
        self.assertEqual(len(self.texts("warn2-")), 1)
        self.assertIn("Plan: HOLD", self.texts("warn2-")[0])
        self.assertEqual(self.p["status"], "OPEN")
        self.assertEqual(self.p["warning2"]["sell_price"], 9.55)

    def test_fast_fall_goes_straight_to_warning_2(self):
        self.step(30, 9.3, 946.0)
        self.assertEqual(len(self.texts("warn1-")), 0)
        self.assertEqual(len(self.texts("warn2-")), 1)
        self.step(60, 9.3, 949.0)
        self.assertEqual(len(self.texts("warn1-")), 0)

    def test_stoploss(self):
        self.step(60, 8.4)
        self.assertEqual((self.p["status"], self.p["exit"]), ("STOPLOSS", 8.35))
        self.assertLess(self.p["net_rs"], 0)
        self.assertEqual(self.texts("hit-") + self.texts("sl-"), [])

    def test_time_exit(self):
        self.step(90 * 60, 10.4)
        self.assertEqual((self.p["status"], self.p["exit"]), ("TIME", 10.35))

    def test_candle_shows_target_missed_between_checks(self):
        self.bar(0, 10, 12, 8, 10)          # entry minute is ignored
        self.bar(1, 10, 10.4, 9.9, 10.2)
        self.bar(2, 10.2, 11.2, 10.1, 10.3)
        self.step(200, 10.3)
        self.assertEqual((self.p["status"], self.p["exit"]), ("TARGET", 11.0))

    def test_stop_wins_when_one_candle_touches_both(self):
        self.bar(1, 10, 11.5, 8.4, 9)
        self.step(200, 9)
        self.assertEqual(self.p["status"], "STOPLOSS")

    def test_other_choices_are_recorded(self):
        self.step(30, 9.6, 948.0)
        self.step(300, 11.0, 955)
        other = self.p["other_choices"]
        self.assertLess(other["sell_at_warning2"], 0)
        self.assertGreater(self.p["net_rs"], 0)

    def test_restart_after_exit_time_uses_history(self):
        for m in range(1, 95):
            self.bar(m, 10.1, 10.2, 10.0, 10.1)
        self.step(4 * 3600, 5.0)
        self.assertEqual(self.p["status"], "TIME")
        self.assertAlmostEqual(self.p["exit"], 10.05, places=2)

    def test_summary_once(self):
        self.step(240, 11.0)
        t = T0.replace(hour=15, minute=19)
        self.scanner.desk.summaries(t)
        self.assertEqual(self.texts("paper-"), [])
        for _ in range(2):
            self.scanner.desk.summaries(T0.replace(hour=15, minute=21))
        self.assertEqual(len(self.texts("paper-")), 1)
        self.assertIn("Z+: 1 trades, 1 won (100%)", self.texts("paper-")[0])

    def test_summary_when_no_alerts(self):
        self.scanner.state["watches"].clear()
        self.scanner.desk.summaries(T0.replace(hour=15, minute=21))
        self.assertIn("Total: no trades", self.texts("paper-")[0])


class PutDeskTests(DeskTests):
    """A put needs the stock to fall, so directions are mirrored."""
    side = "PE"

    def step(self, seconds, option=None, stock=None):
        super().step(seconds, option, 1900.0 - stock if stock else None)

    def test_alert_text(self):
        self.assertIn("BUY CIPLA 950 PE AT 10.00", self.texts("entry-")[0])


class SessionTests(unittest.TestCase):
    def test_session_length(self):
        start = T0.replace(hour=8, minute=0)
        self.assertEqual(bot.session_end(start).strftime("%H:%M"), "13:15")
        start = T0.replace(hour=13, minute=0)
        self.assertEqual(bot.session_end(start).strftime("%H:%M"), "16:45")

    def test_early_run_waits_for_morning(self):
        def run(start):
            clock = [start]
            with mock.patch.object(bot, "now", lambda: clock[0]), \
                    mock.patch.object(bot.time, "sleep", lambda s: clock.__setitem__(
                        0, clock[0] + timedelta(seconds=s))):
                ok = bot.wait_for_morning(start, bot.session_end(start))
            return ok, clock[0].strftime("%H:%M")

        at = lambda h, m: T0.replace(hour=h, minute=m, second=0)
        self.assertEqual(run(at(1, 0)), (False, "06:15"))
        self.assertEqual(run(at(6, 16)), (True, "08:45"))
        self.assertEqual(run(at(10, 0)), (True, "10:00"))

    def test_gap_is_reported(self):
        s = bot.Scanner(Api(), tempfile.mkdtemp())
        day = {"date": "2026-12-28"}
        s.note_session(day, T0.replace(hour=9, minute=0))
        s.note_session(day, T0.replace(hour=9, minute=21))
        s.note_session(day, T0.replace(hour=9, minute=25))
        self.assertNotIn("gaps", day)
        s.note_session(day, T0.replace(hour=11, minute=5))
        self.assertEqual(day["gaps"], [["09:25", "11:05"]])
        s.note_session(day, T0.replace(hour=16, minute=20))
        self.assertEqual(day["gaps"][1], ["11:05", "15:20"])
        s.note_session(day, T0.replace(hour=16, minute=40))
        self.assertEqual(len(day["gaps"]), 2)

    def test_late_first_start(self):
        s = bot.Scanner(Api(), tempfile.mkdtemp())
        day = {"date": "2026-12-28"}
        s.note_session(day, T0.replace(hour=11, minute=10))
        self.assertEqual(day["gaps"], [["09:20", "11:10"]])


if __name__ == "__main__":
    unittest.main()
