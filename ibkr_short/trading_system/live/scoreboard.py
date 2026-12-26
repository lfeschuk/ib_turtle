"""Scoreboard: one row of plain P&L statistics per strategy, built from the journals only (read only).

Rows
  gap           Small-Cap Gap + D2 (gapshort journal, both tiers; per-tier split nested under "tiers")
  dux           Dux intraday setups (dux journal)
  combo         Golden+3P (combo journal), only when combo is enabled
  shorts_total  the shared $100k shorts ledger (gap + dux)
  all           shorts ledger + combo

W/L basis
  gap / dux     closed trades (trade P&L net of commissions)
  combo         closed round-trips per symbol lot: a position opened from 0 and closed back to 0 is one trade,
                P&L from the fills (virtual fills included)
Every row also has up_days / down_days so all strategies can be compared on days.

Daily P&L
  gap           mark-to-market from the end-of-day report table (edge_daily: realized + open marks, net of
                commissions and borrow) when it exists, else realized by exit day
  dux           realized by exit day (intraday: flat by the close)
  combo         daily change of the combo ledger NAV (marked to the close)
  shorts_total  daily change of the shorts ledger equity (paper/live/demo); in shadow the sum of gap + dux
  all           shorts_total + combo
Nothing here talks to IBKR or places orders.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta

from . import market_calendar as mc

PERIODS = ("all", "ytd", "mtd", "30d")
MIN_SHARPE_DAYS = 20
STRATEGY_KEYS = ("gap", "dux", "zab", "combo")
LABELS = {"gap": "Gap+D2", "dux": "Dux", "zab": "ZAB", "combo": "Golden+3P", "shorts_total": "Shorts ledger", "all": "Total"}
_RANK = {"ok": 0, "warn": 1, "bad": 2}


def _f(x) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def _num(x, default: float = 0.0) -> float:
    return float(x) if _f(x) else default


def _iso(d) -> str:
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def worst(*statuses: str) -> str:
    return max((s for s in statuses if s in _RANK), key=lambda s: _RANK[s], default="ok")


# ------------------------------------------------------------------------------------------------ periods / days
def period_start(period: str, today: date) -> str | None:
    """First day included by a period (None = everything)."""
    if period == "ytd":
        return date(today.year, 1, 1).isoformat()
    if period == "mtd":
        return date(today.year, today.month, 1).isoformat()
    if period == "30d":
        return (today - timedelta(days=30)).isoformat()
    return None


def trading_days(start: str, end: str) -> list:
    """NYSE trading days from start to end (inclusive), ISO strings."""
    out = []
    try:
        d, last = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    except ValueError:
        return out
    while d <= last and len(out) < 20000:
        if mc.is_trading_day(d):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


# ------------------------------------------------------------------------------------------------ metrics
def trade_stats(pnls: list, capital: float) -> dict:
    """W/L, win rate, average win / loss, payoff ratio, profit factor and expectancy of closed trades ($)."""
    p = [float(x) for x in pnls if _f(x)]
    wins = [x for x in p if x > 0]
    losses = [x for x in p if x < 0]
    n = len(p)
    gw, gl = sum(wins), sum(losses)
    avg_win = gw / len(wins) if wins else None
    avg_loss = gl / len(losses) if losses else None
    exp = sum(p) / n if n else None
    return {
        "trades": n, "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins) / n if n else None,
        "avg_win": avg_win, "avg_loss": avg_loss,
        "payoff_ratio": avg_win / abs(avg_loss) if avg_win is not None and avg_loss else None,
        "profit_factor": gw / abs(gl) if gl < 0 else None,
        "expectancy_per_trade": exp,
        "expectancy_per_trade_pct": exp / capital if exp is not None and capital > 0 else None,
    }


def curve_stats(daily: list, capital: float) -> dict:
    """daily = [(day, pnl $)] in order. Max drawdown (% of the running equity peak), annualized Sharpe of daily
    returns (rf 0, None below MIN_SHARPE_DAYS days), up / down days."""
    eq = capital
    peak = capital
    mdd = 0.0
    rets = []
    up = down = 0
    for _, pnl in daily:
        pnl = _num(pnl)
        if eq > 0:
            rets.append(pnl / eq)
        eq += pnl
        peak = max(peak, eq)
        if peak > 0:
            mdd = max(mdd, (peak - eq) / peak)
        up += pnl > 1e-9
        down += pnl < -1e-9
    sharpe = None
    if len(rets) >= MIN_SHARPE_DAYS:
        mu = sum(rets) / len(rets)
        var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
        sd = math.sqrt(var)
        sharpe = mu / sd * math.sqrt(252) if sd > 1e-12 else None
    return {"max_drawdown_pct": mdd, "sharpe": sharpe, "up_days": up, "down_days": down}


def round_trips(fills: list) -> list:
    """Closed round-trips per symbol from fills (oldest first): a long lot opened from 0 shares and closed back to 0
    is one trade. P&L = sells - buys - commissions of that lot. Returns [{symbol, open_day, close_day, pnl}]."""
    state: dict = {}
    out = []
    for f in fills:
        sym = f.get("symbol")
        qty = abs(_num(f.get("shares")))
        px = _num(f.get("price"))
        comm = _num(f.get("commission"))
        if not sym or qty <= 0:
            continue
        buy = str(f.get("side", "")).upper() in ("BUY", "BOT")
        st = state.get(sym)
        if st is None:
            if not buy:
                continue                        # selling a lot opened before the data starts: not a full trip
            st = state[sym] = {"qty": 0.0, "cash": 0.0, "open_day": f.get("day")}
        st["cash"] += (-qty * px if buy else qty * px) - comm
        st["qty"] += qty if buy else -qty
        if st["qty"] <= 1e-6:
            out.append({"symbol": sym, "open_day": st["open_day"], "close_day": f.get("day"), "pnl": st["cash"]})
            del state[sym]
    return out


def _cum_curve(daily: list) -> list:
    tot, out = 0.0, []
    for d, p in daily:
        tot += _num(p)
        out.append([d, round(tot, 2)])
    return out


# ------------------------------------------------------------------------------------------------ raw sources
def _diffs(rows: list, key: str, base: float) -> dict:
    """{day: value - previous value} from equity-like rows; the first day is measured against `base`."""
    out, prev = {}, base
    for r in rows:
        v = r.get(key)
        if not _f(v):
            continue
        out[str(r["day"])[:10]] = float(v) - prev
        prev = float(v)
    return out


def gap_source(journal, mode: str) -> dict:
    """Closed trades, daily P&L and open positions of the gap short (both tiers)."""
    from .journal import tier_of

    virtual = mode == "shadow"
    trades, per_day, basis, open_n, first = [], {}, "", 0, None
    if virtual:
        for r in journal.twin_rows(kinds=("shadow",)):
            first = min(first or r["day"], r["day"])
            if r["status"] in ("waiting", "open"):
                open_n += 1
            if r["status"] == "closed" and _f(r.get("m_entry")) and r.get("m_exit_day"):
                shares, entry = _num(r.get("shares")), float(r["m_entry"])
                ex = r["m_exit"] if _f(r.get("m_exit")) else entry
                pnl = shares * (entry - float(ex)) - _num(r.get("m_borrow"))
                trades.append({"day": r["m_exit_day"], "pnl": pnl, "tier": tier_of(r.get("setups"))})
    else:
        comm = journal.commissions_by_trade()
        for t in journal.trades_by_id().values():
            first = min(first or t["entry_date"], t["entry_date"])
            if t["status"] == "open":
                open_n += 1
            if t["status"] == "closed" and t.get("exit_date") and _f(t.get("pnl")):
                trades.append({"day": t["exit_date"], "pnl": float(t["pnl"]) - comm.get(int(t["id"]), 0.0),
                               "tier": t.get("tier") or tier_of(t.get("setups"))})
    series = journal.edge_series(100000) if hasattr(journal, "edge_series") else []
    key = "theory" if virtual else "actual"
    if series:
        prev = 0.0
        for s in series:
            v = s.get(key)
            v = float(v) if _f(v) else prev            # "actual" stays None until the first real short
            per_day[s["day"]] = v - prev
            prev = v
            first = min(first or s["day"], s["day"])
        basis = "mark-to-market (end-of-day report: realized + open marks, net of fees and borrow)"
    else:
        for t in trades:
            per_day[t["day"]] = per_day.get(t["day"], 0.0) + t["pnl"]
        basis = "realized only (by exit day)"
    return {"trades": trades, "per_day": per_day, "pnl_basis": basis, "open_positions": open_n,
            "first_day": first, "virtual": virtual, "wl_basis": "trades"}


def dux_source(dux_journal, virtual: bool) -> dict:
    kind = "virtual" if virtual else "live"
    trades, per_day, open_n, first = [], {}, 0, None
    for t in dux_journal.trades(kind=kind, limit=1_000_000):
        first = min(first or t["day"], t["day"])
        if t["status"] == "open" or (virtual and t["status"] == "pending"):
            open_n += 1
        if t["status"] == "closed" and _f(t.get("pnl")):
            pnl = float(t["pnl"]) - _num(t.get("commission"))
            trades.append({"day": t["day"], "pnl": pnl, "setup": t.get("setup")})
            per_day[t["day"]] = per_day.get(t["day"], 0.0) + pnl
    return {"trades": trades, "per_day": per_day, "open_positions": open_n, "first_day": first, "virtual": virtual,
            "pnl_basis": "realized only (intraday: flat by the close)", "wl_basis": "trades"}


def zab_source(zab_journal, virtual: bool) -> dict:
    kind = "virtual" if virtual else "live"
    trades, per_day, open_n, first = [], {}, 0, None
    for t in zab_journal.trades(limit=1_000_000):
        if t.get("kind") != kind and not virtual:
            continue
        first = min(first or t["day"], t["day"])
        if t.get("status") == "open" and int(t.get("remaining_shares") or 0) > 0:
            open_n += 1
        if _f(t.get("realized_pnl")) and (t.get("status") == "closed" or float(t.get("realized_pnl") or 0.0) != 0.0):
            pnl = float(t["realized_pnl"]) - _num(t.get("commission"))
            trades.append({"day": t["day"], "pnl": pnl, "symbol": t.get("symbol"), "direction": t.get("direction")})
            per_day[t["day"]] = per_day.get(t["day"], 0.0) + pnl
    return {"trades": trades, "per_day": per_day, "open_positions": open_n, "first_day": first, "virtual": virtual,
            "pnl_basis": "realized only (intraday: flat at the close via 15:49 MOC)", "wl_basis": "trades"}


def _combo_own_nav(row: dict, pcs_trade: bool = False) -> float:
    """Combo's standalone NAV from an equity row (`cash + gross + virtual PCS`), excluding peer_pnl from ZAB/shorts.
    Falls back to `row['nav']` when `cash` and `gross` are both 0 (synthetic unit tests)."""
    cash = _num(row.get("cash"))
    gross = _num(row.get("gross"))
    if abs(cash) > 1e-9 or abs(gross) > 1e-9:
        pcs_v = 0.0 if pcs_trade else _num(row.get("pcs_virtual_pnl"))
        return cash + gross + pcs_v
    return _num(row.get("nav"))


def combo_source(combo_journal, capital: float, virtual: bool, pcs_trade: bool = False) -> dict:
    eq = [dict(r, own_nav=_combo_own_nav(r, pcs_trade)) for r in combo_journal.equity()]
    per_day = _diffs(eq, "own_nav", capital)
    fills = list(reversed(combo_journal.fills(limit=1_000_000)))
    trips = round_trips(fills)
    firsts = ([eq[0]["day"]] if eq else []) + ([fills[0]["day"]] if fills else [])
    first = min(firsts) if firsts else None
    return {"trades": [{"day": t["close_day"], "pnl": t["pnl"], "symbol": t["symbol"]} for t in trips],
            "per_day": per_day, "open_positions": len(combo_journal.shares()), "first_day": first,
            "virtual": virtual, "pnl_basis": "mark-to-market (combo ledger NAV at the close)",
            "wl_basis": "round-trips"}


# ------------------------------------------------------------------------------------------------ rows
def build_row(key: str, src: dict, capital: float, today: date, period: str, status: dict | None = None) -> dict:
    t_iso = today.isoformat()
    start_day = src.get("first_day") or t_iso
    if start_day > t_iso:
        start_day = t_iso
    p0 = period_start(period, today)
    lo = max(start_day, p0) if p0 else start_day
    per_day = src.get("per_day") or {}
    # P&L before the period start moves the capital the period's returns are measured on
    before = sum(v for d, v in per_day.items() if d < lo)
    cap_p = capital + before
    axis = trading_days(lo, t_iso)
    extra = sorted(d for d in per_day if d >= lo and d not in set(axis) and d <= t_iso)
    axis = sorted(set(axis) | set(extra))
    daily = [(d, per_day.get(d, 0.0)) for d in axis]
    closed = [t for t in src.get("trades") or [] if lo <= (t.get("day") or "") <= t_iso]
    total_all = sum(v for d, v in per_day.items() if d <= t_iso)
    pnl_period = sum(p for _, p in daily)

    def since(d0: str) -> float:
        return sum(v for d, v in per_day.items() if d0 <= d <= t_iso)

    row = {"key": key, "label": LABELS.get(key, key), "start_capital": capital, "start_day": start_day,
           "period": period, "period_start": lo,
           "pnl_today": per_day.get(t_iso, 0.0), "pnl_mtd": since(t_iso[:8] + "01"),
           "pnl_ytd": since(t_iso[:5] + "01-01"), "pnl_total": total_all, "pnl_period": pnl_period,
           "return_total_pct": total_all / capital if capital > 0 else None,
           "return_period_pct": pnl_period / cap_p if cap_p > 0 else None,
           "open_positions": src.get("open_positions", 0),
           "days_live": len(trading_days(start_day, t_iso)) if src.get("first_day") else 0,
           "wl_basis": src.get("wl_basis", "trades"), "pnl_basis": src.get("pnl_basis", ""),
           "realized_only": "realized only" in (src.get("pnl_basis") or ""),
           "virtual": bool(src.get("virtual"))}
    row.update(trade_stats([t["pnl"] for t in closed], cap_p))
    row.update(curve_stats(daily, cap_p))
    row["status"] = status or {"status": "ok", "reason": ""}
    row["_curve"] = _cum_curve(daily)
    return row


def sum_sources(srcs: list, pnl_basis: str, per_day: dict | None = None) -> dict:
    """Combine sources: trades are pooled; per-day P&L is summed unless given."""
    if per_day is None:
        per_day = {}
        for s in srcs:
            for d, v in (s.get("per_day") or {}).items():
                per_day[d] = per_day.get(d, 0.0) + v
    firsts = [s["first_day"] for s in srcs if s.get("first_day")]
    bases = {s.get("wl_basis") for s in srcs}
    return {"trades": [t for s in srcs for t in s.get("trades") or []], "per_day": per_day,
            "open_positions": sum(s.get("open_positions", 0) for s in srcs), "first_day": min(firsts) if firsts else None,
            "virtual": any(s.get("virtual") for s in srcs), "pnl_basis": pnl_basis,
            "wl_basis": "trades" if bases == {"trades"} else "trades + round-trips"}


# ------------------------------------------------------------------------------------------------ status
def freshness(journal_get, stages: list, today: date, now: datetime | None, ready_after: dict) -> tuple:
    """(status, reason) of the stages expected to have run by `now` on a trading day.
    journal_get(stage) -> the last day the stage ran; ready_after = {stage: minutes after the close (negative =
    before) by which it must have run}."""
    if now is None or not mc.is_trading_day(today):
        return "ok", ""
    close = mc.close_time(today)
    late = []
    for st in stages:
        due = close + timedelta(minutes=ready_after.get(st, 0) + 15)    # 15 min of grace
        if now >= due and journal_get(st) != today.isoformat():
            late.append(st)
    if late:
        return "warn", "not run yet today: " + ", ".join(late)
    return "ok", ""


def service_health(svc) -> tuple:
    """(status, reason) from a running service object (duck-typed: state, problem)."""
    if svc is None:
        return "ok", ""
    state = getattr(svc, "state", "") or ""
    problem = getattr(svc, "problem", "") or ""
    if state == "error":
        return "bad", problem or "service error"
    if state in ("disconnected", "connecting"):
        return "warn", problem or "not connected to IBKR"
    if problem:
        return "warn", problem
    return "ok", ""


def _gap_status(journal, mode: str, model, svc, today: date, now, cfg) -> dict:
    st, reasons = "ok", []
    s, r = service_health(svc)
    st = worst(st, s)
    reasons += [r] if r else []
    if mode != "demo":
        s, r = freshness(lambda k: journal.get(f"last_{k}_day"), ["decision", "reconcile"], today, now,
                         {"decision": -int(getattr(cfg, "decision_minutes_before_close", 15)) + 10,
                          "reconcile": int(getattr(cfg, "reconcile_minutes_after_close", 15))})
        st = worst(st, s)
        reasons += [r] if r else []
    try:
        from . import edge_report

        rep = edge_report.build_report(journal, model, mode)
        for part in ("edge", "execution"):
            v = (rep.get(part) or {}).get("verdict")
            if v in ("bad", "watch"):
                st = worst(st, "bad" if v == "bad" else "warn")
                reasons.append(f"{part}: {(rep.get(part) or {}).get('text', v)}")
    except Exception as exc:          # numpy / research code missing: the status just skips the edge verdict
        reasons.append(f"edge report unavailable ({type(exc).__name__})")
    if journal.get("paused", "0") == "1":
        reasons.append("paused")
    return {"status": st, "reason": "; ".join(reasons)[:240]}


def _simple_status(svc, stage_get, stages, ready, today, now, paused: bool, mode: str) -> dict:
    st, reasons = "ok", []
    s, r = service_health(svc)
    st = worst(st, s)
    reasons += [r] if r else []
    if mode != "demo":
        s, r = freshness(stage_get, stages, today, now, ready)
        st = worst(st, s)
        reasons += [r] if r else []
    if paused:
        reasons.append("paused")
    return {"status": st, "reason": "; ".join(reasons)[:240]}


def _portfolio_marks(services: dict) -> tuple[dict[str, dict], dict[tuple, dict]]:
    """Read in-memory IBKR `ib.portfolio()` items across connected sleeve brokers (0 network I/O).
    Returns (stk_by_sym, opt_by_key) where opt_key = (symbol, expiry_iso, round(strike, 4), right)."""
    from datetime import datetime as _dt

    stk: dict[str, dict] = {}
    opt: dict[tuple, dict] = {}
    for svc in (services or {}).values():
        br = getattr(svc, "broker", None)
        ib = getattr(br, "ib", None)
        if ib is None:
            continue
        try:
            if not ib.isConnected():
                continue
            acct = getattr(br, "account_id", "") or ""
            items = ib.portfolio(acct) if acct else ib.portfolio()
        except Exception:
            continue
        for it in items or ():
            c = getattr(it, "contract", None)
            if c is None:
                continue
            sh = _num(getattr(it, "position", 0.0))
            mk = _num(getattr(it, "marketPrice", None), float("nan"))
            av = _num(getattr(it, "averageCost", None), float("nan"))
            mv = _num(getattr(it, "marketValue", None), float("nan"))
            upnl = _num(getattr(it, "unrealizedPNL", None), float("nan"))
            rec = {
                "shares": sh,
                "mark": mk if _f(mk) and mk > 0 else None,
                "avg_cost": av if _f(av) and av > 0 else None,
                "market_value": mv if _f(mv) else None,
                "unrealized_pnl": upnl if _f(upnl) else None,
            }
            if c.secType == "STK" and c.symbol:
                prev = stk.get(c.symbol)
                if prev is None or (rec["mark"] is not None and prev.get("mark") is None):
                    stk[c.symbol] = rec
            elif c.secType == "OPT" and c.symbol:
                raw_exp = str(getattr(c, "lastTradeDateOrContractMonth", "") or "")[:8]
                try:
                    exp_iso = _dt.strptime(raw_exp, "%Y%m%d").date().isoformat()
                except ValueError:
                    exp_iso = raw_exp
                strike = round(_num(getattr(c, "strike", 0.0)), 4)
                right = str(getattr(c, "right", "P") or "P")[:1].upper()
                key = (c.symbol, exp_iso, strike, right)
                prev = opt.get(key)
                if prev is None or (rec["mark"] is not None and prev.get("mark") is None):
                    opt[key] = rec
    return stk, opt


def build_live_snapshot(cfg, journal, dux_journal, combo_journal, zab_journal, put_journal,
                        rows: list[dict], today: date, services: dict) -> dict:
    """Real-time open positions + normal P&L (realized + open unrealized) across all active sleeves."""
    t_iso = today.isoformat()
    w0 = float(cfg.initial_capital)
    shadow = cfg.mode == "shadow"
    stk_marks, opt_marks = _portfolio_marks(services)
    row_map = {r["key"]: r for r in rows}
    positions: list[dict] = []
    by_key: dict[str, dict] = {}

    # 1. Gap+D2 overnight shorts
    gap_open_pnl = 0.0
    gap_today_open_delta = 0.0
    gap_open_n = 0
    if journal is not None and not shadow:
        comm_by_tid = journal.commissions_by_trade()
        for tr in journal.open_trades():
            rem = max(0.0, _num(tr.get("shares")) - _num(tr.get("exit_shares")))
            if rem <= 1e-6:
                continue
            gap_open_n += 1
            sym = tr["symbol"]
            epx = _num(tr.get("entry_price"))
            mk = (stk_marks.get(sym) or {}).get("mark") or epx
            bfee = _num(tr.get("borrow_fee"))
            comm = _num(comm_by_tid.get(int(tr["id"]), 0.0))
            upnl = rem * (epx - mk) - bfee - comm if (epx > 0 and mk > 0) else 0.0
            pct_v = ((epx - mk) / epx * 100.0) if epx > 0 and mk > 0 else 0.0
            gap_open_pnl += upnl
            if tr.get("entry_date") == t_iso:
                gap_today_open_delta += upnl
            elif _f(tr.get("borrow_base")) and mk > 0:
                gap_today_open_delta += float(tr["borrow_base"]) - rem * mk
            stop_s = f"stop ${tr['stop']:.2f}" if _f(tr.get("stop")) else "3d MOC"
            positions.append({
                "sleeve": "Gap+D2", "key": "gap", "symbol": sym, "side": "SHORT", "unit": "sh",
                "shares": rem, "entry": epx, "mark": mk, "value": rem * mk,
                "pnl": upnl, "pnl_pct": pct_v,
                "detail": f"{tr.get('setups') or 'GAP'} · {stop_s}",
            })
        gap_closed_total = sum(
            _num(t.get("pnl")) - _num(t.get("borrow_fee")) - _num(comm_by_tid.get(int(t["id"]), 0.0))
            for t in journal.trades_by_id().values() if t.get("status") == "closed"
        )
        gap_closed_today = sum(
            _num(t.get("pnl")) - _num(t.get("borrow_fee")) - _num(comm_by_tid.get(int(t["id"]), 0.0))
            for t in journal.trades_by_id().values() if t.get("status") == "closed" and t.get("exit_date") == t_iso
        )
        by_key["gap"] = {
            "open_pnl": gap_open_pnl,
            "pnl_today": gap_closed_today + gap_today_open_delta,
            "pnl_total": gap_closed_total + gap_open_pnl,
            "open_positions": gap_open_n,
        }
    elif "gap" in row_map:
        gr = row_map["gap"]
        by_key["gap"] = {"open_pnl": 0.0, "pnl_today": _num(gr["pnl_today"]), "pnl_total": _num(gr["pnl_total"]),
                         "open_positions": int(gr.get("open_positions") or 0)}

    # 2. Dux intraday shorts
    if "dux" in row_map and dux_journal is not None:
        dr = row_map["dux"]
        dux_open_pnl = 0.0
        dux_open_n = 0
        if not dr.get("virtual"):
            for tr in dux_journal.trades(statuses=("open",), kind="live", limit=100):
                sh = abs(_num(tr.get("filled_shares")) or _num(tr.get("shares")))
                if sh <= 1e-6:
                    continue
                dux_open_n += 1
                sym = tr["symbol"]
                epx = _num(tr.get("entry_px")) or _num(tr.get("ref_px"))
                mk = (stk_marks.get(sym) or {}).get("mark") or epx
                upnl = sh * (epx - mk) - _num(tr.get("commission")) if (epx > 0 and mk > 0) else 0.0
                pct_v = ((epx - mk) / epx * 100.0) if epx > 0 and mk > 0 else 0.0
                dux_open_pnl += upnl
                stop_s = f"stop ${tr['stop']:.2f}" if _f(tr.get("stop")) else "15:44 exit"
                positions.append({
                    "sleeve": "Dux", "key": "dux", "symbol": sym, "side": "SHORT", "unit": "sh",
                    "shares": sh, "entry": epx, "mark": mk, "value": sh * mk,
                    "pnl": upnl, "pnl_pct": pct_v,
                    "detail": f"{tr.get('setup') or 'DUX'} · {stop_s}",
                })
        by_key["dux"] = {
            "open_pnl": dux_open_pnl,
            "pnl_today": _num(dr["pnl_today"]) + dux_open_pnl,
            "pnl_total": _num(dr["pnl_total"]) + dux_open_pnl,
            "open_positions": dux_open_n or int(dr.get("open_positions") or 0),
        }

    # 3. ZAB intraday 3x QQQ
    if "zab" in row_map and zab_journal is not None:
        zr = row_map["zab"]
        zab_open_pnl = 0.0
        zab_open_n = 0
        for tr in zab_journal.open_trades():
            if not zr.get("virtual") and tr.get("kind") != "live":
                continue
            rem = int(tr.get("remaining_shares") or 0)
            if rem <= 0:
                continue
            zab_open_n += 1
            sym = tr["symbol"]
            epx = _num(tr.get("entry_px"))
            sm = stk_marks.get(sym) or {}
            mk = sm.get("mark") or epx
            # When ZAB is the sole holder of `sym` on IBKR, IBKR's avgCost includes entry commission
            cost_basis = sm["avg_cost"] if (sm.get("avg_cost") and abs(_num(sm.get("shares")) - rem) < 1e-3) else epx
            upnl = rem * (mk - cost_basis) if (cost_basis > 0 and mk > 0) else 0.0
            pct_v = ((mk - epx) / epx * 100.0) if epx > 0 and mk > 0 else 0.0
            zab_open_pnl += upnl
            stop_txt = "15:49 MOC"
            raw_bs = zab_journal.get(f"broker_stop:{int(tr['id'])}", "")
            if raw_bs:
                try:
                    bs = json.loads(raw_bs)
                    if _f(bs.get("stop")):
                        stop_txt = f"stop ${float(bs['stop']):.2f} · 15:49 MOC"
                except Exception:
                    pass
            positions.append({
                "sleeve": "ZAB", "key": "zab", "symbol": sym, "side": f"LONG ({tr.get('direction', '')})", "unit": "sh",
                "shares": float(rem), "entry": epx, "mark": mk, "value": rem * mk,
                "pnl": upnl, "pnl_pct": pct_v,
                "detail": f"{tr.get('entry_checkpoint') or ''} entry · {stop_txt}".strip(" ·"),
            })
        by_key["zab"] = {
            "open_pnl": zab_open_pnl,
            "pnl_today": _num(zr["pnl_today"]) + zab_open_pnl,
            "pnl_total": _num(zr["pnl_total"]) + zab_open_pnl,
            "open_positions": zab_open_n,
        }

    # 4. Combo (Golden + Coffee-Can + 3-Pillar)
    if "combo" in row_map and combo_journal is not None:
        cr = row_map["combo"]
        c0 = float(getattr(cfg.combo, "initial_capital", w0))
        c_marks = dict(combo_journal.get_json("marks", {}) or {})
        for s, rec in stk_marks.items():
            if rec.get("mark"):
                c_marks[s] = float(rec["mark"])
        held = combo_journal.positions()
        cash_rows = combo_journal.cash_rows(1)
        combo_open_pnl = 0.0
        combo_open_n = 0
        gross_val = 0.0
        for sym, p in sorted(held.items()):
            sh = _num(p.get("shares"))
            if sh <= 1e-6:
                continue
            combo_open_n += 1
            avg = _num(p.get("avg_cost"))
            mk = _num(c_marks.get(sym), avg)
            val = sh * mk
            gross_val += val
            upnl = sh * (mk - avg) if avg > 0 and mk > 0 else 0.0
            pct_v = ((mk - avg) / avg * 100.0) if avg > 0 and mk > 0 else 0.0
            combo_open_pnl += upnl
            sl_name = str(p.get("sleeve") or "combo").upper()
            positions.append({
                "sleeve": f"Combo ({sl_name})", "key": "combo", "symbol": sym, "side": "LONG", "unit": "sh",
                "shares": sh, "entry": avg, "mark": mk, "value": val,
                "pnl": upnl, "pnl_pct": pct_v,
                "detail": f"Golden+3P / CC ({sl_name})",
            })
        if cash_rows:
            cash_bal = _num(cash_rows[0].get("balance"))
            pcs_trade = bool(getattr(cfg.combo, "pcs_trade", False))
            pcs_v = combo_journal.pcs_virtual_pnl() if not pcs_trade else 0.0
            live_nav = cash_bal + gross_val + pcs_v
            eq_rows = combo_journal.equity()
            prev_rows = [e for e in eq_rows if str(e.get("day", ""))[:10] < t_iso]
            prev_nav = _combo_own_nav(prev_rows[-1], pcs_trade) if prev_rows else c0
            c_today = live_nav - prev_nav
            c_total = live_nav - c0
        else:
            c_today, c_total = _num(cr["pnl_today"]), _num(cr["pnl_total"])
        by_key["combo"] = {
            "open_pnl": combo_open_pnl,
            "pnl_today": c_today,
            "pnl_total": c_total,
            "open_positions": combo_open_n,
        }

    # 5. Put Ladder crash insurance
    puts_cfg = getattr(cfg, "puts", None)
    if bool(getattr(puts_cfg, "enabled", False)) and put_journal is not None:
        from . import put_rules as PR

        p_virt = shadow or not bool(getattr(puts_cfg, "trade", False)) or cfg.mode == "demo"
        p_kind = "virtual" if p_virt else "live"
        pst = put_journal.state(p_kind) or PR.new_state()
        last_marks_by_id: dict[str, float] = {}
        prev_marks_by_id: dict[str, float] = {}
        for m in put_journal.marks(limit=60):
            if m.get("kind") != p_kind or not _f(m.get("mid")):
                continue
            bid_m = str(m.get("batch_id") or "")
            if bid_m and bid_m not in last_marks_by_id:
                last_marks_by_id[bid_m] = float(m["mid"])
            if bid_m and str(m.get("day") or "") < t_iso and bid_m not in prev_marks_by_id:
                prev_marks_by_id[bid_m] = float(m["mid"])

        puts_open_pnl = 0.0
        puts_open_val = 0.0
        puts_today_pnl = 0.0
        puts_open_n = 0
        for b in PR.open_batches(pst):
            qty = _num(b.get("qty"))
            if qty <= 0:
                continue
            puts_open_n += 1
            mult = _num(b.get("multiplier"), 100.0)
            cost_c = _num(b.get("cost_per_contract"))
            qty0 = max(qty, _num(b.get("qty0"), qty))
            comm_share = _num(b.get("commission")) * (qty / qty0) if qty0 > 0 else 0.0
            okey = (b["symbol"], str(b["expiry"])[:10], round(_num(b["strike"]), 4), "P")
            orec = opt_marks.get(okey) or {}
            mk = orec.get("mark") or last_marks_by_id.get(b["id"]) or cost_c
            val = qty * mult * mk
            cost_dollars = qty * mult * cost_c + comm_share
            upnl = orec["unrealized_pnl"] if (orec.get("unrealized_pnl") is not None
                                              and abs(_num(orec.get("shares")) - qty) < 1e-3) else (val - cost_dollars)
            pct_v = (upnl / cost_dollars * 100.0) if cost_dollars > 0 else 0.0
            puts_open_pnl += upnl
            puts_open_val += val
            if str(b.get("bought_date") or "") == t_iso:
                puts_today_pnl += upnl
            else:
                prev_m = prev_marks_by_id.get(b["id"], cost_c)
                puts_today_pnl += qty * mult * (mk - prev_m)
            positions.append({
                "sleeve": "Puts", "key": "puts", "symbol": f"{b['symbol']} {b['strike']:g}P",
                "side": "LONG PUT", "unit": "ct",
                "shares": qty, "entry": cost_c, "mark": mk, "value": val,
                "pnl": upnl, "pnl_pct": pct_v,
                "detail": f"exp {b['expiry']} · batch {b['id']}",
            })
        # Include any puts sold/settled today in puts_today_pnl
        for b in pst.get("batches", ()):
            mult = _num(b.get("multiplier"), 100.0)
            cost_c = _num(b.get("cost_per_contract"))
            for s in b.get("sold", ()):
                if str(s.get("date") or "") == t_iso:
                    puts_today_pnl += _num(s.get("qty")) * mult * (_num(s.get("price")) - cost_c) - _num(s.get("commission"))
            stl = b.get("settle")
            if stl and str(stl.get("date") or "") == t_iso:
                puts_today_pnl += _num(stl.get("payout"))
        puts_total_pnl = PR.cash_flow(pst) + puts_open_val
        by_key["puts"] = {
            "open_pnl": puts_open_pnl,
            "pnl_today": puts_today_pnl,
            "pnl_total": puts_total_pnl,
            "open_positions": puts_open_n,
            "virtual": p_virt,
        }

    total_open_pnl = sum(p["pnl"] for p in positions)
    live_today = sum(v["pnl_today"] for v in by_key.values())
    live_total = sum(v["pnl_total"] for v in by_key.values())
    all_cap = row_map["all"]["start_capital"] if "all" in row_map else w0
    return {
        "positions": positions,
        "open_count": len(positions),
        "open_pnl": round(total_open_pnl, 2),
        "pnl_today": round(live_today, 2),
        "pnl_total": round(live_total, 2),
        "return_total_pct": (live_total / all_cap) if all_cap > 0 else None,
        "nlv": round(all_cap + live_total, 2),
        "start_capital": all_cap,
        "by_key": by_key,
    }


# ------------------------------------------------------------------------------------------------ main entry
def build(cfg, journal, dux_journal=None, combo_journal=None, period: str = "all", today: date | None = None,
          now: datetime | None = None, model=None, services: dict | None = None, with_status: bool = True,
          zab_journal=None, put_journal=None) -> dict:
    """The /api/scoreboard payload. `services` = optional {"gap", "dux", "combo", "zab", "puts"} running service objects
    (for the connection state & in-memory IBKR portfolio marks); without them the status uses the journals only."""
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    services = services or {}
    if zab_journal is None and services.get("zab") is not None:
        zab_journal = getattr(services.get("zab"), "journal", None)
    if put_journal is None and services.get("puts") is not None:
        put_journal = getattr(services.get("puts"), "journal", None)
    mode = cfg.mode
    if now is None:
        now = mc.now_ny()
    if today is None:
        today = now.date()
    w0 = float(cfg.initial_capital)
    rows, srcs = [], {}
    # gap
    srcs["gap"] = gap_source(journal, mode)
    gstatus = _gap_status(journal, mode, model, services.get("gap"), today, now, cfg) if with_status else None
    gap_row = build_row("gap", srcs["gap"], w0, today, period, gstatus)
    tiers = []
    for tier in ("GAP", "D2"):
        sub = dict(srcs["gap"])
        sub["trades"] = [t for t in srcs["gap"]["trades"] if t.get("tier") == tier]
        sub_daily = {}
        for t in sub["trades"]:
            sub_daily[t["day"]] = sub_daily.get(t["day"], 0.0) + t["pnl"]
        sub["per_day"] = sub_daily
        sub["pnl_basis"] = "realized only (by exit day)"
        tr = build_row(f"gap_{tier.lower()}", sub, w0, today, period)
        tr["label"] = "Gap 100%+" if tier == "GAP" else "D2"
        tr.pop("_curve", None)
        tiers.append(tr)
    gap_row["tiers"] = tiers
    rows.append(gap_row)
    # dux
    dux_on = bool(getattr(cfg.dux, "enabled", False))
    if dux_journal is not None and (dux_on or dux_journal.trades(limit=1)):
        d_virtual = mode == "shadow" or not bool(getattr(cfg.dux, "trade", False)) or mode == "demo"
        srcs["dux"] = dux_source(dux_journal, d_virtual)
        dst = None
        if with_status:
            close_min = int(getattr(cfg.dux, "exit_minutes_before_close", 16))
            dst = _simple_status(services.get("dux"), lambda k: dux_journal.get(f"done:{k}", ""), ["exit", "reconcile"],
                                 {"exit": -close_min + 5, "reconcile": 15}, today, now,
                                 dux_journal.get("paused", "0") == "1", mode)
        rows.append(build_row("dux", srcs["dux"], w0, today, period, dst))
    # zab
    zab_cfg = getattr(cfg, "zab", None)
    zab_on = bool(getattr(zab_cfg, "enabled", False)) and zab_journal is not None
    if zab_on:
        z_virtual = mode == "shadow" or not bool(getattr(zab_cfg, "trade", False)) or mode == "demo"
        srcs["zab"] = zab_source(zab_journal, z_virtual)
        zst = None
        if with_status:
            moc_min = int(getattr(zab_cfg, "moc_exit_minutes_before_close", 11))
            rec_min = int(getattr(zab_cfg, "reconcile_minutes_after_close", 18))
            zst = _simple_status(services.get("zab"), lambda k: zab_journal.get(f"done:{k}", ""),
                                 ["moc_exit", "reconcile"],
                                 {"moc_exit": -moc_min + 5, "reconcile": rec_min}, today, now,
                                 zab_journal.get("paused", "0") == "1", mode)
        rows.append(build_row("zab", srcs["zab"], w0, today, period, zst))
    # combo
    combo_on = bool(getattr(cfg.combo, "enabled", False)) and combo_journal is not None
    c0 = float(getattr(cfg.combo, "initial_capital", 100_000.0))
    if combo_on:
        c_virtual = not (bool(cfg.combo.trade) and mode in ("paper", "live"))
        srcs["combo"] = combo_source(combo_journal, c0, c_virtual,
                                     pcs_trade=bool(getattr(cfg.combo, "pcs_trade", False)))
        cst = None
        if with_status:
            cst = _simple_status(services.get("combo"), lambda k: combo_journal.get(f"done:{k}", ""),
                                 ["decision", "reconcile"],
                                 {"decision": -int(cfg.combo.decision_minutes_before_close) + 10,
                                  "reconcile": int(cfg.combo.reconcile_minutes_after_close)}, today, now,
                                 combo_journal.get("paused", "0") == "1", mode)
        rows.append(build_row("combo", srcs["combo"], c0, today, period, cst))
    # shorts ledger
    unified_stack = zab_on or bool(getattr(cfg.combo, "cc_enabled", False))
    short_srcs = [srcs[k] for k in ("gap", "dux") if k in srcs]
    if mode == "shadow":
        shorts = sum_sources(short_srcs, "sum of gap + dux (virtual books)")
    elif unified_stack:
        # In unified $100k stack mode, gapshort equity.nlv already embeds ZAB & Combo peer P&L; keep shorts_total to Gap+D2 + Dux
        shorts = sum_sources(short_srcs, "sum of gap + dux")
    else:
        eq = journal.equity(100000)
        if eq:
            shorts = sum_sources(short_srcs, "mark-to-market (shorts ledger equity)", _diffs(eq, "nlv", w0))
            shorts["first_day"] = min([eq[0]["day"]] + ([shorts["first_day"]] if shorts["first_day"] else []))
        else:
            shorts = sum_sources(short_srcs, "sum of gap + dux")
    sstat = {"status": worst(*(r["status"]["status"] for r in rows if r["key"] in ("gap", "dux"))), "reason": ""}
    rows.append(build_row("shorts_total", shorts, w0, today, period, sstat))
    srcs["shorts_total"] = shorts
    # all
    all_parts = [shorts]
    if zab_on:
        all_parts.append(srcs["zab"])
    if combo_on:
        all_parts.append(srcs["combo"])
    if len(all_parts) > 1:
        allsrc = sum_sources(all_parts, "unified $100k stack" if zab_on else "shorts ledger + combo")
        astat = {"status": worst(*(r["status"]["status"] for r in rows)), "reason": ""}
        all_cap = w0 if (zab_on or bool(getattr(cfg.combo, "cc_enabled", False))) else (w0 + c0 if combo_on else w0)
        rows.append(build_row("all", allsrc, all_cap, today, period, astat))
    else:
        a = dict(build_row("all", shorts, w0, today, period, dict(sstat)))
        rows.append(a)
    # leader: best total return among the strategies with any history
    cands = [r for r in rows if r["key"] in STRATEGY_KEYS and r["days_live"] > 0 and _f(r["return_total_pct"])]
    leader = max(cands, key=lambda r: r["return_total_pct"])["key"] if len(cands) > 1 else None
    curves = {r["key"]: r.pop("_curve") for r in rows}
    # top status: worst of the strategies, with the first reason
    top = "ok"
    reason = ""
    for r in rows:
        if r["key"] not in STRATEGY_KEYS:
            continue
        s = r["status"]["status"]
        if _RANK[s] > _RANK[top]:
            top = s
            reason = f"{r['label']}: {r['status']['reason']}"
    total = next(r for r in rows if r["key"] == "all")
    controls = {"gap": {"available": True, "paused": journal.get("paused", "0") == "1"},
                "dux": {"available": services.get("dux") is not None,
                        "paused": bool(getattr(services.get("dux"), "paused", False))},
                "combo": {"available": services.get("combo") is not None,
                          "paused": bool(getattr(services.get("combo"), "paused", False))}}
    if zab_on or services.get("zab") is not None:
        controls["zab"] = {"available": services.get("zab") is not None,
                           "paused": bool(getattr(services.get("zab"), "paused", False))}
    live = build_live_snapshot(cfg, journal, dux_journal, combo_journal, zab_journal, put_journal,
                               rows, today, services)
    return {"mode": mode, "period": period, "today": today.isoformat(), "generated": now.isoformat(timespec="seconds"),
            "virtual": any(r["virtual"] for r in rows),
            "status": {"status": top, "reason": reason or "all ok"},
            "total": {"pnl_today": total["pnl_today"], "pnl_total": total["pnl_total"],
                      "return_total_pct": total["return_total_pct"]},
            "live": live,
            "leader": leader, "rows": rows, "curves": curves, "controls": controls}


def day_rows(sb: dict) -> list:
    """Compact per-row numbers for the daily check file / push line."""
    keys = ("key", "label", "pnl_today", "pnl_mtd", "pnl_ytd", "pnl_total", "return_total_pct", "trades", "wins",
            "losses", "win_rate", "profit_factor", "max_drawdown_pct", "sharpe", "up_days", "down_days",
            "open_positions", "wl_basis", "pnl_basis", "virtual", "status")
    return [{k: r.get(k) for k in keys} for r in sb.get("rows", [])]
