"""Tests for the Dux intraday setups (rules, shadow simulator parity, and a full simulated trading day).

Runs with plain python (no TWS):  python3 tests/test_dux.py
On a machine without `tomli` (Python < 3.11 and no tomli installed) a tiny stub is injected so the config module
imports; nothing here parses TOML.
"""
from __future__ import annotations

import asyncio
import math
import sys
import tempfile
import types
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    import tomllib  # noqa: F401
except ModuleNotFoundError:
    try:
        import tomli  # noqa: F401
    except ModuleNotFoundError:
        sys.modules["tomli"] = types.SimpleNamespace(load=lambda fh: {}, loads=lambda s: {})

from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live.broker import AccountInfo, Bar, FillInfo, PositionInfo  # noqa: E402
from trading_system.live.dux_journal import DuxJournal  # noqa: E402
from trading_system.live.dux_rules import (FrdRules, GapRules, MinuteBar, eval_frd_climax,  # noqa: E402
                                           eval_gap_open, frd_entry_plan, gap_entry_plan, simulate_variants)
from trading_system.live.dux_service import DuxService  # noqa: E402


# ----------------------------------------------------------------------------------------------------- helpers
def daily(day0: date, closes: list, vols: list | None = None) -> list[Bar]:
    out, d = [], day0
    for i, c in enumerate(closes):
        while not mc.is_trading_day(d):
            d += timedelta(days=1)
        v = (vols[i] if vols else 1e6)
        out.append(Bar(d.isoformat(), c, c * 1.02, c * 0.98, c, v))
        d += timedelta(days=1)
    return out


def minute_path(open_px: float, path: list[tuple[int, float]], vol: float = 50_000) -> list[MinuteBar]:
    """Piecewise-linear intraday price path [(minute, price), ...] -> 1-minute bars 9:30..15:59."""
    pts = [(570, open_px)] + path + [(959, path[-1][1] if path else open_px)]
    bars, prev = [], open_px
    for m in range(570, 960):
        for (m0, p0), (m1, p1) in zip(pts, pts[1:]):
            if m0 <= m <= m1:
                px = p0 + (p1 - p0) * ((m - m0) / max(1, m1 - m0))
                break
        o = prev
        c = px
        bars.append(MinuteBar(m, o, max(o, c) * 1.002, min(o, c) * 0.998, c, vol))
        prev = c
    return bars


# ----------------------------------------------------------------------------------------------------- rules
def test_gap_rules() -> None:
    prior = daily(date(2026, 9, 1), [4.0] * 60)
    t = eval_gap_open("ABC", prior, 9.0, GapRules())
    assert t.ok, t.rows
    t = eval_gap_open("ABC", prior, 7.0, GapRules())          # +75% gap
    assert not t.ok and "gap_open" in t.failed()
    t = eval_gap_open("ABC", daily(date(2026, 9, 1), [1.2] * 60), 2.6, GapRules())   # under $3
    assert "open_price" in t.failed()
    t = eval_gap_open("ABC", prior, 9.0, GapRules(), split_flag=True)
    assert "split_clean" in t.failed()
    bars = minute_path(9.0, [(580, 11.0), (599, 9.5)])
    plan, t = gap_entry_plan([b for b in bars if b.minute < 600], 9.5)
    assert t.ok and abs(plan["stop"] - min(max(b.high for b in bars if b.minute < 600) * 1.02, 9.5 * 1.25)) < 1e-9
    print("gap rules ok")


def test_frd_rules() -> None:
    closes = [2.0] * 20 + [3.0, 5.0, 8.0]                       # 3 green days, +300% run
    vols = [1e6] * 20 + [50e6, 120e6, 200e6]                    # rising $ volume; day 3: 8 x 200M = $1.6B
    bars = daily(date(2026, 8, 3), closes, vols)
    plan, t = eval_frd_climax("RUN", bars, init_mcap_now=8.0 * 5e6, rules=FrdRules())   # $40M now -> $10M initial
    assert t.ok, t.rows
    assert plan["block"] == 1e9 and plan["streak"] == 3
    plan2, t2 = eval_frd_climax("RUN", bars, init_mcap_now=8.0 * 100e6, rules=FrdRules())  # $200M initial -> $5B block
    assert not t2.ok and "dollar_block" in t2.failed()
    ep, te = frd_entry_plan(plan, 7.5, FrdRules())
    assert te.ok and ep["stop"] >= 7.5 * 1.15
    ep, te = frd_entry_plan(plan, 4.0, FrdRules())              # gave back > 50% of the run
    assert not te.ok
    # research universe: prior close <= $60 and 50-day $ volume < $150M before the climax day
    pricey = daily(date(2026, 8, 3), [30.0] * 20 + [45.0, 70.0, 110.0], [1e6] * 20 + [20e6, 30e6, 40e6])
    _, tp = eval_frd_climax("BIG", pricey, init_mcap_now=1e9, rules=FrdRules())
    assert "prior_close" in tp.failed(), tp.rows
    liquid = daily(date(2026, 8, 3), [2.0] * 20 + [3.0, 5.0, 8.0], [100e6] * 20 + [150e6, 220e6, 300e6])
    _, tl = eval_frd_climax("LIQ", liquid, init_mcap_now=8.0 * 5e6, rules=FrdRules())
    assert "avg_dollar_vol_50d" in tl.failed(), tl.rows
    print("frd rules ok")


def test_variant_parity_with_research() -> None:
    """Live shadow simulator == research simulator (ib_turtle/dux_v2/minute_sim.py) on cached real minute bars."""
    research = Path("/Users/lfesch/work_files/ib_turtle")
    if not (research / "dux_v2" / "cache" / "minute_results.csv").exists():
        print("variant parity skipped (research cache not on this machine)")
        return
    sys.path.insert(0, str(research))
    import pandas as pd

    from dux_v2 import data as rdata
    from dux_v2 import minute_sim as rsim
    res = pd.read_csv(research / "dux_v2" / "cache" / "minute_results.csv")
    n, worst = 0, 0.0
    for _, r in res.head(120).iterrows():
        b = rdata.minute_bars(r["date"], r["sym"])
        if b is None:
            continue
        mins = (b.index.hour * 60 + b.index.minute).tolist()
        live_bars = [MinuteBar(m, o, h, l, c, v) for m, o, h, l, c, v in
                     zip(mins, b.open, b.high, b.low, b.close, b.volume)]
        ours = simulate_variants(live_bars)
        theirs = rsim.simulate(b)
        theirs.pop("_dv_before", None)
        for v, (net, why, _) in theirs.items():
            mine = ours.get(v, {}).get("net")
            if net is None or (isinstance(net, float) and math.isnan(net)):
                assert mine is None, (r["sym"], r["date"], v, mine)
            else:
                worst = max(worst, abs(mine - net))
                assert abs(mine - net) < 1e-9, (r["sym"], r["date"], v, mine, net)
        n += 1
    print(f"variant parity ok on {n} real symbol-days (max diff {worst:.1e})")


# ----------------------------------------------------------------------------------------------------- fake IBKR
class FakeBroker:
    """Clock-driven fake of the Dux broker: daily + minute bars per symbol, fills at bar prices."""

    client_id = 18

    def __init__(self, day: date, daily_bars: dict, minutes: dict, borrow: dict, mcap: dict | None = None,
                 pm: dict | None = None):
        self.day = day
        self.clock = datetime(day.year, day.month, day.day, 9, 0, tzinfo=mc.NY)
        self.daily_map, self.minutes, self.borrow, self.mcap, self.pm = daily_bars, minutes, borrow, mcap or {}, pm or {}
        self.pos: dict[str, float] = {}
        self.orders: list[dict] = []
        self.fills: list[FillInfo] = []
        self.n_exec = 0
        self.reject_covers = False
        self.prelocks: dict[str, object] = {}

    # clock
    def now(self):
        return self.clock

    def today(self):
        return self.clock.date()

    def trading_days_between(self, d0, d1):
        return mc.trading_days_between(date.fromisoformat(d0), date.fromisoformat(d1))

    def is_connected(self):
        return True

    async def connect(self):
        return None

    def minute_now(self) -> int:
        return self.clock.hour * 60 + self.clock.minute

    # data
    async def movers(self):
        return list(self.minutes)

    async def daily_bars(self, symbol, days=60):
        bars = list(self.daily_map[symbol])
        if self.minute_now() >= 960 and symbol in self.minutes:      # after the close today's bar exists
            mb = self.minutes[symbol]
            bars.append(Bar(self.day.isoformat(), mb[0].open, max(b.high for b in mb), min(b.low for b in mb),
                            mb[-1].close, sum(b.volume for b in mb)))
        return bars[-days:]

    async def minute_bars(self, symbol, rth=True):
        return [b for b in self.minutes.get(symbol, []) if b.minute < self.minute_now()]

    async def premarket(self, symbol, prev_close):
        return self.pm.get(symbol, {"pm_bars": 0})

    async def last_price(self, symbol):
        bars = await self.minute_bars(symbol)
        return bars[-1].close if bars else None

    async def market_cap(self, symbol):
        return self.mcap.get(symbol)

    async def borrow_check(self, symbol, bars):
        a = self.borrow.get(symbol, 0)
        return {"shortable": a > 0, "available": a, "fee": 0.4, "split_flag": False, "data_mode": "live",
                "error": ""}

    async def account(self):
        return AccountInfo("DU123", 1e6, 1e6, 0.0, 9e5)

    async def positions(self):
        return [PositionInfo(s, q, 0.0, 0.0, 0.0) for s, q in self.pos.items() if q]

    # orders
    def _exec(self, sym, side, qty, px, role):
        self.n_exec += 1
        self.fills.append(FillInfo(f"E{self.n_exec}", sym, side, float(qty), float(px), self.day.isoformat(), role, 1.0))
        self.pos[sym] = self.pos.get(sym, 0.0) + (-qty if side == "SLD" else qty)

    async def place_short_with_stop(self, symbol, shares, stop):
        px = (await self.last_price(symbol))
        self._exec(symbol, "SLD", int(shares), px, "dux-entry")
        self.orders.append({"sym": symbol, "type": "STP", "ref": "dx-stop", "qty": int(shares), "stop": stop,
                            "live": True, "since": self.minute_now()})

    async def cancel_dux_orders(self, symbol, refs=("dx-entry", "dx-stop", "dx-exit", "dx-preborrow")):
        self.advance_stops()
        if "dx-preborrow" in refs:
            self.prelocks.pop(symbol, None)
        n = 0
        for o in self.orders:
            if o["sym"] == symbol and o["live"] and o["ref"] in refs:
                o["live"] = False
                n += 1
        return n

    async def place_preborrow_lock(self, symbol, shares, high_limit_price, ref="dx-preborrow"):
        from trading_system.live.broker import OrderInfo
        self.n_exec += 1
        info = OrderInfo(self.n_exec, symbol, "SELL", "LMT", float(int(shares)), float(high_limit_price),
                         None, "Submitted", "dux-preborrow")
        self.prelocks[symbol] = info
        return info

    async def preborrow_orders(self, ref="dx-preborrow"):
        return dict(self.prelocks)

    async def cancel_preborrow_orders(self, symbol=None, ref="dx-preborrow"):
        if symbol is None:
            rel = sum(o.quantity for o in self.prelocks.values())
            self.prelocks.clear()
            return float(rel)
        info = self.prelocks.pop(symbol, None)
        return float(info.quantity) if info is not None else 0.0

    async def working_exit_qty(self, symbol):
        return float(sum(o["qty"] for o in self.orders if o["sym"] == symbol and o["live"] and o["ref"] == "dx-exit"))

    async def cover_dux(self, symbol, shares, how="MKT"):
        if self.reject_covers:
            raise RuntimeError("IBKR rejected the cover (status=Inactive)")
        o = {"sym": symbol, "type": how, "ref": "dx-exit", "qty": int(shares), "live": True, "since": self.minute_now()}
        self.orders.append(o)
        done = [b for b in self.minutes.get(symbol, []) if b.minute < self.minute_now()]
        if how == "MKT" and done:                     # market order in regular hours: fills at the last price
            self._exec(symbol, "BOT", o["qty"], done[-1].close, "dux-exit")
            o["live"] = False

    def advance_stops(self):
        """Fill live stops whose price was reached since they were placed (up to now)."""
        for o in self.orders:
            if not o["live"] or o["type"] != "STP":
                continue
            for b in self.minutes[o["sym"]]:
                if o["since"] <= b.minute < self.minute_now() and b.high >= o["stop"]:
                    self._exec(o["sym"], "BOT", o["qty"], max(o["stop"], b.open), "dux-stop")
                    o["live"] = False
                    break

    def close_auction(self):
        self.advance_stops()
        for o in self.orders:
            if o["live"] and o["type"] == "MOC":
                self._exec(o["sym"], "BOT", o["qty"], self.minutes[o["sym"]][-1].close, "dux-exit")
                o["live"] = False

    async def dux_fills_today(self):
        return [f for f in self.fills if f.role.startswith("dux-")]


class Notes:
    def __init__(self):
        self.sent = []

    async def send(self, title, body="", priority="default"):
        self.sent.append((title, body, priority))

    async def heartbeat(self, ok):
        return None


def dux_cfg(mode="paper", trade=True):
    d = SimpleNamespace(enabled=True, trade=trade, gap_size_pct=0.10, frd_size_pct=0.10, max_gross_pct=1.0,
                        liquidity_cap_pct=0.01, gap_min=1.0, min_price=3.0, max_prev_close=60.0, max_dv50=150e6,
                        trace_gap_min=0.5, max_scan=40, max_borrow_checks=15, premarket_time="09:20",
                        entry_time="10:00", exit_minutes_before_close=16, client_id_offset=1, preborrow=True)
    return SimpleNamespace(mode=mode, dux=d, client_id=17, max_borrow_annual=3.0)


class FakePeer:
    def __init__(self, overnight=()):
        self.paused = False
        self.journal = SimpleNamespace(open_trades=lambda: [{"symbol": s} for s in overnight])

    def _strategy_account_and_shorts(self, raw, shorts):
        return AccountInfo("DU123", 100_000.0, 100_000.0, 0.0, 90_000.0), shorts


def make_service(*args) -> DuxService:
    """Python 3.9 binds asyncio.Lock to the current loop at creation: give each service a fresh loop."""
    asyncio.set_event_loop(asyncio.new_event_loop())
    svc = DuxService(*args)
    svc.EXIT_SETTLE_S = 0.0
    return svc


def run_day(svc: DuxService, fb: FakeBroker) -> None:
    async def go():
        for hh, mm in ((9, 21), (9, 32), (10, 1), (15, 44), (16, 13)):
            fb.clock = fb.clock.replace(hour=hh, minute=mm)
            if (hh, mm) == (15, 44):
                fb.advance_stops()
            if (hh, mm) == (16, 13):
                fb.close_auction()
            await svc.tick()
    asyncio.get_event_loop().run_until_complete(go())


def scenario(day: date):
    """Three gappers + one FRD runner:
    WIN  gaps +150%, pushes to 13, fades to 6 by the close        -> GAP short wins
    STOP gaps +120%, sells off to 9.5 by 10:00, squeezes to 16      -> GAP short stopped
    NOBR gaps +200%, fades, but no shares to borrow                 -> virtual trade only
    RUNR climax yesterday (dollar block hit), opens near the high, fades -> FRD short wins
    """
    d0 = day - timedelta(days=90)
    dm = {"WIN": daily(d0, [4.0] * 60), "STOP": daily(d0, [5.0] * 60), "NOBR": daily(d0, [3.5] * 60),
          "RUNR": daily(d0, [2.0] * 57 + [3.0, 5.0, 8.0], [1e6] * 57 + [50e6, 120e6, 200e6])}
    mins = {"WIN": minute_path(10.0, [(590, 13.0), (620, 11.0), (900, 6.0)]),
            "STOP": minute_path(11.0, [(595, 9.5), (700, 16.0), (959, 15.0)]),
            "NOBR": minute_path(10.5, [(600, 9.0), (959, 6.0)]),
            "RUNR": minute_path(7.6, [(640, 6.0), (959, 5.0)])}
    return dm, mins


def test_service_day(tmp: Path) -> None:
    day = date(2026, 11, 4)
    dm, mins = scenario(day)
    fb = FakeBroker(day, dm, mins, borrow={"WIN": 1e6, "STOP": 1e6, "RUNR": 1e6, "NOBR": 0},
                    pm={"WIN": {"pm_bars": 100, "pm_last": 9.8, "pm_gap": 1.45, "pm_volume": 3e6}})
    j = DuxJournal(tmp / "dux-paper.db")
    svc = make_service(dux_cfg(), fb, j, Notes(), FakePeer())
    # yesterday's reconcile found RUNR's climax day: plan stored for today
    plan, t = eval_frd_climax("RUNR", dm["RUNR"], 8.0 * 5e6, FrdRules())
    assert t.ok
    j.candidate(day.isoformat(), "FRD", "RUNR", "planned", "climax", plan)
    run_day(svc, fb)
    tr = {t["symbol"]: t for t in j.trades(day=day.isoformat())}
    assert tr["WIN"]["kind"] == "live" and tr["WIN"]["status"] == "closed" and tr["WIN"]["pnl"] > 0, tr["WIN"]
    assert tr["STOP"]["status"] == "closed" and tr["STOP"]["exit_reason"] == "stop" and tr["STOP"]["pnl"] < 0
    assert tr["NOBR"]["kind"] == "virtual" and tr["NOBR"]["status"] == "closed", tr["NOBR"]
    assert tr["RUNR"]["setup"] == "FRD" and tr["RUNR"]["kind"] == "live" and tr["RUNR"]["pnl"] > 0, tr["RUNR"]
    assert all(abs(q) < 1e-9 for q in fb.pos.values()), fb.pos          # flat after the close
    # every live trade has its research twin
    assert all(t["model_net"] is not None for t in tr.values())
    # shadow book: all variants for the three gappers and both FRD variants
    sh = j.shadow_rows(day.isoformat())
    assert {r["symbol"] for r in sh if r["setup"] == "GAP"} == {"WIN", "STOP", "NOBR"}
    assert len([r for r in sh if r["symbol"] == "WIN"]) == 13
    assert {r["variant"] for r in sh if r["setup"] == "FRD"} == {"F0_open", "F1_0931"}
    # decision trace covers every stage
    stages = {r["stage"] for r in j.traces(day.isoformat())}
    assert {"premarket", "open", "entry"} <= stages, stages
    # ledger: realized P&L of live trades only
    exp = sum((t["pnl"] or 0) - (t["commission"] or 0) for t in tr.values() if t["kind"] == "live")
    assert abs(j.realized_pnl_since("2026-01-01") - exp) < 1e-6
    st = svc.status()
    assert st["live"]["trades"] == 3 and st["stages"]["reconcile"]
    print(f"service day ok: live P&L ${exp:,.0f}, {len(sh)} shadow rows, "
          f"{len(j.traces(day.isoformat()))} trace rows")


def test_shadow_mode_and_guards(tmp: Path) -> None:
    day = date(2026, 11, 4)
    dm, mins = scenario(day)
    # shadow mode: nothing is sent, every trade is virtual with model fills
    fb = FakeBroker(day, dm, mins, borrow={"WIN": 1e6, "STOP": 1e6, "RUNR": 1e6, "NOBR": 1e6})
    j = DuxJournal(tmp / "dux-shadow.db")
    svc = make_service(dux_cfg(mode="shadow"), fb, j, Notes(), FakePeer())
    run_day(svc, fb)
    assert not fb.fills and all(t["kind"] == "virtual" for t in j.trades())
    assert all(t["status"] == "closed" for t in j.trades()), j.trades()
    # symbol held overnight by the gap-short bot is skipped; paused -> virtual
    fb = FakeBroker(day, dm, mins, borrow={"WIN": 1e6, "STOP": 1e6, "RUNR": 1e6, "NOBR": 1e6})
    j = DuxJournal(tmp / "dux-guard.db")
    peer = FakePeer(overnight=("WIN",))
    svc = make_service(dux_cfg(), fb, j, Notes(), peer)
    j.set("paused", "0")
    run_day(svc, fb)
    syms = {t["symbol"] for t in j.trades()}
    assert "WIN" not in syms and any(c["symbol"] == "WIN" and c["status"] == "skipped" for c in
                                     j.candidates(day.isoformat()))
    fb = FakeBroker(day, dm, mins, borrow={"WIN": 1e6, "STOP": 1e6, "RUNR": 1e6, "NOBR": 1e6})
    j = DuxJournal(tmp / "dux-paused.db")
    svc = make_service(dux_cfg(), fb, j, Notes(), FakePeer())
    j.set("paused", "1")
    run_day(svc, fb)
    assert not fb.fills and all(t["kind"] == "virtual" for t in j.trades())
    print("shadow mode, overnight-symbol guard and pause ok")


def _stuck_short(tmp: Path, name: str, trade_day: date, today: date):
    """A live Dux short from `trade_day` that is still open (e.g. its cover failed), seen on `today`."""
    d0 = today - timedelta(days=90)
    dm = {"OLD": daily(d0, [5.0] * 60)}
    mins = {"OLD": minute_path(5.0, [(700, 5.1), (959, 5.0)])}
    fb = FakeBroker(today, dm, mins, borrow={"OLD": 1e6})
    fb.pos["OLD"] = -100.0
    j = DuxJournal(tmp / name)
    tid = j.add_trade(trade_day.isoformat(), "GAP", "OLD", "X_T1_cap25", "live", 100, 500.0, 0.1, "none", 6.0, 5.0)
    j.update_trade(tid, status="open", filled_shares=100.0, entry_px=5.0)
    svc = make_service(dux_cfg(), fb, j, Notes(), FakePeer())
    return fb, j, svc, tid


def test_leftover_retry_flatten(tmp: Path) -> None:
    loop = lambda coro: asyncio.get_event_loop().run_until_complete(coro)  # noqa: E731
    # 1) leftover from yesterday is covered at the next open, and booked against the old trade
    fb, j, svc, tid = _stuck_short(tmp, "dux-left.db", date(2026, 11, 3), date(2026, 11, 4))
    fb.clock = fb.clock.replace(hour=9, minute=32)
    loop(svc.tick())
    loop(svc._sync_fills("2026-11-03"))
    t = next(x for x in j.trades() if x["id"] == tid)
    assert t["status"] == "closed" and abs(fb.pos["OLD"]) < 1e-9, (t, fb.pos)
    # 2) a cover that is already working (OPG after hours) is never sent twice
    fb, j, svc, tid = _stuck_short(tmp, "dux-retry.db", date(2026, 11, 4), date(2026, 11, 4))
    fb.clock = fb.clock.replace(hour=16, minute=20)
    tr = next(x for x in j.trades() if x["id"] == tid)
    assert loop(svc._close_trade("2026-11-04", tr, "OPG", "test")) == 1
    assert loop(svc._close_trade("2026-11-04", tr, "OPG", "retry")) == 0
    assert len([o for o in fb.orders if o["ref"] == "dx-exit"]) == 1
    # 3) a rejected cover is reported, not silently treated as done
    fb, j, svc, tid = _stuck_short(tmp, "dux-reject.db", date(2026, 11, 4), date(2026, 11, 4))
    fb.clock = fb.clock.replace(hour=15, minute=45)
    fb.reject_covers = True
    tr = next(x for x in j.trades() if x["id"] == tid)
    assert loop(svc._close_trade("2026-11-04", tr, "MKT", "test")) == 0
    assert any("cover failed" in n[0] for n in svc.notifier.sent), svc.notifier.sent
    # 4) app "Close all": market cover in regular hours, Dux paused
    fb, j, svc, tid = _stuck_short(tmp, "dux-flat.db", date(2026, 11, 4), date(2026, 11, 4))
    fb.clock = fb.clock.replace(hour=11, minute=0)
    assert loop(svc.flatten()) == 1
    assert abs(fb.pos["OLD"]) < 1e-9 and svc.paused
    # 5) pending (unreconciled) trade from yesterday with live broker short: recovered & covered at 09:32 open
    fb, j, svc, tid = _stuck_short(tmp, "dux-pend-open.db", date(2026, 11, 3), date(2026, 11, 4))
    j.update_trade(tid, status="pending", filled_shares=0.0, entry_px=None)
    fb.clock = fb.clock.replace(hour=9, minute=32)
    loop(svc.tick())
    loop(svc._sync_fills("2026-11-04"))
    t = next(x for x in j.trades() if x["id"] == tid)
    assert t["status"] == "closed" and t["filled_shares"] == 100.0 and abs(fb.pos["OLD"]) < 1e-9, (t, fb.pos)
    # 6) pending (unreconciled) trade from yesterday when morning open was missed: covered at 15:44 exit
    fb, j, svc, tid = _stuck_short(tmp, "dux-pend-exit.db", date(2026, 11, 3), date(2026, 11, 4))
    j.update_trade(tid, status="pending", filled_shares=0.0, entry_px=None)
    fb.clock = fb.clock.replace(hour=15, minute=44)
    loop(svc.tick())
    loop(svc._sync_fills("2026-11-04"))
    t = next(x for x in j.trades() if x["id"] == tid)
    assert t["status"] == "closed" and t["filled_shares"] == 100.0 and abs(fb.pos["OLD"]) < 1e-9, (t, fb.pos)
    # 7) pending trade from yesterday with no broker short: marked missed, not covered
    fb, j, svc, tid = _stuck_short(tmp, "dux-pend-miss.db", date(2026, 11, 3), date(2026, 11, 4))
    j.update_trade(tid, status="pending", filled_shares=0.0, entry_px=None)
    fb.pos["OLD"] = 0.0
    fb.clock = fb.clock.replace(hour=15, minute=44)
    loop(svc.tick())
    t = next(x for x in j.trades() if x["id"] == tid)
    assert t["status"] == "missed" and not fb.orders, (t, fb.orders)
    print("leftover cover, no double cover, rejected cover alert, flatten, pending recovery ok")


def test_market_cap_web_fallback() -> None:
    """IBKR refuses fundamentals on some accounts (10358): the market cap then comes from the Nasdaq quote API."""
    from trading_system.live import mcap_web
    from trading_system.live.dux_broker import DuxBroker

    # symbols: allow-list, IBKR class shares use a space
    assert mcap_web.nasdaq_symbol("jagx") == "JAGX" and mcap_web.nasdaq_symbol("BRK B") == "BRK.B"
    for bad in ("", "A/B", "../x", "JAGX?x=1", "TOOLONGSYM", "AB CD EF", None):
        assert mcap_web.nasdaq_symbol(bad) is None, bad

    # parsing: only a plain, plausible dollar number is accepted
    def answer(value):
        return {"data": {"summaryData": {"MarketCap": {"label": "Market Cap", "value": value}}}}
    assert mcap_web.parse_nasdaq_market_cap(answer("6,459,452")) == 6459452.0
    assert mcap_web.parse_nasdaq_market_cap(answer("$2,871,383,184")) == 2871383184.0
    for bad in ("N/A", "", None, "-5", "1e30", "12abc", "999", "99999999999999999", True, [1], {"x": 1}):
        assert mcap_web.parse_nasdaq_market_cap(answer(bad)) is None, bad
    for broken in ({}, {"data": None}, {"data": {"summaryData": None}}, None, "text", []):
        assert mcap_web.parse_nasdaq_market_cap(broken) is None, broken

    # lookup: cached per symbol, failures give None and are retried only after a while
    mcap_web._cache.clear()
    calls, clock = [], [1000.0]

    def fetch(sym):
        calls.append(sym)
        if sym == "DOWN":
            raise OSError("blocked")
        return {"JAGX": 6.4e6}.get(sym)
    lookup = lambda s: mcap_web.market_cap(s, fetch=fetch, now=lambda: clock[0])  # noqa: E731
    assert lookup("JAGX") == 6.4e6 and lookup("jagx") == 6.4e6 and calls == ["JAGX"]
    assert lookup("DOWN") is None and lookup("DOWN") is None and calls == ["JAGX", "DOWN"]
    assert lookup("SOXS") is None                     # ETF: no market cap
    assert lookup("A/B") is None and "A/B" not in calls   # never sent
    clock[0] += mcap_web.MISS_TTL_S + 1
    assert lookup("DOWN") is None and calls.count("DOWN") == 2 and calls.count("JAGX") == 1
    clock[0] += mcap_web.CACHE_TTL_S
    assert lookup("JAGX") == 6.4e6 and calls.count("JAGX") == 2
    mcap_web._cache.clear()

    # broker: Nasdaq quote API first (avoids IBKR 10358); IBKR tick 258 fallback only when web returns None
    class FakeIB:
        def __init__(self, ratios, on_request=None):
            self.ratios, self.on_request, self.requests, self.cancels = ratios, on_request, 0, 0

        def reqMktData(self, contract, ticks, *a):
            assert ticks == "258"
            self.requests += 1
            if self.on_request:
                self.on_request()
            return SimpleNamespace(fundamentalRatios=self.ratios)

        def cancelMktData(self, contract):
            self.cancels += 1

    def broker(ib):
        b = DuxBroker.__new__(DuxBroker)
        b.ib, b._recent_errors, b._ib_fundamentals_denied_day, b._ib_fundamentals_denied = ib, [], None, False

        async def contract(symbol):
            return symbol
        b._contract = contract
        return b

    run = lambda coro: asyncio.get_event_loop().run_until_complete(coro)  # noqa: E731
    web_calls = []
    real = mcap_web.market_cap
    mcap_web.market_cap = lambda s: web_calls.append(s) or {"JAGX": 6.4e6, "KSS": 2.9e9}.get(s)
    try:
        # Web hit: IBKR is never called
        ok = broker(FakeIB(SimpleNamespace(MKTCAP=40.0)))
        assert run(ok.market_cap("JAGX")) == 6.4e6 and ok.ib.requests == 0 and web_calls == ["JAGX"]
        # Web miss (e.g. non-Nasdaq symbol): falls back to IBKR when permitted
        assert run(ok.market_cap("OTCM")) == 40e6 and ok.ib.requests == 1 and ok.ib.cancels == 1

        # Web miss + IBKR 10358: caches denial permanently and skips IBKR on later misses
        denied = broker(None)
        denied.ib = FakeIB(None, on_request=lambda: denied._recent_errors.append((7, 10358, "not allowed")))
        assert run(denied.market_cap("SOXS")) is None and denied.ib.requests == 1 and denied.ib.cancels == 1
        assert denied._ib_fundamentals_denied is True and denied._ib_fundamentals_denied_day == mc.now_ny().date()
        assert run(denied.market_cap("UVIX")) is None and denied.ib.requests == 1   # IBKR skipped
        assert run(denied.market_cap("KSS")) == 2.9e9 and denied.ib.requests == 1   # web works directly
    finally:
        mcap_web.market_cap = real
    print("market cap: IBKR first, Nasdaq fallback after 10358, bad symbols and bad answers rejected ok")


def test_config_validation() -> None:
    from trading_system.live.config import LiveConfig

    cfg = LiveConfig()
    assert cfg.dux.trade is False          # code default: virtual only unless the config says trade = true
    cfg.validate()
    for name, bad in (("entry_time", "09:31"), ("entry_time", "14:00"), ("premarket_time", "09:45")):
        cfg = LiveConfig()
        setattr(cfg.dux, name, bad)
        try:
            cfg.validate()
        except ValueError:
            continue
        raise AssertionError(f"{name}={bad} accepted")
    print("config validation ok")


def test_gapshort_ignores_dux_fills(tmp: Path) -> None:
    """The gap-short service must never book a Dux (dx-*) fill against its own trades."""
    from trading_system.live.config import LiveConfig
    from trading_system.live.journal import Journal
    from trading_system.live.service import BotService

    class B:
        async def fills_today(self):
            return [FillInfo("X1", "ABC", "BOT", 100, 5.0, "2026-11-04", "dux-exit", 1.0),
                    FillInfo("X2", "ABC", "SLD", 100, 6.0, "2026-11-04", "dux-entry", 1.0)]

    j = Journal(tmp / "gs.db")
    j.record_entry_fill("ABC", "2026-11-03", 6.0, 50, {"notional": 300})
    svc = BotService(LiveConfig(mode="paper"), B(), j, Notes(), None)
    asyncio.run(svc._sync_fills())
    t = j.open_trades()
    assert len(t) == 1 and t[0]["shares"] == 50 and not j.fill_seen("X1") and not j.fill_seen("X2")
    svc.peer_realized = lambda since: 1234.0
    assert svc._peak_and_ytd("2026-11-04")[1] == 1234.0
    # offline alert: trading day from 08:30 ET to the close, at most hourly; never on weekends / at night
    clock = {"t": datetime(2026, 11, 6, 7, 0, tzinfo=mc.NY)}
    svc.broker = SimpleNamespace(now=lambda: clock["t"])
    notes = Notes()
    svc.notifier = notes
    since = datetime(2026, 11, 5, 16, 45, tzinfo=mc.NY)
    loop = asyncio.new_event_loop()
    assert loop.run_until_complete(svc._offline_alert(since, None)) is None and not notes.sent    # 07:00: too early
    clock["t"] = clock["t"].replace(hour=8, minute=31)
    sent = loop.run_until_complete(svc._offline_alert(since, None))
    assert sent is not None and len(notes.sent) == 1 and notes.sent[0][2] == "high", notes.sent
    assert "since Thu 16:45 ET" in notes.sent[0][1], notes.sent
    assert loop.run_until_complete(svc._offline_alert(since, sent)) == sent and len(notes.sent) == 1   # hourly
    clock["t"] = datetime(2026, 11, 7, 10, 0, tzinfo=mc.NY)                                           # Saturday
    assert loop.run_until_complete(svc._offline_alert(since, None)) is None and len(notes.sent) == 1
    print("gap-short ignores Dux fills; shared ledger hook ok; offline alert ok")


def test_dux_api(tmp: Path) -> None:
    """Dux endpoints sit behind the same session + CSRF checks as the rest of the app."""
    from fastapi.testclient import TestClient

    from trading_system.live.auth import CSRF_COOKIE, AuthStore, hash_password
    from trading_system.live.config import LiveConfig
    from trading_system.live.journal import Journal
    from trading_system.live.service import BotService
    from trading_system.live.web_server import create_app

    day = date(2026, 11, 4)
    dm, mins = scenario(day)
    fb = FakeBroker(day, dm, mins, borrow={"WIN": 1e6, "STOP": 1e6, "RUNR": 1e6, "NOBR": 0})
    dj = DuxJournal(tmp / "dux-api.db")
    dux = make_service(dux_cfg(), fb, dj, Notes(), FakePeer())
    run_day(dux, fb)
    j = Journal(tmp / "gs-api.db")
    gs = BotService(LiveConfig(mode="paper"), fb, j, Notes(), None)
    pw = "correct horse battery staple"
    app = create_app(gs, LiveConfig(mode="paper"), AuthStore(j, hash_password(pw)), dux_service=dux)
    c = TestClient(app, base_url="https://testserver")
    c.get("/")
    csrf = c.cookies.get(CSRF_COOKIE)
    assert c.get("/api/dux/status").status_code == 401
    assert c.post("/api/login", json={"password": pw}, headers={"X-CSRF-Token": csrf}).status_code == 200
    csrf = c.cookies.get(CSRF_COOKIE)
    s = c.get("/api/dux/status").json()
    assert s["enabled"] and s["live"]["trades"] == 3, s
    assert c.get("/api/dux/day?day=2026-1104").status_code == 422
    d = c.get("/api/dux/day?day=2026-11-04").json()
    assert {x["symbol"] for x in d["candidates"]} >= {"WIN", "STOP", "NOBR", "RUNR"} and d["trace"] and d["shadow"]
    assert c.post("/api/dux/pause").status_code == 403
    assert c.post("/api/dux/pause", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert c.get("/api/dux/status").json()["paused"] is True
    print("dux API ok")


def test_dux_preborrow_lock_and_release(tmp: Path) -> None:
    """When shares are available at 09:20/09:31 ET and locked via dx-preborrow, a pool that drains to 0 by 10:00 ET
    still executes the live 10:00 ET GAP short using the released pre-locked shares."""
    day = date(2026, 11, 4)
    d0 = day - timedelta(days=90)
    dm = {"THIN": daily(d0, [4.0] * 60)}
    mins = {"THIN": minute_path(10.0, [(590, 12.0), (620, 10.5), (900, 6.0)])}
    fb = FakeBroker(day, dm, mins, borrow={"THIN": 15_000},
                    pm={"THIN": {"pm_bars": 80, "pm_last": 9.8, "pm_high": 10.5, "pm_gap": 1.45,
                                 "pm_volume": 2e6, "pm_dollar_vol": 19e6}})
    j = DuxJournal(tmp / "dux-preborrow.db")
    svc = make_service(dux_cfg(), fb, j, Notes(), FakePeer())
    loop = lambda coro: asyncio.get_event_loop().run_until_complete(coro)  # noqa: E731

    # 1) 09:21 premarket locks THIN via dx-preborrow ($10k / $9.80 = 1,020 shares)
    fb.clock = fb.clock.replace(hour=9, minute=21)
    loop(svc.tick())
    assert "THIN" in fb.prelocks and fb.prelocks["THIN"].quantity == 1020.0, fb.prelocks
    assert fb.prelocks["THIN"].limit_price >= 10.5 * 3.0 - 0.01

    # 2) 09:32 open keeps the lock on THIN (passes eval_gap_open)
    fb.clock = fb.clock.replace(hour=9, minute=32)
    loop(svc.tick())
    assert "THIN" in fb.prelocks, fb.prelocks

    # 3) By 10:01 entry, public SLB pool on THIN has drained to 0 shares!
    #    stage_entry releases the 1,020 pre-locked shares and executes the live 10:00 short.
    fb.borrow["THIN"] = 0
    fb.clock = fb.clock.replace(hour=10, minute=1)
    loop(svc.tick())
    assert fb.prelocks == {}, f"dx-preborrow should be released at 10:00: {fb.prelocks}"
    tr = j.trades(day=day.isoformat())
    assert len(tr) == 1 and tr[0]["symbol"] == "THIN" and tr[0]["kind"] == "live", tr
    assert fb.pos.get("THIN", 0.0) < -800.0, fb.pos
    # 4) shared 35% short cap across overnight Gap+D2 shorts and intraday Dux shorts
    cfg = dux_cfg()
    cfg.sizing = SimpleNamespace(max_gross_pct=0.35)
    peer = FakePeer(overnight=("OVN",))
    peer.journal = SimpleNamespace(open_trades=lambda: [{"symbol": "OVN", "notional": 28_000.0}])
    svc_cap = make_service(cfg, fb, DuxJournal(tmp / "dux-cap.db"), Notes(), peer)
    sh, notl, capped, _ = loop(svc_cap._size(day.isoformat(), "GAP", "THIN", 0.10, 10.0, 50_000_000.0,
                                             {"available": 100_000}, "entry"))
    assert capped == "Dux total exposure" and abs(notl - 7_000.0) < 1e-6 and sh == 700.0, (sh, notl, capped)
    print("dux preborrow lock at 09:20/09:31 + release into 10:00 entry + shared 35% short cap ok")


def main() -> None:
    test_gap_rules()
    test_frd_rules()
    test_variant_parity_with_research()
    with tempfile.TemporaryDirectory() as d:
        test_service_day(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_shadow_mode_and_guards(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_leftover_retry_flatten(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_dux_preborrow_lock_and_release(Path(d))
    test_config_validation()
    test_market_cap_web_fallback()
    with tempfile.TemporaryDirectory() as d:
        try:
            test_gapshort_ignores_dux_fills(Path(d))
        except ModuleNotFoundError as exc:      # e.g. no ib_async/fastapi on a research Mac
            print(f"gap-short fill test skipped: {exc}")
    with tempfile.TemporaryDirectory() as d:
        try:
            test_dux_api(Path(d))
        except (ModuleNotFoundError, AttributeError) as exc:   # no fastapi / no hashlib.scrypt (LibreSSL)
            print(f"dux API test skipped: {exc}")
        except RuntimeError as exc:                             # starlette TestClient without httpx
            if "httpx" not in str(exc):
                raise
            print("dux API test skipped: pip install httpx to run it")
    print("all dux tests passed")


if __name__ == "__main__":
    main()
