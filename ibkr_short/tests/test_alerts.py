"""Connection-alert tests (run: python3 tests/test_alerts.py).

- IB Gateway <-> IBKR servers (error 1100): alert only after the 3-minute grace, once; "restored" when 1101/1102 arrive.
- Priority: loud ('high') on trading days 08:00 ET .. close, otherwise 'default' (no night-time alarm).
- The broker tracks the link state from IBKR error codes.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:  # Python 3.10 without tomli (the tests never read a TOML file)
    import tomllib  # noqa: F401
except ModuleNotFoundError:
    import types
    sys.modules.setdefault("tomli", types.ModuleType("tomli"))

from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live import service as svc_mod  # noqa: E402
from trading_system.live.broker import IBKRBroker  # noqa: E402
from trading_system.live.config import LiveConfig  # noqa: E402


class Notes:
    def __init__(self):
        self.sent = []

    async def send(self, title, text, priority="default"):
        self.sent.append((title, priority))


class Clock:
    t = 1000.0

    @classmethod
    def monotonic(cls):
        return cls.t


def make_service(now: datetime):
    notes = Notes()
    broker = SimpleNamespace(link_lost_since=None, now=lambda: now)
    s = svc_mod.BotService.__new__(svc_mod.BotService)
    s.broker, s.notifier = broker, notes
    s._log = lambda *a, **k: None
    return s, broker, notes


def test_link_alert() -> None:
    real = svc_mod.time.monotonic
    svc_mod.time.monotonic = Clock.monotonic
    try:
        s, broker, notes = make_service(datetime(2026, 11, 10, 11, 0, tzinfo=mc.NY))   # Tuesday 11:00 ET
        loop = asyncio.new_event_loop()
        assert loop.run_until_complete(s._link_alert(False)) is False and not notes.sent          # link fine
        broker.link_lost_since = Clock.t
        Clock.t += 60
        assert loop.run_until_complete(s._link_alert(False)) is False and not notes.sent          # within grace
        Clock.t += svc_mod.OFFLINE_GRACE_S
        assert loop.run_until_complete(s._link_alert(False)) is True
        assert notes.sent == [("IBKR connection lost", "high")], notes.sent
        assert loop.run_until_complete(s._link_alert(True)) is True and len(notes.sent) == 1      # only once
        broker.link_lost_since = None
        assert loop.run_until_complete(s._link_alert(True)) is False
        assert notes.sent[-1][0] == "IBKR connection restored"
        loop.close()
    finally:
        svc_mod.time.monotonic = real
    print("link alert ok: silent within 3 min, one 'lost' alert, one 'restored'")


def test_priority() -> None:
    day = make_service(datetime(2026, 11, 10, 10, 0, tzinfo=mc.NY))[0]
    night = make_service(datetime(2026, 11, 10, 17, 30, tzinfo=mc.NY))[0]
    early = make_service(datetime(2026, 11, 10, 6, 0, tzinfo=mc.NY))[0]
    weekend = make_service(datetime(2026, 11, 14, 12, 0, tzinfo=mc.NY))[0]
    assert day._alert_priority() == "high"
    assert night._alert_priority() == "default" and early._alert_priority() == "default"
    assert weekend._alert_priority() == "default"
    print("alert priority ok: loud in trading hours, quiet at night / weekends")


def test_broker_link_tracking() -> None:
    import tempfile

    d = tempfile.mkdtemp()
    cfg = LiveConfig(mode="paper", data_dir=d, secrets_path=d + "/s.json")
    b = IBKRBroker(cfg, readonly=True, borrow=None)
    assert b.link_lost_since is None
    b._on_ib_error(-1, 1100, "Connectivity between IBKR and Trader Workstation has been lost.")
    first = b.link_lost_since
    assert first is not None
    b._on_ib_error(-1, 1100, "lost again")
    assert b.link_lost_since == first                      # keeps the first time
    b._on_ib_error(-1, 1102, "restored - data maintained")
    assert b.link_lost_since is None
    b._on_ib_error(-1, 1100, "lost")
    b._on_ib_error(-1, 1101, "restored - data lost")
    assert b.link_lost_since is None
    print("broker link tracking ok (1100 lost, 1101/1102 restored)")


def test_daily_bars_retry_and_fallback() -> None:
    import tempfile
    from trading_system.live import broker as broker_mod
    from trading_system.live.combo_broker import ComboBroker

    d = tempfile.mkdtemp()
    cfg = LiveConfig(mode="paper", data_dir=d, secrets_path=d + "/s.json")
    raw_bar = SimpleNamespace(date="2026-11-11", open=1.0, high=1.2, low=0.9, close=1.1, volume=1000)

    async def no_sleep(_):
        return None

    real_sleep = broker_mod.asyncio.sleep
    real_mono = broker_mod.time.monotonic
    broker_mod.asyncio.sleep = no_sleep
    try:
        # 1) Transient fast error on 2 Y -> retries 2 Y and succeeds
        calls: list[str] = []
        fake_t = [0.0]
        broker_mod.time.monotonic = lambda: fake_t[0]

        class FakeIBRetry:
            async def reqHistoricalDataAsync(self, contract, endDateTime, durationStr, **kw):
                calls.append(durationStr)
                if len(calls) == 1:
                    fake_t[0] += 0.5
                    b._on_ib_error(1, 162, "Historical Market Data Service error")
                    return []
                return [raw_bar]

        b = IBKRBroker(cfg, readonly=True, borrow=None)
        b.ib = FakeIBRetry()
        b._contracts["YMAT"] = "C"
        bars = asyncio.run(b.daily_bars("YMAT"))
        assert len(bars) == 1 and calls == ["2 Y", "2 Y"], (bars, calls)

        # 2) Hang/timeout on 2 Y and 1 Y (>= 6s) -> steps down to 60 D without retrying 2 Y
        calls.clear()

        class FakeIBFallback:
            async def reqHistoricalDataAsync(self, contract, endDateTime, durationStr, **kw):
                calls.append(durationStr)
                if durationStr in ("2 Y", "1 Y"):
                    fake_t[0] += 12.0
                    b2._on_ib_error(2, 162, "API historical data query cancelled")
                    return []
                return [raw_bar]

        b2 = IBKRBroker(cfg, readonly=True, borrow=None)
        b2.ib = FakeIBFallback()
        b2._contracts["WHLR"] = "C"
        bars2 = asyncio.run(b2.daily_bars("WHLR"))
        assert len(bars2) == 1 and calls == ["2 Y", "1 Y", "60 D"], (bars2, calls)

        # 3) ComboBroker never drops to 60 D; raises if 2 Y & 1 Y both fail
        calls.clear()

        class FakeIBComboFail:
            async def reqHistoricalDataAsync(self, contract, endDateTime, durationStr, **kw):
                calls.append(durationStr)
                fake_t[0] += 12.0
                cb._on_ib_error(3, 162, "HMDS error")
                return []

        cb = ComboBroker(cfg, readonly=True)
        cb.ib = FakeIBComboFail()
        cb._contracts["IEF"] = "C"
        try:
            asyncio.run(cb.daily_bars("IEF"))
            raise AssertionError("expected RuntimeError")
        except RuntimeError as exc:
            assert "162" in str(exc) and calls == ["2 Y", "1 Y"], (exc, calls)
    finally:
        broker_mod.asyncio.sleep = real_sleep
        broker_mod.time.monotonic = real_mono
    print("daily_bars retry and fallback ok (transient retry, 60 D step-down, combo SMA200 guard)")


def test_preborrow_lock_and_release() -> None:
    import tempfile
    from datetime import date, timedelta
    from trading_system.live.broker import AccountInfo, Bar, OrderInfo
    from trading_system.live.journal import Journal

    d = tempfile.mkdtemp()
    cfg = LiveConfig(mode="paper", data_dir=d, secrets_path=d + "/s.json", max_positions=2)
    today = date(2026, 11, 10)
    d0 = today - timedelta(days=90)
    prior_bars = []
    cur_d = d0
    for _ in range(55):
        while not mc.is_trading_day(cur_d):
            cur_d += timedelta(days=1)
        prior_bars.append(Bar(cur_d.isoformat(), 4.0, 4.1, 3.9, 4.0, 200_000))
        cur_d += timedelta(days=1)

    # THIN: +150% intraday runner that fades below open by 15:45 (S3a); has 20k sh at 13:30, 0 sh at 15:45
    # NOFADE: +120% intraday runner at 13:30, but closes above open at 15:45 (not a signal) -> preborrow cancelled
    bars_1330 = {
        "THIN": prior_bars + [Bar(today.isoformat(), 10.0, 11.5, 9.5, 10.2, 1_500_000)],
        "NOFADE": prior_bars + [Bar(today.isoformat(), 9.0, 10.0, 8.8, 9.5, 1_500_000)],
    }
    bars_1545 = {
        "THIN": prior_bars + [Bar(today.isoformat(), 10.0, 11.5, 8.0, 8.5, 2_500_000)],
        "NOFADE": prior_bars + [Bar(today.isoformat(), 9.0, 10.5, 8.8, 10.2, 2_500_000)],
    }

    class FakeGSBroker:
        def __init__(self):
            self.phase = "1330"
            self.prelocks: dict[str, OrderInfo] = {}
            self.brackets: list[tuple[str, float]] = []
            self.oid = 100

        def today(self):
            return today

        def trading_days_between(self, d_a, d_b):
            return mc.trading_days_between(date.fromisoformat(d_a), date.fromisoformat(d_b))

        async def fills_today(self):
            return []

        async def positions(self):
            return []

        async def account(self):
            return AccountInfo("DU123", 100_000.0, 100_000.0, 0.0, 90_000.0)

        async def movers(self):
            return ["THIN", "NOFADE"]

        async def daily_bars(self, sym, days=280):
            return (bars_1330 if self.phase == "1330" else bars_1545)[sym]

        async def gate_info(self, sym, bars):
            return dict(ticker_idx=1 if sym == "THIN" else 2, prev_raw_vol=200_000.0, is_top500_prev=False,
                        prior_lifetime_bars=55, split_in_window=False, corrupt_vendor_bar=False,
                        pit_mcap_prev=float("nan"), pit_shares_prev=float("nan"))

        async def borrow_check(self, sym, bars):
            # At 13:30 both have 20,000 shares; by 15:45 the public SLB pool is 0 (drained!)
            avail = 20_000.0 if self.phase == "1330" else 0.0
            return {"shortable": avail > 0, "available": avail, "fee": 0.45, "split_flag": False, "error": ""}

        async def place_preborrow_lock(self, sym, shares, high_limit_price, ref="gs-preborrow"):
            self.oid += 1
            info = OrderInfo(self.oid, sym, "SELL", "LMT", float(int(shares)), high_limit_price, None, "Submitted", "preborrow")
            self.prelocks[sym] = info
            return info

        async def preborrow_orders(self, ref="gs-preborrow"):
            return dict(self.prelocks)

        async def cancel_preborrow_orders(self, symbol=None, ref="gs-preborrow"):
            if symbol is None:
                rel = sum(x.quantity for x in self.prelocks.values())
                self.prelocks.clear()
                return float(rel)
            info = self.prelocks.pop(symbol, None)
            return float(info.quantity) if info is not None else 0.0

        async def place_short_bracket(self, sym, shares, notional, lmt, stop, target, tag, eq):
            self.brackets.append((sym, shares))
            return OrderInfo(999, sym, "SELL", "MOC", shares, None, None, "Submitted", "entry")

    asyncio.set_event_loop(asyncio.new_event_loop())
    fb = FakeGSBroker()
    j = Journal(Path(d) / "gs.db")
    svc = svc_mod.BotService(cfg, fb, j, Notes(), None)
    # 1) 13:30 preborrow cycle locks both intraday runners at >= 3x market price
    res_pb = asyncio.get_event_loop().run_until_complete(svc.preborrow_cycle())
    assert res_pb["locked"] == 2 and set(fb.prelocks) == {"THIN", "NOFADE"}, (res_pb, fb.prelocks)
    assert fb.prelocks["THIN"].limit_price >= 11.5 * 3.0 - 0.01

    # 2) 15:45 decision cycle: public borrow is now 0, but THIN uses its pre-locked shares and places MOC!
    #    Meanwhile NOFADE (which did not confirm as a signal) has its preborrow lock cancelled in finally!
    fb.phase = "1545"
    res_dec = asyncio.get_event_loop().run_until_complete(svc.decision_cycle())
    assert res_dec["placed"] == 1 and len(fb.brackets) == 1 and fb.brackets[0][0] == "THIN", (res_dec, fb.brackets)
    assert fb.prelocks == {}, f"leftover preborrow orders not cancelled: {fb.prelocks}"
    print("gap-short preborrow lock at 13:30 + release into 15:45 MOC + cleanup ok")


def test_untested_security_types_not_shorted() -> None:
    """Three identical S3a signals: a common stock, an ETF and a symbol whose type lookup fails. Only the common
    stock gets a locate and a short; the other two are journaled as skipped and stay out of the twin statistics."""
    import tempfile
    from datetime import date, timedelta
    from trading_system.live.broker import AccountInfo, Bar, OrderInfo
    from trading_system.live.journal import Journal

    d = tempfile.mkdtemp()
    cfg = LiveConfig(mode="paper", data_dir=d, secrets_path=d + "/s.json", max_positions=6)
    today = date(2026, 11, 10)
    prior_bars, cur_d = [], today - timedelta(days=90)
    for _ in range(55):
        while not mc.is_trading_day(cur_d):
            cur_d += timedelta(days=1)
        prior_bars.append(Bar(cur_d.isoformat(), 4.0, 4.1, 3.9, 4.0, 200_000))
        cur_d += timedelta(days=1)
    bars = prior_bars + [Bar(today.isoformat(), 10.0, 11.5, 8.0, 8.5, 2_500_000)]   # +150% gap that fades: S3a
    kinds = {"STOCK": "COMMON", "ETFX": "ETF"}

    class FakeBroker:
        def __init__(self):
            self.prelocks: dict[str, OrderInfo] = {}
            self.brackets: list[str] = []

        def today(self):
            return today

        def trading_days_between(self, d_a, d_b):
            return mc.trading_days_between(date.fromisoformat(d_a), date.fromisoformat(d_b))

        async def fills_today(self):
            return []

        async def positions(self):
            return []

        async def account(self):
            return AccountInfo("DU123", 100_000.0, 100_000.0, 0.0, 90_000.0)

        async def movers(self):
            return ["STOCK", "ETFX", "ODD"]

        async def daily_bars(self, sym, days=280):
            return bars

        async def gate_info(self, sym, bars_):
            return dict(ticker_idx=len(sym), prev_raw_vol=200_000.0, is_top500_prev=False, prior_lifetime_bars=55,
                        split_in_window=False, corrupt_vendor_bar=False, pit_mcap_prev=float("nan"),
                        pit_shares_prev=float("nan"))

        async def stock_type(self, sym):
            if sym not in kinds:
                raise LookupError(sym)
            return kinds[sym]

        async def borrow_check(self, sym, bars_):
            return {"shortable": True, "available": 20_000.0, "fee": 0.45, "split_flag": False, "error": ""}

        async def place_preborrow_lock(self, sym, shares, high_limit_price, ref="gs-preborrow"):
            self.prelocks[sym] = OrderInfo(100 + len(self.prelocks), sym, "SELL", "LMT", float(int(shares)),
                                           high_limit_price, None, "Submitted", "preborrow")
            return self.prelocks[sym]

        async def preborrow_orders(self, ref="gs-preborrow"):
            return dict(self.prelocks)

        async def cancel_preborrow_orders(self, symbol=None, ref="gs-preborrow"):
            gone = list(self.prelocks) if symbol is None else [s for s in (symbol,) if s in self.prelocks]
            return float(sum(self.prelocks.pop(s).quantity for s in gone))

        async def place_short_bracket(self, sym, shares, notional, lmt, stop, target, tag, eq):
            self.brackets.append(sym)
            return OrderInfo(999, sym, "SELL", "MOC", shares, None, None, "Submitted", "entry")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    fb = FakeBroker()
    j = Journal(Path(d) / "gs.db")
    svc = svc_mod.BotService(cfg, fb, j, Notes(), None)
    res_pb = loop.run_until_complete(svc.preborrow_cycle())
    assert set(fb.prelocks) == {"STOCK"}, (res_pb, fb.prelocks)
    res_dec = loop.run_until_complete(svc.decision_cycle())
    assert res_dec["placed"] == 1 and fb.brackets == ["STOCK"], (res_dec, fb.brackets)
    sig = {r["symbol"]: r for r in j.signals(today.isoformat())}
    assert sig["STOCK"]["action"] == "placed", sig
    assert sig["ETFX"]["action"] == "skipped" and sig["ETFX"]["detail"].startswith("ETF: not common stock"), sig
    assert sig["ODD"]["action"] == "skipped" and "lookup failed (LookupError)" in sig["ODD"]["detail"], sig
    assert {r["symbol"] for r in j.twin_rows()} == {"STOCK"}, j.twin_rows()
    assert svc_mod.TESTED_STOCK_TYPES == {"COMMON", "ADR", "REIT"}

    # the real broker: one contract-details request per symbol, and an empty type is asked again
    asked: list[str] = []

    class FakeIB:
        async def reqContractDetailsAsync(self, contract):
            asked.append(contract)
            return [SimpleNamespace(stockType={"C-ETF": "etf", "C-NONE": ""}[contract])]

    b = IBKRBroker(cfg, readonly=True, borrow=None)
    b.ib = FakeIB()
    b._contracts.update({"NEBX": "C-ETF", "NEW": "C-NONE"})
    assert loop.run_until_complete(b.stock_type("NEBX")) == "ETF"
    assert loop.run_until_complete(b.stock_type("NEBX")) == "ETF" and asked == ["C-ETF"]
    assert loop.run_until_complete(b.stock_type("NEW")) == "" and loop.run_until_complete(b.stock_type("NEW")) == ""
    assert asked == ["C-ETF", "C-NONE", "C-NONE"], asked
    loop.close()
    print("security type gate ok: common stock shorted; ETF and unknown type skipped, journaled, not in the twins")


def main() -> None:
    test_link_alert()
    test_priority()
    test_broker_link_tracking()
    test_daily_bars_retry_and_fallback()
    test_preborrow_lock_and_release()
    test_untested_security_types_not_shorted()
    print("all alert tests passed")


if __name__ == "__main__":
    main()
