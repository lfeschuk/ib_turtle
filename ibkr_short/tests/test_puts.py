"""Tests for the Put Ladder: rules (strike / expiry picking, sizing with carry and the premium cap, the halving
trigger, order price steps, emergency plan, reconciliation), the service in shadow and live mode with a fake broker,
state recovery after a restart, config validation and the margin-guard hook.
Runs with plain python (no TWS, no network):  PYTHONPATH=. python3 tests/test_puts.py
"""
from __future__ import annotations

import asyncio
import math
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live import put_rules as PR  # noqa: E402
from trading_system.live.config import LiveConfig, PutSettings, _apply  # noqa: E402
from trading_system.live.put_journal import PutJournal  # noqa: E402
from trading_system.live.put_service import PutService  # noqa: E402

D0 = date(2026, 11, 17)                      # Tuesday, a trading day (go-live day in these tests)


def fridays(start: date, end: date) -> list:
    out, d = [], start
    while d <= end:
        if d.weekday() == 4:
            out.append(d)
        d += timedelta(days=1)
    return out


EXPS = fridays(date(2026, 11, 20), date(2027, 4, 30))
STRIKES = [float(k) for k in range(400, 800, 5)] + [541.0]


class Notes:
    def __init__(self):
        self.sent = []

    async def send(self, title, body="", priority="default"):
        self.sent.append((title, body, priority))

    def titles(self) -> str:
        return " | ".join(t for t, _, _ in self.sent)


class FakePutBroker:
    """XSP / SPY chains with a default two-sided quote; per-contract quote overrides; an order book whose limit
    orders fill when they reach `fill_level` (None = never)."""

    def __init__(self, now: datetime):
        self._now = now
        self.xsp, self.spy = 735.0, 733.0
        self.chains = {"XSP": {"expirations": list(EXPS), "strikes": sorted(STRIKES), "multiplier": 100.0},
                       "SPY": {"expirations": list(EXPS), "strikes": sorted(STRIKES), "multiplier": 100.0}}
        self.unlisted: set = set()          # (symbol, expiry_iso, strike) that do not exist for that expiry
        self.default_quote = (1.00, 1.20)
        self.quotes: dict = {}              # (symbol, expiry_iso, strike) -> (bid, ask) or None for no quote
        self.settle: dict = {}
        self.positions: list = []
        self.placed: list = []
        self.orders: dict = {}
        self.fill_level = None
        self.quote_calls = 0

    def now(self):
        return self._now

    def today(self):
        return self._now.date()

    def set_now(self, dt):
        self._now = dt

    def is_connected(self):
        return True

    async def connect(self):
        return None

    async def spot(self, ratio_default=1.003):
        return {"price": self.xsp, "source": "fake", "spy": self.spy, "ratio": 1.003}

    async def vix(self):
        return 20.0

    async def chain(self, symbol):
        return self.chains.get(symbol, {})

    async def option(self, symbol, expiry, strike):
        if (symbol, expiry.isoformat(), float(strike)) in self.unlisted:
            raise LookupError(f"{symbol} {expiry} {strike}")
        return (symbol, expiry, float(strike))

    async def option_quote(self, symbol, expiry, strike):
        self.quote_calls += 1
        q = self.quotes.get((symbol, expiry.isoformat(), float(strike)), self.default_quote)
        bid, ask = q if q else (None, None)
        mid = (bid + ask) / 2 if (bid is not None and ask is not None) else None
        return {"bid": bid, "ask": ask, "last": None, "close": None, "mid": mid, "min_tick": 0.01, "conId": 4242}

    async def settle_price(self, symbol, expiry, ratio_default=1.003):
        return self.settle.get((symbol, expiry.isoformat()), (None, ""))

    async def option_positions(self, symbols=("XSP", "SPY")):
        return list(self.positions)

    async def place_limit(self, symbol, expiry, strike, action, qty, price, ref):
        oid = 100 + len(self.placed)
        self.placed.append({"id": oid, "symbol": symbol, "expiry": expiry, "strike": strike, "action": action,
                            "qty": qty, "prices": [price], "ref": ref})
        self.orders[oid] = {"status": "Submitted", "filled": 0, "avg_price": None, "commission": 0.0,
                            "action": action, "qty": qty, "limit": price}
        return oid

    async def modify_limit(self, order_id, price):
        self.orders[order_id]["limit"] = price
        next(p for p in self.placed if p["id"] == order_id)["prices"].append(price)

    async def cancel(self, order_id):
        if self.orders[order_id]["status"] != "Filled":
            self.orders[order_id]["status"] = "Cancelled"

    async def order_status(self, order_id):
        o = self.orders[order_id]
        if o["status"] == "Submitted" and self.fill_level is not None:
            hit = o["limit"] >= self.fill_level - 1e-9 if o["action"] == "BUY" else o["limit"] <= self.fill_level + 1e-9
            if hit:
                o.update(status="Filled", filled=o["qty"], avg_price=o["limit"], commission=1.22 * o["qty"])
        return {k: o[k] for k in ("status", "filled", "avg_price", "commission")}


def at(d: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=mc.NY)


def make(tmp: str, trade: bool = False, nlv: float = 100_000.0, now: datetime | None = None, name: str = "puts.db"):
    cfg = LiveConfig(mode="paper", data_dir=tmp)
    cfg.puts.enabled = True
    cfg.puts.trade = trade
    fb = FakePutBroker(now or at(D0, 10, 0, 5))
    notes = Notes()
    j = PutJournal(Path(tmp) / name)
    box = {"nlv": nlv, "init_margin": 55_000.0, "maint_margin": 33_000.0}

    async def stack():
        return dict(box)

    svc = PutService(cfg, fb, j, notes, stack_fn=stack)

    async def fake_sleep(s):
        fb.set_now(fb.now() + timedelta(seconds=max(1.0, float(s))))

    svc._sleep = fake_sleep
    return cfg, fb, j, notes, svc, box


class PutRulesTests(unittest.TestCase):
    def test_expiry_picking(self):
        # closest to 61 days inside 45..75
        self.assertEqual(PR.pick_expiry(D0, EXPS), date(2027, 1, 15))                    # 59 days (66 is further)
        # a tie goes to the later expiry: 58 and 64 days are both 3 away from 61
        self.assertEqual(PR.pick_expiry(D0, [date(2027, 1, 14), date(2027, 1, 20)]), date(2027, 1, 20))
        # nothing inside the window -> None (44 and 76 days are outside 45..75)
        self.assertIsNone(PR.pick_expiry(D0, [D0 + timedelta(days=44), D0 + timedelta(days=76)]))
        self.assertEqual(PR.pick_expiry(D0, [D0 + timedelta(days=45), D0 + timedelta(days=76)]), D0 + timedelta(days=45))
        # go-live exception: ~30 days inside 25..44
        self.assertEqual(PR.pick_expiry(D0, EXPS, 30, 25, 44), date(2026, 12, 18))       # 31 days

    def test_strike_picking(self):
        self.assertEqual(PR.pick_strike(735.0, STRIKES), 510.0)            # 0.70 x 735 = 514.5 -> 510
        self.assertEqual(PR.pick_strike(730.0, STRIKES), 510.0)            # 511.0 -> 510 (541 is an odd strike)
        self.assertEqual(PR.pick_strike(773.0, STRIKES), 541.0)            # 541.1 -> the listed 541
        self.assertEqual(PR.pick_strike(700.0, [485.0, 495.0, 500.0]), 485.0)   # target 490 not listed -> next below
        self.assertIsNone(PR.pick_strike(700.0, [495.0, 500.0]))                # nothing at or below 490
        self.assertIsNone(PR.pick_strike(500.0, [400.0, 450.0]))           # nothing at or below 350
        self.assertIsNone(PR.pick_strike(float("nan"), STRIKES))
        self.assertEqual(PR.strike_ladder(510.0, STRIKES, 2), [510.0, 515.0, 520.0])
        self.assertEqual(PR.strike_ladder(510.0, STRIKES, 0), [510.0])

    def test_sizing_with_carry_over_12_months(self):
        for nlv in (100_000.0, 150_000.0, 250_000.0):
            carry, total, qtys = 0.0, 0, []
            target = nlv / (100.0 * 735.0)
            for _ in range(12):
                sz = PR.size_batch(nlv, 735.0, carry, ask=1.0)
                self.assertGreaterEqual(sz["qty"], 1)
                self.assertLessEqual(sz["qty"], math.ceil(target) + 1)
                self.assertAlmostEqual(sz["carry"], carry + target - sz["qty"], places=9)
                self.assertTrue(-1.0 <= sz["carry"] < 1.0)
                carry = sz["carry"]
                total += sz["qty"]
                qtys.append(sz["qty"])
            self.assertLess(abs(total - 12 * target), 1.0, (nlv, qtys))      # the average stays at 1.0x NLV
        self.assertEqual([PR.size_batch(100_000.0, 735.0, c)["qty"] for c in (0.0, 0.36, 0.72)], [1, 1, 2])
        # bad data never sizes
        self.assertTrue(PR.size_batch(float("nan"), 735.0, 0.0)["skipped"])
        self.assertTrue(PR.size_batch(100_000.0, 0.0, 0.0)["skipped"])
        # a bad carry cannot buy more than ceil(target) + 1
        self.assertEqual(PR.size_batch(100_000.0, 735.0, 7.5)["qty"], 3)

    def test_premium_cap(self):
        # $100k: one contract above $1,000 (ask > 10.00) breaks the 1% cap -> skipped
        sz = PR.size_batch(100_000.0, 735.0, 0.0, ask=10.50)
        self.assertTrue(sz["skipped"] and sz["cut_by_cap"] and sz["qty"] == 0)
        self.assertEqual(PR.size_batch(100_000.0, 735.0, 0.0, ask=9.90)["qty"], 1)
        # $250k: target 3.40 -> 3 contracts; ask 9.00 -> cap allows floor(2500 / 900) = 2
        sz = PR.size_batch(250_000.0, 735.0, 0.0, ask=9.00)
        self.assertEqual((sz["raw_qty"], sz["qty"], sz["cut_by_cap"], sz["skipped"]), (3, 2, True, False))
        # the shortfall is NOT carried: the carry is the same as without the cap
        self.assertAlmostEqual(sz["carry"], PR.size_batch(250_000.0, 735.0, 0.0, ask=0.5)["carry"], places=12)
        self.assertAlmostEqual(sz["cost_pct_nlv"], 2 * 900.0 / 250_000.0)

    def test_halving_rule_and_trigger(self):
        near = dict(spot=1.04 * 510.0, strike=510.0, bid=3.0, ask=3.4, cost=1.0)
        for qty, sell in ((1, 1), (2, 1), (3, 1), (4, 2), (5, 2)):
            t = PR.evaluate_trigger(qty=qty, halved=False, **near)
            self.assertTrue(t["fire"] and t["rule"] == "near" and t["sell_qty"] == sell, (qty, t))
        self.assertTrue(PR.evaluate_trigger(535.5, 510.0, 1.0, 1.2, 1.0, 2, False)["fire"])      # exactly 1.05 x strike
        self.assertFalse(PR.evaluate_trigger(536.0, 510.0, 1.0, 1.2, 1.0, 2, False)["fire"])
        # rich: mid >= 10 x cost and bid >= 5 x cost
        t = PR.evaluate_trigger(700.0, 510.0, 1.75, 1.95, 0.18, 2, False)
        self.assertTrue(t["fire"] and t["rule"] == "rich" and t["sell_qty"] == 1)
        self.assertFalse(PR.evaluate_trigger(700.0, 510.0, 1.60, 1.90, 0.18, 2, False)["fire"])   # mid 1.75 < 1.80
        # a stale wide quote (0.05 x 5.00, mid 2.52) must not fire: the bid is below 5 x cost
        self.assertFalse(PR.evaluate_trigger(700.0, 510.0, 0.05, 5.00, 0.18, 2, False)["fire"])
        self.assertEqual(PR.evaluate_trigger(520.0, 510.0, 2.0, 2.2, 0.18, 2, False)["rule"], "near+rich")
        # once only, and nothing without contracts
        self.assertFalse(PR.evaluate_trigger(qty=2, halved=True, **near)["fire"])
        self.assertFalse(PR.evaluate_trigger(qty=0, halved=False, **near)["fire"])
        # near needs no option quote; rich needs a two-sided one
        self.assertTrue(PR.evaluate_trigger(520.0, 510.0, None, None, 1.0, 1, False)["fire"])
        self.assertFalse(PR.evaluate_trigger(700.0, 510.0, None, 5.0, 0.18, 1, False)["fire"])

    def test_limit_price_steps(self):
        self.assertEqual([PR.limit_price("BUY", 1.00, 1.20, s) for s in range(5)], [1.10, 1.15, 1.20, 1.20, 1.20])
        self.assertEqual([PR.limit_price("SELL", 1.00, 1.20, s) for s in range(5)], [1.10, 1.05, 1.00, 1.00, 1.00])
        self.assertIsNone(PR.limit_price("SELL", 0.0, 0.05, 0))                # bid 0: do not sell
        self.assertEqual(PR.limit_price("BUY", 0.0, 0.05, 0), 0.03)            # mid 0.025 rounded to the tick
        self.assertIsNone(PR.limit_price("BUY", None, 1.2, 0))
        self.assertLessEqual(PR.limit_price("BUY", 1.11, 1.24, 9), 1.24)       # never above the ask
        self.assertGreaterEqual(PR.limit_price("SELL", 1.11, 1.24, 9), 1.11)   # never below the bid

    def test_emergency_plan(self):
        items = [{"id": "a", "qty": 1, "bid": 1.0, "multiplier": 100.0}, {"id": "b", "qty": 2, "bid": 0.6, "multiplier": 100.0}]
        p = PR.emergency_plan(items, 100_000.0, 5_000.0)                        # worth $220 = 0.22% of NLV
        self.assertEqual(p["sell"], [])
        self.assertIn("not sold", p["reason"])
        crash = [{"id": "a", "qty": 1, "bid": 60.0, "multiplier": 100.0}, {"id": "b", "qty": 2, "bid": 45.0, "multiplier": 100.0}]
        p = PR.emergency_plan(crash, 60_000.0, 7_000.0)                         # b is worth $9,000, a $6,000
        self.assertEqual(p["sell"], [{"id": "b", "qty": 2}])
        p = PR.emergency_plan(crash, 60_000.0, 4_000.0)
        self.assertEqual(p["sell"], [{"id": "b", "qty": 1}])                    # stops once the need is covered
        p = PR.emergency_plan(crash, 60_000.0, 50_000.0)
        self.assertEqual(p["sell"], [{"id": "b", "qty": 2}, {"id": "a", "qty": 1}])
        self.assertEqual(PR.emergency_plan(crash, 60_000.0, 0.0)["sell"], [])

    def test_monthly_schedule(self):
        td = mc.is_trading_day
        self.assertEqual(PR.trading_day_of_month(date(2026, 12, 1), td), 1)
        self.assertEqual(PR.monthly_buy_status(date(2026, 12, 1), "2026-11", 3, td), "due")
        self.assertEqual(PR.monthly_buy_status(date(2026, 12, 4), "2026-11", 3, td), "due")      # 4th trading day
        self.assertEqual(PR.monthly_buy_status(date(2026, 12, 7), "2026-11", 3, td), "late")     # 5th trading day
        self.assertEqual(PR.monthly_buy_status(date(2026, 12, 1), "2026-12", 3, td), "done")
        self.assertEqual(PR.monthly_buy_status(date(2026, 12, 5), "2026-11", 3, td), "wait")     # Saturday

    def test_state_and_reconcile(self):
        st = PR.new_state()
        b = PR.new_batch("2026-12", "live", "XSP", 510.0, "2027-01-29", 3, 1.20, "2026-12-01", commission=3.66)
        st["batches"].append(b)
        self.assertAlmostEqual(PR.cash_flow(st), -363.66)
        got = PR.apply_sale(b, 1, 13.0, "2026-12-10", "rich", True, 1.22)
        self.assertEqual((got, b["qty"], b["halved"], b["status"]), (1300.0, 2, True, "open"))
        payout = PR.settle_expired(b, 480.0, "2027-02-01")                      # (510 - 480) x 2 x 100
        self.assertEqual((payout, b["status"], b["qty"]), (6000.0, "closed", 0))
        self.assertAlmostEqual(PR.cash_flow(st), -360.0 + 1300.0 + 6000.0 - 4.88)
        self.assertEqual(PR.open_batches(st), [])
        self.assertEqual(PR.settle_expired(PR.new_batch("x", "live", "XSP", 510.0, "2027-01-29", 1, 1.0, "d"), 600.0, "d2"), 0.0)
        live = [PR.new_batch("a", "live", "XSP", 510.0, "2027-01-15", 2, 1.0, "d"),
                PR.new_batch("b", "live", "XSP", 505.0, "2026-12-18", 1, 1.0, "d")]
        pos = [{"symbol": "XSP", "expiry": "2027-01-15", "strike": 510.0, "qty": 1.0},
               {"symbol": "SPY", "expiry": "2027-01-15", "strike": 500.0, "qty": 3.0}]
        r = PR.reconcile(live, pos)
        self.assertEqual([x["key"][2] for x in r["missing"]], [505.0])
        self.assertEqual((r["reduced"][0]["state_qty"], r["reduced"][0]["ibkr_qty"]), (2, 1))
        self.assertEqual(r["unknown"][0]["key"], ("SPY", "2027-01-15", 500.0))
        self.assertEqual(r["extra"], [])
        self.assertEqual(PR.reconcile(live[:1], [dict(pos[0], qty=5.0)])["extra"][0]["ibkr_qty"], 5)
        cov = PR.coverage_x([live[0], live[1]], {"XSP": 735.0}, 100_000.0)
        self.assertAlmostEqual(cov, 3 * 100 * 735.0 / 100_000.0)


class PutServiceTests(unittest.TestCase):
    def test_shadow_go_live_restart_trigger_and_monthly_buy(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp)
                self.assertFalse(svc.trading_enabled)
                ran = await svc.tick()                                   # 10:00:05 on the go-live day
                self.assertEqual(ran, ["morning", "buy"])
                st = j.state("virtual")
                ids = [b["id"] for b in st["batches"]]
                self.assertEqual(ids, ["2026-11-golive", "2026-11"])
                g, m = st["batches"]
                self.assertEqual((g["expiry"], g["strike"], g["qty"], g["kind"]), ("2026-12-18", 510.0, 1, "virtual"))
                self.assertEqual((m["expiry"], m["strike"], m["qty"]), ("2027-01-15", 510.0, 1))
                self.assertEqual(g["cost_per_contract"], 1.20)           # shadow fill at the ask
                self.assertAlmostEqual(st["carry"], 2 * (100_000 / 73_500) - 2, places=9)
                self.assertTrue(st["go_live_done"] and st["last_buy_month"] == "2026-11")
                self.assertEqual(fb.placed, [])                          # shadow mode never sends an order
                self.assertIsNone(j.state("live"))
                self.assertEqual(svc.cash_pnl(), 0.0)                    # virtual batches never touch the ledger
                self.assertIn("batch bought [shadow]", notes.titles())
                orders = j.orders()
                self.assertEqual(len(orders), 2)
                self.assertTrue(all(o["status"] == "virtual" and o["vix"] == 20.0 and o["mid_at_send"] == 1.10
                                    for o in orders))

                # restart: a new service on the same journal recovers the state and buys nothing more
                cfg2, fb2, _, notes2, svc2, _ = make(tmp)
                self.assertEqual(await svc2.stage_buy(D0.isoformat()), "done")
                self.assertEqual(len(j.state("virtual")["batches"]), 2)
                self.assertTrue(svc2.has_open_batches())

                # 15:20: nothing near or rich -> hold; then the mark at 15:50
                fb.set_now(at(D0, 15, 20, 5))
                self.assertEqual(await svc.tick(), ["trigger"])
                self.assertTrue(all(not b["halved"] for b in j.state("virtual")["batches"]))
                fb.set_now(at(D0, 15, 50, 5))
                self.assertEqual(await svc.tick(), ["mark"])
                marks = j.marks(D0.isoformat())
                self.assertEqual(len(marks), 2)
                self.assertAlmostEqual(marks[0]["coverage"], 2 * 73_500 / 100_000)
                self.assertAlmostEqual(marks[0]["pct_nlv"], 110.0 / 100_000)

                # next day: spot falls to 1.04 x strike -> 'near' fires for both single-contract batches (sold whole)
                d1 = date(2026, 11, 18)
                fb.xsp = 1.04 * 510.0
                fb.default_quote = (30.0, 33.0)
                fb.set_now(at(d1, 15, 20, 5))
                self.assertIn("trigger", await svc.tick())
                st = j.state("virtual")
                self.assertTrue(all(b["halved"] and b["status"] == "closed" and b["qty"] == 0 for b in st["batches"]))
                self.assertEqual(st["batches"][0]["sold"][0], {"date": "2026-11-18", "qty": 1, "price": 30.0, "why": "near+rich"})
                self.assertIn("trigger sale", notes.titles())
                self.assertAlmostEqual(PR.cash_flow(st), 2 * (3000.0 - 120.0))
                self.assertEqual(fb.placed, [])

                # first trading day of December: one batch, floor(1.36 + 0.72) = 2 contracts, no re-buy before
                fb.xsp, fb.default_quote = 735.0, (1.00, 1.20)
                d2 = date(2026, 12, 1)
                fb.set_now(at(d2, 9, 40))
                self.assertEqual(await svc.tick(), ["morning"])            # nothing before 10:00
                fb.set_now(at(d2, 10, 0, 5))
                self.assertEqual(await svc.tick(), ["buy"])
                st = j.state("virtual")
                dec = st["batches"][-1]
                self.assertEqual((dec["id"], dec["qty"], dec["expiry"]), ("2026-12", 2, "2027-01-29"))
                self.assertAlmostEqual(st["carry"], 3 * (100_000 / 73_500) - 4, places=9)
                self.assertEqual(st["last_buy_month"], "2026-12")
                fb.set_now(at(date(2026, 12, 2), 10, 0, 5))
                await svc.tick()
                self.assertEqual(len(j.state("virtual")["batches"]), 3)   # no second December batch

            asyncio.run(scenario())

    def test_rich_trigger_halves_and_expiry_settles(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp, nlv=250_000.0)
                await svc.tick()
                st = j.state("virtual")
                self.assertEqual([b["qty"] for b in st["batches"]], [3, 3])           # target 3.40, carry 0.40 -> 0.80
                key = ("XSP", "2027-01-15", 510.0)
                fb.quotes[key] = (12.5, 13.5)                                           # mid 13.0 >= 10 x 1.20, bid >= 6.0
                fb.set_now(at(D0, 15, 20, 5))
                await svc.tick()
                st = j.state("virtual")
                g, m = st["batches"]
                self.assertEqual((m["qty"], m["halved"], m["status"]), (2, True, "open"))  # floor(3 / 2) = 1 sold
                self.assertEqual(m["sold"][0]["why"], "rich")
                self.assertEqual((g["qty"], g["halved"]), (3, False))
                # the day after, the halved batch is never sold again even though it is still rich
                d1 = date(2026, 11, 18)
                fb.set_now(at(d1, 15, 20, 5))
                await svc.tick()
                self.assertEqual(j.state("virtual")["batches"][1]["qty"], 2)
                # the go-live batch expires 2026-12-18; XSP settles at 480 -> (510 - 480) x 3 x 100 = $9,000
                fb.settle[("XSP", "2026-12-18")] = (480.0, "XSP index close")
                d3 = date(2026, 12, 21)
                fb.set_now(at(d3, 9, 30))
                self.assertEqual(await svc.tick(), ["morning"])
                g = j.state("virtual")["batches"][0]
                self.assertEqual((g["status"], g["qty"], g["settle"]["payout"]), ("closed", 0, 9000.0))
                self.assertIn("expiry payout", notes.titles())

            asyncio.run(scenario())

    def test_no_quote_steps_up_then_spy_fallback_and_cap_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp)
                # 510 has no quote for either expiry -> one strike up (515); 541-style odd strikes are skipped
                for e in ("2026-12-18", "2027-01-15"):
                    fb.quotes[("XSP", e, 510.0)] = None
                await svc.tick()
                st = j.state("virtual")
                self.assertEqual([b["strike"] for b in st["batches"]], [515.0, 515.0])
                self.assertIn("stepped up", st["batches"][0]["note"])
                self.assertEqual(st["batches"][0]["symbol"], "XSP")

            async def scenario_spy():
                cfg, fb, j, notes, svc, box = make(tmp, name="spy.db")
                for e in ("2026-12-18", "2027-01-15"):
                    for k in (510.0, 515.0, 520.0):
                        fb.quotes[("XSP", e, k)] = None                 # three strikes without a quote -> SPY
                await svc.tick()
                st = j.state("virtual")
                self.assertEqual([b["symbol"] for b in st["batches"]], ["SPY", "SPY"])
                self.assertEqual(st["batches"][0]["strike"], 510.0)      # 0.70 x 733 = 513.1 -> 510
                self.assertIn("SPY FALLBACK", notes.sent[0][1])
                self.assertEqual(notes.sent[0][2], "high")

            async def scenario_unlisted():
                cfg, fb, j, notes, svc, box = make(tmp, name="unl.db")
                fb.xsp = 773.0                                           # 0.70 x 773 = 541.1 -> 541 is in the chain ...
                for e in ("2026-12-18", "2027-01-15"):
                    fb.unlisted.add(("XSP", e, 541.0))                   # ... but not listed for these expiries
                await svc.tick()
                self.assertEqual([b["strike"] for b in j.state("virtual")["batches"]], [540.0, 540.0])

            async def scenario_cap():
                cfg, fb, j, notes, svc, box = make(tmp, name="cap.db")
                fb.default_quote = (10.0, 10.6)                          # $1,060 per contract > 1% of $100k
                self.assertEqual(await svc.tick(), ["morning", "buy"])
                st = j.state("virtual")
                self.assertEqual(st["batches"], [])
                self.assertTrue(st["go_live_done"] and st["last_buy_month"] == "2026-11" and st["cap_month"] == "2026-11")
                self.assertAlmostEqual(st["carry"], 2 * (100_000 / 73_500) - 2, places=9)   # as if bought: no catch-up
                self.assertIn("skipped by the premium cap", notes.titles())
                fb.set_now(at(D0, 15, 50, 5))
                await svc.tick()
                self.assertNotIn("coverage low", notes.titles())         # the cap explains the missing coverage

            asyncio.run(scenario())
            asyncio.run(scenario_spy())
            asyncio.run(scenario_unlisted())
            asyncio.run(scenario_cap())

    def test_no_spot_or_no_ledger_postpones_the_buy(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp)
                fb.xsp = None
                self.assertEqual(await svc.stage_buy(D0.isoformat()), "retry")
                fb.xsp, box["nlv"] = 735.0, None
                self.assertEqual(await svc.stage_buy(D0.isoformat()), "retry")
                self.assertIsNone(j.state("virtual"))
                box["nlv"] = 100_000.0
                self.assertEqual(await svc.stage_buy(D0.isoformat()), "done")
                self.assertEqual(len(j.state("virtual")["batches"]), 2)

            asyncio.run(scenario())

    def test_live_orders_work_from_mid_and_reconcile(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp, trade=True)
                self.assertTrue(svc.trading_enabled and svc.kind == "live")
                fb.fill_level = 1.15                                     # fills once the limit reaches 1.15
                self.assertEqual(await svc.stage_buy(D0.isoformat()), "done")
                self.assertEqual(len(fb.placed), 2)
                for p in fb.placed:
                    self.assertEqual((p["action"], p["qty"], p["ref"], p["prices"]), ("BUY", 1, "pl-buy", [1.10, 1.15]))
                st = j.state("live")
                self.assertEqual([b["cost_per_contract"] for b in st["batches"]], [1.15, 1.15])
                self.assertTrue(all(b["kind"] == "live" and b["conId"] == 4242 for b in st["batches"]))
                self.assertAlmostEqual(svc.cash_pnl(), -2 * (115.0 + 1.22))   # premium and commission: spent cash
                self.assertIsNone(j.state("virtual"))
                o = j.orders()[0]
                self.assertEqual((o["price"], o["mid_at_send"], o["bid"], o["ask"], o["steps"]), (1.15, 1.10, 1.0, 1.2, 1))

                # morning reconcile: IBKR lost one batch and holds a put the state does not know
                fb.positions = [{"symbol": "XSP", "expiry": "2027-01-15", "strike": 510.0, "qty": 1.0},
                                {"symbol": "XSP", "expiry": "2027-03-19", "strike": 450.0, "qty": 2.0}]
                d1 = date(2026, 11, 18)
                fb.set_now(at(d1, 9, 30))
                await svc.tick()
                st = j.state("live")
                self.assertEqual([b["status"] for b in st["batches"]], ["closed", "open"])
                self.assertIn("mismatch", notes.titles())
                body = next(b for t, b, _ in notes.sent if "mismatch" in t)
                self.assertIn("not at IBKR", body)
                self.assertIn("does not know", body)
                n_orders = len(fb.placed)
                fb.set_now(at(d1, 10, 0, 5))
                await svc.tick()
                self.assertEqual(len(fb.placed), n_orders)               # the lost batch is not re-bought

            async def scenario_unfilled():
                cfg, fb, j, notes, svc, box = make(tmp, trade=True, name="unf.db")
                fb.fill_level = None                                     # never fills
                self.assertEqual(await svc.stage_buy(D0.isoformat()), "retry")
                self.assertEqual((j.state("live") or {}).get("batches", []), [])
                self.assertTrue(all(o["status"] == "Cancelled" for o in fb.orders.values()))   # nothing left working
                self.assertEqual(fb.placed[0]["prices"][:3], [1.10, 1.15, 1.20])                # mid -> ask, never above
                self.assertLessEqual(max(fb.placed[0]["prices"]), 1.20)
                self.assertIn("buy not filled", notes.titles())
                self.assertLessEqual(fb.now(), at(D0, 15, 30))

            async def scenario_midday_flip_from_shadow_to_paper():
                # Shadow ran at 10:00; flipping trade=True at 11:00 on the same journal still runs live morning+buy
                _, fb_s, j_s, _, svc_s, _ = make(tmp, trade=False, name="flip.db", now=at(D0, 10, 0, 5))
                self.assertEqual(await svc_s.tick(), ["morning", "buy"])
                self.assertEqual(len(j_s.state("virtual")["batches"]), 2)
                self.assertIsNone(j_s.state("live"))

                _, fb_l, j_l, _, svc_l, _ = make(tmp, trade=True, name="flip.db", now=at(D0, 11, 0, 5))
                fb_l.fill_level = 1.10
                snaps = [{"nlv": 731_000.0, "elv": 731_000.0, "el": 698_000.0},
                         {"nlv": 730_998.78, "elv": 730_888.78, "el": 697_888.78},
                         {"nlv": 730_998.78, "elv": 730_888.78, "el": 697_888.78},
                         {"nlv": 730_997.56, "elv": 730_777.56, "el": 697_777.56}]

                async def msnap():
                    return snaps.pop(0) if snaps else {}

                fb_l.margin_snapshot = msnap
                self.assertEqual(await svc_l.tick(), ["morning", "buy"])
                self.assertEqual(len(fb_l.placed), 2)
                self.assertEqual(len(j_l.state("live")["batches"]), 2)
                self.assertEqual(len(j_l.state("virtual")["batches"]), 2)
                ev = " | ".join(e["message"] for e in j_l.events(limit=20) if e["kind"] == "margin")
                self.assertIn("IBKR NLV 731,000.00 -> 730,998.78", ev)
                self.assertIn("ELV 731,000.00 -> 730,888.78 (-111.22)", ev)

            asyncio.run(scenario())
            asyncio.run(scenario_unfilled())
            asyncio.run(scenario_midday_flip_from_shadow_to_paper())

    def test_emergency_sale_last_resort(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp, trade=True, nlv=250_000.0)
                fb.fill_level = 1.10
                await svc.stage_buy(D0.isoformat())                      # two live batches of 3 contracts
                # normal day: the puts are worth ~$600 = 0.24% of NLV -> never sold, whatever the need
                r = await svc.emergency_sale(20_000.0, 250_000.0, "test")
                self.assertEqual(r["action"], "NONE")
                self.assertEqual(len(fb.placed), 2)
                # crash: bids of 60 and 45 -> worth $31,500; need $10,000 -> most valuable batch first
                fb.quotes[("XSP", "2027-01-15", 510.0)] = (60.0, 66.0)
                fb.quotes[("XSP", "2026-12-18", 510.0)] = (45.0, 50.0)
                fb.fill_level = 63.0                                     # fills at the first limit (mid)
                r = await svc.emergency_sale(10_000.0, 150_000.0, "maintenance 92% with ZAB flat")
                self.assertEqual(r["action"], "SELLING")
                self.assertEqual(r["sell"], [{"id": "2026-11", "qty": 2}])
                self.assertEqual((await svc.emergency_sale(10_000.0, 150_000.0))["action"], "WORKING")
                await svc._emergency_task
                st = j.state("live")
                m = st["batches"][1]
                self.assertEqual((m["qty"], m["halved"], m["sold"][0]["why"]), (1, False, "emergency"))
                self.assertEqual(fb.placed[-1]["ref"], "pl-emergency")
                self.assertIn("EMERGENCY sale", notes.titles())

            async def scenario_shadow():
                cfg, fb, j, notes, svc, box = make(tmp, name="sh.db", nlv=250_000.0)
                await svc.tick()
                fb.default_quote = (60.0, 66.0)
                r = await svc.emergency_sale(10_000.0, 150_000.0, "test")
                self.assertEqual(r["action"], "SHADOW")
                self.assertEqual(fb.placed, [])
                self.assertEqual([b["qty"] for b in j.state("virtual")["batches"]], [3, 3])   # nothing booked
                self.assertIn("emergency sale (not sent)", notes.titles())

            asyncio.run(scenario())
            asyncio.run(scenario_shadow())

    def test_stage_failure_never_escapes_and_gives_up_after_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg, fb, j, notes, svc, box = make(tmp, now=at(D0, 9, 30))

                async def boom(symbols=("XSP", "SPY")):
                    raise RuntimeError("gateway down")

                async def boom_settle(*a, **k):
                    raise RuntimeError("gateway down")

                st = PR.new_state()
                st["batches"].append(PR.new_batch("old", "virtual", "XSP", 510.0, "2026-11-13", 1, 1.0, "2026-10-01"))
                j.save_state("virtual", st)
                fb.settle_price = boom_settle
                for k in range(3):
                    self.assertEqual(await svc.tick(), [])               # the error is contained
                    fb.set_now(fb.now() + timedelta(minutes=6))
                self.assertTrue(svc._done("morning", D0.isoformat()))    # given up for today
                self.assertIn("morning failed", notes.titles())

            asyncio.run(scenario())


class PutConfigAndGuardTests(unittest.TestCase):
    def test_config(self):
        cfg = LiveConfig()
        self.assertFalse(cfg.puts.enabled or cfg.puts.trade)
        cfg.validate()
        offs = {cfg.dux.client_id_offset, cfg.combo.client_id_offset, cfg.zab.client_id_offset, cfg.puts.client_id_offset}
        self.assertEqual(len(offs), 4)
        _apply(cfg, {"puts": {"enabled": True, "trade": False, "buy_window": ["10:00", "15:30"]}})
        cfg.validate()
        self.assertEqual(cfg.puts.buy_window, ("10:00", "15:30"))
        with self.assertRaises(ValueError):
            _apply(LiveConfig(), {"puts": {"no_such_key": 1}})
        bad = (("client_id_offset", 3), ("strike_pct_of_spot", 1.2), ("min_days", 80), ("golive_max_days", 50),
               ("max_premium_pct_nlv", 0.0), ("buy_window", ("09:00", "15:30")), ("buy_window", ("10:00",)),
               ("sell_until_minutes_after_close", 20), ("symbol", "SPX"), ("rich_bid_multiple", 50.0))
        for name, value in bad:
            c = LiveConfig()
            setattr(c.puts, name, value)
            with self.assertRaises(ValueError, msg=f"puts.{name}={value!r} accepted"):
                c.validate()
        self.assertEqual(PutSettings().max_premium_pct_nlv, 0.01)

    def test_margin_guard_hook_and_ledger(self):
        from types import SimpleNamespace

        from test_zab import FakeNotifier, FakeZabBroker
        from trading_system.live.zab_journal import ZabJournal
        from trading_system.live.zab_service import ZabService

        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                cfg = LiveConfig(mode="paper", data_dir=tmp)
                zs = ZabService(cfg, FakeZabBroker("2026-11-16"), ZabJournal(Path(tmp) / "zab.db"), FakeNotifier())
                base = (await zs.unified_stack_margin())["nlv"]
                calls = []

                class Puts:
                    open_ = True

                    def cash_pnl(self):
                        return -640.0

                    def has_open_batches(self):
                        return self.open_

                    async def emergency_sale(self, needed, nlv, reason=""):
                        calls.append((round(needed, 2), nlv, reason))
                        return {"action": "SHADOW", "reason": "x"}

                zs.put_service = Puts()
                # the puts enter the ledger as spent cash only
                self.assertAlmostEqual((await zs.unified_stack_margin())["nlv"], base - 640.0)

                box = {"nlv": 100_000.0, "maint_margin": 50_000.0, "excess_liquidity": 50_000.0}

                async def fake_stack(include_zab=True, quotes_override=None):
                    return dict(box)

                zs.unified_stack_margin = fake_stack
                await zs._puts_last_resort()                              # 50% maintenance: nothing
                self.assertEqual(calls, [])
                box.update(maint_margin=92_000.0, excess_liquidity=8_000.0)
                await zs._puts_last_resort()                              # throttled: at most once a minute
                self.assertEqual(calls, [])
                zs._last_puts_poll = float("-inf")
                await zs._puts_last_resort()
                self.assertEqual(len(calls), 1)
                self.assertAlmostEqual(calls[0][0], round(92_000.0 / 0.86 - 100_000.0, 2))     # back to 86%
                # with ZAB flat the guard poll reaches the hook; an error inside it never breaks the ZAB loop
                zs._last_puts_poll = float("-inf")

                async def broken(needed, nlv, reason=""):
                    raise RuntimeError("boom")

                zs.put_service.emergency_sale = broken
                self.assertEqual((await zs.poll_margin_guard("2026-11-16"))["action"], "FLAT")
                zs.put_service.open_ = False
                zs._last_puts_poll = float("-inf")
                await zs._puts_last_resort()
                self.assertEqual(len(calls), 1)

            asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
