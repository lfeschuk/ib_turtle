"""IBKR refusals (Error 201/203: closing-only, compliance, no trading permission) are told apart from margin blocks.

Live cases this covers (paper, Nov 27 - Dec 3 2026): UFG ("closing-only status") and ANPA ("No Opening Trades:
Small Cap, Subject to Compliance Restriction") were journaled as "whatIf margin guard blocked ... (margin check
unavailable)" although IBKR had refused the symbol outright.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:
    import tomllib  # noqa: F401
except ModuleNotFoundError:
    import types

    sys.modules.setdefault("tomli", types.SimpleNamespace(load=lambda fh: {}, loads=lambda s: {}))

from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live import service as service_mod  # noqa: E402
from trading_system.live.broker import AccountInfo, Bar, IBKRBroker, ibkr_block_reason  # noqa: E402
from trading_system.live.config import LiveConfig  # noqa: E402
from trading_system.live.journal import Journal  # noqa: E402
from trading_system.live.service import BotService  # noqa: E402

UFG_MSG = "Order rejected: symbol is in IBKR closing-only status (new positions blocked by IBKR risk desk)"
ANPA_MSG = ("Order rejected - reason:No Trading Permission, Customer Ineligible; Ineligibility reasons:  "
            "No Opening Trades: Small Cap, Subject to Compliance Restriction")
MARGIN_201 = ("Order rejected - reason:YOUR ORDER IS NOT ACCEPTED. IN ORDER TO OBTAIN THE DESIRED POSITION YOUR "
              "EQUITY WITH LOAN VALUE [10000 USD] MUST EXCEED THE INITIAL MARGIN [12000 USD]")


class _FakeOrder(SimpleNamespace):
    def __init__(self, **kw):
        base = dict(orderId=0, action="", totalQuantity=0.0, orderType="", tif="DAY", ocaGroup="", ocaType=0,
                    orderRef="", transmit=True, parentId=0, account="", lmtPrice=None, auxPrice=None)
        base.update(kw)
        super().__init__(**base)


class _Notifier:
    def __init__(self):
        self.sent = []

    async def send(self, title, text, priority="default"):
        self.sent.append((title, text, priority))


class IbkrBlockTests(unittest.TestCase):
    def setUp(self) -> None:
        asyncio.set_event_loop(asyncio.new_event_loop())
        self._orig = sys.modules.get("ib_async")
        sys.modules["ib_async"] = SimpleNamespace(Order=_FakeOrder)

    def tearDown(self) -> None:
        if self._orig is None:
            sys.modules.pop("ib_async", None)
        else:
            sys.modules["ib_async"] = self._orig

    def run_(self, coro):
        return asyncio.get_event_loop().run_until_complete(coro)

    def test_1_reason_classifier(self) -> None:
        self.assertTrue(ibkr_block_reason(UFG_MSG))
        self.assertTrue(ibkr_block_reason(ANPA_MSG))
        self.assertTrue(ibkr_block_reason("Error 201: No Trading Permission, Customer Ineligible; Margin concern/risk"))
        self.assertFalse(ibkr_block_reason(MARGIN_201))     # IBKR margin rejection: a margin question, not a ban
        self.assertFalse(ibkr_block_reason(""))
        self.assertFalse(ibkr_block_reason("whatIf margin guard blocked BIAF short (init 110.1% > 85%)"))

    def _broker(self, tmp, on_whatif):
        brk = IBKRBroker(LiveConfig(mode="paper", data_dir=tmp), readonly=False, borrow=None)
        brk.account_id = "DU1"

        class _IB:
            client = SimpleNamespace(getReqId=lambda: 501)

            def isConnected(self):
                return True

            async def whatIfOrderAsync(self, c, o):
                return on_whatif(brk)

            def accountValues(self, acct=""):
                return []

            def portfolio(self, acct=""):
                return []

            def placeOrder(self, c, o):
                raise AssertionError("no order may be sent for a symbol IBKR refuses")

        brk.ib = _IB()
        return brk

    def test_2_whatif_reports_ibkr_refusal_not_margin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def refuse(b):
                b._recent_errors.append((501, 201, ANPA_MSG))
                return None

            brk = self._broker(tmp, refuse)
            moc = _FakeOrder(action="SELL", totalQuantity=1000, orderType="MOC")
            wm = self.run_(brk.whatif_margin_check(SimpleNamespace(symbol="ANPA"), moc, is_short=True, ref_price=3.0))
            self.assertFalse(wm["ok"])
            self.assertEqual(wm["scale"], 0.0)
            self.assertTrue(wm["ibkr_block"].startswith("[201] "))
            self.assertTrue(wm["reason"].startswith("IBKR blocked the order"))

            # place_short_bracket raises an IBKR block (not "whatIf margin guard blocked") and sends nothing
            brk._contracts["ANPA"] = SimpleNamespace(symbol="ANPA")
            brk._recent_errors.clear()
            with self.assertRaises(RuntimeError) as ctx:
                self.run_(brk.place_short_bracket("ANPA", 1000, 3000.0, 2.9, 3.75, 1.95, "S5b", 100_000.0))
            self.assertIn("IBKR blocked ANPA short", str(ctx.exception))
            self.assertNotIn("margin guard", str(ctx.exception))

    def test_3_empty_whatif_without_refusal_stays_margin_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for errs in ([], [(501, 201, MARGIN_201)]):
                def empty(b, errs=errs):
                    b._recent_errors.extend(errs)
                    return None

                brk = self._broker(tmp, empty)
                moc = _FakeOrder(action="SELL", totalQuantity=500, orderType="MOC")
                wm = self.run_(brk.whatif_margin_check(SimpleNamespace(symbol="X"), moc, is_short=True, ref_price=5.0))
                self.assertNotIn("ibkr_block", wm)
                self.assertIn("margin check unavailable", wm["reason"])

    def test_4_decision_skips_symbol_refused_by_preborrow_and_labels_it(self) -> None:
        """A 13:30 / 14:45 lock refused by IBKR is remembered; at 15:45 the signal is a missed twin noted
        "IBKR blocked", no borrow check or order is attempted, and the fill line says "blocked by IBKR"."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            cfg.validate()
            j = Journal(Path(tmp) / "gs.db")
            today = date(2026, 11, 27)
            calls = {"borrow": 0, "order": 0}

            class _B:
                def today(self):
                    return today

                def now(self):
                    return datetime(2026, 11, 27, 12, 45, tzinfo=mc.NY)

                def trading_days_between(self, d0, d1):
                    return mc.trading_days_between(date.fromisoformat(d0), date.fromisoformat(d1))

                def refresh_borrow(self, force=False):
                    pass

                async def fills_today(self):
                    return []

                async def positions(self):
                    return []

                async def open_orders(self):
                    return []

                async def account(self):
                    return AccountInfo("DU1", 100_000.0, 100_000.0, 10_000.0, 90_000.0)

                async def movers(self):
                    return ["UFG"]

                async def daily_bars(self, sym, days=280):
                    return [Bar("2026-11-26", 5.0, 5.2, 4.9, 5.0, 1e6), Bar("2026-11-27", 9.0, 12.0, 8.5, 10.3, 9e6)]

                async def gate_info(self, sym, bars):
                    return {}

                async def preborrow_orders(self, ref="gs-preborrow"):
                    return {}

                async def cancel_preborrow_orders(self, symbol=None, ref="gs-preborrow"):
                    return 0.0

                async def borrow_check(self, sym, bars, stage="decision"):
                    calls["borrow"] += 1
                    return {"shortable": True, "available": 1e6, "fee": 0.5, "split_flag": False, "error": ""}

                async def place_short_bracket(self, *a, **k):
                    calls["order"] += 1
                    raise AssertionError("must not be called")

            sig = SimpleNamespace(ticker="UFG", d2=False, score=0.67, ticker_idx=1, setups_str="S5b",
                                  ref_close=10.3, ref_high=12.0)
            orig = (service_mod.build_inputs, service_mod.evaluate_candidate, service_mod.size_bet)
            service_mod.build_inputs = lambda sym, bars, gi: (SimpleNamespace(), SimpleNamespace())
            service_mod.evaluate_candidate = lambda pre, bar, q, ec: sig
            service_mod.size_bet = lambda *a, **k: SimpleNamespace(notional=3_000.0, fraction=0.03, capped_by="")
            try:
                svc = BotService(cfg, _B(), j, _Notifier())

                async def _typed(sym):
                    return ""

                svc._untested_type = _typed
                # the 13:30 lock was refused by IBKR (what the preborrow cycle stores)
                j.set(f"ibkr_block:{today.isoformat()}:UFG", f"IBKR rejected preborrow lock (status=Inactive): [201] {UFG_MSG}")
                res = self.run_(svc.decision_cycle())
            finally:
                service_mod.build_inputs, service_mod.evaluate_candidate, service_mod.size_bet = orig
            self.assertEqual(res["placed"], 0)
            self.assertEqual(calls, {"borrow": 0, "order": 0})
            twins = [r for r in j.twin_rows() if r["symbol"] == "UFG"]
            self.assertEqual(len(twins), 1)
            self.assertEqual(twins[0]["kind"], "missed")          # still counts as a missed signal for locate stats
            self.assertTrue(twins[0]["note"].startswith("IBKR blocked"))
            self.assertIn("UFG blocked by IBKR", svc._tier_fill_line(today.isoformat()))


if __name__ == "__main__":
    res = unittest.main(exit=False, verbosity=1).result
    print("OK" if res.wasSuccessful() else "FAILED")
    sys.exit(0 if res.wasSuccessful() else 1)
