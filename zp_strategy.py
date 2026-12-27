"""Z+ and P alerts with follow-up messages and an automatic paper record.

No broker orders. Used by stock_s3_bot.py when STRATEGY=ZP.

Z+ (calls): rule Z, volume/OI <= 3, Nifty up no more than 0.05% in 15 min.
P  (puts) : spread <= 1%, a 1% stock move is worth >= 20% of the option
            price, the stock must move >= 0.3% to reach the target, and it
            is a fresh signal (see classify).
Both      : ATM only, alerts before 14:00, stoploss 15%, exit in 90 minutes.

After an alert the STOCK price is watched:
  0.05% in favour within 10 min -> CONFIRMED, target raised by 3% of entry
  0.10% against                 -> WARNING 1
  0.20% against                 -> WARNING 2 (plan still holds)

Paper results follow the plan (hold to target / stoploss / time exit). What
selling at each warning, buying at confirmation, or adding a lot 8% lower
would have made is recorded beside it, so the choices can be compared.
"""

from datetime import datetime, timedelta, time as dt_time
import math
import os
import time

ENABLED = os.getenv("STRATEGY", "").strip().upper() == "ZP"

ENTRY_CUTOFF = dt_time(14, 0)
Z_MAX_VOL_OI = 3.0
Z_MAX_NIFTY_15M_PCT = 0.05
P_MAX_SPREAD_PCT = 1.0
P_MIN_LEVERAGE = 20.0
P_MIN_STOCK_MOVE_PCT = 0.3

CONFIRM_PCT = 0.05
CONFIRM_MINUTES = 10
TARGET_RAISE_PCT = 3.0
WARN1_PCT = 0.10
WARN2_PCT = 0.20
ADD_BELOW_PCT = 8.0

POLL_SECONDS = 20
CANDLE_SECONDS = 120
SUMMARY_TIME = dt_time(15, 20)

SETTINGS = {
    "strategy": "Z+ and P",
    "entry_before_ist": "14:00",
    "z_plus": {
        "base_rule": "Z",
        "max_volume_oi": Z_MAX_VOL_OI,
        "max_nifty_15m_change_pct": Z_MAX_NIFTY_15M_PCT,
    },
    "p": {
        "side": "PE",
        "max_spread_pct": P_MAX_SPREAD_PCT,
        "min_option_move_pct_per_1pct_stock": P_MIN_LEVERAGE,
        "min_stock_move_to_target_pct": P_MIN_STOCK_MOVE_PCT,
        "fresh_signal_only": True,
    },
    "confirm_pct": CONFIRM_PCT,
    "confirm_minutes": CONFIRM_MINUTES,
    "target_raise_pct_of_entry": TARGET_RAISE_PCT,
    "warnings_pct": [WARN1_PCT, WARN2_PCT],
}


def finite(v):
    return (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
    )


def price_text(v):
    return f"{v:.2f}"


def classify(value, side, spot, nifty_15m, t, fresh_signal=True):
    """Return ('Z+' | 'P' | None, list of failed checks).

    fresh_signal: first record of this option today and no other open
    record in the stock. P was tested only on such signals; later repeats
    of the same option were clearly weaker (59% wins instead of 73%).
    """
    m = value["metrics"]
    checks = {"before_14_00": t.time() < ENTRY_CUTOFF}

    if side == "CE":
        name = "Z+"
        ratio = m.get("vol_oi")
        checks["rule_z"] = bool(value["rules"].get("Z"))
        checks["volume_oi_up_to_3"] = finite(ratio) and ratio <= Z_MAX_VOL_OI
        checks["nifty_15m_up_to_0_05_pct"] = (
            finite(nifty_15m) and nifty_15m <= Z_MAX_NIFTY_15M_PCT
        )
    else:
        name = "P"
        ask = value.get("entry_ask") or 0
        delta = abs(m.get("delta") or 0)
        spread = m.get("spread_pct")
        ok = ask > 0 and delta > 0 and spot > 0
        leverage = delta * spot / ask if ok else 0
        need = (
            (value["target"] - ask) / (delta * spot) * 100 if ok else 0
        )
        value["leverage"] = round(leverage, 3)
        value["stock_move_needed_pct"] = round(need, 4)
        checks["spread_up_to_1_pct"] = (
            finite(spread) and 0 <= spread <= P_MAX_SPREAD_PCT
        )
        checks["option_moves_20x"] = leverage >= P_MIN_LEVERAGE
        checks["stock_move_needed_0_3_pct"] = need >= P_MIN_STOCK_MOVE_PCT
        checks["fresh_signal"] = bool(fresh_signal)

    failed = [k for k, ok in checks.items() if not ok]
    return (None if failed else name), failed


def charges(buy, sell, qty):
    """Estimated charges: Rs 20 per order, exchange fee, GST, STT, stamp."""
    b, s = buy * qty, sell * qty
    brokerage = 40.0
    exchange = 0.0003553 * (b + s)
    sebi = 0.000001 * (b + s)
    gst = 0.18 * (brokerage + exchange + sebi)
    return brokerage + exchange + sebi + gst + 0.0015 * s + 0.00003 * b


def net_rupees(buy, sell, lot):
    return (sell - buy) * lot - charges(buy, sell, lot)


class TradeDesk:
    """Follows every Z+/P alert until target, stoploss or time exit."""

    def __init__(self, scanner, bot):
        self.scanner = scanner
        self.bot = bot  # the stock_s3_bot module (its now()/num()/fresh())
        self.last_poll = float("-inf")

    # ---- opening ------------------------------------------------------
    def open(self, watch, t):
        entry = watch["entry_ask"]
        spread = (watch["metrics"].get("spread_pct") or 0) / 100
        watch["paper"] = {
            "status": "OPEN",
            "entry": entry,
            "lot": watch["lot"],
            "stock_at_entry": watch["spot"],
            "half_spread": spread / 2,
            "stop": watch["stoploss_price"],
            "first_target": round(watch["target"], 2),
            "target": round(watch["target"], 2),
            "raised_target": round(
                watch["target"] + entry * TARGET_RAISE_PCT / 100, 2
            ),
            "exit_by": watch["exit_by"],
            "confirmed": None,
            "warning1": None,
            "warning2": None,
            "added": None,
            "bars_until": None,
            "last_candle_try": self.bot.iso(t),
        }
        p = watch["paper"]
        cost = entry * watch["lot"]
        confirm_by = t + timedelta(minutes=CONFIRM_MINUTES)
        name = self.name(watch)
        text = (
            f"BUY {name} AT {price_text(entry)} "
            f"TARGET {price_text(p['target'])} "
            f"STOPLOSS {price_text(p['stop'])} | "
            f"TIME EXIT {self.bot.parse(p['exit_by']):%H:%M}\n"
            f"Rule {watch['strategy']} | 1 lot = {watch['lot']:g} "
            f"(Rs {cost:,.0f}) | {watch['symbol']} now "
            f"{watch['spot']:.2f}\n"
            f"If confirmed by {confirm_by:%H:%M}, target becomes "
            f"{price_text(p['raised_target'])}\n"
            f"{t:%H:%M:%S} IST | PAPER | ID {watch['id']}"
        )
        self.scanner.emit("entry-" + watch["id"], text)

    @staticmethod
    def name(watch):
        return f"{watch['symbol']} {watch['strike']:g} {watch['side']}"

    def trades(self, date=None, status=None):
        return [
            w
            for w in self.scanner.state["watches"]
            if w.get("paper")
            and (date is None or w["day"] == date)
            and (status is None or w["paper"]["status"] == status)
        ]

    def log(self, watch, kind, t, **extra):
        day = self.scanner.state["days"].get(watch["day"])
        if day:
            self.scanner.record_event(
                day,
                {
                    "type": kind,
                    "t": self.bot.iso(t),
                    "watch_id": watch["id"],
                    **extra,
                },
            )

    # ---- following ----------------------------------------------------
    def poll(self, t):
        rows = self.trades(t.date().isoformat(), "OPEN")

        if not rows or time.monotonic() - self.last_poll < POLL_SECONDS:
            return

        self.last_poll = time.monotonic()
        keys = []

        for w in rows:
            keys += [w["key"], w["underlying"]]

        quotes = self.scanner.api.quotes(list(dict.fromkeys(keys)))
        seen = self.bot.now()

        for w in rows:
            self.follow(
                w,
                quotes.get(w["key"]) or {},
                quotes.get(w["underlying"]) or {},
                seen,
            )

        self.scanner.save()

    def follow(self, watch, option, stock, t):
        bot, p = self.bot, watch["paper"]
        ltp = (
            bot.num(option.get("last_price")) if bot.fresh(option, t) else 0
        )
        depth = option.get("depth") or {}
        bid = bot.num((depth.get("buy") or [{}])[0].get("price"))
        ask = bot.num((depth.get("sell") or [{}])[0].get("price"))
        spot = (
            bot.num(stock.get("last_price")) if bot.fresh(stock, t) else 0
        )

        due = (
            ltp > 0 and (ltp <= p["stop"] or ltp >= p["target"])
        ) or t >= bot.parse(p["exit_by"])
        stale = (
            t - bot.parse(p["last_candle_try"])
        ).total_seconds() >= CANDLE_SECONDS

        # Completed candles first: they show touches between two checks.
        if due or stale:
            self.settle(watch, t)

        if p["status"] != "OPEN":
            return

        if ltp > 0 and ltp <= p["stop"]:
            price = min(p["stop"], bid or ltp * (1 - p["half_spread"]))
            return self.close(watch, "STOPLOSS", price, t)

        if ltp > 0 and ltp >= p["target"]:
            return self.close(watch, "TARGET", p["target"], t)

        if t >= bot.parse(p["exit_by"]):
            last = ltp or bot.num(watch.get("last_price"))
            price = bid or last * (1 - p["half_spread"])
            if price > 0:
                self.close(watch, "TIME", price, t)
            return

        now_price = ltp or bot.num(watch.get("last_price"))
        sell = bid or now_price * (1 - p["half_spread"])
        buy = ask or now_price * (1 + p["half_spread"])

        if spot > 0:
            sign = 1 if watch["side"] == "CE" else -1
            move = sign * (spot / p["stock_at_entry"] - 1) * 100
            self.direction(watch, move, spot, now_price, buy, sell, t)

        if (
            p["confirmed"]
            and not p["added"]
            and 0 < ltp <= p["entry"] * (1 - ADD_BELOW_PCT / 100)
        ):
            p["added"] = {"t": bot.iso(t), "price": round(buy, 2)}

    def direction(self, watch, move, spot, option_price, buy, sell, t):
        bot, p = self.bot, watch["paper"]
        name, symbol = self.name(watch), watch["symbol"]
        age = (t - bot.parse(watch["entered"])).total_seconds() / 60
        minute = f"{t:%H:%M}"
        way = f"{symbol} {spot:.2f}, was {p['stock_at_entry']:.2f} at alert"

        # Checked once a minute, the same way the rule was tested.
        if (
            not p["confirmed"]
            and age <= CONFIRM_MINUTES
            and p.get("confirm_checked") != minute
        ):
            p["confirm_checked"] = minute

            if move >= CONFIRM_PCT:
                p["confirmed"] = {
                    "t": bot.iso(t),
                    "move_pct": round(move, 3),
                    "buy_price": round(buy, 2),
                }
                p["target"] = p["raised_target"]
                self.log(watch, "strategy_confirmed", t, detail=p["confirmed"])
                self.scanner.emit(
                    "confirm-" + watch["id"],
                    f"CONFIRMED: {name} moving in your favour "
                    f"({move:+.2f}%)\n"
                    f"NEW TARGET {price_text(p['target'])} "
                    f"(was {price_text(p['first_target'])}) | "
                    f"STOPLOSS {price_text(p['stop'])} stays\n"
                    f"Option now {price_text(option_price)} | {way}\n"
                    f"{t:%H:%M:%S} IST | ID {watch['id']}",
                )

        level = (
            2 if move <= -WARN2_PCT else 1 if move <= -WARN1_PCT else 0
        )

        if not level or p[f"warning{level}"] or p["warning2"]:
            return

        record = {
            "t": bot.iso(t),
            "move_pct": round(move, 3),
            "sell_price": round(sell, 2),
        }

        if not p["warning1"]:
            p["warning1"] = record

        change = (option_price / p["entry"] - 1) * 100

        if level == 1:
            text = (
                f"WARNING 1: {name} - stock moving AGAINST you "
                f"({move:+.2f}%)\nPlan: HOLD. Next message comes at "
                f"-{WARN2_PCT:.2f}%.\n"
            )
        else:
            p["warning2"] = record
            text = (
                f"WARNING 2: {name} - stock still moving AGAINST you\n"
                f"Stock {move:+.2f}% from the alert price. Plan: HOLD with the "
                "stoploss. In past tests about half of these still won.\n"
            )

        self.log(watch, f"strategy_warning{level}", t, detail=record)
        self.scanner.emit(
            f"warn{level}-" + watch["id"],
            text
            + f"Option now {price_text(option_price)} ({change:+.1f}% from "
            f"{price_text(p['entry'])}) | STOPLOSS "
            f"{price_text(p['stop'])}\n{way}\n"
            f"{t:%H:%M:%S} IST | ID {watch['id']}",
        )

    def settle(self, watch, t):
        """Apply completed 1-minute option candles in time order."""
        bot, p = self.bot, watch["paper"]
        p["last_candle_try"] = bot.iso(t)

        try:
            bars = self.scanner.api.candles(watch["key"], watch["day"])
        except bot.AuthError:
            raise
        except bot.APIError:
            return

        entry_minute = bot.parse(watch["entered"]).replace(
            second=0, microsecond=0
        )
        after = bot.parse(p["bars_until"]) if p["bars_until"] else entry_minute
        exit_by = bot.parse(p["exit_by"])
        raised = (
            bot.parse(p["confirmed"]["t"]).replace(second=0, microsecond=0)
            if p["confirmed"]
            else None
        )
        half = 1 - p["half_spread"]

        for bar in bars:
            start = bot.parse(bar[0])
            end = start + timedelta(minutes=1)

            if start.date().isoformat() != watch["day"] or start <= after:
                continue
            if end > t:
                break

            o, high, low, c = (bot.num(x) for x in bar[1:5])

            if min(o, high, low, c) <= 0 or high < low:
                continue

            p["bars_until"] = bot.iso(start)

            if start >= exit_by:
                return self.close(watch, "TIME", o * half, start)
            if low <= p["stop"]:
                return self.close(
                    watch, "STOPLOSS", min(p["stop"], o) * half, end
                )

            # A minute before the confirmation still had the first target.
            goal = (
                p["target"]
                if raised is None or start >= raised
                else p["first_target"]
            )
            if high >= goal:
                return self.close(watch, "TARGET", max(goal, o), end)

            p["last_close"] = c

    def close(self, watch, why, price, t):
        bot, p = self.bot, watch["paper"]

        if p["status"] != "OPEN":
            return

        lot, entry = p["lot"], p["entry"]
        price = round(price, 2)
        rs = net_rupees(entry, price, lot)
        p.update(
            status=why,
            exit=price,
            exit_time=bot.iso(t),
            net_rs=round(rs, 2),
            net_pct=round(rs / (entry * lot) * 100, 3),
        )

        # What the other choices would have made (recording only).
        before = lambda e: e and bot.parse(e["t"]) <= t
        other = {}

        for key in ("warning1", "warning2"):
            sold = p[key]["sell_price"] if before(p[key]) else price
            other["sell_at_" + key] = round(net_rupees(entry, sold, lot), 2)

        if before(p["confirmed"]) and p["confirmed"]["buy_price"] < p["target"]:
            other["buy_at_confirmation"] = round(
                net_rupees(p["confirmed"]["buy_price"], price, lot), 2
            )
        if before(p["added"]):
            other["second_lot_8pct_lower"] = round(
                net_rupees(p["added"]["price"], price, lot), 2
            )

        p["other_choices"] = other
        self.log(
            watch, "strategy_exit", t,
            why=why, price=price, net_rs=p["net_rs"], other=other,
        )
        head = {
            "TARGET": "TARGET HIT",
            "STOPLOSS": "STOPLOSS HIT",
            "TIME": "TIME EXIT",
        }[why]
        self.scanner.emit(
            "exit-" + watch["id"],
            f"{head}: SELL {self.name(watch)} AT {price_text(price)}\n"
            f"Bought {price_text(entry)} | 1 lot after charges: "
            f"Rs {rs:+,.0f} ({p['net_pct']:+.1f}%)\n"
            f"{t:%H:%M:%S} IST | PAPER | ID {watch['id']}",
        )

    # ---- daily summary ------------------------------------------------
    def summaries(self, t):
        """Send each day's paper summary once, also after a restart."""
        today = t.date().isoformat()

        for date, day in self.scanner.state["days"].items():
            if not day.get("strategy_on") or day.get("paper_summary"):
                continue
            if date == today and t.time() < SUMMARY_TIME:
                continue

            for w in self.trades(date, "OPEN"):
                self.settle(w, t)

            left = self.trades(date, "OPEN")

            if left and date == today and t.time() < dt_time(16, 10):
                continue
            for w in left:
                w["paper"]["status"] = "NOT_VERIFIED"

            self.scanner.emit("paper-" + date, self.summary_text(date, day))
            day["paper_summary"] = True
            self.scanner.save()

    def summary_text(self, date, day):
        done = ("TARGET", "STOPLOSS", "TIME")
        rows = self.trades(date)
        closed = [w for w in rows if w["paper"]["status"] in done]
        every = [w for w in self.trades() if w["paper"]["status"] in done]

        def line(label, group):
            if not group:
                return f"{label}: no trades"
            wins = sum(w["paper"]["net_rs"] > 0 for w in group)
            rs = sum(w["paper"]["net_rs"] for w in group)
            return (
                f"{label}: {len(group)} trades, {wins} won "
                f"({wins / len(group) * 100:.0f}%), Rs {rs:+,.0f}"
            )

        out = [f"PAPER SUMMARY {date} (1 lot each, after charges)"]

        for w in rows:
            p = w["paper"]
            marks = "".join(
                m
                for m, k in (
                    (" [confirmed]", "confirmed"),
                    (" [warning 1]", "warning1"),
                    (" [warning 2]", "warning2"),
                )
                if p[k]
            )
            result = (
                f"{p['status']} {price_text(p['exit'])} = "
                f"Rs {p['net_rs']:+,.0f}"
                if p["status"] in done
                else "result could not be verified"
            )
            out.append(
                f"{self.bot.parse(w['entered']):%H:%M} {w['strategy']} "
                f"{self.name(w)} {price_text(p['entry'])} -> {result}{marks}"
            )

        for label, group in (("TODAY", closed), ("ALL DAYS SO FAR", every)):
            out += ["", label]
            out += [
                line(rule, [w for w in group if w["strategy"] == rule])
                for rule in ("Z+", "P")
            ]
            out.append(line("Total", group))

        if every:
            out += ["", "IF YOU HAD DONE IT DIFFERENTLY (all days)"]
            plan = sum(w["paper"]["net_rs"] for w in every)
            out.append(f"Followed the plan: Rs {plan:+,.0f}")

            for key, label in (
                ("sell_at_warning1", "Sold at WARNING 1"),
                ("sell_at_warning2", "Sold at WARNING 2"),
            ):
                total = sum(w["paper"]["other_choices"][key] for w in every)
                out.append(f"{label}: Rs {total:+,.0f}")

            for key, label in (
                ("buy_at_confirmation", "Bought only at CONFIRMED"),
                ("second_lot_8pct_lower", "Second lot 8% lower, by itself"),
            ):
                got = [
                    w["paper"]["other_choices"][key]
                    for w in every
                    if key in w["paper"]["other_choices"]
                ]
                out.append(f"{label}: Rs {sum(got):+,.0f} ({len(got)} trades)")

        gaps = day.get("gaps") or []
        out += [
            "",
            "Bot offline today: "
            + (", ".join(f"{a} to {b}" for a, b in gaps) if gaps else "no gaps"),
        ]
        return "\n".join(out)
