"""Tests for ZAB intraday noise-area breakout rules, journal, service, and unified $100k stack integration."""
from __future__ import annotations

import asyncio
import math
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from trading_system.live import market_calendar as mc
from trading_system.live import zab_rules as ZR
from trading_system.live.broker import AccountInfo, PositionInfo, role_for_ref
from trading_system.live.combo_journal import ComboJournal
from trading_system.live.combo_service import ComboService
from trading_system.live.config import LiveConfig
from trading_system.live.zab_journal import ZabJournal
from trading_system.live.zab_service import ZabService


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, title: str, body: str, priority: str = "default") -> None:
        self.sent.append((title, body, priority))


class FakeZabBroker:
    def __init__(self, day_str: str = "2026-11-16"):
        self.day_str = day_str
        self._connected = True
        self.link_lost_since = None
        self.positions_list = [PositionInfo("TQQQ", 206.0, 75.0, 80.0, 1030.0)]  # Golden's 206 TQQQ shares
        self.quotes_map = {
            "QQQ": {"bid": 510.0, "ask": 510.05, "last": 510.02, "close": 500.0, "price": 510.02},
            "TQQQ": {"bid": 80.0, "ask": 80.04, "last": 80.02, "close": 76.0, "price": 80.02},
            "SQQQ": {"bid": 25.0, "ask": 25.02, "last": 25.01, "close": 26.5, "price": 25.01},
        }
        self.bars_today = []
        self.orders_sent = []
        self.moc_sent = []
        self.mkt_sent = []
        self.now_dt = datetime(2026, 11, 16, 10, 0, 15, tzinfo=mc.NY)
        self.limit_fill_fraction = 1.0   # < 1: marketable limit SELLs fill only this part (the rest is cancelled)
        self.progress = {}               # order id -> {"filled", "avg_price", "working"} as ZabBroker.order_progress
        self.margin_tags = {
            "NetLiquidation": 734_000.0,
            "InitMarginReq": 68_000.0,
            "MaintMarginReq": 55_000.0,
            "ExcessLiquidity": 679_000.0,
            "LookAheadMaintMarginReq": 55_000.0,
        }

    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    def today(self) -> date:
        return date.fromisoformat(self.day_str)

    def now(self) -> datetime:
        return self.now_dt

    async def positions(self) -> list:
        return list(self.positions_list)

    async def account_margin_tags(self) -> dict:
        return dict(self.margin_tags)

    def _move(self, symbol: str, delta: float, px: float) -> None:
        for idx, p in enumerate(self.positions_list):
            if p.symbol == symbol:
                self.positions_list[idx] = PositionInfo(symbol, p.shares + delta, p.avg_cost, px, 0.0)
                return
        if delta != 0:
            self.positions_list.append(PositionInfo(symbol, float(delta), px, px, 0.0))

    async def order_progress(self, order_id: int) -> dict:
        d = self.progress.get(int(order_id), {"filled": 0.0, "avg_price": None, "working": False})
        return {"order_id": int(order_id), "commission": 0.0, "status": "", **d}

    async def zab_fills_with_orders(self) -> list:
        return []

    async def quote(self, symbol: str) -> dict:
        return dict(self.quotes_map.get(symbol, {}))

    async def quotes(self, symbols: list[str]) -> dict:
        return {s: dict(self.quotes_map.get(s, {})) for s in symbols}

    async def whatif_margin_rate(self, symbol: str, ref_price: float | None = None, default_rate: float = 0.75) -> float:
        return 0.75

    async def minute_bars_today(self, symbol: str = "QQQ") -> list:
        return list(self.bars_today)

    async def backfill_sessions(self, symbol: str = "QQQ", duration_str: str = "25 D", checkpoints=ZR.DEFAULT_CHECKPOINTS):
        out = {}
        for i in range(1, 16):
            d_iso = f"2026-10-{10 + i:02d}"
            cks = {ck: 500.0 * (1.0 + 0.004) for ck in checkpoints}  # 40 bps average move
            out[d_iso] = {"open_px": 500.0, "close_px": 501.0, "ck_closes": cks}
        return out

    async def place_marketable_limit(self, symbol: str, action: str, qty: int, ref_price: float,
                                     limit_offset_pct: float = 0.10, order_ref: str = "zb-entry") -> dict:
        self.orders_sent.append((symbol, action, qty, ref_price, order_ref))
        filled = qty if action == "BUY" else int(qty * self.limit_fill_fraction)
        # Update fake broker position
        self._move(symbol, filled if action == "BUY" else -filled, ref_price)
        oid = len(self.orders_sent)
        self.progress[oid] = {"filled": float(filled), "avg_price": ref_price if filled else None, "working": False}
        return {"order_id": oid, "status": "Filled" if filled == qty else "Cancelled", "filled": filled,
                "avg_price": ref_price, "limit_price": ref_price}

    async def place_moc_sell(self, symbol: str, qty: int) -> dict:
        self.moc_sent.append((symbol, qty))
        oid = 900 + len(self.moc_sent)
        self.progress[oid] = {"filled": 0.0, "avg_price": None, "working": True}
        return {"order_id": oid, "status": "Submitted", "qty": qty}

    def close_auction(self, order_id: int, symbol: str, qty: int, price: float | None) -> None:
        """The MOC `order_id` fills `qty` at `price`, or (price None) ends cancelled and unfilled."""
        if price is None:
            self.progress[order_id] = {"filled": 0.0, "avg_price": None, "working": False}
            return
        self._move(symbol, -qty, price)
        self.progress[order_id] = {"filled": float(qty), "avg_price": price, "working": False}

    async def place_market_sell(self, symbol: str, qty: int, order_ref: str = "zb-guard") -> dict:
        self.mkt_sent.append((symbol, qty, order_ref))
        oid = 800 + len(self.mkt_sent)
        px = self.quotes_map[symbol]["bid"]
        self._move(symbol, -qty, px)
        self.progress[oid] = {"filled": float(qty), "avg_price": px, "working": False}
        return {"order_id": oid, "status": "Filled", "filled": qty, "avg_price": px}

    async def cancel_zab_orders(self, symbol=None) -> int:
        return 0

    async def zab_fills_today(self) -> list:
        return []


class ZabTests(unittest.TestCase):
    def test_order_refs_mapped(self):
        self.assertEqual(role_for_ref("zb-entry"), "zab-entry")
        self.assertEqual(role_for_ref("zb-exit"), "zab-exit")
        self.assertEqual(role_for_ref("zb-trim"), "zab-trim")
        self.assertEqual(role_for_ref("zb-moc"), "zab-moc")
        self.assertEqual(role_for_ref("zb-guard"), "zab-guard")

    def test_signal_rules_and_same_direction_hold(self):
        # Open = 500, PrevClose = 502, sigma = 0.005 -> UB = 502 * 1.005 = 504.51, LB = 500 * 0.995 = 497.50
        ev_long = ZR.evaluate_checkpoint("FLAT", qqq_price=505.0, open_d=500.0, prev_close_d=502.0,
                                         sigma_k=0.005, vwap_k=503.0, allow_entry=True)
        self.assertEqual(ev_long["enter"], "LONG")
        self.assertEqual(ev_long["pos_after"], "LONG")

        # Same-direction hold: if pos == LONG and UB (504.51) < P (505.0) < VWAP (505.5), exit and long entry both trigger -> HOLD
        ev_hold = ZR.evaluate_checkpoint("LONG", qqq_price=505.0, open_d=500.0, prev_close_d=502.0,
                                         sigma_k=0.005, vwap_k=505.5, allow_entry=True)
        self.assertFalse(ev_hold["exit"])
        self.assertIsNone(ev_hold["enter"])
        self.assertEqual(ev_hold["pos_after"], "LONG")
        self.assertEqual(ev_hold["action"], "HOLD_SAME_DIR")

        # At 15:30 (allow_entry=False), P < VWAP exits LONG without re-entering
        ev_1530 = ZR.evaluate_checkpoint("LONG", qqq_price=505.0, open_d=500.0, prev_close_d=502.0,
                                         sigma_k=0.005, vwap_k=505.5, allow_entry=False)
        self.assertTrue(ev_1530["exit"])
        self.assertIsNone(ev_1530["enter"])
        self.assertEqual(ev_1530["pos_after"], "FLAT")

    def test_sizing_formula_and_guard(self):
        # NLV = $100k, IM = $67.7k (67.7%), MM = $55k (55%), m = 0.75, ask = $80
        # room_init = (90k - 67.7k)/0.75 = $29,733.33 -> 371 shares ($29,680 = 29.68% NLV)
        sz = ZR.size_zab_entry(nlv=100_000.0, init_margin_req=67_700.0, maint_margin_req=55_000.0,
                               margin_rate=0.75, ask_price=80.0)
        self.assertEqual(sz["shares"], 371)
        self.assertAlmostEqual(sz["pct_nlv"], 0.2968, places=4)

        # Guard: maint = 89% -> TRIM down to 86%
        g_trim = ZR.evaluate_margin_guard(nlv=100_000.0, maint_margin_req=89_000.0, excess_liquidity=11_000.0,
                                          lookahead_maint_req=89_000.0, margin_rate=0.75, zab_shares=371, zab_price=80.0)
        self.assertEqual(g_trim["action"], "TRIM")
        self.assertEqual(g_trim["sell_shares"], 50)  # (3,000 / 0.75) / 80 = 50 shares

        # Guard: maint = 96% -> EJECT_ALL
        g_ej = ZR.evaluate_margin_guard(nlv=100_000.0, maint_margin_req=96_000.0, excess_liquidity=4_000.0,
                                        lookahead_maint_req=96_000.0, margin_rate=0.75, zab_shares=321, zab_price=80.0)
        self.assertEqual(g_ej["action"], "EJECT_ALL")
        self.assertEqual(g_ej["sell_shares"], 321)

    def test_service_unified_100k_and_golden_tqqq_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            cfg.combo.enabled = True
            cfg.combo.cc_enabled = True
            cfg.combo.golden_weight = 0.50
            cfg.combo.cc_weight = 0.50
            cfg.combo.threep_dose = 0.35
            cfg.combo.regt_max_util = 0.75
            cfg.zab.enabled = True
            cfg.zab.trade = True

            cj = ComboJournal(p / "combo-paper.db")
            cj.cash_flow("2026-11-13", "deposit", 100_000.0, "init")
            # Book 206 shares of Golden TQQQ at $75 ($15,450)
            cj.book_fill("e1", "2026-11-13", "TQQQ", "golden", "BUY", 206.0, 75.0, 0.0, "real", "cb-golden-TQQQ")
            cj.set_json("marks", {"TQQQ": 80.0})

            zj = ZabJournal(p / "zab-paper.db")
            zb = FakeZabBroker("2026-11-16")
            notif = FakeNotifier()

            combo_svc = ComboService(cfg, SimpleNamespace(), cj, notif, zab_shares_fn=zj.open_shares_by_symbol)
            zab_svc = ZabService(cfg, zb, zj, notif, combo_service=combo_svc)

            # Build 09:30..09:59 QQQ bars breaking above UB (open=500, prev_close=501, sigma=0.004 -> UB=503.004, px=506)
            zb.bars_today = [
                ZR.QQQMinuteBar(570 + m, 500.0 if m == 0 else 505.0, 506.5, 500.0, 506.0, 100_000.0)
                for m in range(30)
            ]

            async def scenario():
                await zab_svc.stage_morning("2026-11-16")
                res = await zab_svc.stage_checkpoint("2026-11-16", "10:00")
                self.assertEqual(res["action"], "ENTER_LONG")
                self.assertGreater(res["shares"], 0)
                zab_sh = res["shares"]

                # Verify Golden's 206 TQQQ shares are protected even if someone requests selling 10,000 shares
                safe_sh = await zab_svc._safe_sellable_zab_shares("TQQQ", 10_000)
                self.assertEqual(safe_sh, zab_sh)

                # Trim for Dux priority ($3,000 margin needed)
                trimmed = await zab_svc.trim_for_margin("2026-11-16", 3_000.0, reason="dux_priority")
                self.assertGreater(trimmed, 0)

                # MOC exit at 15:49 sends only remaining ZAB shares, leaving Golden's 206 TQQQ untouched
                moc = await zab_svc.stage_moc_exit("2026-11-16")
                self.assertEqual(moc["status"], "moc_sent")
                self.assertEqual(moc["shares"], zab_sh - trimmed)

            asyncio.run(scenario())

    def _zab_only(self, tmp: str):
        """A ZAB service with real orders on a fake broker, no other sleeve, long TQQQ after the 10:00 checkpoint."""
        cfg = LiveConfig(mode="paper", data_dir=tmp)
        cfg.zab.enabled = True
        cfg.zab.trade = True
        zj = ZabJournal(Path(tmp) / "zab-paper.db")
        zb = FakeZabBroker("2026-11-16")
        zb.positions_list = []
        notif = FakeNotifier()
        svc = ZabService(cfg, zb, zj, notif)
        zb.bars_today = [
            ZR.QQQMinuteBar(570 + m, 500.0 if m == 0 else 505.0, 506.5, 500.0, 506.0, 100_000.0)
            for m in range(30)
        ]
        return cfg, zj, zb, notif, svc

    def test_partial_exit_books_real_fill_and_forces_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)

            async def scenario():
                await svc.stage_morning("2026-11-16")
                res = await svc.stage_checkpoint("2026-11-16", "10:00")
                self.assertEqual(res["action"], "ENTER_LONG")
                sh = res["shares"]
                self.assertEqual(len(notif.sent), 0)                  # a clean entry raises no position check
                active = zj.active_trade("2026-11-16")
                zb.limit_fill_fraction = 0.4                          # the limit exit fills 40%
                zb.quotes_map["TQQQ"] = {"bid": 81.0, "ask": 81.04, "last": 81.02, "close": 76.0, "price": 81.02}
                await svc._close_active_position("2026-11-16", active, reason="ckpt_10:30:test")
                first = int(sh * 0.4)
                # the limit booked what it filled; the rest went out at market at once, with ZAB's own reference
                self.assertEqual(zb.mkt_sent, [("TQQQ", sh - first, "zb-guard")])
                tr = zj.trade(active["id"])
                self.assertEqual((tr["status"], tr["remaining_shares"]), ("closed", 0))
                self.assertAlmostEqual(tr["realized_pnl"], sh * (81.0 - active["entry_px"]), places=6)
                self.assertEqual(sum(p.shares for p in zb.positions_list if p.symbol == "TQQQ"), 0)
                forced = [n for n in notif.sent if n[0] == "ZAB position check"]
                self.assertEqual(len(forced), 1)
                self.assertEqual(forced[0][2], "high")
                self.assertIn(f"FORCED CLOSE: sold {sh - first} of {sh - first} TQQQ", forced[0][1])
                out = await svc.stage_reconcile("2026-11-16")
                self.assertEqual(out["position_issues"], 1)
                self.assertIn("FORCED CLOSE", zj.events(1)[0]["message"])   # the daily summary names it

            asyncio.run(scenario())

    def test_disaster_stop_rule_and_schedule(self):
        self.assertFalse(ZR.evaluate_disaster_stop(80.0, 72.5, 0.10)["hit"])          # -9.4%
        hit = ZR.evaluate_disaster_stop(80.0, 72.0, 0.10)                              # -10.0% exactly
        self.assertTrue(hit["hit"])
        self.assertAlmostEqual(hit["loss"], 0.10)
        self.assertTrue(ZR.evaluate_disaster_stop(80.0, 60.0, 0.10)["hit"])
        self.assertFalse(ZR.evaluate_disaster_stop(80.0, 60.0, 0.0)["hit"])            # 0 = off
        for bad in (None, float("nan"), 0.0, -1.0):
            self.assertFalse(ZR.evaluate_disaster_stop(80.0, bad, 0.10)["hit"])        # no price never triggers
            self.assertFalse(ZR.evaluate_disaster_stop(bad, 60.0, 0.10)["hit"])
        m = ZR.hm_to_minute
        # every 5 minutes between the open and the close, not at the half-hour checkpoints
        self.assertIsNone(ZR.disaster_stop_slot(m("09:30")))
        self.assertIsNone(ZR.disaster_stop_slot(m("09:34")))
        self.assertIsNotNone(ZR.disaster_stop_slot(m("09:35")))
        self.assertIsNone(ZR.disaster_stop_slot(m("10:00")))
        self.assertIsNone(ZR.disaster_stop_slot(m("10:04")))                           # still the 10:00 mark
        self.assertEqual(ZR.disaster_stop_slot(m("10:05")), ZR.disaster_stop_slot(m("10:09")))
        self.assertNotEqual(ZR.disaster_stop_slot(m("10:05")), ZR.disaster_stop_slot(m("10:10")))
        self.assertIsNone(ZR.disaster_stop_slot(m("15:30")))
        self.assertIsNotNone(ZR.disaster_stop_slot(m("15:45")))
        self.assertIsNotNone(ZR.disaster_stop_slot(m("15:55")))
        self.assertIsNone(ZR.disaster_stop_slot(m("16:00")))
        marks = {ZR.disaster_stop_slot(x) for x in range(m("09:30"), m("16:00"))} - {None}
        self.assertEqual(len(marks), 77 - 12)                # 77 five-minute marks 09:35..15:55, less 12 checkpoints
        # 13:00 close: 12:30 is the last checkpoint, 12:35..12:55 are checked, nothing from 13:00
        self.assertIsNone(ZR.disaster_stop_slot(m("12:30"), close_minute=780))
        self.assertIsNotNone(ZR.disaster_stop_slot(m("12:55"), close_minute=780))
        self.assertIsNone(ZR.disaster_stop_slot(m("13:00"), close_minute=780))
        cfg = LiveConfig(mode="paper")
        self.assertEqual((cfg.zab.disaster_stop_pct, cfg.zab.disaster_stop_check_minutes), (0.10, 5))
        cfg.zab.disaster_stop_pct = 0.0
        cfg.validate()                                       # off is allowed
        cfg.zab.disaster_stop_pct = 0.005
        with self.assertRaises(ValueError):
            cfg.validate()

    def test_disaster_stop_sells_at_market_and_blocks_reentry(self):
        asyncio.set_event_loop(asyncio.new_event_loop())
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            day = "2026-11-16"

            async def scenario():
                await svc.stage_morning(day)
                res = await svc.stage_checkpoint(day, "10:00")
                self.assertEqual(res["action"], "ENTER_LONG")
                sh = res["shares"]
                entry = zj.active_trade(day)["entry_px"]
                self.assertAlmostEqual(entry, 80.04)

                # -5%: holds
                zb.quotes_map["TQQQ"] = {"bid": 76.0, "ask": 76.04, "last": 76.02, "close": 76.0, "price": 76.02}
                out = await svc.poll_disaster_stop(day)
                self.assertEqual(out["action"], "HOLD")
                self.assertEqual(zb.mkt_sent, [])

                # no usable price (yesterday's close only): nothing is sold, a warning is logged
                zb.quotes_map["TQQQ"] = {"bid": None, "ask": None, "last": None, "close": 60.0, "price": 60.0}
                out = await svc.poll_disaster_stop(day)
                self.assertEqual(out["action"], "NO_PRICE")
                self.assertEqual(zb.mkt_sent, [])
                self.assertIn("could not be checked", zj.events(1)[0]["message"])

                # -10.5%: everything is sold at market, once
                zb.quotes_map["TQQQ"] = {"bid": 71.6, "ask": 71.7, "last": 71.65, "close": 76.0, "price": 71.65}
                out = await svc.poll_disaster_stop(day)
                self.assertEqual(out["action"], "STOP")
                self.assertEqual(zb.mkt_sent, [("TQQQ", sh, "zb-guard")])
                tr = zj.trades(day=day)[0]
                self.assertEqual((tr["status"], tr["remaining_shares"]), ("closed", 0))
                self.assertTrue(str(tr["exit_reason"]).startswith("disaster_stop:"))
                self.assertAlmostEqual(tr["realized_pnl"], sh * (71.6 - entry), places=6)   # booked at the real fill
                self.assertAlmostEqual(out["pnl"], sh * (71.6 - entry), places=6)
                sent = [n for n in notif.sent if n[0] == "ZAB disaster stop"]
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][2], "high")
                self.assertEqual((await svc.poll_disaster_stop(day))["action"], "FLAT")
                self.assertEqual(len(zb.mkt_sent), 1)

                # no new ZAB trade that day, although the 10:30 signal is still long
                self.assertTrue(svc._guard_halted(day))
                zb.bars_today = [ZR.QQQMinuteBar(570 + m, 500.0 if m == 0 else 505.0, 506.5, 500.0, 506.0, 100_000.0)
                                 for m in range(60)]
                buys_before = len([o for o in zb.orders_sent if o[1] == "BUY"])
                res2 = await svc.stage_checkpoint(day, "10:30")
                self.assertEqual(res2["pos_after"], "FLAT")
                self.assertEqual(len([o for o in zb.orders_sent if o[1] == "BUY"]), buys_before)

            asyncio.get_event_loop().run_until_complete(scenario())

    def test_disaster_stop_runs_once_per_mark_from_the_tick_loop(self):
        asyncio.set_event_loop(asyncio.new_event_loop())
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            day = "2026-11-16"
            calls = []
            real = svc.poll_disaster_stop

            async def counted(d):
                calls.append(zb.now_dt.strftime("%H:%M:%S"))
                return await real(d)

            svc.poll_disaster_stop = counted

            async def scenario():
                await svc.stage_morning(day)
                svc._mark("morning", day)
                await svc.stage_checkpoint(day, "10:00")
                svc._mark("ckpt:10:00", day)
                sh = zj.active_trade(day)["remaining_shares"]
                zb.quotes_map["TQQQ"] = {"bid": 70.0, "ask": 70.1, "last": 70.05, "close": 76.0, "price": 70.05}
                for hh, mm, ss in ((10, 2, 0), (10, 4, 58)):          # still the 10:00 checkpoint's mark: no check
                    zb.now_dt = datetime(2026, 11, 16, hh, mm, ss, tzinfo=mc.NY)
                    await svc.tick()
                self.assertEqual(calls, [])
                self.assertEqual(zb.mkt_sent, [])
                for hh, mm, ss in ((10, 5, 1), (10, 5, 3), (10, 9, 59)):   # the 10:05 mark: checked once
                    zb.now_dt = datetime(2026, 11, 16, hh, mm, ss, tzinfo=mc.NY)
                    await svc.tick()
                self.assertEqual(calls, ["10:05:01"])
                self.assertEqual(zb.mkt_sent, [("TQQQ", sh, "zb-guard")])
                zb.now_dt = datetime(2026, 11, 16, 10, 10, 1, tzinfo=mc.NY)
                await svc.tick()
                self.assertEqual(calls, ["10:05:01", "10:10:01"])     # next mark: checked again, already flat
                self.assertEqual(len(zb.mkt_sent), 1)

                cfg.zab.disaster_stop_pct = 0.0                        # off: the tick loop never calls it
                zb.now_dt = datetime(2026, 11, 16, 10, 15, 1, tzinfo=mc.NY)
                await svc.tick()
                self.assertEqual(len(calls), 2)

            asyncio.get_event_loop().run_until_complete(scenario())

    def test_margin_guards_fail_closed(self):
        """No answer about the account's margin means no new risk, and after a minute no ZAB position."""
        asyncio.set_event_loop(asyncio.new_event_loop())
        from trading_system.live.broker import IBKRBroker

        class Ib:
            def __init__(self, answer):
                self.answer = answer

            async def whatIfOrderAsync(self, contract, order):
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer

        order = SimpleNamespace(parentId=0, ocaGroup="", transmit=True, orderType="LMT", action="SELL", totalQuantity=100,
                                lmtPrice=10.0)
        contract = SimpleNamespace(symbol="XYZ")
        good = SimpleNamespace(initMarginBefore="40000", initMarginAfter="41000", maintMarginBefore="30000",
                               maintMarginAfter="30500", equityWithLoanBefore="100000", equityWithLoanAfter="100000")

        async def check(answer, fail_closed=True):
            b = IBKRBroker.__new__(IBKRBroker)
            b.cfg = LiveConfig(mode="paper")
            b.cfg.whatif_fail_closed = fail_closed
            b.ib, b.diag, b.account_id = Ib(answer), None, "DU1"
            return await b.whatif_margin_check(contract, order, is_short=False)

        loop = asyncio.get_event_loop()
        self.assertTrue(LiveConfig().whatif_fail_closed)
        ok = loop.run_until_complete(check(good))
        self.assertEqual((ok["ok"], ok["scale"]), (True, 1.0))                       # a real answer: unchanged
        for bad in (TimeoutError("x"), None, SimpleNamespace(initMarginAfter="41000"),
                    SimpleNamespace(equityWithLoanAfter="100000")):
            r = loop.run_until_complete(check(bad))
            self.assertEqual((r["ok"], r["scale"]), (False, 0.0), bad)               # no answer: entry blocked
            self.assertIn("margin check unavailable", r["reason"])
            r_old = loop.run_until_complete(check(bad, fail_closed=False))
            self.assertEqual((r_old["ok"], r_old["scale"]), (True, 1.0))             # the old behaviour, by setting

        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            day = "2026-11-16"
            good_tags = zb.account_margin_tags

            async def no_tags():
                raise ConnectionError("account summary timed out")

            async def scenario():
                await svc.stage_morning(day)
                # 1. the account cannot be read at the checkpoint: no entry, no order
                zb.account_margin_tags = no_tags
                res = await svc.stage_checkpoint(day, "10:00")
                self.assertEqual((res["action"], res["pos_after"]), ("SKIP_LONG", "FLAT"))
                self.assertEqual(zb.orders_sent, [])
                self.assertIn("unreadable", zj.checkpoints(day)[-1]["reason"])
                # 2. readable again: the entry goes through
                zb.account_margin_tags = good_tags
                zb.bars_today = [ZR.QQQMinuteBar(570 + m, 500.0 if m == 0 else 505.0, 506.5, 500.0, 506.0, 100_000.0)
                                 for m in range(60)]
                res = await svc.stage_checkpoint(day, "10:30")
                self.assertEqual(res["action"], "ENTER_LONG")
                sh = res["shares"]
                self.assertEqual((await svc.poll_margin_guard(day))["action"], "NONE")
                self.assertIsNone(svc._margin_blind_since)
                # 3. unreadable while ZAB holds shares: a warning first, the sale after 60 seconds without a reading
                zb.account_margin_tags = no_tags
                g = await svc.poll_margin_guard(day)
                self.assertNotEqual(g.get("action"), "EJECT_BLIND")
                self.assertEqual(zb.mkt_sent, [])
                self.assertIsNotNone(svc._margin_blind_since)
                zb.account_margin_tags = good_tags                      # one good reading resets the clock
                await svc.poll_margin_guard(day)
                self.assertIsNone(svc._margin_blind_since)
                zb.account_margin_tags = no_tags
                await svc.poll_margin_guard(day)
                svc._margin_blind_since -= 61.0                         # a minute later, still unreadable
                g = await svc.poll_margin_guard(day)
                self.assertEqual(g["action"], "EJECT_BLIND")
                self.assertEqual(zb.mkt_sent, [("TQQQ", sh, "zb-guard")])
                self.assertTrue(svc._guard_halted(day))
                self.assertEqual([n[2] for n in notif.sent if n[0] == "ZAB Margin Guard BLIND"], ["high"])
                self.assertIsNone(zj.active_trade(day))

            loop.run_until_complete(scenario())

        # margin_blind_eject_seconds = 0: entries stay blocked, but shares are never sold for this reason
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            cfg.zab.margin_blind_eject_seconds = 0

            async def scenario2():
                await svc.stage_morning("2026-11-16")
                await svc.stage_checkpoint("2026-11-16", "10:00")

                async def no_tags():
                    raise ConnectionError("x")

                zb.account_margin_tags = no_tags
                await svc.poll_margin_guard("2026-11-16")
                svc._margin_blind_since -= 3600.0
                g = await svc.poll_margin_guard("2026-11-16")
                self.assertNotEqual(g.get("action"), "EJECT_BLIND")
                self.assertEqual(zb.mkt_sent, [])

            loop.run_until_complete(scenario2())

    def _with_broker_stop(self, zb):
        """Give the fake broker the two calls the resting stop needs, and a way to make the stop fire at IBKR."""
        zb.stops, zb.cancels, zb.cancel_ok = [], [], True

        async def place_stop_sell(symbol, qty, stop_price, order_ref="zb-stop"):
            oid = 700 + len(zb.stops) + 1
            zb.stops.append({"order_id": oid, "symbol": symbol, "qty": int(qty), "stop": float(stop_price), "ref": order_ref})
            zb.progress[oid] = {"filled": 0.0, "avg_price": None, "working": True}
            return {"order_id": oid, "status": "PreSubmitted", "qty": int(qty), "stop_price": float(stop_price)}

        async def cancel_order(order_id):
            zb.cancels.append(int(order_id))
            if not zb.cancel_ok:
                return False
            if zb.progress[int(order_id)]["working"]:
                zb.progress[int(order_id)] = dict(zb.progress[int(order_id)], working=False)
            return True

        def fire(order_id, price):
            st = next(x for x in zb.stops if x["order_id"] == order_id)
            zb._move(st["symbol"], -st["qty"], price)
            zb.progress[order_id] = {"filled": float(st["qty"]), "avg_price": price, "working": False}

        zb.place_stop_sell, zb.cancel_order, zb.fire_stop = place_stop_sell, cancel_order, fire

    def test_broker_stop_rests_at_ibkr_and_is_never_sold_twice(self):
        asyncio.set_event_loop(asyncio.new_event_loop())
        loop = asyncio.get_event_loop()
        day = "2026-11-16"
        self.assertEqual(role_for_ref("zb-stop"), "zab-stop")
        self.assertEqual(LiveConfig().zab.broker_stop_pct, 0.10)

        # 1. placed at the entry; cancelled before the bot's own exit; the exit sells every share once
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            self._with_broker_stop(zb)

            async def scenario():
                await svc.stage_morning(day)
                res = await svc.stage_checkpoint(day, "10:00")
                sh = res["shares"]
                self.assertEqual(len(zb.stops), 1)
                st = zb.stops[0]
                self.assertEqual((st["symbol"], st["qty"], st["ref"]), ("TQQQ", sh, "zb-stop"))
                self.assertAlmostEqual(st["stop"], 72.03)                      # 80.04 entry, 10% lower, rounded down
                await svc._watch_resting_stop(day)
                self.assertEqual(len(zb.stops), 1)                             # one stop per trade, not one per loop
                self.assertEqual(await svc._safe_sellable_zab_shares("TQQQ", 10_000), sh)   # it does not block the bot's sales
                active = zj.active_trade(day)
                await svc._close_active_position(day, active, reason="ckpt_10:30:test")
                self.assertEqual(zb.cancels, [st["order_id"]])                 # the stop came off first
                sells = [o for o in zb.orders_sent if o[1] == "SELL"]
                self.assertEqual([(o[0], o[2]) for o in sells], [("TQQQ", sh)])
                self.assertEqual(sum(p.shares for p in zb.positions_list if p.symbol == "TQQQ"), 0)
                self.assertIsNone(svc._resting_stop(active["id"]))
                await svc._watch_resting_stop(day)
                self.assertEqual(len(zb.stops), 1)                             # flat: no new stop
                # the statistics file has the checkpoint's line: IBKR's figures next to the bot's
                import json as _json
                rows = [_json.loads(x) for x in (Path(tmp) / "zab-margin-paper.jsonl").read_text().splitlines()]
                self.assertTrue(rows[0]["context"].startswith("ckpt:10:00"))
                self.assertEqual((rows[0]["account_ok"], rows[0]["acct_maint"], rows[0]["zab_shares"]), (True, 55_000.0, sh))
                self.assertAlmostEqual(rows[0]["acct_maint_pct"], 55_000.0 / 734_000.0, places=4)

            loop.run_until_complete(scenario())

        # 2. the stop fires at IBKR (the bot may have been down): booked at the real fill, no re-entry, one alert
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            self._with_broker_stop(zb)

            async def scenario2():
                await svc.stage_morning(day)
                sh = (await svc.stage_checkpoint(day, "10:00"))["shares"]
                entry = zj.active_trade(day)["entry_px"]
                zb.fire_stop(zb.stops[0]["order_id"], 71.90)
                svc2 = ZabService(cfg, zb, zj, notif)                          # a restarted bot: only the journal knows
                await svc2._watch_resting_stop(day)
                tr = zj.trades(day=day)[0]
                self.assertEqual((tr["status"], tr["remaining_shares"]), ("closed", 0))
                self.assertAlmostEqual(tr["realized_pnl"], sh * (71.90 - entry), places=6)
                self.assertTrue(str(tr["exit_reason"]).startswith("broker_stop"))
                self.assertTrue(svc2._guard_halted(day))
                alerts = [n for n in notif.sent if "BROKER STOP" in n[1]]
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0][2], "high")
                await svc2._watch_resting_stop(day)
                self.assertEqual((len(zb.stops), len(zb.mkt_sent), len([o for o in zb.orders_sent if o[1] == "SELL"])), (1, 0, 0))
                # the bot's own exit arriving late finds nothing left to sell
                out = await svc2._sell(day, tr, sh, "market", "late")
                self.assertEqual((out["filled"], len(zb.mkt_sent)), (0, 0))

            loop.run_until_complete(scenario2())

        # 3. the stop cannot be cancelled: the bot sends no second sell order; 4. after a trim the stop is renewed
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            self._with_broker_stop(zb)

            async def scenario3():
                await svc.stage_morning(day)
                sh = (await svc.stage_checkpoint(day, "10:00"))["shares"]
                active = zj.active_trade(day)
                zb.cancel_ok = False
                out = await svc._sell(day, active, sh, "market", "test")
                self.assertIn("could not be cancelled", out["error"])
                self.assertEqual((zb.mkt_sent, [o for o in zb.orders_sent if o[1] == "SELL"]), ([], []))
                self.assertIsNotNone(svc._resting_stop(active["id"]))          # still protecting the shares
                zb.cancel_ok = True
                trimmed = await svc.trim_for_margin(day, 3_000.0, reason="dux_priority")
                self.assertGreater(trimmed, 0)
                self.assertIsNone(svc._resting_stop(active["id"]))
                svc._last_stop_try.clear()
                await svc._watch_resting_stop(day)
                self.assertEqual((len(zb.stops), zb.stops[-1]["qty"]), (2, sh - trimmed))   # renewed for what is left
                # the closing order: the stop comes off and is not renewed while the MOC works
                await svc.stage_moc_exit(day)
                svc._last_stop_try.clear()
                await svc._watch_resting_stop(day)
                self.assertEqual(len(zb.stops), 2)
                self.assertEqual(zb.moc_sent, [("TQQQ", sh - trimmed)])

            loop.run_until_complete(scenario3())

        # 5. broker_stop_pct = 0: no stop order at all
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)
            self._with_broker_stop(zb)
            cfg.zab.broker_stop_pct = 0.0

            async def scenario4():
                await svc.stage_morning(day)
                await svc.stage_checkpoint(day, "10:00")
                await svc._watch_resting_stop(day)
                self.assertEqual(zb.stops, [])

            loop.run_until_complete(scenario4())

    def test_moc_is_booked_at_the_closing_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)

            async def scenario():
                await svc.stage_morning("2026-11-16")
                sh = (await svc.stage_checkpoint("2026-11-16", "10:00"))["shares"]
                active = zj.active_trade("2026-11-16")
                zb.now_dt = datetime(2026, 11, 16, 15, 49, 0, tzinfo=mc.NY)
                moc = await svc.stage_moc_exit("2026-11-16")
                self.assertEqual((moc["status"], moc["shares"]), ("moc_sent", sh))
                # nothing is booked before the fill, and the working MOC's shares cannot be sold a second time
                tr = zj.trade(active["id"])
                self.assertEqual((tr["status"], tr["remaining_shares"], tr["exit_px"]), ("open", sh, None))
                self.assertEqual(await svc._safe_sellable_zab_shares("TQQQ", sh, trade=tr), 0)
                self.assertEqual((await svc.poll_margin_guard("2026-11-16"))["action"], "FLAT")
                zb.close_auction(901, "TQQQ", sh, 82.5)                # the auction fills at 82.50
                zb.now_dt = datetime(2026, 11, 16, 16, 0, 5, tzinfo=mc.NY)
                await svc._book_working_orders("2026-11-16")
                tr = zj.trade(active["id"])
                self.assertEqual((tr["status"], tr["remaining_shares"], tr["exit_reason"]), ("closed", 0, "moc_close"))
                self.assertEqual(tr["exit_px"], 82.5)
                self.assertAlmostEqual(tr["realized_pnl"], sh * (82.5 - active["entry_px"]), places=6)
                out = await svc.stage_reconcile("2026-11-16")
                self.assertEqual(out["position_issues"], 0)
                self.assertEqual(notif.sent, [])

            asyncio.run(scenario())

    def test_unfilled_moc_stays_open_and_is_sold_next_morning(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)

            async def scenario():
                await svc.stage_morning("2026-11-16")
                sh = (await svc.stage_checkpoint("2026-11-16", "10:00"))["shares"]
                active = zj.active_trade("2026-11-16")
                zb.now_dt = datetime(2026, 11, 16, 15, 49, 0, tzinfo=mc.NY)
                await svc.stage_moc_exit("2026-11-16")
                zb.close_auction(901, "TQQQ", sh, None)                # cancelled unfilled at the close
                zb.now_dt = datetime(2026, 11, 16, 16, 18, 0, tzinfo=mc.NY)
                out = await svc.stage_reconcile("2026-11-16")
                tr = zj.trade(active["id"])
                self.assertEqual((tr["status"], tr["remaining_shares"]), ("open", sh))   # true quantity, still open
                self.assertEqual(zb.mkt_sent, [])                      # no market order after the close
                self.assertEqual(out["position_issues"], 1)
                self.assertEqual(len(notif.sent), 1)
                self.assertEqual(notif.sent[0][2], "high")
                self.assertIn(f"NOT FLAT: ZAB still holds {sh} TQQQ", notif.sent[0][1])
                # next session, 09:25: the leftover goes out at market (the fake fills it at once)
                zb.day_str = "2026-11-17"
                zb.now_dt = datetime(2026, 11, 17, 9, 25, 0, tzinfo=mc.NY)
                await svc.stage_morning("2026-11-17")
                self.assertEqual(zb.mkt_sent, [("TQQQ", sh, "zb-guard")])
                tr = zj.trade(active["id"])
                self.assertEqual((tr["status"], tr["remaining_shares"]), ("closed", 0))
                self.assertEqual(tr["exit_reason"], "leftover_morning_cleanup")
                self.assertEqual(tr["exit_px"], zb.quotes_map["TQQQ"]["bid"])

            asyncio.run(scenario())

    def test_release_for_short_sells_only_what_the_margin_check_needs(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, zj, zb, notif, svc = self._zab_only(tmp)

            async def scenario():
                await svc.stage_morning("2026-11-16")
                sh = (await svc.stage_checkpoint("2026-11-16", "10:00"))["shares"]
                # account: $100k equity, initial margin 84% -> a $4,000 short ($2,000 initial) needs $1,000 freed
                zb.margin_tags = {"NetLiquidation": 100_000.0, "InitMarginReq": 84_000.0, "MaintMarginReq": 60_000.0}
                self.assertEqual(await svc.release_for_short("2026-11-16", "ABC", 100, 10.0), 0)   # 85.0%: fits
                sold = await svc.release_for_short("2026-11-16", "ABC", 400, 10.0)
                # need $1,000 (+1%) of margin at 75% = $1,346.67 of TQQQ at the $80 bid -> 17 shares
                self.assertEqual(sold, 17)
                self.assertEqual(zj.active_trade("2026-11-16")["remaining_shares"], sh - 17)
                self.assertAlmostEqual(await svc.margin_in_use("2026-11-16"), (sh - 17) * 80.0 * 0.75, places=6)

            asyncio.run(scenario())

    def test_old_journal_file_is_migrated_in_place(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zab-paper.db"
            db = sqlite3.connect(str(path))
            db.executescript(
                "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, direction TEXT NOT NULL, "
                "symbol TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, shares INTEGER NOT NULL, "
                "remaining_shares INTEGER NOT NULL, notional REAL, pct_nlv REAL, entry_checkpoint TEXT, entry_ts TEXT, "
                "entry_px REAL, exit_ts TEXT, exit_px REAL, exit_reason TEXT, realized_pnl REAL DEFAULT 0.0, "
                "commission REAL DEFAULT 0.0, note TEXT);"
                "CREATE TABLE fills (exec_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, shares REAL, price REAL, "
                "day TEXT, role TEXT, commission REAL DEFAULT 0.0, trade_id INTEGER);"
                "INSERT INTO trades (day, direction, symbol, kind, status, shares, remaining_shares, entry_px, exit_px, "
                "exit_reason, realized_pnl) VALUES ('2026-11-13', 'LONG', 'TQQQ', 'live', 'closed', 100, 0, 80.0, 81.0, "
                "'moc_close', 100.0);"
                "INSERT INTO fills VALUES ('e1', 'TQQQ', 'SLD', 100, 81.0, '2026-11-13', 'zab-moc', 0.0, NULL);")
            db.commit()
            db.close()
            for _ in range(2):                                          # opening twice must also be harmless
                zj = ZabJournal(path)
                tr = zj.trades()[0]
                self.assertEqual((tr["day"], tr["shares"], tr["exit_px"], tr["realized_pnl"], tr["status"]),
                                 ("2026-11-13", 100, 81.0, 100.0, "closed"))
                self.assertEqual(zj.realized_pnl_since("0000-01-01"), 100.0)
                self.assertTrue(zj.fill_seen("e1"))
                self.assertEqual(zj.orders(), [])
                self.assertIn("order_id", {r["name"] for r in zj._q("PRAGMA table_info(fills)")})

    def test_kelly_stepup_daily_check(self):
        from trading_system.live import daily_check as DC

        cfg = LiveConfig(mode="paper")
        cfg.sizing.mode = "perbet"
        cfg.sizing.kelly_mult = 0.145
        cfg.sizing.model_path = "dummy.json"

        class FakeGapJournal:
            def __init__(self, twins, trades):
                self._twins = twins
                self._trades = trades

            def twin_rows(self):
                return self._twins

            def trades_by_id(self):
                return self._trades

        fake_rep = lambda j, m, mode: {"edge": {"verdict": "ok", "text": "ok", "n": 15},
                                       "execution": {"verdict": "ok", "text": "ok", "n": 12}}

        # Case 1: Only 4 signals so far -> status == "ok" (collecting sample)
        twins_early = [
            {"day": "2026-11-16", "symbol": f"S{i}", "kind": "taken", "trade_id": i, "m_close": 10.0}
            for i in range(1, 5)
        ]
        trades_early = {i: {"entry_price": 9.99} for i in range(1, 5)}
        out_early = DC.check_gap(cfg, FakeGapJournal(twins_early, trades_early), None, "2026-11-20", report_fn=fake_rep)
        step_early = [c for c in out_early if c["name"] == "gap.kelly_stepup"]
        self.assertEqual(len(step_early), 1)
        self.assertEqual(step_early[0]["status"], "ok")
        self.assertIn("4/15 signals", step_early[0]["detail"])

        # Case 2: 16 signals (12 taken, 75% locate, -0.10% slip) -> status == "warn" ("READY TO STEP UP")
        twins_ready = [
            {"day": "2026-11-16", "symbol": f"S{i}", "kind": "taken" if i <= 12 else "missed",
             "trade_id": i if i <= 12 else None, "m_close": 10.0}
            for i in range(1, 17)
        ]
        trades_ready = {i: {"entry_price": 9.99} for i in range(1, 13)}
        out_ready = DC.check_gap(cfg, FakeGapJournal(twins_ready, trades_ready), None, "2026-12-10", report_fn=fake_rep)
        step_ready = [c for c in out_ready if c["name"] == "gap.kelly_stepup"]
        self.assertEqual(len(step_ready), 1)
        self.assertEqual(step_ready[0]["status"], "warn")
        self.assertIn("READY TO STEP UP", step_ready[0]["detail"])


if __name__ == "__main__":
    unittest.main()

