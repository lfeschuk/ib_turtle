"""Unit tests for the 5 IBKR margin & borrow fixes and diagnostics telemetry (`diagnostics-<mode>.db`)."""
from __future__ import annotations

import asyncio
import io
import json
import math
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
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

from trading_system.live import main as cli_main  # noqa: E402
from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live.borrow import BorrowTable  # noqa: E402
from trading_system.live.broker import AccountInfo, Bar, IBKRBroker, OrderInfo, PositionInfo  # noqa: E402
from trading_system.live.combo_journal import ComboJournal  # noqa: E402
from trading_system.live.combo_service import ComboService  # noqa: E402
from trading_system.live.config import LiveConfig  # noqa: E402
from trading_system.live.diagnostics import DiagnosticsRunner, DiagnosticsStore  # noqa: E402
from trading_system.live.journal import Journal  # noqa: E402
from trading_system.live.service import BotService  # noqa: E402
from trading_system.live.zab_broker import ZabBroker  # noqa: E402
from trading_system.live.zab_journal import ZabJournal  # noqa: E402
from trading_system.live.zab_service import ZabService  # noqa: E402


class _FakeOrder(SimpleNamespace):
    def __init__(self, **kw):
        base = dict(
            orderId=0, clientId=0, action="", totalQuantity=0.0, orderType="",
            lmtPrice=1.7976931348623157e308, auxPrice=1.7976931348623157e308,
            tif="DAY", outsideRth=False, ocaGroup="", ocaType=0, orderRef="",
            transmit=True, parentId=0, account="",
        )
        base.update(kw)
        super().__init__(**base)


class _SilentNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, title: str, text: str, priority: str = "default") -> None:
        self.sent.append((title, text, priority))


class MarginBorrowFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        asyncio.set_event_loop(asyncio.new_event_loop())
        self._orig_ib_async = sys.modules.get("ib_async")
        sys.modules["ib_async"] = SimpleNamespace(
            Order=_FakeOrder,
            Stock=lambda s, e="SMART", c="USD", **kw: SimpleNamespace(symbol=s, secType="STK", **kw),
        )

    def tearDown(self) -> None:
        if self._orig_ib_async is None:
            sys.modules.pop("ib_async", None)
        else:
            sys.modules["ib_async"] = self._orig_ib_async

    def test_1_borrow_accrual_ibkr_vs_backtest_weekend(self) -> None:
        """Fix 1: IBKR ceil(1.02 * px) * cal_days / 360 vs backtest px * trading_days / 252 across a weekend."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            usa = p / "ibkr_usa.txt"
            usa.write_text(
                "#BOF|2026.11.16|09:15:00\n"
                "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|\n"
                "PENN|USD|PENN|1|US000|2.80|150.00|>10000000|\n"
            )
            bt = BorrowTable(usa, max_age_s=900)
            bt._download = lambda: None
            info = bt.info("PENN")
            self.assertAlmostEqual(info["fee"], 1.50, places=6)
            self.assertAlmostEqual(info["rebate"], 0.028, places=6)
            self.assertEqual(info["ftp_available"], 10_000_000.0)
            self.assertEqual(info["file_ts"], "2026.11.16 09:15:00")

            # Friday 2026-11-13 -> Monday 2026-11-16 (1 trading day, 3 calendar days), 1,000 sh @ $1.20
            # Backtest: 1 * 1000 * 1.20 * 1.50 / 252 = $7.142857
            # IBKR:     3 * 1000 * ceil(1.02 * 1.20 = 1.224 -> $2.00) * 1.50 / 360 = $25.00
            for mode_name, expected in (("backtest", 1000.0 * 1.20 * 1.50 / 252.0), ("ibkr", 25.0)):
                cfg = LiveConfig(mode="paper", data_dir=tmp, borrow_accrual_mode=mode_name)
                cfg.validate()
                j = Journal(p / f"gs-{mode_name}.db")
                tid, _, _ = j.record_entry_fill("PENN", "2026-11-13", 1.20, 1000.0, {"borrow_rate": 1.50})
                brk = SimpleNamespace(
                    trading_days_between=lambda d0, d1: mc.trading_days_between(date.fromisoformat(d0), date.fromisoformat(d1)),
                    current_borrow_fee=lambda sym: bt.fee(sym),
                )
                svc = BotService(cfg, brk, j, _SilentNotifier())
                svc._mark_borrow_base([PositionInfo("PENN", -1000.0, 1.20, 1.20, 0.0)])
                svc._accrue_borrow("2026-11-16", held={"PENN"})
                tr = j.open_trades()[0]
                self.assertAlmostEqual(tr["borrow_fee"], expected, places=5)

    def test_2_afternoon_borrow_refresh_and_midhold_spike_exit(self) -> None:
        """Fix 2: 15:45 borrow refresh blocks spiked entries and ejects open overnight shorts > borrow_spike_exit_annual."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="paper", data_dir=tmp, max_borrow_annual=3.00, borrow_spike_exit_annual=5.00)
            cfg.validate()
            j = Journal(p / "gs.db")
            # Open overnight short entered Friday 2026-11-13 at 80%/yr; by Monday 2026-11-16 15:45 fee spikes to 620%/yr!
            j.record_entry_fill("SPIKE", "2026-11-13", 5.00, 400.0, {"stop": 6.50, "target": 3.25, "borrow_rate": 0.80})

            usa = p / "ibkr_usa.txt"
            usa.write_text("#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|\nSPIKE|USD|S|1|X|0.0|80.00|50000|\n")
            bt = BorrowTable(usa, max_age_s=900)
            self.assertAlmostEqual(bt.fee("SPIKE"), 0.80, places=4)

            def _afternoon_download():
                usa.write_text("#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|\nSPIKE|USD|S|1|X|-580.0|620.00|5000|\n")

            bt._download = _afternoon_download
            covers: list[tuple[str, float, str]] = []

            class _SpikeBroker:
                def today(self):
                    return date(2026, 11, 16)

                def now(self):
                    return datetime(2026, 11, 16, 15, 45, tzinfo=mc.NY)

                def trading_days_between(self, d0, d1):
                    return mc.trading_days_between(date.fromisoformat(d0), date.fromisoformat(d1))

                def refresh_borrow(self, force=False):
                    bt.refresh(force=force)

                def current_borrow_fee(self, sym):
                    return bt.fee(sym)

                async def fills_today(self):
                    return []

                async def positions(self):
                    return [PositionInfo("SPIKE", -400.0, 5.00, 4.80, 80.0)]

                async def open_orders(self):
                    return [OrderInfo(11, "SPIKE", "BUY", "STP", 400.0, None, 6.50, "Submitted", "stop")]

                async def cancel_brackets(self, sym):
                    return 1

                async def cancel_orders(self, sym, refs=("gs-stop", "gs-target")):
                    return 1, True

                async def cover(self, sym, shares, how, ref=None):
                    covers.append((sym, shares, how))
                    return OrderInfo(22, sym, "BUY", how, abs(shares), None, None, "Submitted", "exit")

                async def place_protective(self, *a, **k):
                    return OrderInfo(33, "SPIKE", "BUY", "STP", 400.0, None, 6.50, "Submitted", "stop")

                async def account(self):
                    return AccountInfo("DU1", 100_000.0, 100_000.0, 10_000.0, 90_000.0)

                async def movers(self):
                    return []

                async def preborrow_orders(self, ref="gs-preborrow"):
                    return {}

                async def cancel_preborrow_orders(self, symbol=None, ref="gs-preborrow"):
                    return 0.0

            svc = BotService(cfg, _SpikeBroker(), j, _SilentNotifier())
            res = asyncio.get_event_loop().run_until_complete(svc.decision_cycle())
            self.assertEqual(res["exits"], 1)
            self.assertEqual(covers, [("SPIKE", -400.0, "MOC")])

    def test_3_eod_regt_and_sma_margin_trap_guards(self) -> None:
        """Fix 3: Combo BUY clamp on LookAheadAvailableFunds/SMA, ZAB LookAhead release, and MOC EOD Reg-T whatIf."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            # 3A) ComboService._execute clamps 15:46 BUY to min(AvailableFunds, LookAheadAvailableFunds, SMA) - buffer
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            cfg.combo.enabled = True
            cfg.combo.trade = True
            cfg.combo.account_buffer_pct = 0.05  # $5,000 buffer on $100,000 NLV
            cj = ComboJournal(p / "combo.db")
            cj.cash_flow("2026-11-16", "deposit", 100_000.0, "init")

            sent_buys: list[tuple[str, float]] = []

            class _FakeComboBroker:
                readonly = False

                async def positions(self):
                    return []

                async def quotes(self, syms):
                    return {"TMF": {"bid": 39.98, "ask": 40.00, "last": 40.00, "price": 40.00}}

                async def account_funds(self):
                    # Intraday AvailableFunds looks huge ($50k), but 15:50 EOD Reg-T SMA is only $9,000!
                    return {
                        "NetLiquidation": 100_000.0,
                        "AvailableFunds": 50_000.0,
                        "LookAheadAvailableFunds": 12_000.0,
                        "SMA": 9_000.0,
                        "ExcessLiquidity": 60_000.0,
                    }

                async def place_limit(self, sym, action, qty, lim, ref):
                    sent_buys.append((sym, float(qty)))
                    return 101

                async def order_status(self, oid):
                    return {"status": "Filled", "filled": sent_buys[-1][1] if sent_buys else 0.0}

                async def fills_today(self):
                    return []

            csvc = ComboService(cfg, _FakeComboBroker(), cj, _SilentNotifier())
            orders = [{"symbol": "TMF", "sleeve": "threep", "action": "BUY", "qty": 500, "price": 40.0,
                       "notional": 20_000.0, "reason": "rebal"}]
            q = {"TMF": {"bid": 39.98, "ask": 40.00, "last": 40.00, "price": 40.00}}
            asyncio.get_event_loop().run_until_complete(csvc._execute("2026-11-16", orders, q, {"sent": 0, "filled": 0, "skipped": 0}))
            # eff_avail = min(50k, 12k, 9k) = $9,000; minus $5,000 buffer = $4,000 budget!
            # Reg-T margin on TMF is 0.75 * $40 = $30/sh -> max 133 shares (instead of 500 shares = $15k margin -> liquidation!)
            self.assertEqual(sent_buys, [("TMF", 133.0)])

            # 3B) ZabService.release_for_short uses LookAheadInitMarginReq when > InitMarginReq
            cfg.zab.enabled = True
            cfg.zab.trade = True
            zj = ZabJournal(p / "zab.db")
            zj.open_position("2026-11-16", "LONG", "TQQQ", "live", 300, 80.0, 0.24, "10:00")
            zj.set("margin_rate:TQQQ", "0.7875")
            mkt_sold: list[int] = []

            class _FakeZB:
                def is_connected(self):
                    return True

                async def account_margin_tags(self):
                    # Intraday InitMarginReq is $70k (looks < $85k cap!), but 15:50 LookAheadInitMarginReq is $84k!
                    return {"NetLiquidation": 100_000.0, "InitMarginReq": 70_000.0, "LookAheadInitMarginReq": 84_000.0,
                            "MaintMarginReq": 60_000.0}

                async def positions(self):
                    return [PositionInfo("TQQQ", 300.0, 80.0, 80.0, 0.0)]

                async def quote(self, sym):
                    return {"bid": 80.0, "ask": 80.02, "price": 80.0}

                async def cancel_zab_orders(self, sym):
                    return 0

                async def place_marketable_limit(self, symbol, action, qty, ref_price, limit_offset_pct=0.002, order_ref="zb-trim"):
                    mkt_sold.append(qty)
                    return {"order_id": 1, "status": "Filled", "filled": qty, "avg_price": 80.0}

                async def order_progress(self, oid):
                    return {"filled": float(mkt_sold[-1]), "avg_price": 80.0, "working": False}

            zsvc = ZabService(cfg, _FakeZB(), zj, _SilentNotifier())
            # Short 400 sh @ $10 ($2,000 Reg-T init): $84k + $2k = $86k > $85k cap -> MUST sell TQQQ even though intraday init is $70k!
            sold = asyncio.get_event_loop().run_until_complete(zsvc.release_for_short("2026-11-16", "ABC", 400, 10.0))
            self.assertGreater(sold, 0)

            # 3C) IBKRBroker.whatif_margin_check scales MOC order when LookAheadInitMarginReq is close to 85%
            brk = IBKRBroker(cfg, readonly=False, borrow=None)
            brk.account_id = "DU1"

            class _FakeWhatIfIB:
                async def whatIfOrderAsync(self, c, o):
                    # Intraday whatIf says 60k -> 61.26k (looks fine!), but LookAheadInitMarginReq is 83.5k on $100k ELV!
                    return SimpleNamespace(
                        initMarginBefore="60000", initMarginAfter="61260",
                        maintMarginBefore="50000", maintMarginAfter="51200",
                        equityWithLoanBefore="100000", equityWithLoanAfter="100000",
                    )

                def accountValues(self, acct=""):
                    return [
                        SimpleNamespace(account="DU1", currency="USD", tag="InitMarginReq", value="60000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="LookAheadInitMarginReq", value="83500"),
                    ]

                def portfolio(self, acct=""):
                    return []

            brk.ib = _FakeWhatIfIB()
            moc = _FakeOrder(action="SELL", totalQuantity=400, orderType="MOC")
            wm = asyncio.get_event_loop().run_until_complete(
                brk.whatif_margin_check(SimpleNamespace(symbol="ABC"), moc, is_short=True, ref_price=10.0)
            )
            # Reg-T init on 400 sh @ $10 ($5/sh min) = $2,000; eod_base = $83,500 -> room to $85,000 is $1,500 -> scale = 0.75!
            self.assertFalse(wm["ok"])
            self.assertAlmostEqual(wm["scale"], 0.75, places=3)
            self.assertIn("eod_regt_init", wm["reason"])

    def test_4_preborrow_no_25_floor_and_no_error_201(self) -> None:
        """Fix 4: $2 stock uses $7.00 limit (not $25) and _whatif_preborrow_scale prevents Error 201."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            brk = IBKRBroker(cfg, readonly=False, borrow=None)
            brk.account_id = "DU1"
            placed = []

            class _PreIB:
                def __init__(self, init_b: float, d_init: float):
                    self.init_b = init_b
                    self.d_init = d_init
                    self.client = SimpleNamespace(getReqId=lambda: 77)

                def isConnected(self):
                    return True

                async def qualifyContractsAsync(self, *cs):
                    return list(cs)

                async def whatIfOrderAsync(self, c, o):
                    return SimpleNamespace(
                        initMarginBefore=str(self.init_b),
                        initMarginAfter=str(self.init_b + self.d_init),
                        maintMarginBefore="50000",
                        maintMarginAfter="52000",
                        equityWithLoanBefore="100000",
                        equityWithLoanAfter="100000",
                    )

                def placeOrder(self, c, o):
                    placed.append(o)
                    return SimpleNamespace(contract=c, order=o, orderStatus=SimpleNamespace(status="Submitted", filled=0.0))

            # Case A: ZAB holds 90% intraday margin, IBKR charges d_init = 0 on far-OTM LMT -> placed at $7.00 (no $25 floor!)
            brk.ib = _PreIB(init_b=90_000.0, d_init=0.0)
            info_ok = asyncio.get_event_loop().run_until_complete(
                brk.place_preborrow_lock("LOWPX", 500, max(2.20 * 3.0, 2.00 * 3.5, 1.0))
            )
            self.assertEqual(info_ok.quantity, 500.0)
            self.assertAlmostEqual(info_ok.limit_price, 7.00, places=2)
            self.assertEqual(len(placed), 1)

            # Case B: IBKR charges margin on resting LMT and account is already at 98% -> SkippedMargin, placeOrder NOT called!
            placed.clear()
            brk.ib = _PreIB(init_b=98_000.0, d_init=5_000.0)
            info_skip = asyncio.get_event_loop().run_until_complete(
                brk.place_preborrow_lock("LOWPX", 500, 7.00)
            )
            self.assertEqual(info_skip.quantity, 0.0)
            self.assertEqual(info_skip.status, "SkippedMargin")
            self.assertEqual(placed, [])

    def test_5_zab_10k_notional_probe_beats_2000_minimum(self) -> None:
        """Fix 5: ZabBroker.whatif_margin_rate probes ~$10,000 notional so $16 SQQQ returns 0.7875 instead of 1.00."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            zb = ZabBroker(cfg, readonly=True)
            zb.account_id = "DU1"
            probed_qtys: list[float] = []

            class _Min2000IB:
                def isConnected(self):
                    return True

                async def qualifyContractsAsync(self, *cs):
                    return list(cs)

                async def whatIfOrderAsync(self, c, o):
                    probed_qtys.append(float(o.totalQuantity))
                    notional = float(o.totalQuantity) * 16.0
                    # IBKR charges max($2,000 flat minimum, 78.75% * notional) when flat!
                    d_init = max(2000.0, 0.7875 * notional)
                    return SimpleNamespace(initMarginBefore="0", initMarginAfter=f"{d_init:.2f}")

            zb.ib = _Min2000IB()
            rate = asyncio.get_event_loop().run_until_complete(zb.whatif_margin_rate("SQQQ", ref_price=16.0))
            self.assertEqual(probed_qtys, [float(math.ceil(10_000.0 / 16.0))])  # 625 shares = $10,000 notional
            self.assertAlmostEqual(rate, 0.7875, places=4)

    def test_6_diagnostics_borrow_log_margin_probes_and_cli_report(self) -> None:
        """Diagnostics store + runner record borrow_log, margin_probes, extra_tags_json, and render in diag-report."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            st = DiagnosticsStore(p / "diagnostics-paper.db", enabled=True)
            usa = p / "ibkr_usa.txt"
            usa.write_text(
                "#BOF|2026.11.18|15:40:00\n"
                "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|\n"
                "GME|USD|GME|1|X|-395.0|400.00|12000|\n"
            )
            bt = BorrowTable(usa, max_age_s=900)
            bt._download = lambda: None
            brk = IBKRBroker(cfg, readonly=True, borrow=bt)
            brk.account_id = "DU1"
            st.register_broker(brk)

            class _DiagIB:
                clientId = 17
                ex = SimpleNamespace(shortable_shares_for=lambda s: 8000.0)

                def isConnected(self):
                    return True

                async def accountSummaryAsync(self, acct=""):
                    return [
                        SimpleNamespace(account="DU1", currency="USD", tag="NetLiquidation", value="105000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="InitMarginReq", value="42000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="MaintMarginReq", value="35000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="ExcessLiquidity", value="70000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="LookAheadInitMarginReq", value="56000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="LookAheadMaintMarginReq", value="35000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="SMA", value="49000"),
                        SimpleNamespace(account="DU1", currency="USD", tag="AccruedCash", value="-142.50"),
                    ]

                def portfolio(self, acct=""):
                    return [
                        SimpleNamespace(
                            contract=SimpleNamespace(symbol="GME", secType="STK"),
                            position=-500.0, averageCost=4.0, marketPrice=3.80, marketValue=-1900.0,
                        )
                    ]

                def openTrades(self):
                    return [
                        SimpleNamespace(
                            contract=SimpleNamespace(symbol="GME"),
                            order=SimpleNamespace(orderId=5, action="BUY", orderType="STP", tif="GTC",
                                                  totalQuantity=500.0, lmtPrice=None, auxPrice=5.20,
                                                  orderRef="gs-stop", parentId=0),
                            orderStatus=SimpleNamespace(status="Submitted", remaining=500.0),
                        )
                    ]

                async def qualifyContractsAsync(self, *cs):
                    return list(cs)

                async def reqTickersAsync(self, *cs):
                    return [SimpleNamespace(bid=500.0, ask=500.1, last=500.05, close=499.0)]

                async def whatIfOrderAsync(self, c, o):
                    notional = float(o.totalQuantity) * (3.80 if c.symbol == "GME" else 500.05)
                    rate = 0.2625 if c.symbol == "SPY" and o.orderType == "MKT" else 0.50
                    return SimpleNamespace(
                        initMarginBefore="42000", initMarginAfter=f"{42000 + rate * notional:.2f}",
                        maintMarginBefore="35000", maintMarginAfter=f"{35000 + 0.25 * notional:.2f}",
                    )

            brk.ib = _DiagIB()
            j = Journal(p / "gapshort-paper.db")
            j.record_entry_fill("GME", "2026-11-17", 4.00, 500.0, {"stop": 5.20, "borrow_rate": 1.20})
            gsvc = BotService(cfg, brk, j, _SilentNotifier())
            runner = DiagnosticsRunner(cfg, st, _SilentNotifier(), gap_service=gsvc, brokers=[brk])
            today_iso = mc.now_ny().date().isoformat()
            checks = asyncio.get_event_loop().run_until_complete(runner.run_checkpoint(today_iso, "pre_short"))

            self.assertTrue(any(c["code"] == "BORROW_SPIKE" and c["status"] == "warn" for c in checks))
            b_rows = st.borrow_rows(day=today_iso)
            self.assertEqual(len(b_rows), 1)
            self.assertAlmostEqual(b_rows[0]["ftp_fee"], 4.00, places=4)
            self.assertEqual(b_rows[0]["collateral_px"], 4.0)  # ceil(1.02 * 3.80 = 3.876) -> $4.00
            cal_days = 3.0 if date.fromisoformat(today_iso).weekday() == 4 else 1.0
            self.assertAlmostEqual(b_rows[0]["est_daily_bt"], 500.0 * 3.80 * 4.00 / 252.0, places=4)
            self.assertAlmostEqual(b_rows[0]["est_daily_ibkr"], cal_days * 500.0 * 4.00 * 4.00 / 360.0, places=4)

            m_rows = st.margin_probe_rows(day=today_iso)
            self.assertGreaterEqual(len(m_rows), 6)  # SPY MKT + MOC, TQQQ, SVIX, GME MKT/MOC/LMT@3.5x/LMT@$25
            snaps = st.snapshots(day=today_iso)
            self.assertEqual(json.loads(snaps[0]["extra_tags_json"])["AccruedCash"], -142.5)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main.cmd_diag_report(cfg, today_iso)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("-- margin probes", out)
            self.assertIn("-- borrow telemetry", out)
            self.assertIn("BORROW_SPIKE", out)

    def test_7_zab_buy_whatif_and_checkpoint_rejection_no_retry_loop(self) -> None:
        """ZAB BUY whatIf scales <= 98% ELV under resting preborrows and stage_checkpoint records skipped on Error 201."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            cfg.zab.enabled = True
            cfg.zab.trade = True
            zb = ZabBroker(cfg, readonly=False)
            zb.account_id = "DU1"
            placed_qtys: list[int] = []

            class _ZabBuyIB:
                def __init__(self, init_b: float):
                    self.init_b = init_b

                def isConnected(self):
                    return True

                async def qualifyContractsAsync(self, *cs):
                    return list(cs)

                async def whatIfOrderAsync(self, c, o):
                    d_init = 0.75 * float(o.totalQuantity) * 80.0
                    return SimpleNamespace(
                        initMarginBefore=str(self.init_b),
                        initMarginAfter=f"{self.init_b + d_init:.2f}",
                        equityWithLoanBefore="100000",
                        equityWithLoanAfter="100000",
                    )

                def placeOrder(self, c, o):
                    o.orderId = 901
                    placed_qtys.append(int(o.totalQuantity))
                    return SimpleNamespace(
                        contract=c, order=o,
                        orderStatus=SimpleNamespace(status="Filled", filled=float(o.totalQuantity), avgFillPrice=80.02),
                    )

            # A) Resting preborrow orders occupy $95k of $100k ELV -> room to 98% ($98k) is $3k -> scales 400 sh ($24k init) to 50 sh!
            zb.ib = _ZabBuyIB(init_b=95_000.0)
            r1 = asyncio.get_event_loop().run_until_complete(
                zb.place_marketable_limit("TQQQ", "BUY", 400, 80.0, wait_seconds=0.5)
            )
            self.assertEqual(placed_qtys, [50])
            self.assertEqual(r1["filled"], 50)

            # B) Already at $99k (> 98% ELV) -> SkippedMargin, placeOrder NOT called!
            placed_qtys.clear()
            zb.ib = _ZabBuyIB(init_b=99_000.0)
            r2 = asyncio.get_event_loop().run_until_complete(
                zb.place_marketable_limit("TQQQ", "BUY", 400, 80.0, wait_seconds=0.5)
            )
            self.assertEqual(r2["status"], "SkippedMargin")
            self.assertEqual(placed_qtys, [])

            # C) If IBKR still rejects zb-entry (e.g. Error 201 / LULD), tick() marks ckpt done once (0 retry loop!)
            zj = ZabJournal(p / "zab.db")
            zj.set("done:morning", "2026-11-16")
            zj.set("sigmas:2026-11-16", json.dumps({"10:00": 0.002}))
            zj.set("prev_close:2026-11-16", "500.0")
            attempts = [0]

            class _RejectingZB:
                def is_connected(self):
                    return True

                def now(self):
                    return datetime(2026, 11, 16, 10, 1, tzinfo=mc.NY)

                async def minute_bars_today(self, sym):
                    return [
                        SimpleNamespace(minute=570, open=500.0, high=502.0, low=500.0, close=501.0, volume=10_000.0),
                        SimpleNamespace(minute=599, open=503.0, high=505.0, low=503.0, close=505.0, volume=10_000.0),
                    ]

                async def quotes(self, syms):
                    return {"TQQQ": {"bid": 80.0, "ask": 80.02, "price": 80.01}, "SQQQ": {"bid": 16.0, "ask": 16.02, "price": 16.01}}

                async def account_margin_tags(self):
                    return {"NetLiquidation": 100_000.0, "InitMarginReq": 40_000.0, "MaintMarginReq": 35_000.0,
                            "LookAheadMaintMarginReq": 35_000.0}

                async def positions(self):
                    return []

                async def place_marketable_limit(self, **kw):
                    attempts[0] += 1
                    raise RuntimeError("IBKR rejected ZAB BUY TQQQ (status=Inactive): Error 201")

            zsvc = ZabService(cfg, _RejectingZB(), zj, _SilentNotifier())
            ran1 = asyncio.get_event_loop().run_until_complete(zsvc.tick())
            ran2 = asyncio.get_event_loop().run_until_complete(zsvc.tick())
            self.assertEqual(attempts[0], 1)
            self.assertEqual(ran1, ["ckpt:10:00"])
            self.assertEqual(ran2, [])
            cks = zj.checkpoints("2026-11-16")
            self.assertEqual(cks[0]["action"], "SKIP_LONG")

    def test_8_repeg_brackets_to_actual_moc_fill(self) -> None:
        """Reconcile re-pegs today's newly filled MOC short bracket to actual fill VWAP (no double slip) and Day-1 high."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="paper", data_dir=tmp, slip_per_side=0.005)
            j = Journal(p / "gs.db")
            # Simulate AIXI: 15:45 plan was $2.19 (stop $2.72, target $1.42), actual 16:00 MOC fill was $2.35
            j.set("plan:AIXI", json.dumps({"stop": 2.7238125, "target": 1.4163825, "ref_high": 3.80, "setups": "S5b"}))
            tid, _, _ = j.record_entry_fill("AIXI", "2026-12-02", 2.35, 1037.0,
                                            {"stop": 2.7238125, "target": 1.4163825, "setups": "S5b"})
            # Also a D2 short capped by Day-1 high * 1.01
            j.set("plan:D2X", json.dumps({"stop": 1.194, "target": -1.0, "ref_high": 1.12, "setups": "D2"}))
            tid2, _, _ = j.record_entry_fill("D2X", "2026-12-02", 1.05, 500.0,
                                             {"stop": 1.194, "target": -1.0, "setups": "D2"})

            placed_prot: list[tuple] = []
            cur_orders = [
                OrderInfo(6895, "AIXI", "BUY", "STP", 1037.0, None, 2.72, "PreSubmitted", "stop", 6894, 1037.0),
                OrderInfo(6896, "AIXI", "BUY", "LMT", 1037.0, 1.42, None, "PreSubmitted", "target", 6894, 1037.0),
                OrderInfo(6901, "D2X", "BUY", "STP", 500.0, None, 1.19, "PreSubmitted", "stop", 6900, 500.0),
            ]

            class _RepegBroker:
                def today(self):
                    return date(2026, 12, 2)

                def now(self):
                    return datetime(2026, 12, 2, 16, 15, tzinfo=mc.NY)

                def trading_days_between(self, d0, d1):
                    return mc.trading_days_between(date.fromisoformat(d0), date.fromisoformat(d1))

                async def cancel_preborrow_orders(self, symbol=None, ref="gs-preborrow"):
                    return 0.0

                async def fills_today(self):
                    return []

                async def account(self):
                    return AccountInfo("DU1", 100_000.0, 100_000.0, 10_000.0, 90_000.0)

                async def positions(self):
                    return [
                        PositionInfo("AIXI", -1037.0, 2.35, 2.34, 10.37),
                        PositionInfo("D2X", -500.0, 1.05, 1.04, 5.0),
                    ]

                async def open_orders(self):
                    return list(cur_orders)

                async def daily_bars(self, sym, days=3):
                    if sym == "AIXI":
                        return [Bar("2026-12-02", 1.20, 3.85, 1.15, 2.34, 10_000_000.0)]
                    return [Bar("2026-12-02", 1.10, 1.15, 1.00, 1.04, 12_000_000.0)]

                async def cancel_orders(self, sym, refs=("gs-stop", "gs-target")):
                    nonlocal cur_orders
                    before = len(cur_orders)
                    cur_orders = [o for o in cur_orders if o.symbol != sym]
                    return before - len(cur_orders), True

                async def place_protective(self, sym, shares, stop_px, target_px=0.0):
                    rs = round(stop_px, 2)
                    rt = round(target_px, 2) if target_px > 0 else 0.0
                    placed_prot.append((sym, shares, rs, rt))
                    cur_orders.append(OrderInfo(7000 + len(placed_prot), sym, "BUY", "STP", shares, None, rs,
                                                "PreSubmitted", "stop", 0, shares))
                    if rt > 0:
                        cur_orders.append(OrderInfo(8000 + len(placed_prot), sym, "BUY", "LMT", shares, rt, None,
                                                    "PreSubmitted", "target", 0, shares))
                    return OrderInfo(7000 + len(placed_prot), sym, "BUY", "STP", shares, None, rs,
                                     "PreSubmitted", "stop", 0, shares)

            svc = BotService(cfg, _RepegBroker(), j, _SilentNotifier())
            res = asyncio.get_event_loop().run_until_complete(svc.reconcile())
            self.assertEqual(res["problems"], [])
            # AIXI: 2.35 * 1.25 = 2.9375 -> 2.94; 2.35 * 0.65 = 1.5275 -> 1.53 (high 3.85*1.01 > 2.94)
            # D2X: min(1.05 * 1.20 = 1.26, max(1.15 * 1.01 = 1.1615, 1.05)) -> 1.16, no target
            self.assertEqual(placed_prot, [("AIXI", 1037.0, 2.94, 1.53), ("D2X", 500.0, 1.16, 0.0)])
            by_id = j.trades_by_id()
            self.assertAlmostEqual(by_id[tid]["stop"], 2.35 * 1.25, places=6)
            self.assertAlmostEqual(by_id[tid]["target"], 2.35 * 0.65, places=6)
            self.assertAlmostEqual(by_id[tid2]["stop"], 1.15 * 1.01, places=6)
            self.assertEqual(by_id[tid2]["target"], -1.0)
            # Second reconcile pass is idempotent (no duplicate cancel/replace)
            res2 = asyncio.get_event_loop().run_until_complete(svc.reconcile())
            self.assertEqual(res2["problems"], [])
            self.assertEqual(len(placed_prot), 2)

    def test_9_whatif_uses_virtual_stack_equity_in_paper_only(self) -> None:
        """Paper mode caps whatIf equity at the virtual $100k stack NLV; live mode always uses physical equity."""
        with tempfile.TemporaryDirectory() as tmp:
            class _BigPaperIB:
                async def whatIfOrderAsync(self, c, o):
                    # Exact AIXI scenario: $745k paper acct, IM $72,115 -> $92,674 (+$20,559), MM $68,681 -> $84,234
                    return SimpleNamespace(
                        initMarginBefore="72115", initMarginAfter="92674",
                        maintMarginBefore="68681", maintMarginAfter="84234",
                        equityWithLoanBefore="745061", equityWithLoanAfter="745061",
                    )

                def accountValues(self, acct=""):
                    return []

                def portfolio(self, acct=""):
                    return []

            moc = _FakeOrder(action="SELL", totalQuantity=1037, orderType="MOC")
            # Paper mode with stack_equity = $107,396 -> AIXI triggers IBKR's non-additive 1.10x short stress floor
            # (init 86.3% > 85%, standalone stress maint $84,234 / $107,396 = 78.4% > 40%) -> scaled to 40% maint cap!
            cfg_p = LiveConfig(mode="paper", data_dir=tmp)
            brk_p = IBKRBroker(cfg_p, readonly=False, borrow=None)
            brk_p.account_id = "DU2856040"
            brk_p.ib = _BigPaperIB()
            brk_p.whatif_equity_fn = lambda: 107_396.0
            wm_p = asyncio.get_event_loop().run_until_complete(
                brk_p.whatif_margin_check(SimpleNamespace(symbol="AIXI"), moc, is_short=True, ref_price=2.18)
            )
            self.assertFalse(wm_p["ok"])
            self.assertTrue(wm_p["stress_floor"])
            self.assertAlmostEqual(wm_p["effective_eq"], 107_396.0, places=1)
            expected_stress_scale = (0.40 * 107_396.0) / 84_234.0
            self.assertAlmostEqual(wm_p["scale"], expected_stress_scale, places=4)
            self.assertIn("short_stress_maint", wm_p["reason"])
            self.assertIn("stack_eq=$107,396", wm_p["reason"])

            # Additive short (non-stress-floor, ia/ma != 1.10) still scales linearly on init cap using stack_equity
            class _AdditivePaperIB(_BigPaperIB):
                async def whatIfOrderAsync(self, c, o):
                    return SimpleNamespace(
                        initMarginBefore="72115", initMarginAfter="92674",
                        maintMarginBefore="68681", maintMarginAfter="73681",
                        equityWithLoanBefore="745061", equityWithLoanAfter="745061",
                    )

            brk_p.ib = _AdditivePaperIB()
            wm_add = asyncio.get_event_loop().run_until_complete(
                brk_p.whatif_margin_check(SimpleNamespace(symbol="NRSN"), moc, is_short=True, ref_price=2.18)
            )
            self.assertFalse(wm_add["ok"])
            self.assertFalse(wm_add["stress_floor"])
            expected_init_scale = (0.85 * 107_396.0 - 72_115.0) / (92_674.0 - 72_115.0)
            self.assertAlmostEqual(wm_add["scale"], expected_init_scale, places=4)
            brk_p.ib = _BigPaperIB()

            # Preborrow lock also uses virtual stack equity in paper mode (EZGO +$512k spike -> scaled sharply)
            lmt = _FakeOrder(action="SELL", totalQuantity=3284, orderType="LMT", lmtPrice=12.6)
            pb = asyncio.get_event_loop().run_until_complete(
                brk_p._whatif_preborrow_scale(SimpleNamespace(symbol="AIXI"), lmt, ref_price=2.18)
            )
            self.assertTrue(pb["ok"])  # 92,674 / 107,396 = 86.3% <= 97% preborrow init cap and 78.4% <= 92% maint cap

            # Live mode ignores whatif_equity_fn and uses physical equity ($745,061 -> 12.4% <= 85% -> ok)
            cfg_l = LiveConfig(mode="live", data_dir=tmp, allow_live=True)
            brk_l = IBKRBroker(cfg_l, readonly=False, borrow=None)
            brk_l.account_id = "U1234567"
            brk_l.ib = _BigPaperIB()
            brk_l.whatif_equity_fn = lambda: 107_396.0
            wm_l = asyncio.get_event_loop().run_until_complete(
                brk_l.whatif_margin_check(SimpleNamespace(symbol="AIXI"), moc, is_short=True, ref_price=2.18)
            )
            self.assertTrue(wm_l["ok"])
            self.assertEqual(wm_l["scale"], 1.0)
            self.assertAlmostEqual(wm_l["effective_eq"], 745_061.0, places=1)

    def test_10_short_unprotected_filled_parent_vs_waiting_child(self) -> None:
        """SHORT_UNPROTECTED accepts armed PreSubmitted stop whose parent filled, but rejects waiting child stops."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="paper", data_dir=tmp)
            cfg.diagnostics.probe_margins = False
            cfg.diagnostics.poll_open_borrows = False
            st = DiagnosticsStore(p / "diag.db", enabled=True)
            brk = IBKRBroker(cfg, readonly=True, borrow=None)
            brk.account_id = "DU1"

            def _run_with_trades(trades_list):
                class _IB:
                    clientId = 17

                    def isConnected(self):
                        return True

                    async def accountSummaryAsync(self, acct=""):
                        return [
                            SimpleNamespace(account="DU1", currency="USD", tag="NetLiquidation", value="100000"),
                            SimpleNamespace(account="DU1", currency="USD", tag="MaintMarginReq", value="30000"),
                            SimpleNamespace(account="DU1", currency="USD", tag="ExcessLiquidity", value="70000"),
                        ]

                    def portfolio(self, acct=""):
                        return [SimpleNamespace(contract=SimpleNamespace(symbol="AIXI", secType="STK"),
                                                position=-1037.0, averageCost=2.35, marketPrice=2.34, marketValue=-2426.58)]

                    def openTrades(self):
                        return trades_list

                brk.ib = _IB()
                runner = DiagnosticsRunner(cfg, st, _SilentNotifier(), brokers=[brk])
                checks = asyncio.get_event_loop().run_until_complete(runner.run_checkpoint("2026-12-02", "post_recon"))
                return next(c for c in checks if c["code"] == "SHORT_UNPROTECTED")

            # A) Entry-night armed stop: parent 6894 already filled (not in openTrades), whyHeld='trigger' -> OK
            c_armed = _run_with_trades([
                SimpleNamespace(
                    contract=SimpleNamespace(symbol="AIXI"),
                    order=SimpleNamespace(orderId=6895, action="BUY", orderType="STP", tif="GTC",
                                          totalQuantity=1037.0, lmtPrice=None, auxPrice=2.72,
                                          orderRef="gs-stop", parentId=6894),
                    orderStatus=SimpleNamespace(status="PreSubmitted", remaining=1037.0, whyHeld="trigger"),
                )
            ])
            self.assertEqual(c_armed["status"], "ok")

            # B) Child stop still held by whyHeld='child,trigger' -> BAD
            c_held = _run_with_trades([
                SimpleNamespace(
                    contract=SimpleNamespace(symbol="AIXI"),
                    order=SimpleNamespace(orderId=6895, action="BUY", orderType="STP", tif="GTC",
                                          totalQuantity=1037.0, lmtPrice=None, auxPrice=2.72,
                                          orderRef="gs-stop", parentId=6894),
                    orderStatus=SimpleNamespace(status="PreSubmitted", remaining=1037.0, whyHeld="child,trigger"),
                )
            ])
            self.assertEqual(c_held["status"], "bad")

            # C) Child stop whose parent 6894 is still working in openTrades -> BAD
            c_parent_open = _run_with_trades([
                SimpleNamespace(
                    contract=SimpleNamespace(symbol="AIXI"),
                    order=SimpleNamespace(orderId=6894, action="SELL", orderType="MOC", tif="DAY",
                                          totalQuantity=1037.0, lmtPrice=None, auxPrice=None,
                                          orderRef="gs-entry", parentId=0),
                    orderStatus=SimpleNamespace(status="PendingSubmit", remaining=1037.0, whyHeld=""),
                ),
                SimpleNamespace(
                    contract=SimpleNamespace(symbol="AIXI"),
                    order=SimpleNamespace(orderId=6895, action="BUY", orderType="STP", tif="GTC",
                                          totalQuantity=1037.0, lmtPrice=None, auxPrice=2.72,
                                          orderRef="gs-stop", parentId=6894),
                    orderStatus=SimpleNamespace(status="PreSubmitted", remaining=1037.0, whyHeld=""),
                ),
            ])
            self.assertEqual(c_parent_open["status"], "bad")

    def test_11_live_regt_and_sma_moc_guard(self) -> None:
        """Live MOC whatIf uses RegTMargin when LookAheadInitMarginReq == InitMarginReq, and clamps on SMA."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LiveConfig(mode="live", allow_live=True, data_dir=tmp)
            brk = IBKRBroker(cfg, readonly=False, borrow=None)
            brk.account_id = "U1"

            # A) LookAheadInitMarginReq equals InitMarginReq ($13k), but RegTMargin is $16k on $20k ELV.
            #    Short 200 sh @ $10 -> intraday d_init=$630 (looks 68.2% OK), EOD Reg-T=$1,000 ($5/sh) ->
            #    $16k + $1k = $17k (85% limit = $17k; test with RegTMargin=$16,500 -> room $500 -> scale=0.50).
            class _RegTIB:
                async def whatIfOrderAsync(self, c, o):
                    return SimpleNamespace(
                        initMarginBefore="13000", initMarginAfter="13630",
                        maintMarginBefore="12000", maintMarginAfter="12600",
                        equityWithLoanBefore="20000", equityWithLoanAfter="20000",
                    )

                def accountValues(self, acct=""):
                    return [
                        SimpleNamespace(account="U1", currency="USD", tag="InitMarginReq", value="13000"),
                        SimpleNamespace(account="U1", currency="USD", tag="LookAheadInitMarginReq", value="13000"),
                        SimpleNamespace(account="U1", currency="USD", tag="RegTMargin", value="16500"),
                        SimpleNamespace(account="U1", currency="USD", tag="SMA", value="10000"),
                    ]

                def portfolio(self, acct=""):
                    return []

            brk.ib = _RegTIB()
            moc = _FakeOrder(action="SELL", totalQuantity=200, orderType="MOC")
            wm = asyncio.get_event_loop().run_until_complete(
                brk.whatif_margin_check(SimpleNamespace(symbol="ABC"), moc, is_short=True, ref_price=10.0)
            )
            self.assertFalse(wm["ok"])
            self.assertAlmostEqual(wm["scale"], 0.50, places=3)
            self.assertIn("eod_regt_init", wm["reason"])

            # B) Tight SMA ($1,500 on $20k ELV -> 5% buffer = $1,000 -> room = $500) scales $1,000 MOC short to 0.50
            class _TightSMAIB(_RegTIB):
                def accountValues(self, acct=""):
                    return [
                        SimpleNamespace(account="U1", currency="USD", tag="InitMarginReq", value="5000"),
                        SimpleNamespace(account="U1", currency="USD", tag="LookAheadInitMarginReq", value="5000"),
                        SimpleNamespace(account="U1", currency="USD", tag="RegTMargin", value="6000"),
                        SimpleNamespace(account="U1", currency="USD", tag="SMA", value="1500"),
                    ]

                async def whatIfOrderAsync(self, c, o):
                    return SimpleNamespace(
                        initMarginBefore="5000", initMarginAfter="5630",
                        maintMarginBefore="4500", maintMarginAfter="5100",
                        equityWithLoanBefore="20000", equityWithLoanAfter="20000",
                    )

            brk.ib = _TightSMAIB()
            wm_sma = asyncio.get_event_loop().run_until_complete(
                brk.whatif_margin_check(SimpleNamespace(symbol="ABC"), moc, is_short=True, ref_price=10.0)
            )
            self.assertFalse(wm_sma["ok"])
            self.assertAlmostEqual(wm_sma["scale"], 0.50, places=3)
            self.assertIn("eod_sma", wm_sma["reason"])

    def test_12_small_account_margin_probes_stay_within_headroom(self) -> None:
        """Margin probes cap SPY/TQQQ/SVIX and short sizes to AvailableFunds so $19k live accounts never hit Error 201."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = LiveConfig(mode="live", allow_live=True, data_dir=tmp)
            cfg.diagnostics.enabled = True
            cfg.diagnostics.probe_margins = True
            st = DiagnosticsStore(p / "diag.db", enabled=True)
            probed: list[tuple[str, str, float]] = []

            class _SmallAcctIB:
                def isConnected(self):
                    return True

                async def qualifyContractsAsync(self, *cs):
                    return list(cs)

                async def reqTickersAsync(self, c):
                    px_map = {"SPY": 700.0, "TQQQ": 50.0, "SVIX": 17.0, "SPWH": 2.60}
                    px = px_map.get(c.symbol, 10.0)
                    return [SimpleNamespace(bid=px, ask=px, last=px, close=px)]

                async def whatIfOrderAsync(self, c, o):
                    probed.append((c.symbol, o.orderType, float(o.totalQuantity)))
                    return SimpleNamespace(
                        initMarginBefore="2000", initMarginAfter="3500",
                        maintMarginBefore="1800", maintMarginAfter="3100",
                        equityWithLoanBefore="19000", equityWithLoanAfter="19000",
                    )

            br = SimpleNamespace(account_id="U1", ib=_SmallAcctIB(), is_connected=lambda: True)
            runner = DiagnosticsRunner(cfg, st, _SilentNotifier(), brokers=[br])
            positions = {"SPWH": {"shares": -144.0, "mark": 2.60, "avg_cost": 2.68, "val": -374.4}}
            tags = {"NetLiquidation": 19_000.0, "AvailableFunds": 16_000.0, "ExcessLiquidity": 17_000.0}
            asyncio.get_event_loop().run_until_complete(
                runner._run_margin_probes(br, "2026-12-18", "pre_short", positions, tags=tags)
            )
            by_sym = {s: q for s, _, q in probed}
            # SPY @ $700 with $16k avail -> 50% = $8k -> 12 shares ($8.4k), NOT 100 shares ($70k)!
            self.assertLessEqual(by_sym["SPY"], 15.0)
            # TQQQ @ $50 with $16k avail -> 25% = $4k -> 80 shares ($4k)
            self.assertLessEqual(by_sym["TQQQ"], 100.0)
            # SPWH short @ $2.60 -> 8% of $16k = $1,280 -> <= 500 shares (not $5k / 1924 shares)
            self.assertLessEqual(by_sym["SPWH"], 550.0)

    def test_13_scanner_timeout_never_hangs_and_cancels_subscription(self) -> None:
        """A hung IBKR scanner request times out cleanly, cancels its reqId, and still returns other scan codes."""
        import sys
        import time
        import types

        with tempfile.TemporaryDirectory() as tmp:
            cfg = LiveConfig(mode="live", allow_live=True, data_dir=tmp)
            brk = IBKRBroker(cfg, readonly=False, borrow=None)
            brk.scanner_timeout_s = 0.05
            cancelled: list[int] = []
            ended: list[int] = []

            class _FakeWrapper:
                def __init__(self):
                    self._n = 0

                def startReq(self, req_id, container=None):
                    fut = asyncio.get_event_loop().create_future()
                    if container.scan_code == "TOP_PERC_GAIN":
                        row = SimpleNamespace(contractDetails=SimpleNamespace(contract=SimpleNamespace(symbol="JUNS")))
                        fut.set_result([row])
                    elif container.scan_code == "HOT_BY_PRICE_RANGE":
                        row = SimpleNamespace(contractDetails=SimpleNamespace(contract=SimpleNamespace(symbol="SPWH")))
                        fut.set_result([row])
                    # HOT_BY_VOLUME never resolves (simulates dropped scannerDataEnd from IBKR)
                    return fut

                def _endReq(self, req_id, result=None, success=True):
                    ended.append(req_id)

            class _FakeIB:
                def __init__(self):
                    self.wrapper = _FakeWrapper()
                    self._req = 100

                def reqScannerSubscription(self, sub, opts, filters):
                    self._req += 1
                    return SimpleNamespace(reqId=self._req, scan_code=sub.scanCode)

                def cancelScannerSubscription(self, data_list):
                    cancelled.append(data_list.reqId)

            brk.ib = _FakeIB()
            fake_mod = types.ModuleType("ib_async")
            fake_mod.ScannerSubscription = lambda **kw: SimpleNamespace(**kw)
            fake_mod.TagValue = lambda k, v: (k, v)
            prev_mod = sys.modules.get("ib_async")
            sys.modules["ib_async"] = fake_mod
            try:
                t0 = time.monotonic()
                syms = asyncio.get_event_loop().run_until_complete(brk.movers())
                elapsed = time.monotonic() - t0
            finally:
                if prev_mod is None:
                    sys.modules.pop("ib_async", None)
                else:
                    sys.modules["ib_async"] = prev_mod

            self.assertEqual(syms, ["JUNS", "SPWH"])
            self.assertLess(elapsed, 0.5)
            # All 3 reqIds (101, 102 hung, 103) were cancelled and cleaned up cleanly
            self.assertEqual(cancelled, [101, 102, 103])
            self.assertEqual(ended, [101, 102, 103])


if __name__ == "__main__":
    unittest.main()

