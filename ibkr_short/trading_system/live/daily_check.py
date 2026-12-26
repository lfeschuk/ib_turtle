"""Daily self-check (deterministic, no AI): did every service run, do its decisions follow its rules, and do the
results still look like the research? Runs inside the service once per trading day at close +
`checks.check_minutes_after_close`, and from the CLI (`main.py daily-check`).

Every check is {name, status: ok | warn | bad, detail}. The result, plus the scoreboard rows of the day, is written
to data_dir/daily_checks/YYYY-MM-DD.json (the last KEEP_FILES files are kept) so an external reviewer can read one
file. Read only: nothing here talks to IBKR or places orders (the in-service runner may pass the combo account
positions it already has).
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import market_calendar as mc

log = logging.getLogger(__name__)

KEEP_FILES = 400
NOTE_MAX_BODY = 3500
NOTE_MAX_TITLE = 120
Z_WARN = -2.0
Z_BAD = -3.0
_RANK = {"ok": 0, "warn": 1, "bad": 2}
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
DUX_ENTRY_STAGES = ("premarket", "open", "entry")
DUX_LATE_STAGES = ("exit", "reconcile")
DUX_REPEAT_RULES = ("one_dux_trade_per_symbol", "no_overnight_bot_short")   # logged on later, rejected attempts
CBOE = ("VIX", "VIX9D", "VIX3M")


def _f(x) -> bool:
    try:
        return x is not None and not isinstance(x, bool) and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def chk(name: str, status: str, detail: str = "") -> dict:
    return {"name": name, "status": status if status in _RANK else "bad", "detail": str(detail)[:600]}


def worst(checks: list) -> str:
    return max((c["status"] for c in checks), key=lambda s: _RANK[s], default="ok")


def _close(a, b, tol: float = 1e-6) -> bool:
    if a is None or b is None:
        return a is b
    return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(a)), abs(float(b)))


def _month_days(d: date) -> list:
    x, out = date(d.year, d.month, 1), []
    while x.month == d.month:
        if mc.is_trading_day(x):
            out.append(x)
        x += timedelta(days=1)
    return out


# ------------------------------------------------------------------------------------------------ 1 schedule
def check_schedule(cfg, journal, dux_journal, combo_journal, day: str) -> list:
    out = []
    if cfg.mode == "demo":
        return [chk("schedule", "ok", "demo mode: replay, no schedule")]
    gap_missing = [s for s in ("decision", "reconcile") if journal.get(f"last_{s}_day") != day]
    out.append(chk("schedule.gap", "bad" if gap_missing else "ok",
                   f"not recorded today: {', '.join(gap_missing)}" if gap_missing else "decision and reconcile ran"))
    if dux_journal is not None and getattr(cfg.dux, "enabled", False):
        from .reset_flow import read_reset_marker

        reset_min = -1
        marker = read_reset_marker(cfg.data_path, cfg.mode)
        if marker and marker.get("day") == day and marker.get("reset_iso"):
            try:
                rt = datetime.fromisoformat(str(marker["reset_iso"])).astimezone(mc.NY)
                reset_min = rt.hour * 60 + rt.minute
            except Exception:
                reset_min = -1
        # Dux entry stage windows end at: premarket 09:29 (570m), open 09:59 (600m), entry 10:30 (631m)
        stage_end_min = {"premarket": 9 * 60 + 30, "open": 10 * 60, "entry": 10 * 60 + 31}
        late = [s for s in DUX_LATE_STAGES if dux_journal.get(f"done:{s}", "") != day]
        early = [
            s for s in DUX_ENTRY_STAGES
            if dux_journal.get(f"done:{s}", "") != day and reset_min < stage_end_min.get(s, 9999)
        ]
        st = "bad" if late else "warn" if early else "ok"
        ok_msg = "all post-reset stages ran" if reset_min >= 0 else "all five stages ran"
        out.append(chk("schedule.dux", st, ("not recorded today: " + ", ".join(late + early)) if (late or early)
                       else ok_msg))
    if combo_journal is not None and getattr(cfg.combo, "enabled", False):
        miss = [s for s in ("decision", "reconcile") if combo_journal.get(f"done:{s}", "") != day]
        out.append(chk("schedule.combo", "bad" if miss else "ok",
                       f"not recorded today: {', '.join(miss)}" if miss else "decision and reconcile ran"))
    out.append(check_connection(cfg, journal, day))
    return out


def check_connection(cfg, journal, day: str) -> dict:
    """IBKR connection at decision time: connection warnings logged from 30 min before the decision to the close."""
    d = date.fromisoformat(day)
    close = mc.close_time(d)
    lo = close - timedelta(minutes=int(getattr(cfg, "decision_minutes_before_close", 15)) + 30)
    hits = []
    for e in journal.events(1000):
        if e.get("kind") != "connection" or e.get("level") not in ("warn", "error"):
            continue
        try:
            ts = datetime.fromisoformat(e["ts"])
        except (ValueError, TypeError, KeyError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if lo <= ts.astimezone(mc.NY) <= close:
            hits.append(e.get("message", ""))
    if hits:
        return chk("schedule.connection", "warn", f"{len(hits)} connection warning(s) near the decision: {hits[0]}")
    if journal.get("last_decision_day") != day:
        return chk("schedule.connection", "bad", "no gap decision today: the IBKR connection was probably down")
    return chk("schedule.connection", "ok", "connected at decision time")


# ------------------------------------------------------------------------------------------------ 2 gap
def check_gap(cfg, journal, model, day: str, report_fn=None) -> list:
    out = []
    try:
        if report_fn is None:
            from .edge_report import build_report as report_fn
        rep = report_fn(journal, model, cfg.mode)
    except Exception as exc:
        return [chk("gap.backtest", "warn", f"edge report unavailable: {type(exc).__name__}: {exc}"[:200])]
    for part in ("edge", "execution"):
        p = rep.get(part) or {}
        v = p.get("verdict", "early")
        st = "bad" if v == "bad" else "warn" if v == "watch" else "ok"
        out.append(chk(f"gap.{part}", st, f"{v}: {p.get('text', '')} (n={p.get('n', 0)})"))
    # today's twins vs actual
    try:
        from .edge_report import EXEC_BAD, EXEC_OK
    except Exception:
        EXEC_OK, EXEC_BAD = -0.005, -0.015
    rows = [r for r in journal.twin_rows() if r.get("day") == day]
    trades = journal.trades_by_id()
    missed = [r["symbol"] for r in rows if r.get("kind") == "missed"]
    slips, bad_slip = [], []
    for r in rows:
        t = trades.get(r.get("trade_id")) if r.get("kind") == "taken" else None
        if t is None or not _f(r.get("m_close")) or not r["m_close"] or not _f(t.get("entry_price")):
            continue
        vs = t["entry_price"] / r["m_close"] - 1.0     # short: a fill below the close is worse than the backtest
        slips.append(f"{r['symbol']} {vs:+.2%}")
        if vs < EXEC_OK:
            bad_slip.append(r["symbol"])
    st = "warn" if (missed or bad_slip) else "ok"
    detail = (f"{len(rows)} signals today; missed: {', '.join(missed) or 'none'}; "
              f"entry vs close: {', '.join(slips) or 'n/a'}")
    if bad_slip:
        detail += f"; worse than {EXEC_OK:.1%}: {', '.join(bad_slip)}"
    out.append(chk("gap.today", st, detail))
    if getattr(getattr(cfg, "combo", None), "cc_enabled", False):
        all_twins = [r for r in journal.twin_rows() if r.get("kind") in ("taken", "missed")]
        loc_rate = (sum(1 for r in all_twins if r.get("kind") == "taken") / len(all_twins)) if len(all_twins) >= 5 else None
        all_slips = []
        for r in all_twins:
            t = trades.get(r.get("trade_id")) if r.get("kind") == "taken" else None
            if t is not None and _f(r.get("m_close")) and r["m_close"] and _f(t.get("entry_price")):
                all_slips.append(float(t["entry_price"]) / float(r["m_close"]) - 1.0)
        mean_slip = (sum(all_slips) / len(all_slips)) if len(all_slips) >= 5 else None
        edge_v = (rep.get("edge") or {}).get("verdict", "early")
        exec_v = (rep.get("execution") or {}).get("verdict", "early")
        degraded = (edge_v in ("watch", "bad") or exec_v in ("watch", "bad")
                    or (loc_rate is not None and loc_rate < 0.40)
                    or (mean_slip is not None and mean_slip < -0.010))
        gw = float(getattr(cfg.combo, "golden_weight", 0.5))
        cw = float(getattr(cfg.combo, "cc_weight", 0.5))
        loc_s = f"{loc_rate:.0%}" if loc_rate is not None else "early"
        slip_s = f"{mean_slip:+.2%}" if mean_slip is not None else "early"
        if degraded:
            out.append(chk("gap.short_edge_dial", "warn",
                           f"short edge degraded (edge={edge_v}, exec={exec_v}, locate={loc_s}, slip={slip_s}): "
                           f"consider dialing Golden/CC from {gw:.0%}/{cw:.0%} toward 60/40 or 70/30"))
        else:
            out.append(chk("gap.short_edge_dial", "ok",
                           f"short edge healthy for {gw:.0%}/{cw:.0%} Golden/CC split "
                           f"(locate={loc_s}, slip={slip_s})"))
    # Automatic reminder to step up kelly_mult from 0.145 (1/12) -> 0.25 once MOC fills & locates are proven
    km = float(getattr(getattr(cfg, "sizing", None), "kelly_mult", 0.25) or 0.25)
    if getattr(getattr(cfg, "sizing", None), "mode", "static") != "static" and km < 0.24:
        all_twins_k = [r for r in journal.twin_rows() if r.get("kind") in ("taken", "missed")]
        n_sig = len(all_twins_k)
        loc_k = (sum(1 for r in all_twins_k if r.get("kind") == "taken") / n_sig) if n_sig >= 1 else None
        slips_k = []
        for r in all_twins_k:
            t = trades.get(r.get("trade_id")) if r.get("kind") == "taken" else None
            if t is not None and _f(r.get("m_close")) and r["m_close"] and _f(t.get("entry_price")):
                slips_k.append(float(t["entry_price"]) / float(r["m_close"]) - 1.0)
        n_tak = len(slips_k)
        mean_slip_k = (sum(slips_k) / n_tak) if n_tak >= 1 else None
        first_d = min((str(r["day"])[:10] for r in all_twins_k if r.get("day")), default=day)
        try:
            days_el = max(0, (date.fromisoformat(day) - date.fromisoformat(first_d)).days)
        except ValueError:
            days_el = 0
        loc_ks = f"{loc_k:.0%}" if loc_k is not None else "n/a"
        slip_ks = f"{mean_slip_k:+.2%}" if mean_slip_k is not None else "n/a"
        edge_vk = (rep.get("edge") or {}).get("verdict", "early")
        sample_ready = (n_sig >= 15 and n_tak >= 8) or (days_el >= 30 and n_sig >= 5)
        fills_good = (loc_k is not None and loc_k >= 0.50
                      and mean_slip_k is not None and mean_slip_k >= -0.0075
                      and edge_vk != "bad")
        if sample_ready and fills_good:
            out.append(chk("gap.kelly_stepup", "warn",
                           f"READY TO STEP UP kelly_mult {km:.3f} -> 0.25: {n_sig} signals over {days_el}d, "
                           f"locate={loc_ks} (>=50%), mean MOC slip={slip_ks} (>=-0.75%)"))
        elif days_el >= 30:
            out.append(chk("gap.kelly_stepup", "warn",
                           f"30-day kelly_mult review ({km:.3f}): keep at {km:.3f} for now "
                           f"(signals={n_sig}, taken={n_tak}, locate={loc_ks}, mean MOC slip={slip_ks})"))
        else:
            out.append(chk("gap.kelly_stepup", "ok",
                           f"step-in kelly_mult={km:.3f}: {n_sig}/15 signals ({days_el}/30d, "
                           f"locate={loc_ks}, MOC slip={slip_ks}) — collecting sample before 0.25 step-up"))
    return out


# ------------------------------------------------------------------------------------------------ 3 dux
def check_dux(cfg, dux_journal, day: str) -> list:
    if dux_journal is None or not getattr(cfg.dux, "enabled", False):
        return []
    trades = [t for t in dux_journal.trades(day=day, limit=10000) if t["status"] in ("open", "closed")]
    bad, notrace = [], []
    for t in trades:
        rows = [r for r in dux_journal.traces(day, t["symbol"]) if r.get("setup") == t["setup"]
                and r.get("stage") in ("premarket", "open", "entry") and r.get("rule") not in DUX_REPEAT_RULES]
        if t["kind"] == "virtual":
            rows = [r for r in rows if r.get("rule") != "size"]      # size too small is why a trade goes virtual
        if not rows:
            notrace.append(t["symbol"])
            continue
        failed = sorted({r["rule"] for r in rows if r.get("passed") == 0})
        if failed:
            bad.append(f"{t['symbol']} ({t['kind']}): {', '.join(failed)}")
    out = [chk("dux.rules", "bad" if bad else "warn" if notrace else "ok",
               ("trades with a failed rule: " + "; ".join(bad)) if bad else
               (f"no trace for: {', '.join(notrace)}" if notrace else f"{len(trades)} trades, every rule passed"))]
    gaps = []
    for t in trades:
        if t["kind"] != "live" or t["status"] != "closed" or not _f(t.get("model_net")):
            continue
        n = (t.get("filled_shares") or 0.0) * (t.get("entry_px") or 0.0)
        if n > 0 and _f(t.get("pnl")):
            gaps.append(((t["pnl"] - (t.get("commission") or 0.0)) / n - t["model_net"], t["symbol"]))
    if gaps:
        mean = sum(g for g, _ in gaps) / len(gaps)
        st = "bad" if mean < -0.015 else "warn" if mean < -0.005 else "ok"
        out.append(chk("dux.vs_model", st, f"live minus shadow variant: {mean:+.2%} per trade over {len(gaps)} "
                                           f"trades (" + ", ".join(f"{s} {g:+.2%}" for g, s in gaps[:6]) + ")"))
    else:
        out.append(chk("dux.vs_model", "ok", "no closed live Dux trades today"))
    return out


# ------------------------------------------------------------------------------------------------ 4 combo
def _prev_payload(combo_journal, day: str):
    """The latest decision before `day` that was not paused (the Golden state only advances on those)."""
    for r in combo_journal.signal_rows(400):
        if r["day"] < day:
            p = combo_journal.signals(r["day"])
            if p and not p.get("paused"):
                return p
    return None


def recompute_combo(payload: dict, c, prev: dict | None) -> list:
    """Re-derive today's 3-Pillar and Golden decisions from the journaled inputs. Returns the mismatches."""
    from . import combo_rules as R

    bad = []
    day = payload.get("day")
    cal = payload.get("calendar") or {}
    try:
        d = date.fromisoformat(day)
        nxt = mc.next_trading_day(d)
        tdm, td_rem, dow = R.month_calendar(nxt, _month_days(nxt))
        if cal.get("t_next") != nxt.isoformat() or payload.get("session") != nxt.isoformat():
            bad.append(f"session {cal.get('t_next')} != next trading day {nxt}")
        if (cal.get("tdm"), cal.get("td_rem"), cal.get("dow")) != (tdm, td_rem, dow):
            bad.append(f"calendar {cal.get('tdm')}/{cal.get('td_rem')}/{cal.get('dow')} != {tdm}/{td_rem}/{dow}")
    except (TypeError, ValueError) as exc:
        return [f"calendar unreadable: {exc}"]
    tp = payload.get("pillars") or {}
    p1, p2, p3 = tp.get("P1") or {}, tp.get("P2") or {}, tp.get("P3") or {}
    # P1
    rd = p1.get("rebal_diff")
    if _f(p1.get("spy_mtd")) and _f(p1.get("tlt_mtd")) and not _close(rd, p1["spy_mtd"] - p1["tlt_mtd"]):
        bad.append("P1 rebal_diff != SPY_MTD - TLT_MTD")
    if R.p1_needs_mtd(tdm, td_rem) and not _f(rd):
        hold = None
    else:
        hold = R.p1_signal(tdm, td_rem, rd if _f(rd) else None)
    if p1.get("hold") != hold:
        bad.append(f"P1 hold {p1.get('hold')} != recomputed {hold}")
    # P2
    on2 = R.p2_signal(tdm)
    if bool(p2.get("on")) != on2:
        bad.append(f"P2 {p2.get('on')} != recomputed {on2}")
    # P3
    p3_enabled = bool(getattr(c, "p3_enabled", True))
    feats = ("ts_9_30", "ts_30_90", "ts_vel10", "disloc1")
    if not p3_enabled:
        on3 = False
    elif all(_f(p3.get(k)) for k in feats):
        base = R.p3_base({k: float(p3[k]) for k in feats})
        on3 = base and dow in (0, 2, 4)
        if bool(p3.get("base")) != base:
            bad.append(f"P3 base {p3.get('base')} != recomputed {base}")
    else:
        on3 = False
    if bool(p3.get("on")) != on3:
        bad.append(f"P3 {p3.get('on')} != recomputed {on3}")
    dose = float(getattr(c, "threep_dose", 0.0) or 0.0)
    svix_cap = float(getattr(c, "svix_max_pct", 0.0) or 0.0)
    w = (R.threep_dose_weights(hold, on2, on3, dose, svix_max_pct=svix_cap)
         if dose > 0 else R.threep_weights(hold, on2, on3, 1.0, 1.0, c.p3_weight))
    jw = tp.get("weights") or {}
    if any(not _close(jw.get(s, 0.0), w[s], 1e-9) for s in R.THREEP_SYMBOLS):
        bad.append(f"3P weights {jw} != recomputed {w}")
    # 3P targets: weight x sleeve x Reg-T scale (a pillar without a live quote may be zeroed)
    nav = payload.get("nav")
    scale = (payload.get("regt") or {}).get("scale", 1.0)
    tg = payload.get("targets") or {}
    sleeve = nav if (dose > 0 and _f(nav)) else (c.threep_weight * nav if _f(nav) else None)
    if _f(sleeve) and _f(scale):
        for s in R.THREEP_SYMBOLS:
            exp = w[s] * sleeve * scale
            got = tg.get(s, 0.0) or 0.0
            if not (_close(got, exp, 1e-6) or abs(got) < 1e-9):
                bad.append(f"{s} target {got:,.0f} != {exp:,.0f}")
    # Golden
    g = payload.get("golden") or {}
    s11 = g.get("s11")
    if s11:
        if list(R.s11_weights(bool(s11.get("ief_on")), bool(s11.get("gld_on")))) != list(s11.get("weights") or []):
            bad.append("S11 weights do not match ief_on / gld_on")
        for k, last, avg in (("ief_on", "ief_last", "ief_sma"), ("gld_on", "gld_last", "gld_sma")):
            if _f(s11.get(last)) and _f(s11.get(avg)) and bool(s11.get(k)) != (s11[last] > s11[avg]):
                bad.append(f"S11 {k} does not match last vs SMA200")
    if _f(g.get("qqq_last")) and _f(g.get("qqq_sma")):
        if g.get("qqq_up") is not None and bool(g["qqq_up"]) != (g["qqq_last"] > g["qqq_sma"]):
            bad.append("qqq_up does not match QQQ vs SMA200")
        if g.get("qqq_up103") is not None and bool(g["qqq_up103"]) != (g["qqq_last"] > 1.03 * g["qqq_sma"]):
            bad.append("qqq_up103 does not match QQQ vs 1.03 x SMA200")
    if g.get("note"):
        if g.get("event"):
            bad.append(f"Golden event {g.get('event')} although it should hold ({g.get('note')})")
    elif g.get("event") == "initial":
        if s11 and list(g.get("state") or []) != list(s11.get("weights") or []):
            bad.append("Golden initial state != S11 weights")
    elif prev is not None and (prev.get("golden") or {}).get("state") is not None and s11:
        pg = prev.get("golden") or {}
        new_month = bool(g.get("new_month"))
        new_year = bool(g.get("new_year"))
        if not pg.get("note") and not pg.get("incomplete") and prev.get("day"):
            if new_month != (prev["day"][:7] != day[:7]):
                bad.append(f"Golden new_month {new_month} inconsistent with the previous decision {prev['day']}")
            if new_year != (prev["day"][:4] != day[:4]):
                bad.append(f"Golden new_year {new_year} inconsistent with the previous decision {prev['day']}")
        vals = g.get("values") or {}
        T, I, G, B = (float(vals.get(s, 0.0) or 0.0) for s in R.GOLDEN_SYMBOLS)
        state = tuple(pg.get("state"))
        new_state = tuple(s11["weights"]) if new_month else state
        res = R.golden_step(T, I, G, B, state, bool(pg.get("pending")), new_state, new_year, g.get("qqq_up"),
                            g.get("qqq_up103"), c.tq_weight, c.tq_cap, c.reload_mode)
        if res["event"] != g.get("event"):
            bad.append(f"Golden event {g.get('event')} != recomputed {res['event']}")
        if [round(x, 9) for x in res["state"]] != [round(float(x), 9) for x in (g.get("state") or [])]:
            bad.append(f"Golden state {g.get('state')} != recomputed {list(res['state'])}")
        if bool(res["pending"]) != bool(g.get("pending")):
            bad.append(f"Golden pending {g.get('pending')} != recomputed {res['pending']}")
    return bad


def check_combo(cfg, combo_journal, day: str, ibkr_positions: dict | None = None) -> list:
    if combo_journal is None or not getattr(cfg.combo, "enabled", False):
        return []
    from . import combo_rules as R

    c = cfg.combo
    out = []
    payload = combo_journal.signals(day)
    if not payload:
        return [chk("combo.decision", "bad", "no combo decision journaled today")]
    # (a)
    mism = recompute_combo(payload, c, _prev_payload(combo_journal, day))
    out.append(chk("combo.recompute", "bad" if mism else "ok",
                   "; ".join(mism) if mism else "3-Pillar and Golden decisions match the rules"))
    # (b) drift after reconcile
    nav = payload.get("nav") or 0.0
    marks = combo_journal.get_json("marks", {}) or {}
    shares = combo_journal.shares()
    targets = payload.get("targets") or {}
    skipped = {o["symbol"] for o in payload.get("orders_planned") or [] if o.get("skipped")}
    tol = max(float(c.min_trade_usd), float(c.drift_band_pct) * nav)
    off, explained, far = [], [], False
    for s in sorted(set(targets) | set(shares)):
        px = marks.get(s)
        tgt = float(targets.get(s, 0.0) or 0.0)
        if not _f(px):
            if shares.get(s) or tgt:
                explained.append(f"{s}: no mark")
            continue
        val = float(shares.get(s, 0.0)) * float(px)
        miss = abs(val - tgt)
        if miss > tol + 2 * float(px):            # 2 shares of rounding / intraday move to the close
            msg = f"{s} ${val:,.0f} vs target ${tgt:,.0f}"
            if s in skipped or payload.get("paused"):
                explained.append(msg)
            else:
                off.append(msg)
                far = far or miss > 2 * tol + 2 * float(px)
    # just outside the band can be a cash clamp on buys or the move to the close: warn; far outside: bad
    st = "bad" if far else "warn" if (off or explained) else "ok"
    out.append(chk("combo.drift", st, ("outside the band: " + "; ".join(off)) if off else
                   ("explained (paused / order skipped / no mark): " + "; ".join(explained)) if explained else
                   f"every position within ${tol:,.0f} of its target"))
    # (c) ledger <= account
    real = bool(c.trade) and cfg.mode in ("paper", "live")
    clamped = [e["message"] for e in combo_journal.events(200)
               if e["ts"][:10] >= day and "ledger clamped" in (e.get("message") or "")]
    if not real:
        out.append(chk("combo.ledger_vs_ibkr", "ok", "virtual ledger (no real orders)"))
    elif ibkr_positions is None:
        out.append(chk("combo.ledger_vs_ibkr", "warn" if clamped else "ok",
                       ("reconcile clamped: " + "; ".join(clamped[:3])) if clamped else
                       "not compared here (no IBKR connection in this run); reconcile clamps the ledger daily"))
    else:
        over = [f"{s} {sh:g} > {ibkr_positions.get(s, 0.0):g}" for s, sh in shares.items()
                if sh > max(0.0, float(ibkr_positions.get(s, 0.0))) + 1e-6]
        out.append(chk("combo.ledger_vs_ibkr", "bad" if over else "warn" if clamped else "ok",
                       ("ledger above account: " + "; ".join(over)) if over else
                       ("reconcile clamped: " + "; ".join(clamped[:3])) if clamped else "ledger <= account"))
    # (d) Reg-T
    util = (payload.get("regt") or {}).get("util_after")
    if _f(util) and nav > 0:
        recomputed = R.regt_requirement(targets, (payload.get("pcs") or {}).get("real_risk_usd", 0.0)
                                        if getattr(c, "pcs_trade", False) else 0.0) / nav
        st = "bad" if util > c.regt_max_util + 1e-6 else "ok"
        out.append(chk("combo.regt", st, f"Reg-T util {util:.1%} (recomputed {recomputed:.1%}), limit "
                                         f"{c.regt_max_util:.0%}"))
    else:
        out.append(chk("combo.regt", "warn", "Reg-T utilisation not journaled"))
    # (e) PCS
    probs = []
    for p in combo_journal.pcs_rows(limit=1000):
        try:
            exp = date.fromisoformat(p["expiry"])
        except (TypeError, ValueError):
            probs.append(f"#{p['id']}: bad expiry {p['expiry']!r}")
            continue
        if not (_f(p["k_short"]) and _f(p["k_long"]) and p["k_short"] > p["k_long"] > 0 and p["contracts"] > 0):
            probs.append(f"#{p['id']}: strikes/contracts {p['k_short']}/{p['k_long']} x{p['contracts']}")
        if p["status"] == "open" and exp.isoformat() < day:
            probs.append(f"#{p['id']}: still open after its expiry {exp}")
        if p["status"] == "closed" and (not p.get("closed_day") or not _f(p.get("settle_px"))
                                        or (p["closed_day"] or "") < exp.isoformat()):
            probs.append(f"#{p['id']}: closed {p.get('closed_day')} without a settlement on/after expiry {exp}")
    out.append(chk("combo.pcs", "bad" if probs else "ok", "; ".join(probs[:5]) if probs else "PCS state consistent"))
    return out


# ------------------------------------------------------------------------------------------------ 5 expectation
def zscore(navs: list, start: float, mean: float, sd: float) -> dict:
    """Cumulative live return vs the research expectation: z = (sum r - n mean) / (sd sqrt n)."""
    rets, prev = [], start
    for v in navs:
        if _f(v) and prev > 0:
            rets.append(float(v) / prev - 1.0)
            prev = float(v)
    n = len(rets)
    if n == 0 or sd <= 0:
        return {"n": n, "z": None, "cum": 0.0}
    s = sum(rets)
    return {"n": n, "z": (s - n * mean) / (sd * math.sqrt(n)), "cum": prev / start - 1.0, "sum": s,
            "expected_sum": n * mean}


def z_status(z) -> str:
    if z is None:
        return "ok"
    return "bad" if z < Z_BAD else "warn" if z < Z_WARN else "ok"


def check_expectation(cfg, combo_journal, day: str) -> list:
    if combo_journal is None or not getattr(cfg.combo, "enabled", False):
        return []
    from .scoreboard import _combo_own_nav

    ck = cfg.checks
    pcs_trade = bool(getattr(cfg.combo, "pcs_trade", False))
    eq = [r for r in combo_journal.equity() if r["day"] <= day]
    zs = zscore([_combo_own_nav(r, pcs_trade) for r in eq], float(cfg.combo.initial_capital),
                float(ck.combo_exp_mean_daily), float(ck.combo_exp_sd_daily))
    if zs["z"] is None:
        return [chk("combo.expectation", "ok", "no combo equity yet")]
    return [chk("combo.expectation", z_status(zs["z"]),
                f"z {zs['z']:+.2f} over {zs['n']} days (live {zs['cum']:+.2%} vs expected "
                f"{zs['expected_sum']:+.2%} as sum of daily returns); per-pillar CUSUM skipped (the ledger has "
                f"no per-pillar P&L split)")]


# ------------------------------------------------------------------------------------------------ 6 data
def check_data(cfg, journal, dux_journal, combo_journal, day: str) -> list:
    out = []
    if combo_journal is not None and getattr(cfg.combo, "enabled", False):
        payload = combo_journal.signals(day) or {}
        q = payload.get("quotes") or {}
        bad_px = sorted(s for s, v in q.items() if not (_f((v or {}).get("price")) and float(v["price"]) > 0))
        cboe = [s for s in CBOE if s in bad_px or s not in q]
        out.append(chk("data.combo_quotes", "warn" if bad_px else "ok", ("NaN/zero price: " + ", ".join(bad_px)) if bad_px
                       else f"{len(q)} quotes priced"))
        out.append(chk("data.cboe", "warn" if cboe else "ok",
                       ("missing " + ", ".join(cboe) + " -> P3 flat") if cboe else "VIX, VIX9D, VIX3M present"))
    if dux_journal is not None and getattr(cfg.dux, "enabled", False):
        badsnap = []
        for s in dux_journal.snaps(day, stage="open"):
            p = s.get("payload") or {}
            for k in ("open", "prev_close"):
                if k in p and not (_f(p[k]) and float(p[k]) > 0):
                    badsnap.append(f"{s['symbol']}.{k}")
        out.append(chk("data.dux_snaps", "warn" if badsnap else "ok",
                       ("NaN/zero: " + ", ".join(badsnap[:8])) if badsnap else "open snapshots priced"))
    bad_twin = [r["symbol"] for r in journal.twin_rows() if r.get("day") == day and r.get("kind") in ("taken", "shadow")
                and r.get("status") in ("open", "closed") and not (_f(r.get("m_close")) and r["m_close"] > 0)]
    out.append(chk("data.gap_closes", "warn" if bad_twin else "ok",
                   ("no close for: " + ", ".join(bad_twin)) if bad_twin else "twin closes priced"))
    return out


# ------------------------------------------------------------------------------------------------ run
def edge_model(cfg):
    """The per-bet model the gap service uses for its end-of-day report: the sizing model, else the packaged one."""
    try:
        from .live_strategy import PerBetModel
    except Exception:
        return None
    paths = ([cfg.sizing.model_path] if cfg.sizing.mode != "static" else []) + \
        [str(Path(__file__).with_name("model_perbet.json"))]
    for p in paths:
        try:
            return PerBetModel(p)
        except Exception:
            continue
    return None


def run_checks(cfg, journal, dux_journal=None, combo_journal=None, day: str | None = None, model=None,
               ibkr_positions: dict | None = None, report_fn=None, zab_journal=None, put_journal=None) -> dict:
    day = day or mc.now_ny().date().isoformat()
    if not mc.is_trading_day(date.fromisoformat(day)):
        checks = [chk("schedule", "ok", "not a trading day")]
    else:
        checks = []
        for fn in (lambda: check_schedule(cfg, journal, dux_journal, combo_journal, day),
                   lambda: check_gap(cfg, journal, model, day, report_fn),
                   lambda: check_dux(cfg, dux_journal, day),
                   lambda: check_combo(cfg, combo_journal, day, ibkr_positions),
                   lambda: check_expectation(cfg, combo_journal, day),
                   lambda: check_data(cfg, journal, dux_journal, combo_journal, day)):
            try:
                checks += fn()
            except Exception as exc:          # a broken check is itself a failure, the rest still run
                log.exception("daily check failed")
                checks.append(chk("check.error", "bad", f"{type(exc).__name__}: {exc}"))
    from . import scoreboard

    try:
        today = date.fromisoformat(day)
        # with the ZAB journal the rows have a ZAB line and "all" is the whole stack, as in the app's scoreboard
        sb = scoreboard.build(cfg, journal, dux_journal,
                              combo_journal if getattr(cfg.combo, "enabled", False) else None, "all", today=today,
                              now=mc.close_time(today) + timedelta(hours=4), model=model, with_status=False,
                              zab_journal=zab_journal, put_journal=put_journal)
        rows = scoreboard.day_rows(sb)
    except Exception as exc:
        log.exception("scoreboard for the daily check failed")
        rows = []
        checks.append(chk("scoreboard", "warn", f"scoreboard unavailable: {type(exc).__name__}"))
    st = worst(checks)
    return {"day": day, "mode": cfg.mode, "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": st, "counts": {k: sum(1 for c in checks if c["status"] == k) for k in _RANK},
            "checks": checks, "scoreboard": rows}


def write_result(data_dir: Path, result: dict, keep: int = KEEP_FILES) -> Path:
    d = Path(data_dir) / "daily_checks"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", result["day"]):
        raise ValueError("bad day")
    path = d / f"{result['day']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=1, default=str))
    tmp.chmod(0o600)
    tmp.replace(path)
    files = sorted(p for p in d.glob("*.json") if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name))
    for old in files[:-keep] if keep > 0 else []:
        old.unlink()
    return path


def _usd(x) -> str:
    x = float(x or 0.0)
    return f"{'+' if x >= 0 else '-'}${abs(x):,.0f}"


def push_line(result: dict) -> str:
    c = result["counts"]
    if result["status"] == "ok":
        head = "Daily check \u2713 all ok"
    elif result["status"] == "warn":
        head = f"Daily check \u26a0 {c['warn']} warn"
    else:
        head = f"Daily check \u2717 {c['bad']} bad" + (f", {c['warn']} warn" if c["warn"] else "")
    names = {"gap": "Gap", "dux": "Dux", "combo": "Golden+3P", "zab": "ZAB"}
    parts = [f"{names[r['key']]} {_usd(r.get('pnl_today'))}" for r in result.get("scoreboard") or []
             if r.get("key") in names]
    return head + (" | " + ", ".join(parts) if parts else "")


async def notify(notifier, result: dict, push_daily: bool = True) -> None:
    if push_daily:
        await notifier.send("Daily check", push_line(result))
    stepup = [c for c in result["checks"] if c["name"] == "gap.kelly_stepup" and c["status"] == "warn"]
    if stepup:
        await notifier.send("Short Kelly Step-Up Review", stepup[0]["detail"], "high")
    bad = [c for c in result["checks"] if c["status"] == "bad"]
    if bad:
        text = "\n".join(f"{c['name']}: {c['detail']}"[:300] for c in bad[:10])
        await notifier.send(f"Daily check FAILED ({len(bad)})", text, "high")


# ------------------------------------------------------------------------------------------------ send-note
def clean_note(title: str, body: str) -> tuple:
    """Validate and trim an external note. Raises ValueError when there is nothing to send."""
    t = " ".join(_CTRL.sub(" ", str(title or "")).split())[:NOTE_MAX_TITLE]
    b = _CTRL.sub("", str(body or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    if len(b) > NOTE_MAX_BODY:
        b = b[:NOTE_MAX_BODY - 1].rstrip() + "\u2026"
    if not t:
        raise ValueError("title is empty")
    if not b:
        raise ValueError("body (stdin) is empty")
    return t, b


async def send_note(notifier, title: str, body: str) -> tuple:
    t, b = clean_note(title, body)
    await notifier.send(t, b)
    return t, b


# ------------------------------------------------------------------------------------------------ in-service runner
class DailyCheckRunner:
    """Runs the check once per trading day at close + check_minutes_after_close (inside main.py `run`)."""

    def __init__(self, cfg, journal, dux_journal, combo_journal, notifier, model=None, positions_fn=None,
                 zab_journal=None, put_journal=None):
        self.cfg, self.journal, self.dux_journal, self.combo_journal = cfg, journal, dux_journal, combo_journal
        self.zab_journal, self.put_journal = zab_journal, put_journal
        self.notifier, self.model, self.positions_fn = notifier, model, positions_fn
        self._stop = None              # asyncio.Event, created in run() (3.9: needs the running loop)
        self._stopped = False
        self.last = None

    def stop(self) -> None:
        self._stopped = True
        if self._stop is not None:
            self._stop.set()

    def due(self, now: datetime) -> bool:
        d = now.date()
        if not mc.is_trading_day(d):
            return False
        at = mc.close_time(d) + timedelta(minutes=int(self.cfg.checks.check_minutes_after_close))
        return now >= at and self.journal.get("daily_check_day") != d.isoformat()

    async def run_once(self, day: str) -> dict:
        positions = None
        if self.positions_fn is not None:
            try:
                positions = await self.positions_fn()
            except Exception as exc:
                log.warning("daily check: positions unavailable (%s)", type(exc).__name__)
        res = run_checks(self.cfg, self.journal, self.dux_journal, self.combo_journal, day, self.model, positions,
                         zab_journal=self.zab_journal, put_journal=self.put_journal)
        path = write_result(self.cfg.data_path, res)
        self.journal.event("info" if res["status"] == "ok" else "warn", "check",
                           f"Daily check {res['status']}: {res['counts']} -> {path.name}")
        await notify(self.notifier, res, bool(self.cfg.checks.push_daily))
        self.last = res
        return res

    async def run(self) -> None:
        import asyncio

        self._stop = asyncio.Event()
        if self._stopped:
            self._stop.set()
        if not self.cfg.checks.enabled or self.cfg.mode == "demo":
            await self._stop.wait()
            return
        while not self._stop.is_set():
            try:
                now = mc.now_ny()
                if self.due(now):
                    day = now.date().isoformat()
                    self.journal.set("daily_check_day", day)       # once per day, also when it fails
                    await self.run_once(day)
            except Exception as exc:
                log.exception("daily check runner")
                try:
                    await self.notifier.send("Daily check error", f"{type(exc).__name__}", "high")
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
