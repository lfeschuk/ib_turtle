"""Tests for the live service and phone app (run: python tests/test_live_app.py).

1. Demo mode (service + simulated broker) reproduces the backtest engine trade for trade on 2026 YTD.
2. End-of-day report: the backtest twin matches the account exactly in demo mode, shadow mode's virtual book makes
   exactly the backtest's trades, and worse fills show up as execution cost (entry, exit) of the right size.
3. API security: login, CSRF, sessions, rate limits, password checks, headers, methods.
4. Calendar, auth helpers, partial fills in the journal, and the edge check statistics.
5. Stop protection: split detection, the protected / not protected decision, the journal's split rewrite and its
   migration of an older database, and the broker's protective and closing orders against a fake IB.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from trading_system.live import edge_report  # noqa: E402
from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live.auth import (CSRF_COOKIE, SESSION_COOKIE, LoginLimiter, csrf_ok, hash_password,  # noqa: E402
                                      verify_password)
from trading_system.live.broker import AccountInfo, SimBroker  # noqa: E402
from trading_system.live.config import LiveConfig  # noqa: E402
from trading_system.live.journal import Journal  # noqa: E402
from trading_system.live.live_strategy import PerBetModel  # noqa: E402
from trading_system.live.notify import Notifier  # noqa: E402
from trading_system.live.service import PACKAGED_MODEL, BotService  # noqa: E402

PASSWORD = "correct horse battery staple"


def test_calendar() -> None:
    assert not mc.is_trading_day(date(2026, 7, 3))           # Independence Day observed
    assert not mc.is_trading_day(date(2026, 10, 24))         # Saturday
    assert mc.is_trading_day(date(2026, 10, 23))
    assert mc.close_time(date(2026, 11, 27)).hour == 13      # day after Thanksgiving
    assert mc.close_time(date(2026, 11, 30)).hour == 16
    assert mc.trading_days_between(date(2026, 10, 16), date(2026, 10, 21)) == 3
    print("calendar ok")


def test_auth_helpers() -> None:
    h = hash_password(PASSWORD)
    assert verify_password(PASSWORD, h) and not verify_password("wrong password!", h)
    assert not verify_password(PASSWORD, "garbage")
    assert csrf_ok("abc", "abc") and not csrf_ok("abc", "abd") and not csrf_ok(None, "abc") and not csrf_ok("abc", "")
    lim = LoginLimiter(max_failures=3, window_s=60)
    for _ in range(3):
        assert not lim.blocked()
        lim.failure()
    assert lim.blocked()
    lim.success()
    assert not lim.blocked()
    print("auth helpers ok")


def test_journal_partial_fills() -> None:
    with tempfile.TemporaryDirectory() as d:
        j = Journal(Path(d) / "j.db")
        tid, total, new = j.record_entry_fill("ABC", "2026-10-20", 4.00, 300, {"notional": 2000.0})
        tid2, total, new2 = j.record_entry_fill("ABC", "2026-10-20", 4.10, 200, {})
        assert tid == tid2 and new and not new2 and total == 500
        t = j.open_trades()[0]
        assert abs(t["entry_price"] - 4.04) < 1e-9                     # VWAP of the two sells
        r = j.record_exit_fill("ABC", "2026-10-23", 3.00, 200, "time exit")
        assert r and not r["closed"] and j.open_trades()
        r = j.record_exit_fill("ABC", "2026-10-23", 3.20, 300, "time exit")
        assert r["closed"] and not j.open_trades()
        t = j.recent_trades(1)[0]
        assert abs(t["exit_price"] - 3.12) < 1e-9 and abs(t["pnl"] - (500 * 4.04 - 200 * 3.00 - 300 * 3.20)) < 1e-6
        assert t["exit_date"] == "2026-10-23" and j.last_exit_date("ABC") == "2026-10-23"
        assert j.record_exit_fill("ABC", "2026-10-23", 3.20, 10, "manual") is None   # nothing left to cover
    print("journal partial fills ok")


def test_split_ratio() -> None:
    """A split of an open short, read from the broker's share count and average cost against the journal."""
    from trading_system.live.service import split_ratio

    r = split_ratio(6831, 455, 1.19394, 1.19394 * 15)                  # 1-for-15; 0.4 share was paid in cash
    assert r["status"] == "split" and r["ratio"] == 15.0, r
    assert abs(r["by_shares"] - 6831 / 455) < 1e-12 and abs(r["by_cost"] - 15.0) < 1e-9
    r = split_ratio(2907, 581, 2.0, 10.0)                              # 1-for-5
    assert r["status"] == "split" and r["ratio"] == 5.0, r
    r = split_ratio(6831, 455, 1.19394, 1.19394 * 15 * 0.99)           # live: commission lowers the average cost
    assert r["status"] == "split" and r["ratio"] == 15.0, r
    r = split_ratio(500, 1000, 4.0, 2.0)                               # 2-for-1 forward split
    assert r["status"] == "split" and r["ratio"] == 0.5, r
    r = split_ratio(300, 450, 3.0, 2.0)                                # 3-for-2
    assert r["status"] == "split" and abs(r["ratio"] - 2 / 3) < 1e-12, r
    r = split_ratio(750, 100, 2.0, 15.0)                               # 1-for-7.5: no whole ratio fits, one half does
    assert r["status"] == "split" and r["ratio"] == 7.5, r
    assert split_ratio(1000, 1000, 2.0, 30.0)["status"] == "none"      # same share count: nothing happened
    assert split_ratio(1000, 0, 2.0, 2.0)["status"] == "none"
    r = split_ratio(1000, 800, 2.0, 2.0)                               # cost unchanged: another size, not a split
    assert r["status"] == "size" and r["ratio"] is None, r
    r = split_ratio(6831, 455, 1.0, 10.0)                              # cost says 10, shares say 15: do not guess
    assert r["status"] == "unclear" and r["ratio"] is None and min(r["candidates"]) == 10.0, r
    r = split_ratio(100, 1, 1.0, 100.0)                                # one share left: 1-for-99 .. 1-for-102 all fit
    assert r["status"] == "unclear" and min(r["candidates"]) == 98.5 and max(r["candidates"]) == 102.0, r
    r = split_ratio(100000, 1000, 1.0, 100.0)                          # enough shares: only 1-for-100 fits
    assert r["status"] == "split" and r["ratio"] == 100.0, r
    r = split_ratio(6831, 455, 1.19394, None)                          # no average cost: one estimate only
    assert r["status"] == "unclear" and r["candidates"] == [6831 / 455], r
    r = split_ratio(1000, 800, 2.0, 2.5)                               # x1.25 is no plain split ratio
    assert r["status"] == "unclear" and sorted(r["candidates"]) == [1.25, 1.25], r
    print("split ratio ok")


def test_protection_status() -> None:
    """Protected = one working stop for exactly the position at the trade's price (+ target), or a full closing order."""
    from trading_system.live.broker import OrderInfo
    from trading_system.live.service import protection_status

    def order(role, status, qty, stop=None, limit=None, kind="STP", remaining=None, action="BUY"):
        return OrderInfo(1, "ABC", action, kind, qty, limit, stop, status, role, 0, remaining)

    stop, target = 2.3505713, 1.2222971
    pair = [order("stop", "PreSubmitted", 500, 2.35), order("target", "Submitted", 500, None, 1.22, "LMT")]
    st = protection_status(500, pair, stop, target)
    assert st["protected"] and st["by"] == "stop" and not st["issues"] and not st["oversize"], st
    assert st["stop_order"] is pair[0] and st["target_order"] is pair[1]
    assert protection_status(500, pair[:1], stop, -1.0)["protected"]                   # D2: stop only
    assert not protection_status(500, pair, stop, -1.0)["protected"]                   # a target the trade has not
    assert protection_status(500, pair[:1], stop, target)["issues"] == ["no working target order"]
    for dead in ("Inactive", "Cancelled", "ApiCancelled", "PendingCancel", "PendingSubmit", "ApiPending"):
        st = protection_status(500, [order("stop", dead, 500, 2.35)], stop, -1.0)
        assert not st["protected"] and st["stop_order"] is None and st["issues"][0].startswith("no working stop"), st
    assert not protection_status(500, [], stop, -1.0)["protected"]
    st = protection_status(337, [order("stop", "Submitted", 5063, 2.35)], stop, -1.0)  # after a 1-for-15 split
    assert not st["protected"] and st["oversize"], st
    st = protection_status(500, [order("stop", "Submitted", 300, 2.35)], stop, -1.0)
    assert not st["protected"] and not st["oversize"], st
    assert not protection_status(500, [order("stop", "Submitted", 500, 2.30)], stop, -1.0)["protected"]   # price
    st = protection_status(500, [order("stop", "Submitted", 500, 2.35)] * 2, stop, -1.0)                  # duplicates
    assert not st["protected"] and st["oversize"] and st["issues"] == ["2 working stop orders"], st
    assert protection_status(200, [order("stop", "Submitted", 500, 2.35, remaining=200)], stop, -1.0)["protected"]
    assert not protection_status(500, [order("stop", "Submitted", 500, 2.35, action="SELL")], stop, -1.0)["protected"]
    assert protection_status(500, [order("stop", "Submitted", 500, 0.4568)], 0.45678, -1.0)["protected"]  # under $1
    assert not protection_status(500, [order("stop", "Submitted", 500, 0.4570)], 0.45678, -1.0)["protected"]
    st = protection_status(500, [order("stop", "Submitted", 500, 2.35)], None, -1.0)   # journal without a stop price
    assert st["protected"] and st["no_reference"], st
    # a working closing order for the full size (the day-3 market-on-close, a manual cover)
    moc = order("exit", "Submitted", 500, kind="MOC")
    st = protection_status(500, [moc], stop, target)
    assert st["protected"] and st["by"] == "closing" and not st["leftovers"], st
    st = protection_status(500, [moc, pair[0]], stop, target)
    assert st["by"] == "closing" and st["leftovers"] == [pair[0]], st                  # the stop could fill as well
    assert protection_status(500, [order("manual", "PreSubmitted", 500, kind="MKT")], stop, -1.0)["by"] == "closing"
    assert not protection_status(500, [order("exit", "Submitted", 300, kind="MOC")], stop, -1.0)["protected"]
    assert not protection_status(500, [order("exit", "PendingSubmit", 500, kind="MOC")], stop, -1.0)["protected"]
    assert not protection_status(500, [order("exit", "Inactive", 500, kind="MOC")], stop, -1.0)["protected"]
    print("protection status ok")


def test_journal_split() -> None:
    """The journal's split rewrite: post-split terms, P&L already booked unchanged, the trade then closes as usual."""
    with tempfile.TemporaryDirectory() as d:
        j = Journal(Path(d) / "j.db")
        tid, _, _ = j.record_entry_fill("ABC", "2026-10-20", 1.20, 6831, {"stop": 1.50, "target": 0.78})
        j.set_borrow_base(tid, 6831 * 1.10)
        j.twin_add("2026-10-20", "ABC", "S5b", 1.0, "pending", "", 0.05, 6831.0, 1.21, 1.5)
        j.twin_link_fill("2026-10-20", "ABC", tid, 6831.0)
        tw = j.twin_rows()[0]
        j.twin_update(tw["id"], status="open", m_entry=1.20, m_stop=1.50, m_target=0.78, m_mark=1.10, a_mark=1.10)
        res = j.apply_split(tid, 15.0, 455, cash_pnl=0.4 * (18.0 - 16.5))               # 6831 / 15 = 455.4
        t = j.open_trades()[0]
        assert res["old"]["shares"] == 6831 and res["new"]["shares"] == 455 == t["shares"]
        assert abs(t["entry_price"] - 18.0) < 1e-9 and abs(t["stop"] - 22.5) < 1e-9 and abs(t["target"] - 11.7) < 1e-9
        assert abs(t["borrow_base"] - 455 * 15 * 1.10) < 1e-6 and t["split_ratio"] == 15.0
        assert abs(t["pnl"] - 0.6) < 1e-9 and abs(t["split_cash"] - 0.6) < 1e-9 and (t["exit_shares"] or 0.0) == 0.0
        tw = j.twin_rows()[0]
        assert abs(tw["shares"] - 455.4) < 1e-9 and abs(tw["m_stop"] - 22.5) < 1e-9 and abs(tw["m_mark"] - 16.5) < 1e-9
        assert abs(tw["m_target"] - 11.7) < 1e-9 and abs(tw["plan_price"] - 18.15) < 1e-9
        r = j.record_exit_fill("ABC", "2026-10-23", 16.0, 455, "time exit")
        assert r["closed"] and abs(r["pnl"] - (0.6 + 455 * 2.0)) < 1e-6 and j.last_exit_date("ABC") == "2026-10-23"
        # partly bought back before the split: that P&L stays, the broker's shares close the trade
        tid, _, _ = j.record_entry_fill("XYZ", "2026-10-20", 2.0, 1000, {"stop": 2.5, "target": -1.0})
        assert abs(j.record_exit_fill("XYZ", "2026-10-21", 1.5, 400, "target")["pnl"] - 200.0) < 1e-9
        j.apply_split(tid, 5.0, 120)                                                    # 600 open -> 120
        t = j.open_trades()[0]
        assert abs(t["shares"] - 200) < 1e-9 and abs(t["exit_shares"] - 80) < 1e-9 and t["target"] == -1.0
        assert abs(t["pnl"] - 200.0) < 1e-9 and abs(t["exit_price"] - 7.5) < 1e-9 and abs(t["stop"] - 12.5) < 1e-9
        r = j.record_exit_fill("XYZ", "2026-10-23", 9.0, 120, "time exit")
        assert r["closed"] and abs(r["pnl"] - (200.0 + 120 * 1.0)) < 1e-6
        assert j.apply_split(tid, 2.0, 100) is None and j.apply_split(999, 2.0, 100) is None   # closed / unknown
    print("journal split ok")


def test_journal_migration() -> None:
    """A database written before the split columns existed opens in place and its trades read as before."""
    import sqlite3

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "old.db"
        db = sqlite3.connect(str(path))
        db.executescript("""
            CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, entry_date TEXT NOT NULL,
                entry_price REAL, shares REAL NOT NULL, notional REAL, stop REAL, target REAL, score REAL, setups TEXT,
                status TEXT NOT NULL, exit_date TEXT, exit_price REAL, exit_reason TEXT, pnl REAL,
                exit_shares REAL DEFAULT 0);
            INSERT INTO trades (symbol, entry_date, entry_price, shares, notional, stop, target, score, setups, status,
                exit_date, exit_price, exit_reason, pnl, exit_shares)
                VALUES ('OLD', '2026-10-01', 4.0, 500, 2000, 5.0, 2.6, 1.5, 'S5b', 'closed', '2026-10-06', 3.0,
                        'time exit', 500.0, 500);
            INSERT INTO trades (symbol, entry_date, entry_price, shares, notional, stop, target, score, setups, status)
                VALUES ('OPN', '2026-10-05', 2.0, 300, 600, 2.4, -1.0, 0.7, 'D2', 'open');
        """)
        db.commit()
        db.close()
        before = {r[0]: r for r in sqlite3.connect(str(path)).execute(
            "SELECT symbol, entry_price, shares, stop, target, status, pnl, exit_shares FROM trades")}
        j = Journal(path)
        j2 = Journal(path)                                                               # a second start changes nothing
        rows = {t["symbol"]: t for t in j2.trades_since("0000-01-01")}
        for sym, old in before.items():
            t = rows[sym]
            assert (t["entry_price"], t["shares"], t["stop"], t["target"], t["status"], t["pnl"]) == (
                old[1], old[2], old[3], old[4], old[5], old[6]), (sym, t)
            assert t["split_ratio"] is None and (t["split_cash"] or 0.0) == 0.0 and (t["borrow_fee"] or 0.0) == 0.0
        assert rows["OLD"]["tier"] == "GAP" and rows["OPN"]["tier"] == "D2"
        assert abs(j.realized_net_since("0000-01-01") - 500.0) < 1e-9 and j.last_exit_date("OLD") == "2026-10-06"
        assert [t["symbol"] for t in j.open_trades()] == ["OPN"]
        r = j.record_exit_fill("OPN", "2026-10-08", 1.5, 300, "time exit")
        assert r["closed"] and abs(r["pnl"] - 150.0) < 1e-9
    print("journal migration ok")


def test_protective_orders(tmp: Path) -> None:
    """IBKRBroker.place_protective / cancel_orders / cover against a fake IB: the orders sent, and what happens when
    IBKR does not take them."""
    from types import SimpleNamespace

    from trading_system.live.borrow import BorrowTable
    from trading_system.live.broker import IBKRBroker

    class _Order(SimpleNamespace):
        def __init__(self, **kw):
            base = dict(orderId=0, action="", totalQuantity=0.0, orderType="", lmtPrice=1.7976931348623157e308,
                        auxPrice=1.7976931348623157e308, tif="", ocaGroup="", ocaType=0, orderRef="", transmit=True,
                        parentId=0, account="")
            base.update(kw)
            super().__init__(**base)

    class _FakeIB:
        def __init__(self, accept=lambda order: "Submitted"):
            self._req, self.accept, self.trades, self.cancelled = 700, accept, [], []
            self.client = SimpleNamespace(getReqId=self._next_id)

        def _next_id(self) -> int:
            self._req += 1
            return self._req

        def isConnected(self) -> bool:
            return True

        async def qualifyContractsAsync(self, *contracts):
            return list(contracts)

        def placeOrder(self, contract, order):
            if not order.orderId:
                order.orderId = self._next_id()
            tr = SimpleNamespace(contract=contract, order=order,
                                 orderStatus=SimpleNamespace(status=self.accept(order), filled=0.0))
            self.trades.append(tr)
            return tr

        def cancelOrder(self, order):
            self.cancelled.append(order.orderId)
            for tr in self.trades:
                if tr.order.orderId == order.orderId:
                    tr.orderStatus.status = "Cancelled"

        def openTrades(self):
            return [t for t in self.trades if t.orderStatus.status not in ("Cancelled", "Filled", "Inactive")]

    ib_async = sys.modules.get("ib_async")
    sys.modules["ib_async"] = SimpleNamespace(Order=_Order, Stock=lambda s, e, c: SimpleNamespace(symbol=s))
    try:
        cfg = LiveConfig(mode="paper", data_dir=str(tmp), secrets_path=str(tmp / "s.json"))
        cfg.validate()
        brk = IBKRBroker(cfg, readonly=False, borrow=BorrowTable(tmp / "usa.txt"))
        brk.account_id = "DU999999"

        async def no_wait(_):
            return None

        real_sleep, asyncio.sleep = asyncio.sleep, no_wait
        try:
            brk.ib = ib = _FakeIB()
            info = asyncio.run(brk.place_protective("GAPSYM", 337, 22.3864, 11.6409))
            stop, target = [t.order for t in ib.trades]
            assert (stop.action, stop.orderType, stop.tif, stop.totalQuantity, stop.auxPrice) == ("BUY", "STP", "GTC", 337, 22.39)
            assert (target.orderType, target.tif, target.totalQuantity, target.lmtPrice) == ("LMT", "GTC", 337, 11.64)
            assert stop.ocaGroup and stop.ocaGroup == target.ocaGroup and stop.parentId == 0 and stop.orderRef == "gs-stop"
            assert info.role == "stop" and info.quantity == 337 and info.status == "Submitted"
            orders = asyncio.run(brk.open_orders())
            assert [(o.role, o.remaining, o.stop_price, o.limit_price) for o in orders] == [
                ("stop", 337.0, 22.39, None), ("target", 337.0, None, 11.64)]
            assert asyncio.run(brk.cancel_orders("GAPSYM")) == (2, True) and not ib.openTrades()

            brk.ib = ib = _FakeIB()                                                     # D2: a stop and nothing else
            asyncio.run(brk.place_protective("D2SYM", 300, 5.01, -1.0))
            assert len(ib.trades) == 1 and ib.trades[0].order.ocaGroup == ""

            for state in ("Inactive", "Cancelled", "PendingSubmit"):                    # rejected / never acknowledged
                brk.ib = ib = _FakeIB(accept=lambda o, s=state: s if o.orderType == "STP" else "Submitted")
                try:
                    asyncio.run(brk.place_protective("GAPSYM", 337, 22.3864, 11.6409))
                    raise AssertionError("a stop that is not working must raise")
                except RuntimeError:
                    pass
                assert not ib.openTrades()                                              # nothing is left behind

            brk.ib = ib = _FakeIB()
            c = asyncio.run(brk.cover("GAPSYM", -337, "MOC"))
            assert c.role == "exit" and ib.trades[0].order.orderRef == "gs-exit" and ib.trades[0].order.orderType == "MOC"
            c = asyncio.run(brk.cover("GAPSYM", -337, "MKT", ref="gs-exit"))            # a time exit sent at market
            assert c.role == "exit" and ib.trades[1].order.orderType == "MKT"
            brk.ib = ib = _FakeIB(accept=lambda o: "Inactive")                          # the closing order is rejected
            try:
                asyncio.run(brk.cover("GAPSYM", -337, "MOC"))
                raise AssertionError("a rejected closing order must raise")
            except RuntimeError:
                pass
        finally:
            asyncio.sleep = real_sleep
    finally:
        if ib_async is None:
            sys.modules.pop("ib_async", None)
        else:
            sys.modules["ib_async"] = ib_async
    print("protective orders ok")


def _fake_rows(rets: np.ndarray, scores: np.ndarray, model: PerBetModel) -> list[dict]:
    """Closed shadow twins with the given net returns (1 share at $1, so P&L = return)."""
    return [{"id": i, "status": "closed", "kind": "shadow", "m_entry": 1.0, "m_exit": 1.0 - r, "m_mark": 1.0,
             "m_borrow": 0.0, "shares": 1.0, "score": float(s), "exp_ret": model.expected(s),
             "m_exit_day": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}"} for i, (r, s) in enumerate(zip(rets, scores))]


def test_edge_stats_synthetic() -> None:
    model = PerBetModel(PACKAGED_MODEL)
    rng = np.random.default_rng(7)
    scores = rng.choice([0.4, 0.8, 2.3, 2.9, 3.4], size=300)
    noise = rng.choice(model.residuals, size=300)
    on_track = edge_report.edge_stats(_fake_rows(np.array([model.expected(s) for s in scores]) + noise, scores, model),
                                      model)
    gone = edge_report.edge_stats(_fake_rows(noise, scores, model), model)              # same luck, zero edge
    worse = edge_report.edge_stats(_fake_rows(noise - 0.05, scores, model), model)
    assert on_track["verdict"] in ("ok", "watch") and abs(on_track["z_rank"]) < 3, on_track
    assert gone["verdict"] == "bad" and gone["fade"] >= edge_report.FADE_ALARM, gone
    assert worse["verdict"] == "bad" and worse["rank"] < gone["rank"] < on_track["rank"]
    assert edge_report.edge_stats(_fake_rows(noise[:5], scores[:5], model), model)["verdict"] == "early"
    print(f"edge stats ok: on track rank {on_track['rank']:.3f} ({on_track['verdict']}), "
          f"no edge rank {gone['rank']:.3f} ({gone['verdict']}), alarm after about {on_track['needed']} trades")


def test_perbet_sizing() -> None:
    """Plain per-bet Kelly: bet = kelly_mult x the setup's Kelly size, the same in a drawdown, then the hard caps."""
    from types import SimpleNamespace

    from trading_system.live.live_strategy import size_bet

    model = PerBetModel(PACKAGED_MODEL)
    cfg = LiveConfig()
    cfg.sizing.mode, cfg.sizing.model_path = "perbet", str(PACKAGED_MODEL)
    cfg.validate()
    acct = AccountInfo("U0", 100_000.0, 100_000.0, 0.0, float("inf"))

    def bet(score: float, dollar_vol: float = 1e9, peak_adj: float | None = None, d2: bool = False,
            excess_liq: float = float("inf")):
        Acct = AccountInfo("U0", 100_000.0, 100_000.0, 0.0, excess_liq)
        sig = SimpleNamespace(score=score, dollar_vol=dollar_vol, ref_close=5.0, d2=d2)
        return size_bet(cfg, sig, 5.0, Acct, peak_adj=peak_adj, realized_ytd=0.0, model=model)

    sizes = []
    for score in (0.5, 1.5, 3.4):
        d = bet(score)
        assert abs(d.fraction - model.fraction(score, is_d2=False) / 6) < 1e-12 and d.capped_by == "none", (score, d)
        assert abs(bet(score, peak_adj=100_000 / 0.7).fraction - d.fraction) < 1e-12   # no brake: 30% down, same bet
        sizes.append(d.fraction)
    assert sizes[0] < sizes[1] < sizes[2]   # stronger setups get more

    d_d2 = bet(0.7, d2=True)
    assert abs(d_d2.fraction - model.fraction(0.7, is_d2=True) / 6) < 1e-12 and d_d2.capped_by == "none", d_d2
    assert abs(bet(0.7, peak_adj=100_000 / 0.7, d2=True).fraction - d_d2.fraction) < 1e-12
    d_margin = bet(0.7, d2=True, excess_liq=2_500.0)
    assert d_margin.capped_by == "margin" and abs(d_margin.notional - 2_000.0) < 1e-6, d_margin

    cfg.sizing.kelly_mult = 1.0
    d = bet(3.4)
    assert d.capped_by == "max per short" and abs(d.fraction - cfg.sizing.max_position_pct) < 1e-12
    d = bet(1.5, dollar_vol=200_000)
    assert d.capped_by == "liquidity" and abs(d.notional - 2_000) < 1e-6
    for bad in ({"mode": "perbet", "model_path": ""}, {"mode": "perbet", "model_path": "m.json", "kelly_mult": 0.0},
                {"mode": "kelly"}):
        c = LiveConfig()
        for k, v in bad.items():
            setattr(c.sizing, k, v)
        try:
            c.validate()
        except ValueError:
            continue
        raise AssertionError(f"config should be rejected: {bad}")
    print("per-bet sizing ok: 1/6 Kelly 100%+ = " + ", ".join(f"{f:.1%}" for f in sizes)
          + f", D2 = {d_d2.fraction:.1%}")


def test_house_sizing(tmp: Path) -> None:
    """House money: the year's starting money at 1/6 Kelly, this year's profit (net of tax owed) at 1/3 Kelly."""
    from types import SimpleNamespace

    from trading_system.live import main as cli
    from trading_system.live.live_strategy import size_bet

    model = PerBetModel(PACKAGED_MODEL)
    cfg = LiveConfig(data_dir=str(tmp))
    cfg.sizing.mode, cfg.sizing.model_path = "perbet_house", str(PACKAGED_MODEL)
    cfg.validate()
    k = model.fraction(1.5)
    sig = SimpleNamespace(score=1.5, dollar_vol=1e9, ref_close=5.0)

    def frac(nlv: float, start: float | None, realized: float = 0.0) -> float:
        acct = AccountInfo("U0", nlv, nlv, 0.0, float("inf"))
        return size_bet(cfg, sig, 5.0, acct, None, realized, model, year_start_adj=start).fraction

    assert abs(frac(150_000, 150_000) - k / 6) < 1e-12                                  # no profit yet: 1/6
    assert abs(frac(150_000, None) - k / 6) < 1e-12                                     # no start recorded yet
    assert abs(frac(150_000, 100_000) - k * (1 / 6 + (1 / 6) * 50_000 / 150_000)) < 1e-12  # up 50%: 0.222 Kelly
    assert abs(frac(150_000, 100_000, 40_000) - k * (1 / 6 + (1 / 6) * 40_000 / 150_000)) < 1e-12  # $10k tax owed
    assert abs(frac(150_000, 200_000) - k / 6) < 1e-12                                  # below the start: still 1/6
    assert frac(400_000, 100_000) < cfg.sizing.max_position_pct + 1e-12                 # 10% cap still applies

    # the year's starting point: first equity of the year, unless reset by hand within the same year
    journal = Journal(tmp / f"gapshort-{cfg.mode}.db")
    for day, adj in (("2025-12-31", 90_000.0), ("2026-01-02", 100_000.0), ("2026-01-05", 110_000.0)):
        journal.record_equity(day, adj, adj)
    stub = SimpleNamespace(journal=journal)
    assert BotService._year_start_adj(stub, "2026-06-01") == 100_000.0
    assert BotService._year_start_adj(stub, "2027-01-02") is None
    assert cli.cmd_reset_year_start(cfg) == 0                                            # uses the last record
    assert BotService._year_start_adj(stub, "2026-06-01") == 110_000.0
    assert BotService._year_start_adj(stub, "2027-03-01") is None                       # a reset only lasts its year
    bad = LiveConfig()
    bad.sizing.mode, bad.sizing.model_path, bad.sizing.profit_kelly_mult = "perbet_house", "m.json", 0.1
    try:
        bad.validate()
        raise AssertionError("profit_kelly_mult below kelly_mult should be rejected")
    except ValueError:
        pass
    print(f"house-money sizing ok: typical setup {k / 6:.1%} flat, {frac(150_000, 100_000):.1%} when up 50% this year")


def build_demo_service(tmp: Path):
    from trading_system.live.broker import SimBroker
    from trading_system.live.service import BotService

    cfg = LiveConfig(mode="demo", data_dir=str(tmp), secrets_path=str(tmp / "secrets.json"), demo_start="2026-01-01",
                     demo_seconds_per_day=0)
    cfg.validate()
    sim = SimBroker(cfg)
    journal = Journal(tmp / "demo.db")
    return cfg, sim, journal, BotService(cfg, sim, journal, Notifier(cfg, {}))


def test_demo_matches_backtest(cfg, sim, service) -> None:
    asyncio.run(service.run_demo(seconds_per_day=0, loop=False))
    live = sim.mock.summarize_performance()
    ref = sim.adp.run_replay(sim.engine_cfg, start_date=cfg.demo_start).summarize_performance()
    cols = ["ticker_idx", "entry_day_idx", "exit_day_idx", "exit_reason"]
    a = live["trades_df"].sort_values(["entry_day_idx", "ticker_idx"]).reset_index(drop=True)
    b = ref["trades_df"].sort_values(["entry_day_idx", "ticker_idx"]).reset_index(drop=True)
    assert len(a) == len(b) > 100, (len(a), len(b))
    assert (a[cols].values == b[cols].values).all()
    assert float(np.max(np.abs(a["net_return_pct"].to_numpy() - b["net_return_pct"].to_numpy()))) < 1e-9
    eq_diff = float(np.max(np.abs(live["equity_series"].to_numpy() - ref["equity_series"].to_numpy())))
    assert eq_diff < 1e-6, eq_diff
    jt = pd.DataFrame(service.journal.recent_trades(10_000))
    assert int((jt["status"] == "closed").sum()) == len(a)
    n_d2 = int(a["setups"].str.contains("D2", na=False).sum())
    n_100 = len(a) - n_d2
    assert n_100 > 200 and n_d2 > 40, (n_100, n_d2)
    assert service.problem == "", service.problem
    print(f"demo parity ok: {len(a)} combined trades ({n_100} 100%+ + {n_d2} D2), max equity diff ${eq_diff:.2e}, "
          f"after-tax CAGR {live['cagr']:.2%} vs {ref['cagr']:.2%}")


def test_report_in_demo(service) -> None:
    """Demo fills are the backtest's fills, so the twin must match the account to the cent."""
    j = service.journal
    rows = j.twin_rows()
    trades, comm = j.trades_by_id(), j.commissions_by_trade()
    closed = [t for t in trades.values() if t["status"] == "closed"]
    taken = [r for r in rows if r["kind"] == "taken"]
    assert len(taken) == len(trades) and all(r["status"] in ("open", "closed") for r in taken)
    ex = edge_report.execution_rows(rows, trades, comm)
    assert len(ex) == len(closed) > 100
    assert max(abs(e["gap"]) for e in ex) < 1e-9
    by_id = {r["trade_id"]: r for r in taken}
    for t in closed:
        r = by_id[t["id"]]
        assert r["m_exit_day"] == t["exit_date"] and {"time": "time exit"}.get(r["m_reason"], r["m_reason"]) == t["exit_reason"]
    series = j.edge_series(1000)
    assert max(abs(s["actual"] - s["theory"]) for s in series) < 1e-6
    rep = service.report_view()
    assert rep["execution"]["verdict"] == "ok" and abs(rep["execution"]["gap"]) < 1e-9
    assert rep["edge"]["n"] == len(ex) and rep["edge"]["verdict"] in ("ok", "watch", "bad")
    assert rep["day"] == series[-1]["day"] and rep["today"]["gap"] == 0.0 and rep["series"] and rep["daily"]
    print(f"report in demo ok: {len(ex)} trades, backtest twin = account (max gap {max(abs(e['gap']) for e in ex):.1e}), "
          f"edge check '{rep['edge']['verdict']}' (rank {rep['edge']['rank']:.3f})")


class BigSim(SimBroker):
    """A large account, so whole-share rounding never drops a trade (split-adjusted demo prices can be huge)."""

    async def account(self) -> AccountInfo:
        return AccountInfo(self.account_id, 1e9, 1e9, 0.0, 1e9)


class SlipSim(SimBroker):
    """Fills 1% worse than the backtest on both sides: sells 1% lower, buys back 1% higher."""

    async def fills_today(self):
        out = await super().fills_today()
        for f in out:
            f.price *= 0.99 if f.side == "SLD" else 1.01
        return out


async def _drive(service, sim) -> None:
    while not sim.finished:
        sim.begin_day()
        await service.decision_cycle(allow_entries=sim.days_left() >= 2)
        sim.end_day()
        await service.reconcile()


def test_shadow_book_matches_backtest(tmp: Path) -> None:
    cfg = LiveConfig(mode="shadow", data_dir=str(tmp), secrets_path=str(tmp / "s.json"), demo_start="2026-01-01",
                     demo_seconds_per_day=0)
    cfg.validate()
    sim = BigSim(cfg)
    service = BotService(cfg, sim, Journal(tmp / "shadow.db"), Notifier(cfg, {}))
    asyncio.run(_drive(service, sim))
    rows = [r for r in service.journal.twin_rows(kinds=("shadow",)) if r["status"] == "closed"]
    got = sorted((r["symbol"], r["day"], r["m_exit_day"], r["m_reason"], round(edge_report.model_ret(r), 9))
                 for r in rows)
    ref = sim.adp.run_replay(sim.engine_cfg, start_date=cfg.demo_start).summarize_performance()["trades_df"]
    exp = sorted((t.ticker, str(t.entry_date.date()), str(t.exit_date.date()), t.exit_reason,
                  round(t.net_return_pct, 9)) for t in ref.itertuples())
    assert got == exp, (len(got), len(exp), sorted(set(exp) ^ set(got))[:4])
    assert not sim.mock.positions() and not sim.mock.all_executions                     # nothing was ever sent
    print(f"shadow book ok: {len(got)} virtual trades = the backtest's trades, no orders sent")


def test_execution_attribution(tmp: Path) -> None:
    cfg = LiveConfig(mode="demo", data_dir=str(tmp), secrets_path=str(tmp / "s.json"), demo_start="2026-07-01",
                     demo_seconds_per_day=0)
    cfg.validate()
    sim = SlipSim(cfg)
    service = BotService(cfg, sim, Journal(tmp / "slip.db"), Notifier(cfg, {}))
    asyncio.run(service.run_demo(seconds_per_day=0, loop=False))
    ex = service.report_view()["execution"]
    assert ex["n"] > 50 and abs(ex["entry"] + 0.01) < 1e-9, ex                         # sold 1% below the backtest
    assert -0.0135 < ex["exit"] < -0.0065 and abs(ex["borrow"]) < 1e-12 and ex["fees"] == 0.0, ex
    assert abs(ex["gap"] - (ex["entry"] + ex["exit"])) < 1e-12 and ex["verdict"] == "bad", ex
    print(f"execution attribution ok: {ex['n']} trades, entry {ex['entry']:+.2%}, exit {ex['exit']:+.2%}, "
          f"total {ex['gap']:+.2%} per trade -> '{ex['verdict']}'")


def test_api(cfg, service, journal) -> None:
    from fastapi.testclient import TestClient

    from trading_system.live.auth import AuthStore
    from trading_system.live.web_server import create_app

    app = create_app(service, cfg, AuthStore(journal, hash_password(PASSWORD)))

    def client() -> TestClient:
        return TestClient(app, base_url="https://testserver")

    c = client()
    r = c.get("/")
    assert r.status_code == 200
    for header in ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy",
                   "permissions-policy"):
        assert header in r.headers, header
    assert "unsafe-inline" not in r.headers["content-security-policy"]
    set_cookie = r.headers.get("set-cookie", "")
    assert CSRF_COOKIE in set_cookie and "Secure" in set_cookie and "SameSite=strict" in set_cookie
    csrf = c.cookies.get(CSRF_COOKIE)

    assert c.get("/api/status").status_code == 401
    assert c.get("/api/positions").status_code == 401
    assert c.get("/api/report").status_code == 401
    assert c.post("/api/login", json={"password": PASSWORD}).status_code == 403          # no CSRF header
    assert c.post("/api/pause", headers={"X-CSRF-Token": csrf}).status_code == 401       # no session
    assert c.put("/api/status").status_code == 405
    assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 404
    big = c.post("/api/login", content=b"x" * 5000, headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"})
    assert big.status_code == 413

    r = c.post("/api/login", json={"password": PASSWORD}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    sc = r.headers.get("set-cookie", "")
    assert SESSION_COOKIE in sc and "HttpOnly" in sc and "Secure" in sc and "SameSite=strict" in sc
    assert "Domain" not in sc
    csrf = c.cookies.get(CSRF_COOKIE)                                                     # rotated at login
    s = c.get("/api/status")
    assert s.status_code == 200 and s.json()["mode"] == "demo"
    assert s.headers["cache-control"] == "no-store"
    for path in ("/api/positions", "/api/orders", "/api/signals", "/api/trades", "/api/equity", "/api/events",
                 "/api/report"):
        assert c.get(path).status_code == 200, path
    rep = c.get("/api/report").json()
    assert {"day", "today", "events", "series", "daily", "edge", "execution", "missed", "trades"} <= set(rep)

    assert c.post("/api/pause").status_code == 403                                        # session but no CSRF
    assert c.post("/api/pause", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert c.post("/api/pause", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert journal.get("paused") == "1"
    assert c.post("/api/resume", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert journal.get("paused") == "0"

    assert c.post("/api/close", json={"symbol": "../x", "password": PASSWORD},
                  headers={"X-CSRF-Token": csrf}).status_code == 422
    assert c.post("/api/close", json={"symbol": "ZZZZ", "password": PASSWORD},
                  headers={"X-CSRF-Token": csrf}).status_code == 404
    assert c.post("/api/flatten", json={"password": "not the password"},
                  headers={"X-CSRF-Token": csrf}).status_code == 401
    assert c.get("/api/status").status_code == 200                                        # still signed in
    r = c.post("/api/flatten", json={"password": PASSWORD}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and journal.get("paused") == "1"

    assert c.post("/api/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert c.get("/api/status").status_code == 401

    # brute force: 5 wrong passwords, then even the right one is refused for a while
    c2 = client()
    c2.get("/")
    csrf2 = c2.cookies.get(CSRF_COOKIE)
    codes = [c2.post("/api/login", json={"password": f"wrong-{i}-xxxxxxxx"},
                     headers={"X-CSRF-Token": csrf2}).status_code for i in range(5)]
    assert codes == [401] * 5, codes
    r = c2.post("/api/login", json={"password": PASSWORD}, headers={"X-CSRF-Token": csrf2})
    assert r.status_code == 429 and "retry-after" in r.headers
    print("api security ok")


def test_legacy_100pct_only_parity(tmp: Path) -> None:
    """When enable_d2 = False, the service reproduces the original 275-trade 100%+-only 2026 YTD backtest."""
    cfg = LiveConfig(mode="demo", data_dir=str(tmp), secrets_path=str(tmp / "s.json"), demo_start="2026-01-01",
                     demo_seconds_per_day=0, enable_d2=False)
    cfg.validate()
    sim = SimBroker(cfg)
    svc = BotService(cfg, sim, Journal(tmp / "legacy.db"), Notifier(cfg, {}))
    asyncio.run(svc.run_demo(seconds_per_day=0, loop=False))
    live = sim.mock.summarize_performance()
    ref = sim.adp.run_replay(sim.engine_cfg, start_date=cfg.demo_start).summarize_performance()
    a = live["trades_df"].sort_values(["entry_day_idx", "ticker_idx"]).reset_index(drop=True)
    b = ref["trades_df"].sort_values(["entry_day_idx", "ticker_idx"]).reset_index(drop=True)
    assert len(a) == len(b) == 275, (len(a), len(b))
    assert not a["setups"].str.contains("D2", na=False).any()
    eq_diff = float(np.max(np.abs(live["equity_series"].to_numpy() - ref["equity_series"].to_numpy())))
    assert eq_diff < 1e-6, eq_diff
    print(f"legacy 100%-only parity ok: {len(a)} trades, max equity diff ${eq_diff:.2e}")


def test_d2_priority_brackets_and_perbet_demo(tmp: Path) -> None:
    """Verifies 100%+ slot priority over D2, 2-leg D2 IBKR brackets, and 1/6 per-bet Kelly demo parity."""
    from types import SimpleNamespace

    from trading_system.engine import TradingEngine
    from trading_system.live.borrow import BorrowTable
    from trading_system.live.broker import IBKRBroker
    from trading_system.live.live_strategy import size_bet
    from trading_system.models import BarSnapshot, BorrowQuote, EngineConfig, PreEventContext
    from trading_system.sizing import short_maintenance_per_share

    # 1. Slot priority: 100%+ candidate beats D2 candidate for the single open slot even if D2 has higher raw score
    eng_cfg = EngineConfig(max_positions=1, enable_d2=True, enforce_clean_data=True)
    eng = TradingEngine(eng_cfg)
    dt0 = pd.Timestamp("2026-06-01")
    bq = BorrowQuote(ticker="ANY", shortable=True, available_shares=100_000, fee_rate_annual=1.0)
    pre_common = dict(prev_close=4.0, prev_raw_close=4.0, prev_raw_vol=50_000.0, prev_dv50=5_000_000.0,
                      sma200_prev=8.0, high252_prev=12.0, is_top500_prev=False, prior_lifetime_bars=260,
                      split_in_window=False, corrupt_vendor_bar=False,
                      pit_mcap_prev=float("nan"), pit_shares_prev=float("nan"), prev_surge=0.05)
    # Candidate A (ticker_idx 0): D2 (+80% surge, closes +5% -> high giveback score ~0.94, d2=True)
    pre_d2 = PreEventContext(ticker="D2SYM", ticker_idx=0, **pre_common)
    bar_d2 = BarSnapshot(date=dt0, day_idx=0, ticker="D2SYM", ticker_idx=0, open=6.0, high=7.2, low=4.1, close=4.2,
                         volume=3_000_000.0, raw_close=4.2, dollar_vol=12_600_000.0)
    # Candidate B (ticker_idx 1): S5b (+120% surge, closes +75% -> lower raw score ~0.375, d2=False)
    pre_100 = PreEventContext(ticker="GAPSYM", ticker_idx=1, **pre_common)
    bar_100 = BarSnapshot(date=dt0, day_idx=0, ticker="GAPSYM", ticker_idx=1, open=5.5, high=8.8, low=5.2, close=7.0,
                          volume=2_000_000.0, raw_close=7.0, dollar_vol=14_000_000.0)
    eng.on_market_day(dt0, 0, True, True, 0.0, 0.0, {}, [(pre_d2, bar_d2, bq), (pre_100, bar_100, bq)])
    assert list(eng.open_positions.keys()) == [1] and eng.open_positions[1].setups == "S5b"

    # 2. IBKRBroker.place_short_bracket: 3 legs for 100%+ (target > 0) vs 2 legs stop-only for D2 (target <= 0)
    cfg_ib = LiveConfig(mode="paper", data_dir=str(tmp), secrets_path=str(tmp / "s.json"))
    cfg_ib.validate()
    ib_brk = IBKRBroker(cfg_ib, readonly=False, borrow=BorrowTable(tmp / "usa.txt"))
    ib_brk.account_id = "DU999999"

    class _FakeStockIB:
        def __init__(self):
            self._req = 500
            self.placed: list = []
            self.client = SimpleNamespace(getReqId=self._next_id)

        def _next_id(self) -> int:
            self._req += 1
            return self._req

        def isConnected(self) -> bool:
            return True

        async def qualifyContractsAsync(self, *contracts):
            for c in contracts:
                c.conId = 42
            return list(contracts)

        def placeOrder(self, contract, order):
            if not getattr(order, "orderId", 0):
                order.orderId = self._next_id()
            self.placed.append(order)
            return SimpleNamespace(contract=contract, order=order, orderStatus=SimpleNamespace(status="Submitted"))

    fake_ib = _FakeStockIB()
    ib_brk.ib = fake_ib
    asyncio.run(ib_brk.place_short_bracket("GAPSYM", 200, 1400.0, 6.79, 8.70, 4.52, "S5b", 100_000.0))
    assert len(fake_ib.placed) == 3
    p3, s3, t3 = fake_ib.placed
    assert (p3.orderType, s3.orderType, t3.orderType) == ("MOC", "STP", "LMT")
    assert (p3.transmit, s3.transmit, t3.transmit) == (False, False, True) and s3.ocaGroup == t3.ocaGroup

    fake_ib2 = _FakeStockIB()
    ib_brk.ib = fake_ib2
    asyncio.run(ib_brk.place_short_bracket("D2SYM", 300, 1260.0, 4.07, 5.01, -1.0, "D2", 100_000.0))
    assert len(fake_ib2.placed) == 2
    p2, s2 = fake_ib2.placed
    assert (p2.orderType, s2.orderType) == ("MOC", "STP")
    assert p2.transmit is False and s2.transmit is True and s2.parentId == p2.orderId

    # 3. End-to-end 1/6 per-bet Kelly demo parity (Combined 100%+ + D2) against TradingEngine
    model = PerBetModel(PACKAGED_MODEL)
    cfg_k = LiveConfig(mode="demo", data_dir=str(tmp), secrets_path=str(tmp / "sk.json"),
                       demo_start="2026-06-01", demo_seconds_per_day=0, enable_d2=True, initial_capital=1e8)
    cfg_k.sizing.mode = "perbet"
    cfg_k.sizing.kelly_mult = 1.0 / 6.0
    cfg_k.sizing.model_path = str(PACKAGED_MODEL)
    cfg_k.validate()

    sim_k = SimBroker(cfg_k)
    svc_k = BotService(cfg_k, sim_k, Journal(tmp / "kelly6.db"), Notifier(cfg_k, {}), model=model)
    asyncio.run(svc_k.run_demo(seconds_per_day=0, loop=False))
    assert svc_k.problem == "", svc_k.problem

    class _PerBetRefEngine(TradingEngine):
        def position_notional(self, sig, day_idx: int, cur_eq: float) -> float:
            maint = sum(short_maintenance_per_share(p.raw_mark_price) * p.notional_0 / p.entry_fill_price
                        for p in self.open_positions.values())
            acct = AccountInfo("REF", cur_eq, self.cash, maint, cur_eq - maint)
            entry_fill = sig.ref_close * (1.0 - self.cfg.slip_per_side)
            return size_bet(cfg_k, sig, entry_fill, acct, None, self.realized_ytd, model).notional

    ref_eng = _PerBetRefEngine(sim_k.engine_cfg)
    sim_k.adp.run_replay(sim_k.engine_cfg, start_date=cfg_k.demo_start, engine=ref_eng)
    live_res = sim_k.mock.summarize_performance()
    ref_res = ref_eng.summarize_performance()
    la = live_res["trades_df"].sort_values(["entry_day_idx", "ticker_idx"]).reset_index(drop=True)
    lb = ref_res["trades_df"].sort_values(["entry_day_idx", "ticker_idx"]).reset_index(drop=True)
    assert len(la) == len(lb) > 100
    assert (la[["ticker_idx", "entry_day_idx", "exit_day_idx", "exit_reason"]].values
            == lb[["ticker_idx", "entry_day_idx", "exit_day_idx", "exit_reason"]].values).all()
    rel_eq_diff = float(np.max(np.abs(live_res["equity_series"].to_numpy() - ref_res["equity_series"].to_numpy()))
                        / cfg_k.initial_capital)
    assert rel_eq_diff < 1e-6, rel_eq_diff
    print(f"d2 priority, 2-leg brackets & 1/6 per-bet Kelly demo parity ok: {len(la)} trades, "
          f"rel equity diff {rel_eq_diff:.2e}")


def main() -> None:
    test_calendar()
    test_auth_helpers()
    test_journal_partial_fills()
    test_split_ratio()
    test_protection_status()
    test_journal_split()
    test_journal_migration()
    with tempfile.TemporaryDirectory() as d:
        test_protective_orders(Path(d))
    test_edge_stats_synthetic()
    test_perbet_sizing()
    with tempfile.TemporaryDirectory() as d:
        test_house_sizing(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_legacy_100pct_only_parity(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_d2_priority_brackets_and_perbet_demo(Path(d))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg, sim, journal, service = build_demo_service(tmp)
        test_demo_matches_backtest(cfg, sim, service)
        test_report_in_demo(service)
        test_api(cfg, service, journal)
    with tempfile.TemporaryDirectory() as d:
        test_shadow_book_matches_backtest(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_execution_attribution(Path(d))
    print("all tests passed")


if __name__ == "__main__":
    main()
