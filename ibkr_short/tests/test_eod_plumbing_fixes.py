"""Stateful multi-service EOD integration & unit tests for the 4 slot-4 / margin plumbing fixes:

1. Explicit `combo.p3_enabled` boolean (replaces the `svix_max_pct = 0` uncapped footgun).
2. Pre-trade `whatIf` check on 3-Pillar BUYs before Phase-1 crowding trims (replays 2026-12-03 AIXI + SVIX).
3. Dec 31 quarter-end Coffee-Can & Golden state-commit protection + next-session retry on blocked BUYs.
4. Shared-broker 15:46 ZAB -> Combo margin release (`zab_peer.release_for_combo`).
5. Non-additive IBKR 1.10x short stress-floor detection (`CODX`, `AIXI`, stacked `BIAF` vs normal additive shorts).
"""
from __future__ import annotations

import asyncio
import math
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

from trading_system.live import combo_rules as R  # noqa: E402
from trading_system.live import daily_check  # noqa: E402
from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live.broker import Bar, FillInfo, IBKRBroker, PositionInfo  # noqa: E402
from trading_system.live.combo_broker import ComboBroker, role_for_ref  # noqa: E402
from trading_system.live.combo_journal import ComboJournal  # noqa: E402
from trading_system.live.combo_service import ComboService  # noqa: E402
from trading_system.live.config import LiveConfig, _apply  # noqa: E402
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


class _StatefulIB:
    """Shared stateful IBKR mock modeling additive ETF margin PLUS an optional non-additive short stress floor."""

    def __init__(self, equity: float, prices: dict[str, float], positions: dict[str, float],
                 stress_floor_init: float = 0.0, stress_floor_maint: float = 0.0,
                 blocked_symbols: set[str] | None = None):
        self.equity = float(equity)
        self.prices = dict(prices)
        self.positions = {k: float(v) for k, v in positions.items() if v}
        self.stress_floor_init = float(stress_floor_init)
        self.stress_floor_maint = float(stress_floor_maint)
        self.blocked_symbols = set(blocked_symbols or ())
        self._oid = 100
        self.placed_orders: list[dict] = []
        self.fills: list[FillInfo] = []
        self._day = "2026-12-03"

    def isConnected(self) -> bool:
        return True

    def _rates(self, sym: str) -> tuple[float, float]:
        if sym in ("TQQQ", "SQQQ", "TMF", "TMV"):
            return 0.7875, 0.75
        if sym == "UGL":
            return 0.525, 0.50
        if sym == "SVIX":
            return 0.2625, 0.25
        if sym in ("IEF", "GLD", "SGOV"):
            return 0.2625, 0.25
        return 0.50, 0.30

    def _margin_for(self, pos: dict[str, float]) -> tuple[float, float]:
        reg_i = 0.0
        reg_m = 0.0
        for sym, sh in pos.items():
            if sh == 0:
                continue
            px = self.prices.get(sym, 50.0)
            ri, rm = self._rates(sym)
            if sh > 0:
                reg_i += sh * px * ri
                reg_m += sh * px * rm
        init_m = max(reg_i, self.stress_floor_init)
        maint_m = max(reg_m, self.stress_floor_maint)
        return init_m, maint_m

    def current_margins(self) -> tuple[float, float]:
        return self._margin_for(self.positions)

    def accountValues(self, acct: str = ""):
        im, mm = self.current_margins()
        avail = max(0.0, self.equity - im)
        return [
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="NetLiquidation", value=str(self.equity)),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="AvailableFunds", value=str(avail)),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="LookAheadAvailableFunds", value=str(avail)),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="SMA", value=str(avail + 50_000.0)),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="ExcessLiquidity", value=str(max(0.0, self.equity - mm))),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="InitMarginReq", value=str(im)),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="LookAheadInitMarginReq", value=str(im)),
            SimpleNamespace(account=acct or "DU1", currency="USD", tag="MaintMarginReq", value=str(mm)),
        ]

    def portfolio(self, acct: str = ""):
        out = []
        for sym, sh in self.positions.items():
            px = self.prices.get(sym, 50.0)
            out.append(SimpleNamespace(
                contract=SimpleNamespace(symbol=sym, secType="STK"),
                position=sh, marketPrice=px, averageCost=px, unrealizedPNL=0.0,
            ))
        return out

    async def whatIfOrderAsync(self, contract, order):
        sym = contract.symbol
        if sym in self.blocked_symbols and order.action == "BUY":
            # Simulate margin breach specifically on this symbol
            return SimpleNamespace(
                initMarginBefore=str(self.equity * 0.90),
                initMarginAfter=str(self.equity * 0.96),
                maintMarginBefore=str(self.equity * 0.82),
                maintMarginAfter=str(self.equity * 0.88),
                equityWithLoanBefore=str(self.equity),
                equityWithLoanAfter=str(self.equity),
            )
        ib, mb = self.current_margins()
        after_pos = dict(self.positions)
        sgn = 1.0 if order.action == "BUY" else -1.0
        after_pos[sym] = after_pos.get(sym, 0.0) + sgn * float(order.totalQuantity)
        ia, ma = self._margin_for(after_pos)
        return SimpleNamespace(
            initMarginBefore=str(ib), initMarginAfter=str(ia),
            maintMarginBefore=str(mb), maintMarginAfter=str(ma),
            equityWithLoanBefore=str(self.equity), equityWithLoanAfter=str(self.equity),
        )

    def placeOrder(self, contract, order):
        self._oid += 1
        order.orderId = self._oid
        sym = contract.symbol
        qty = float(order.totalQuantity)
        px = self.prices.get(sym, float(order.lmtPrice or 50.0))
        sgn = 1.0 if order.action == "BUY" else -1.0
        self.positions[sym] = self.positions.get(sym, 0.0) + sgn * qty
        if abs(self.positions[sym]) < 1e-9:
            self.positions.pop(sym, None)
        self.placed_orders.append({
            "id": self._oid, "symbol": sym, "action": order.action,
            "qty": qty, "ref": order.orderRef, "price": px,
        })
        self.fills.append(FillInfo(
            f"ex{self._oid}", sym, "BOT" if order.action == "BUY" else "SLD",
            qty, px, self._day, role_for_ref(order.orderRef or ""), 1.0,
        ))
        return SimpleNamespace(
            order=order,
            orderStatus=SimpleNamespace(status="Filled", filled=qty, remaining=0.0, avgFillPrice=px),
        )


class _TestComboBroker(ComboBroker):
    """Real ComboBroker (uses real place_limit + preview_buy_margin + whatif_margin_check) wired to _StatefulIB."""

    def __init__(self, cfg: LiveConfig, ib: _StatefulIB, hist: dict[str, list[tuple[str, float]]],
                 cal_days: list[str], today_iso: str):
        super().__init__(cfg, readonly=False)
        self.ib = ib
        self.account_id = "DU1"
        self._hist = hist
        self._cal = [date.fromisoformat(d) for d in cal_days]
        self._today = date.fromisoformat(today_iso)
        self.ib._day = today_iso
        self.missing_quotes: set[str] = set()

    def is_connected(self) -> bool:
        return True

    def today(self) -> date:
        return self._today

    def now(self) -> datetime:
        return datetime(self._today.year, self._today.month, self._today.day, 15, 46, tzinfo=mc.NY)

    def is_trading_day(self, d: date) -> bool:
        return d in self._cal

    def prev_trading_day(self, d: date) -> date:
        prevs = [x for x in self._cal if x < d]
        return prevs[-1]

    def next_trading_day(self, d: date) -> date:
        nxts = [x for x in self._cal if x > d]
        return nxts[0]

    def month_trading_days(self, d: date) -> list[date]:
        return [x for x in self._cal if x.year == d.year and x.month == d.month]

    async def _contract(self, symbol: str):
        return SimpleNamespace(symbol=symbol, secType="STK")

    async def daily_bars(self, symbol: str, days: int = 260) -> list[Bar]:
        cut = self._today.isoformat()
        rows = [(d, px) for d, px in self._hist.get(symbol, []) if d < cut][-days:]
        return [Bar(d, px, px, px, px, 1_000_000.0) for d, px in rows]

    async def quotes(self, symbols: list[str]) -> dict:
        out = {}
        for s in symbols:
            if s in self.missing_quotes:
                continue
            px = self.ib.prices.get(s)
            if px is None:
                continue
            if s in ("VIX", "VIX9D", "VIX3M", "XSP", "SPX"):
                out[s] = {"bid": px, "ask": px, "last": px, "close": px, "price": px}
            else:
                out[s] = {"bid": px * 0.9999, "ask": px * 1.0001, "last": px, "close": px, "price": px}
        return out

    async def account_funds(self) -> dict:
        out = {}
        for v in self.ib.accountValues(self.account_id):
            out[v.tag] = float(v.value)
        return out

    async def positions(self) -> list:
        return [PositionInfo(s, sh, self.ib.prices.get(s, 50.0), self.ib.prices.get(s, 50.0), 0.0)
                for s, sh in self.ib.positions.items() if sh]

    async def fills_today(self) -> list:
        day = self._today.isoformat()
        return [f for f in self.ib.fills if f.day == day]

    async def combo_fills_today(self) -> list:
        return [f for f in await self.fills_today() if f.role.startswith("combo-")]


class _SharedZabBroker:
    """ZAB broker facade hitting the exact same _StatefulIB as _TestComboBroker."""

    def __init__(self, ib: _StatefulIB):
        self.ib = ib
        self.whatif_equity_fn = None

    def is_connected(self) -> bool:
        return True

    async def account_margin_tags(self) -> dict[str, float]:
        return {v.tag: float(v.value) for v in self.ib.accountValues("DU1")}

    async def positions(self) -> list[PositionInfo]:
        return [PositionInfo(s, sh, self.ib.prices.get(s, 50.0), self.ib.prices.get(s, 50.0), 0.0)
                for s, sh in self.ib.positions.items() if sh]

    async def quote(self, sym: str) -> dict:
        px = self.ib.prices[sym]
        return {"bid": px, "ask": px * 1.0002, "price": px}

    async def cancel_zab_orders(self, sym: str) -> int:
        return 0

    async def place_marketable_limit(self, symbol: str, action: str, qty: int, ref_price: float,
                                     limit_offset_pct: float = 0.002, order_ref: str = "zb-trim") -> dict:
        c = SimpleNamespace(symbol=symbol, secType="STK")
        o = _FakeOrder(action=action, totalQuantity=int(qty), orderType="LMT", lmtPrice=ref_price, orderRef=order_ref)
        tr = self.ib.placeOrder(c, o)
        return {"order_id": tr.order.orderId, "status": "Filled", "filled": float(qty),
                "avg_price": float(self.ib.prices[symbol])}

    async def order_progress(self, oid: int) -> dict:
        o = next(x for x in self.ib.placed_orders if x["id"] == oid)
        return {"filled": o["qty"], "avg_price": o["price"], "working": False}


def _make_hist_and_cal() -> tuple[list[str], dict[str, list[tuple[str, float]]], dict[str, float]]:
    """Build 260 trading days through early Jan 2027 including 2026-12-03, 2026-12-31 (Q4 end), and 2027-01-04."""
    days = []
    d = date(2025, 12, 1)
    while d <= date(2027, 2, 5):
        if d.weekday() < 5 and d not in (
            date(2025, 12, 25), date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
            date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3),
            date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1),
            date(2027, 1, 18),
        ):
            days.append(d.isoformat())
        d = date.fromordinal(d.toordinal() + 1)

    hist: dict[str, list[tuple[str, float]]] = {}
    n = len(days)
    # Uptrending IEF, GLD, QQQ so S11 = (0.5, 0.5, 0.0) and QQQ > SMA200
    hist["IEF"] = [(days[i], 90.0 + 0.05 * i) for i in range(n)]
    hist["GLD"] = [(days[i], 200.0 + 0.10 * i) for i in range(n)]
    hist["QQQ"] = [(days[i], 450.0 + 0.25 * i) for i in range(n)]
    hist["SPY"] = [(days[i], 550.0 + 0.30 * i) for i in range(n)]
    hist["TLT"] = [(days[i], 95.0 - 0.02 * i) for i in range(n)]
    # VIX term structure tuned so P3 fires cleanly on Mon/Wed/Fri holding sessions:
    # ratio_hist ~ 0.92, live VIX/VIX3M = 0.85 -> ts_vel10 ~ 0.93 < 0.95, ts_30_90 = 0.85 < 0.96, ts_9_30 = 0.90 < 0.98
    hist["VIX"] = [(days[i], 18.4) for i in range(n)]
    hist["VIX3M"] = [(days[i], 20.0) for i in range(n)]
    hist["VIXY"] = [(days[i], 30.0) for i in range(n)]
    prices = {
        "TQQQ": 50.0, "SQQQ": 45.0, "IEF": 105.0, "GLD": 230.0, "SGOV": 100.0,
        "TMF": 40.0, "TMV": 45.0, "UGL": 36.0, "SVIX": 20.0,
        "SPY": 640.0, "TLT": 88.0, "QQQ": 520.0, "XSP": 640.0,
        "VIX": 17.0, "VIX9D": 15.3, "VIX3M": 20.0, "VIXY": 31.0,
        "C00": 100.0, "C01": 100.0, "C02": 100.0, "C03": 100.0, "C04": 100.0, "C05": 100.0, "C99": 100.0,
    }
    return days, hist, prices


def _make_cfg(tmp: str, *, mode: str = "live", p3_enabled: bool = True, svix_max_pct: float = 0.125,
              cc_enabled: bool = False, initial_capital: float = 100_000.0) -> LiveConfig:
    cfg = LiveConfig(mode=mode, allow_live=(mode == "live"), data_dir=tmp, initial_capital=initial_capital)
    cfg.combo.enabled = True
    cfg.combo.trade = True
    cfg.combo.pcs_enabled = False
    cfg.combo.pcs_trade = False
    cfg.combo.initial_capital = initial_capital
    cfg.combo.golden_weight = 0.60 if cc_enabled else 0.60
    cfg.combo.cc_enabled = cc_enabled
    cfg.combo.cc_weight = 0.40 if cc_enabled else 0.0
    cfg.combo.cc_top_n = 4
    cfg.combo.cc_keep_n = 10
    cfg.combo.threep_dose = 0.35
    cfg.combo.p3_enabled = p3_enabled
    cfg.combo.svix_max_pct = svix_max_pct
    cfg.combo.regt_max_util = 0.75
    cfg.combo.sgov_as_cash = True
    cfg.combo.min_trade_usd = 50.0
    cfg.combo.drift_band_pct = 0.02
    cfg.zab.enabled = True
    cfg.zab.trade = True
    cfg.validate()
    return cfg


class EodPlumbingFixesTests(unittest.TestCase):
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

    def test_1_p3_enabled_flag_replaces_svix_zero_footgun(self) -> None:
        """p3_enabled=False disables SVIX cleanly (exits held SVIX, ignores missing VIX, passes daily_check)."""
        cfg = LiveConfig()
        _apply(cfg, {"combo": {"enabled": True, "threep_dose": 0.35, "p3_enabled": False, "svix_max_pct": 0.0}})
        cfg.validate()
        self.assertFalse(cfg.combo.p3_enabled)

        days, hist, prices = _make_hist_and_cal()
        # 2026-12-03 is Thursday -> t_next is Friday (dow=4, Mon/Wed/Fri P3 window; tdm=4 -> P1=TMV, P2=UGL)
        day = "2026-12-03"
        prev_day = days[days.index(day) - 1]
        prev_days = days[days.index(day) - 9:days.index(day)]
        hist_cut = {k: [(d, px) for d, px in v if d < day] for k, v in hist.items()}

        # With p3_enabled=True and svix_max_pct=0.0, SVIX is uncapped (31.92%)
        tp_uncapped = R.threep_evaluate(prev_day, "2026-11-30", 4, 18, 4, prices, hist_cut,
                                        prev_days=prev_days, dose=0.35, svix_max_pct=0.0, p3_enabled=True)
        self.assertTrue(tp_uncapped["P3"]["on"])
        self.assertAlmostEqual(tp_uncapped["weights"]["SVIX"], 0.3192, places=6)

        # With p3_enabled=False (even with svix_max_pct=0.0 and missing VIX quotes!), SVIX weight is strictly 0
        no_vix_prices = {k: v for k, v in prices.items() if k not in ("VIX", "VIX9D", "VIX3M", "VIXY")}
        tp_off = R.threep_evaluate(prev_day, "2026-11-30", 4, 18, 4, no_vix_prices, hist_cut,
                                   prev_days=prev_days, dose=0.35, svix_max_pct=0.0, p3_enabled=False)
        self.assertFalse(tp_off["P3"]["on"])
        self.assertEqual(tp_off["weights"]["SVIX"], 0.0)
        self.assertNotIn("missing", tp_off["P3"]["reason"])

        # End-to-end through ComboService + daily_check: exits a held SVIX position and never buys SVIX
        with tempfile.TemporaryDirectory() as tmp:
            cfg_off = _make_cfg(tmp, p3_enabled=False, svix_max_pct=0.0)
            ib = _StatefulIB(100_000.0, prices, {"TQQQ": 240, "IEF": 228, "GLD": 104, "TMV": 700, "UGL": 1100, "SVIX": 200})
            brk = _TestComboBroker(cfg_off, ib, hist, days, day)
            brk.missing_quotes = {"VIX", "VIX9D", "VIX3M"}
            cj = ComboJournal(Path(tmp) / "combo-live.db")
            cj.cash_flow("2026-11-30", "deposit", 100_000.0, "init")
            for sym, sh, sl in (("TQQQ", 240, "golden"), ("IEF", 228, "golden"), ("GLD", 104, "golden"),
                                ("TMV", 700, "3p"), ("UGL", 1100, "3p"), ("SVIX", 200, "3p")):
                cj.book_fill(f"seed-{sym}", "2026-11-30", sym, sl, "BUY", sh, prices[sym], 0.0, "real")
            cj.set_json("golden", {"initialized": True, "state": [0.5, 0.5, 0.0], "pending": False,
                                   "month": "2026-12", "year": "2026", "b_cash": 0.0})
            svc = ComboService(cfg_off, brk, cj, _SilentNotifier())
            res = asyncio.get_event_loop().run_until_complete(svc.stage_decision(day))
            self.assertFalse(res["p3"])
            self.assertEqual(cj.shares().get("SVIX", 0.0), 0.0)  # held SVIX exited cleanly
            self.assertTrue(any(o["symbol"] == "SVIX" and o["action"] == "SELL" and o["qty"] == 200 for o in ib.placed_orders))
            sig = cj.last_signals()
            self.assertEqual(sig["problems"], [])  # no spurious missing-VIX alert
            mism = daily_check.recompute_combo(sig, cfg_off.combo, None)
            self.assertEqual(mism, [], mism)

    def test_2_blocked_svix_never_trims_tmv_and_ugl_2026_12_03_replay(self) -> None:
        """Exact 2026-12-03 replay: when AIXI pins InitMargin > 85% (d_init == 0), SVIX is dropped BEFORE trimming TMV/UGL."""
        days, hist, prices = _make_hist_and_cal()
        day = "2026-12-03"  # Thu -> Fri holding day: P1=TMV, P2=UGL, P3=SVIX all ON; Reg-T 75% binds when SVIX is on!

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, mode="paper", p3_enabled=True, svix_max_pct=0.125, initial_capital=107_404.0)
            # Start with TMV & UGL already at their exact 2-pillar (no-SVIX) Reg-T-scaled targets so only SVIX would crowd them
            base_g = {"TQQQ": 12_888.0, "IEF": 25_777.0, "GLD": 25_777.0, "SGOV": 0.0}
            base_3p = {"TMF": 0.0, "TMV": 0.336 * 107_404.0, "UGL": 0.4368 * 107_404.0, "SVIX": 0.0}
            rg_no_svix = R.regt_scale_3p({**base_g, **base_3p}, 107_404.0, 0.75)
            init_sh = {
                "TQQQ": int(base_g["TQQQ"] // prices["TQQQ"]),
                "IEF": int(base_g["IEF"] // prices["IEF"]),
                "GLD": int(base_g["GLD"] // prices["GLD"]),
                "TMV": int(rg_no_svix["targets"]["TMV"] // prices["TMV"]),
                "UGL": int(rg_no_svix["targets"]["UGL"] // prices["UGL"]),
            }
            # Stateful IBKR with $749.5k paper acct and AIXI pinning InitMargin = $92,690 (86.3% of $107,404 stack!)
            ib = _StatefulIB(749_569.0, prices, {**init_sh, "AIXI": -1037},
                             stress_floor_init=92_690.0, stress_floor_maint=84_248.0)
            brk = _TestComboBroker(cfg, ib, hist, days, day)
            brk.whatif_equity_fn = lambda: 107_404.0
            cj = ComboJournal(Path(tmp) / "combo-paper.db")
            cj.cash_flow("2026-11-30", "deposit", 107_404.0, "init")
            for sym, sh in init_sh.items():
                cj.book_fill(f"seed-{sym}", "2026-11-30", sym, R.SLEEVE_OF[sym], "BUY", sh, prices[sym], 0.0, "real")
            cj.set_json("golden", {"initialized": True, "state": [0.5, 0.5, 0.0], "pending": False,
                                   "month": "2026-12", "year": "2026", "b_cash": 0.0})

            svc = ComboService(cfg, brk, cj, _SilentNotifier())
            res = asyncio.get_event_loop().run_until_complete(svc.stage_decision(day))
            self.assertTrue(res["p3"])
            # CRITICAL: ZERO orders sent — TMV and UGL were NOT trimmed and SVIX was NOT sent!
            self.assertEqual(ib.placed_orders, [], f"Expected no trims when SVIX is blocked, got {ib.placed_orders}")
            self.assertEqual(cj.shares()["TMV"], init_sh["TMV"])
            self.assertEqual(cj.shares()["UGL"], init_sh["UGL"])
            self.assertEqual(cj.shares().get("SVIX", 0.0), 0.0)
            sig = cj.last_signals()
            self.assertIn("SVIX", sig.get("whatif_blocked") or {})
            self.assertTrue(any("SVIX" in p and "before trimming" in p for p in sig["problems"]))
            # daily_check still validates the adjusted targets cleanly
            self.assertEqual(daily_check.recompute_combo(sig, cfg.combo, None), [])

        # Complement: with additive margin (no stress floor) where trimming TMV/UGL DOES free room, SVIX buys cleanly!
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, mode="live", p3_enabled=True, svix_max_pct=0.125, initial_capital=107_404.0)
            ib_ok = _StatefulIB(107_404.0, prices, init_sh)  # additive: ~77% init -> plenty of room after trims
            brk_ok = _TestComboBroker(cfg, ib_ok, hist, days, day)
            cj_ok = ComboJournal(Path(tmp) / "combo-live.db")
            cj_ok.cash_flow("2026-11-30", "deposit", 107_404.0, "init")
            for sym, sh in init_sh.items():
                cj_ok.book_fill(f"seed-{sym}", "2026-11-30", sym, R.SLEEVE_OF[sym], "BUY", sh, prices[sym], 0.0, "real")
            cj_ok.set_json("golden", {"initialized": True, "state": [0.5, 0.5, 0.0], "pending": False,
                                      "month": "2026-12", "year": "2026", "b_cash": 0.0})
            svc_ok = ComboService(cfg, brk_ok, cj_ok, _SilentNotifier())
            asyncio.get_event_loop().run_until_complete(svc_ok.stage_decision(day))
            self.assertGreater(cj_ok.shares().get("SVIX", 0.0), 0.0)

    def test_3_dec31_cc_quarter_end_and_golden_retry_after_blocked_buys(self) -> None:
        """Blocked Dec 31 quarter-end Coffee-Can & Golden BUYs queue for retry on Jan 4 instead of sitting in cash."""
        days, hist, prices = _make_hist_and_cal()
        dec31 = "2026-12-31"
        jan04 = "2027-01-04"

        cands = [
            {"symbol": f"C0{i}", "close": 100.0, "raw_close": 100.0, "dv50": 1e8 - i * 1e6,
             "sma50": 95.0, "sma200": 80.0, "mom": 1.5 - i * 0.05, "fip": 0.8 - i * 0.02,
             "res_rs": 0.9 - i * 0.01, "eps_yoy": 0.40, "rev_yoy": 0.25, "fund_age_days": 20.0}
            for i in range(6)
        ]

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, mode="live", cc_enabled=True, p3_enabled=False, initial_capital=100_000.0)
            # Start with C99 (will be dropped), C00, C02, C03 held; C01 will be newly added on Dec 31!
            # Block C01 and IEF on Dec 31 to simulate a margin-guard rejection at quarter-end.
            init_pos = {"TQQQ": 200, "IEF": 150, "GLD": 100, "C00": 100, "C02": 100, "C03": 100, "C99": 100}
            ib = _StatefulIB(100_000.0, prices, init_pos, blocked_symbols={"C01", "IEF"})
            brk = _TestComboBroker(cfg, ib, hist, days, dec31)
            cj = ComboJournal(Path(tmp) / "combo-live.db")
            cj.cash_flow("2026-09-30", "deposit", 100_000.0, "init")
            for sym, sh in init_pos.items():
                sl = R.SLEEVE_OF.get(sym, "cc")
                cj.book_fill(f"seed-{sym}", "2026-09-30", sym, sl, "BUY", sh, prices[sym], 0.0, "real")
            cj.set_json("golden", {"initialized": True, "state": [0.5, 0.5, 0.0], "pending": False,
                                   "month": "2026-12", "year": "2026", "b_cash": 0.0})
            cj.set_json("cc", {"initialized": True, "last_rebal": "2026-09-30", "sleeve_cash": 0.0,
                               "kept": ["C00", "C02", "C03", "C99"]})

            svc = ComboService(cfg, brk, cj, _SilentNotifier())
            async def _fake_cc_candidates(day):
                return cands, True, ""
            svc._cc_candidates = _fake_cc_candidates

            # Dec 31 (quarter-end): C99 sells, C01 & IEF BUYs are blocked by whatIf
            asyncio.get_event_loop().run_until_complete(svc.stage_decision(dec31))
            self.assertEqual(cj.shares().get("C99", 0.0), 0.0)
            self.assertEqual(cj.shares().get("C01", 0.0), 0.0)
            cc_kv = cj.get_json("cc", {})
            self.assertIn("C01", cc_kv.get("pending_targets") or {})
            g_kv = cj.get_json("golden", {})
            self.assertTrue(g_kv.get("pending_rescale"))
            sig_dec31 = cj.signals(dec31)
            self.assertTrue(sig_dec31["golden"].get("incomplete"))

            # Jan 4 (NOT quarter-end): margin clears -> C01 and Golden rescale automatically retry and fill!
            ib.blocked_symbols.clear()
            brk._today = date.fromisoformat(jan04)
            ib._day = jan04
            asyncio.get_event_loop().run_until_complete(svc.stage_decision(jan04))
            self.assertGreater(cj.shares().get("C01", 0.0), 50.0)  # C01 bought on Jan 4!
            cc_kv2 = cj.get_json("cc", {})
            self.assertNotIn("pending_targets", cc_kv2)
            self.assertEqual(cj.signals(jan04)["cc"]["event"], "pending_retry")
            g_kv2 = cj.get_json("golden", {})
            self.assertFalse(g_kv2.get("pending_rescale"))
            self.assertEqual(g_kv2["year"], "2027")
            # daily_check validates Jan 4 cleanly even after Dec 31 was incomplete
            mism = daily_check.recompute_combo(cj.signals(jan04), cfg.combo, sig_dec31)
            self.assertEqual(mism, [], mism)

    def test_4_zab_releases_margin_for_1546_combo_buys_shared_stateful_ib(self) -> None:
        """15:46 Combo BUYs trigger zab_peer.release_for_combo on a shared IBKR account so Combo BUYs fill cleanly."""
        days, hist, prices = _make_hist_and_cal()
        day = "2026-12-30"  # Wed -> Thu (td_rem=0 -> P1=TMF BUY!)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(tmp, mode="live", p3_enabled=False, initial_capital=100_000.0)
            # Combo holds Golden ($60k: $12k TQQQ + $24k IEF + $24k GLD -> init ~$22k),
            # AND ZAB still holds 1,400 SQQQ ($63k notional -> $49.6k init!) -> total init = $71.6k (71.6%).
            # Combo wants to BUY ~840 TMF ($33.6k -> +$26.5k init) -> $98k > 85% WITHOUT ZAB release!
            init_pos = {"TQQQ": 240, "IEF": 228, "GLD": 104, "SQQQ": 1400}
            ib = _StatefulIB(100_000.0, prices, init_pos)
            cb = _TestComboBroker(cfg, ib, hist, days, day)
            zb = _SharedZabBroker(ib)

            cj = ComboJournal(Path(tmp) / "combo-live.db")
            cj.cash_flow("2026-12-01", "deposit", 100_000.0, "init")
            for sym, sh in (("TQQQ", 240), ("IEF", 228), ("GLD", 104)):
                cj.book_fill(f"seed-{sym}", "2026-12-01", sym, "golden", "BUY", sh, prices[sym], 0.0, "real")
            cj.set_json("golden", {"initialized": True, "state": [0.5, 0.5, 0.0], "pending": False,
                                   "month": "2026-12", "year": "2026", "b_cash": 0.0})

            zj = ZabJournal(Path(tmp) / "zab-live.db")
            zj.open_position(day, "SHORT", "SQQQ", "live", 1400, prices["SQQQ"], 0.63, "14:00")
            zj.set("margin_rate:SQQQ", "0.7875")
            zsvc = ZabService(cfg, zb, zj, _SilentNotifier())
            csvc = ComboService(cfg, cb, cj, _SilentNotifier(), zab_peer=zsvc)

            asyncio.get_event_loop().run_until_complete(csvc.stage_decision(day))

            # ZAB trimmed SQQQ BEFORE Combo bought TMF, and TMF filled at full target without any whatIf rejection!
            zab_trims = [o for o in ib.placed_orders if o["symbol"] == "SQQQ" and o["ref"] == "zb-trim"]
            tmf_buys = [o for o in ib.placed_orders if o["symbol"] == "TMF" and o["action"] == "BUY"]
            self.assertTrue(zab_trims, "ZAB should have trimmed SQQQ to make room for Combo TMF buy")
            self.assertTrue(tmf_buys, "Combo TMF buy should have executed after ZAB trim")
            self.assertLess(zab_trims[0]["id"], tmf_buys[0]["id"], "ZAB trim must occur BEFORE Combo BUY")
            self.assertEqual(cj.shares().get("TMF", 0.0), 840.0)
            im_after, mm_after = ib.current_margins()
            self.assertLessEqual(im_after / ib.equity, 0.85)
            self.assertLessEqual(mm_after / ib.equity, 0.80)

            # Paper mode check: release_for_combo honors whatif_equity_fn ($100k stack on $745k paper acct)
            cfg_p = _make_cfg(tmp, mode="paper", p3_enabled=False, initial_capital=100_000.0)
            ib_p = _StatefulIB(745_000.0, prices, {"TQQQ": 240, "IEF": 228, "GLD": 104, "SQQQ": 1400})
            zb_p = _SharedZabBroker(ib_p)
            zb_p.whatif_equity_fn = lambda: 100_000.0
            zj_p = ZabJournal(Path(tmp) / "zab-paper.db")
            zj_p.open_position(day, "SHORT", "SQQQ", "live", 1400, prices["SQQQ"], 0.63, "14:00")
            zj_p.set("margin_rate:SQQQ", "0.7875")
            zsvc_p = ZabService(cfg_p, zb_p, zj_p, _SilentNotifier())
            trimmed = asyncio.get_event_loop().run_until_complete(zsvc_p.release_for_combo(day, 25_000.0, 24_000.0, "TMF"))
            self.assertGreater(trimmed, 0)

    def test_5_short_non_additive_stress_floor_catches_codx_aixi_and_stacked_biaf(self) -> None:
        """Exact paper-DB IBKR whatIf replays: catches 1.10x stress floor on CODX/AIXI/BIAF, leaves NRSN additive."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = LiveConfig(mode="live", allow_live=True, data_dir=tmp)
            brk = IBKRBroker(cfg, readonly=False, borrow=None)
            brk.account_id = "U1"

            def _run_whatif(ib_before, ib_after, mb_before, mb_after, eq, sym, qty, px, portfolio=None):
                class _IB:
                    async def whatIfOrderAsync(self, c, o):
                        return SimpleNamespace(
                            initMarginBefore=str(ib_before), initMarginAfter=str(ib_after),
                            maintMarginBefore=str(mb_before), maintMarginAfter=str(mb_after),
                            equityWithLoanBefore=str(eq), equityWithLoanAfter=str(eq),
                        )

                    def accountValues(self, acct=""):
                        return []

                    def portfolio(self, acct=""):
                        return list(portfolio or [])

                brk.ib = _IB()
                moc = _FakeOrder(action="SELL", totalQuantity=qty, orderType="MOC")
                return asyncio.get_event_loop().run_until_complete(
                    brk.whatif_margin_check(SimpleNamespace(symbol=sym), moc, is_short=True, ref_price=px)
                )

            # 1) CODX (2026-12-09): Combo held TMV ($46.4k maint); CODX snapped account to 1.1004x ($51.5k maint = 47.4% of $108.6k)
            wm_codx = _run_whatif(48_771.05, 56_698.85, 46_448.62, 51_527.27, 108_600.0, "CODX", 1072, 4.57)
            self.assertFalse(wm_codx["ok"])
            self.assertTrue(wm_codx["stress_floor"])
            self.assertAlmostEqual(wm_codx["short_maint_pct"], 51_527.27 / 108_600.0, places=4)
            self.assertAlmostEqual(wm_codx["scale"], (0.40 * 108_600.0) / 51_527.27, places=4)
            self.assertIn("short_stress_maint", wm_codx["reason"])

            # 2) AIXI (2026-12-02): scaled to 40% maint cap (~0.510), not linear 0.932
            wm_aixi = _run_whatif(72_114.97, 92_673.99, 68_680.93, 84_233.94, 107_400.0, "AIXI", 1037, 2.18)
            self.assertFalse(wm_aixi["ok"])
            self.assertTrue(wm_aixi["stress_floor"])
            self.assertAlmostEqual(wm_aixi["scale"], (0.40 * 107_400.0) / 84_233.94, places=4)

            # 3) BIAF (2026-12-03) stacked while AIXI is already open under 1.1002x floor -> existing_sm uses maint_b -> scale 0
            open_aixi = [SimpleNamespace(contract=SimpleNamespace(symbol="AIXI", secType="STK"),
                                         position=-1037.0, marketPrice=2.01, averageCost=2.34)]
            wm_biaf = _run_whatif(92_691.26, 117_993.67, 84_248.97, 107_251.16, 107_209.0, "BIAF", 1111, 2.52,
                                  portfolio=open_aixi)
            self.assertFalse(wm_biaf["ok"])
            self.assertEqual(wm_biaf["scale"], 0.0)
            self.assertAlmostEqual(wm_biaf["short_maint_pct"], 107_251.16 / 107_209.0, places=3)

            # 4) NRSN (2026-11-25): normal additive Reg-T short (ia/ma = 1.62) -> stress_floor=False, passes cleanly
            wm_nrsn = _run_whatif(19_440.09, 37_913.95, 18_514.37, 23_349.37, 100_000.0, "NRSN", 1934, 1.84)
            self.assertTrue(wm_nrsn["ok"])
            self.assertFalse(wm_nrsn["stress_floor"])
            self.assertAlmostEqual(wm_nrsn["short_maint_pct"], (23_349.37 - 18_514.37) / 100_000.0, places=4)


if __name__ == "__main__":
    unittest.main()
