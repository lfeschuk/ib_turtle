"""Tests for the Scoreboard (P&L statistics per strategy) and the daily self-check.
Runs with plain python (no TWS, no network, no Databento):  python3 tests/test_scoreboard.py
The API test is skipped when fastapi / httpx are not installed. On a machine without `tomli` (Python < 3.11 and no
tomli installed) a tiny stub is injected so the config module imports; nothing here parses TOML.
"""
from __future__ import annotations

import asyncio
import json
import math
import statistics
import sys
import tempfile
import types
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    import tomllib  # noqa: F401
except ModuleNotFoundError:
    try:
        import tomli  # noqa: F401
    except ModuleNotFoundError:
        sys.modules["tomli"] = types.SimpleNamespace(load=lambda fh: {}, loads=lambda s: {})

from trading_system.live import combo_rules as R  # noqa: E402
from trading_system.live import daily_check as dc  # noqa: E402
from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live import scoreboard as sbm  # noqa: E402
from trading_system.live.combo_journal import ComboJournal  # noqa: E402
from trading_system.live.config import ChecksSettings, LiveConfig  # noqa: E402
from trading_system.live.dux_journal import DuxJournal  # noqa: E402
from trading_system.live.journal import Journal  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="scoreboard-test-"))
TODAY = date(2026, 11, 6)          # a Friday (trading day)


def approx(a, b, tol=1e-9) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol * max(1.0, abs(a), abs(b))


# ------------------------------------------------------------------------------------------------ pure metrics
def test_trade_stats() -> None:
    s = sbm.trade_stats([100, -50, 200, 0, -25, float("nan"), None], 100_000)
    assert s["trades"] == 5 and s["wins"] == 2 and s["losses"] == 2, s
    assert approx(s["win_rate"], 0.4)
    assert approx(s["avg_win"], 150) and approx(s["avg_loss"], -37.5)
    assert approx(s["profit_factor"], 4.0) and approx(s["payoff_ratio"], 4.0)
    assert approx(s["expectancy_per_trade"], 45) and approx(s["expectancy_per_trade_pct"], 45 / 100_000)
    e = sbm.trade_stats([], 100_000)
    assert e["trades"] == 0 and e["win_rate"] is None and e["profit_factor"] is None
    w = sbm.trade_stats([10, 20], 1000)
    assert w["profit_factor"] is None and w["losses"] == 0 and w["avg_loss"] is None


def test_curve_stats() -> None:
    c = sbm.curve_stats([("d1", 1000), ("d2", -2000), ("d3", 500), ("d4", 0)], 100_000)
    assert approx(c["max_drawdown_pct"], 2000 / 101_000), c
    assert c["up_days"] == 2 and c["down_days"] == 1 and c["sharpe"] is None
    pnls = [((i * 37) % 11 - 4) * 100.0 for i in range(30)]
    c = sbm.curve_stats([(str(i), p) for i, p in enumerate(pnls)], 100_000)
    eq, rets = 100_000.0, []
    for p in pnls:
        rets.append(p / eq)
        eq += p
    ref = statistics.mean(rets) / statistics.stdev(rets) * math.sqrt(252)
    assert approx(c["sharpe"], ref, 1e-9), (c["sharpe"], ref)
    assert sbm.curve_stats([], 1000) == {"max_drawdown_pct": 0.0, "sharpe": None, "up_days": 0, "down_days": 0}


def test_round_trips() -> None:
    fills = [
        {"symbol": "AAA", "side": "SELL", "shares": 5, "price": 9, "day": "d0"},       # lot opened before the data
        {"symbol": "TQQQ", "side": "BUY", "shares": 10, "price": 10, "commission": 0.5, "day": "d1"},
        {"symbol": "TQQQ", "side": "BUY", "shares": 10, "price": 12, "commission": 0.5, "day": "d2"},
        {"symbol": "TQQQ", "side": "SELL", "shares": 20, "price": 13, "commission": 1.0, "day": "d3"},
        {"symbol": "GLD", "side": "BUY", "shares": 4, "price": 100, "day": "d3"},       # still open
        {"symbol": "TQQQ", "side": "BUY", "shares": 3, "price": 20, "day": "d4"},
        {"symbol": "TQQQ", "side": "SELL", "shares": 3, "price": 18, "day": "d5"},
    ]
    t = sbm.round_trips(fills)
    assert [(x["symbol"], x["open_day"], x["close_day"]) for x in t] == [("TQQQ", "d1", "d3"), ("TQQQ", "d4", "d5")], t
    assert approx(t[0]["pnl"], 20 * 13 - 100 - 120 - 2.0) and approx(t[1]["pnl"], -6.0)


def test_periods() -> None:
    assert sbm.period_start("all", TODAY) is None
    assert sbm.period_start("ytd", TODAY) == "2026-01-01"
    assert sbm.period_start("mtd", TODAY) == "2026-11-01"
    assert sbm.period_start("30d", TODAY) == "2026-10-07"
    days = sbm.trading_days("2026-11-01", "2026-11-08")
    assert days == ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"], days
    assert sbm.worst("ok", "warn") == "warn" and sbm.worst("warn", "bad", "ok") == "bad" and sbm.worst() == "ok"


# ------------------------------------------------------------------------------------------------ journals -> payload
def make_cfg(mode: str = "paper", dux_trade: bool = True, combo: bool = True) -> LiveConfig:
    cfg = LiveConfig(mode=mode)
    cfg.data_dir = str(TMP / f"data-{mode}")
    cfg.dux.enabled = True
    cfg.dux.trade = dux_trade
    cfg.combo.enabled = combo
    cfg.combo.trade = False
    return cfg


def make_journals(tag: str):
    j = Journal(TMP / f"gap-{tag}.db")
    tid, _, _ = j.record_entry_fill("AAA", "2026-11-02", 10.0, 100, {"setups": "gap", "tier": "GAP"})
    j.record_exit_fill("AAA", "2026-11-04", 8.0, 100, "target")                          # +200
    j.record_entry_fill("BBB", "2026-11-03", 10.0, 100, {"setups": "d2", "tier": "D2"})
    j.record_exit_fill("BBB", "2026-11-05", 11.0, 100, "stop")                           # -100
    j.record_entry_fill("CCC", "2026-11-05", 5.0, 100, {"setups": "gap", "tier": "GAP"})   # open
    j.record_equity("2026-11-04", 100_200.0, 100_200.0)
    j.record_equity("2026-11-05", 100_100.0, 100_100.0)
    d = DuxJournal(TMP / f"dux-{tag}.db")
    a = d.add_trade("2026-11-05", "gap", "XYZ", "base", "live", 100, 1000, 0.01, "", 11.0, 10.0)
    d.update_trade(a, status="closed", pnl=300.0, commission=5.0)
    b = d.add_trade("2026-11-06", "frd", "QQQQ", "base", "live", 100, 1000, 0.01, "", 11.0, 10.0)
    d.update_trade(b, status="closed", pnl=-100.0, commission=0.0)
    v = d.add_trade("2026-11-06", "frd", "VVV", "base", "virtual", 100, 1000, 0.01, "", 11.0, 10.0)
    d.update_trade(v, status="closed", pnl=9999.0)                                      # virtual: not in a live row
    c = ComboJournal(TMP / f"combo-{tag}.db")
    c.book_fill("e1", "2026-11-03", "TQQQ", "golden", "BUY", 10, 100.0, 0.0, "virtual")
    c.book_fill("e2", "2026-11-05", "TQQQ", "golden", "SELL", 10, 110.0, 1.0, "virtual")  # round-trip +99
    c.book_fill("e3", "2026-11-05", "GLD", "golden", "BUY", 5, 200.0, 0.0, "virtual")     # open
    for day, nav in (("2026-11-03", 100_000.0), ("2026-11-04", 100_500.0), ("2026-11-05", 100_099.0)):
        c.record_equity(day, nav, 0.0, 0.0, 0.0, 0.0, 0.0, nav)
    return j, d, c


def rows_by_key(sb: dict) -> dict:
    return {r["key"]: r for r in sb["rows"]}


def test_build_paper() -> None:
    cfg = make_cfg()
    j, d, c = make_journals("paper")
    sb = sbm.build(cfg, j, d, c, "all", today=TODAY, now=mc.close_time(TODAY) + timedelta(hours=2), with_status=False)
    json.dumps(sb)                                       # the payload must be JSON-serializable as is
    r = rows_by_key(sb)
    assert set(r) == {"gap", "dux", "combo", "shorts_total", "all"}, set(r)
    g = r["gap"]
    assert g["trades"] == 2 and g["wins"] == 1 and g["losses"] == 1 and approx(g["win_rate"], 0.5), g
    assert approx(g["pnl_total"], 100.0) and g["open_positions"] == 1 and g["start_day"] == "2026-11-02"
    assert g["realized_only"] and g["wl_basis"] == "trades" and not g["virtual"]
    tiers = {t["key"]: t for t in g["tiers"]}
    assert approx(tiers["gap_gap"]["pnl_total"], 200.0) and tiers["gap_gap"]["wins"] == 1
    assert approx(tiers["gap_d2"]["pnl_total"], -100.0) and tiers["gap_d2"]["losses"] == 1
    x = r["dux"]
    assert x["trades"] == 2 and approx(x["pnl_total"], 195.0) and approx(x["pnl_today"], -100.0), x
    assert approx(x["profit_factor"], 295.0 / 100.0)
    k = r["combo"]
    assert k["virtual"] and k["wl_basis"] == "round-trips" and k["trades"] == 1 and k["wins"] == 1, k
    assert approx(k["pnl_total"], 99.0) and k["open_positions"] == 1 and k["up_days"] == 1 and k["down_days"] == 1
    assert approx(k["max_drawdown_pct"], 401.0 / 100_500.0)
    s = r["shorts_total"]
    assert approx(s["pnl_total"], 100.0) and "equity" in s["pnl_basis"], s     # paper: ledger NLV, not the sum
    a = r["all"]
    assert approx(a["pnl_total"], 199.0) and approx(a["start_capital"], 200_000.0)
    assert approx(a["return_total_pct"], 199.0 / 200_000.0)
    assert sb["leader"] == "dux", sb["leader"]
    assert approx(sb["total"]["pnl_total"], 199.0) and sb["virtual"]
    curve = sb["curves"]["combo"]
    assert curve[0] == ["2026-11-03", 0.0] and curve[-1] == ["2026-11-06", 99.0], curve
    assert set(sb["controls"]) == {"gap", "dux", "combo"} and sb["controls"]["gap"]["paused"] is False
    # periods: December MTD has no trades but keeps the all-time total; 30d still sees November
    later = date(2026, 12, 15)
    sb = sbm.build(cfg, j, d, c, "mtd", today=later, now=mc.close_time(later), with_status=False)
    g = rows_by_key(sb)["gap"]
    assert g["trades"] == 0 and approx(g["pnl_period"], 0.0) and approx(g["pnl_total"], 100.0), g
    assert g["period_start"] == "2026-12-01" and g["win_rate"] is None
    assert approx(g["pnl_mtd"], 0.0) and approx(g["pnl_ytd"], 100.0)
    soon = date(2026, 11, 20)                            # 30d window starts 2026-10-21
    sb = sbm.build(cfg, j, d, c, "30d", today=soon, now=mc.close_time(soon), with_status=False)
    assert approx(rows_by_key(sb)["dux"]["pnl_period"], 195.0)
    sb = sbm.build(cfg, j, d, c, "30d", today=later, now=mc.close_time(later), with_status=False)
    assert approx(rows_by_key(sb)["dux"]["pnl_period"], 0.0)          # 2026-11-15.. excludes Nov 5-6
    try:
        sbm.build(cfg, j, d, c, "week", today=TODAY, with_status=False)
        raise AssertionError("bad period accepted")
    except ValueError:
        pass


def test_build_shadow_and_status() -> None:
    cfg = make_cfg("shadow", dux_trade=False, combo=False)
    j, d, c = make_journals("shadow")
    sb = sbm.build(cfg, j, d, None, "all", today=TODAY, now=mc.close_time(TODAY) + timedelta(hours=2),
                   with_status=False)
    r = rows_by_key(sb)
    assert "combo" not in r and r["dux"]["virtual"] and r["gap"]["virtual"]
    assert approx(r["dux"]["pnl_total"], 9999.0)                          # shadow: the virtual Dux book
    assert approx(r["all"]["pnl_total"], r["shorts_total"]["pnl_total"])
    assert sb["leader"] in (None, "gap", "dux")
    # status: after the close with nothing recorded today -> warn (journals only, no services)
    sb = sbm.build(cfg, j, d, None, "all", today=TODAY, now=mc.close_time(TODAY) + timedelta(hours=2))
    g = rows_by_key(sb)["gap"]
    assert g["status"]["status"] in ("warn", "bad") and "not run yet today" in g["status"]["reason"], g["status"]
    assert sb["status"]["status"] in ("warn", "bad")
    j.set("last_decision_day", TODAY.isoformat())
    j.set("last_reconcile_day", TODAY.isoformat())
    d.set("done:exit", TODAY.isoformat())
    d.set("done:reconcile", TODAY.isoformat())
    sb = sbm.build(cfg, j, d, None, "all", today=TODAY, now=mc.close_time(TODAY) + timedelta(hours=2))
    assert "not run yet" not in rows_by_key(sb)["gap"]["status"]["reason"]
    assert rows_by_key(sb)["dux"]["status"]["status"] == "ok", rows_by_key(sb)["dux"]["status"]
    svc = types.SimpleNamespace(state="error", problem="TWS gone")
    assert sbm.service_health(svc) == ("bad", "TWS gone")
    assert sbm.service_health(types.SimpleNamespace(state="disconnected", problem=""))[0] == "warn"
    assert sbm.service_health(None) == ("ok", "")


# ------------------------------------------------------------------------------------------------ daily check
def combo_payload(day: str, c) -> dict:
    d = date.fromisoformat(day)
    nxt = mc.next_trading_day(d)
    tdm, td_rem, dow = R.month_calendar(nxt, dc._month_days(nxt))
    spy, tlt = 0.02, -0.01
    hold = None if (R.p1_needs_mtd(tdm, td_rem) and False) else R.p1_signal(tdm, td_rem, spy - tlt)
    on2 = R.p2_signal(tdm)
    feats = {"ts_9_30": 0.9, "ts_30_90": 0.9, "ts_vel10": 0.0, "disloc1": 0.0}
    base = R.p3_base(feats)
    on3 = base and dow in (0, 2, 4)
    w = R.threep_weights(hold, on2, on3, 1.0, 1.0, c.p3_weight)
    nav = 100_000.0
    targets = {s: w[s] * c.threep_weight * nav for s in R.THREEP_SYMBOLS}
    s11w = list(R.s11_weights(True, False))
    return {"day": day, "session": nxt.isoformat(), "calendar": {"t_next": nxt.isoformat(), "tdm": tdm,
            "td_rem": td_rem, "dow": dow}, "nav": nav, "regt": {"scale": 1.0, "util_after": 0.5},
            "pillars": {"P1": {"spy_mtd": spy, "tlt_mtd": tlt, "rebal_diff": spy - tlt, "hold": hold},
                        "P2": {"on": on2}, "P3": dict(feats, base=base, on=on3), "weights": w},
            "targets": targets, "orders_planned": [],
            "golden": {"s11": {"ief_on": True, "gld_on": False, "weights": s11w, "ief_last": 100, "ief_sma": 95,
                               "gld_last": 180, "gld_sma": 190},
                       "event": "initial", "state": s11w, "pending": False},
            "quotes": {s: {"price": 10.0} for s in ("TQQQ", "VIX", "VIX9D", "VIX3M")}}


def test_recompute_combo() -> None:
    c = make_cfg().combo
    p = combo_payload("2026-11-05", c)
    assert dc.recompute_combo(p, c, None) == [], dc.recompute_combo(p, c, None)
    bad = json.loads(json.dumps(p))
    bad["pillars"]["P2"]["on"] = not p["pillars"]["P2"]["on"]
    assert any(m.startswith("P2") for m in dc.recompute_combo(bad, c, None))
    bad = json.loads(json.dumps(p))
    bad["calendar"]["tdm"] = 99
    assert any("calendar" in m for m in dc.recompute_combo(bad, c, None))
    bad = json.loads(json.dumps(p))
    bad["golden"]["state"] = [0.5, 0.5, 0.0]
    assert any("initial" in m for m in dc.recompute_combo(bad, c, None))
    # threep_dose = 0.35 recompute
    c_dose = make_cfg().combo
    c_dose.threep_dose = 0.35
    p_dose = combo_payload("2026-11-05", c_dose)
    d_dt = date.fromisoformat("2026-11-05")
    nxt_dt = mc.next_trading_day(d_dt)
    tdm, td_rem, dow = R.month_calendar(nxt_dt, dc._month_days(nxt_dt))
    w_dose = R.threep_dose_weights(p_dose["pillars"]["P1"]["hold"], p_dose["pillars"]["P2"]["on"],
                                   p_dose["pillars"]["P3"]["on"], 0.35)
    p_dose["pillars"]["weights"] = w_dose
    p_dose["targets"] = {s: w_dose[s] * 100_000.0 for s in R.THREEP_SYMBOLS}
    assert dc.recompute_combo(p_dose, c_dose, None) == [], dc.recompute_combo(p_dose, c_dose, None)
    # gap.short_edge_dial check when cc_enabled is True
    cfg_cc = make_cfg()
    cfg_cc.combo.cc_enabled = True
    cfg_cc.combo.golden_weight = 0.50
    cfg_cc.combo.cc_weight = 0.50
    j_cc, _, _ = make_journals("ccdial")
    cks_warn = dc.check_gap(cfg_cc, j_cc, None, "2026-11-05",
                            report_fn=lambda *a: {"edge": {"verdict": "watch", "text": "low"},
                                                  "execution": {"verdict": "ok"}})
    dial_w = next(x for x in cks_warn if x["name"] == "gap.short_edge_dial")
    assert dial_w["status"] == "warn" and "60/40 or 70/30" in dial_w["detail"], dial_w
    cks_ok = dc.check_gap(cfg_cc, j_cc, None, "2026-11-05",
                          report_fn=lambda *a: {"edge": {"verdict": "ok", "text": "good"},
                                                "execution": {"verdict": "ok"}})
    dial_ok = next(x for x in cks_ok if x["name"] == "gap.short_edge_dial")
    assert dial_ok["status"] == "ok", dial_ok


def test_daily_check_run() -> None:
    cfg = make_cfg()
    cfg.checks = ChecksSettings()
    j, d, c = make_journals("check")
    day = "2026-11-05"
    # nothing recorded for the day -> schedule bad
    res = dc.run_checks(cfg, j, d, c, day, report_fn=lambda *a: {"edge": {"verdict": "ok"},
                                                                  "execution": {"verdict": "early"}})
    names = {x["name"]: x for x in res["checks"]}
    assert names["schedule.gap"]["status"] == "bad" and names["combo.decision"]["status"] == "bad", names
    assert res["status"] == "bad" and res["counts"]["bad"] >= 2
    assert {r["key"] for r in res["scoreboard"]} >= {"gap", "dux", "combo"}
    # record the day -> schedule ok, combo recompute ok
    for k in ("decision", "reconcile"):
        j.set(f"last_{k}_day", day)
        c.set(f"done:{k}", day)
    for k in dc.DUX_LATE_STAGES + dc.DUX_ENTRY_STAGES:
        d.set(f"done:{k}", day)
    c.record_signals(day, combo_payload(day, cfg.combo))
    res = dc.run_checks(cfg, j, d, c, day, report_fn=lambda *a: {"edge": {"verdict": "watch", "text": "low"},
                                                                  "execution": {"verdict": "ok"}})
    names = {x["name"]: x for x in res["checks"]}
    assert names["schedule.gap"]["status"] == "ok" and names["schedule.dux"]["status"] == "ok", names
    assert names["schedule.combo"]["status"] == "ok" and names["combo.recompute"]["status"] == "ok", names
    assert names["gap.edge"]["status"] == "warn" and names["combo.ledger_vs_ibkr"]["status"] == "ok"
    assert names["data.cboe"]["status"] == "ok"
    assert names["dux.rules"]["status"] == "warn"            # the synthetic Dux trade has no rule trace
    # non-trading day
    res = dc.run_checks(cfg, j, d, c, "2026-11-07")
    assert res["checks"][0]["detail"] == "not a trading day"
    # report file: atomic write + pruning
    p = None
    for dd in ("2026-11-03", "2026-11-04", "2026-11-05"):
        p = dc.write_result(TMP / "dcdata", dict(res, day=dd), keep=2)
    files = sorted(x.name for x in (TMP / "dcdata" / "daily_checks").glob("*.json"))
    assert files == ["2026-11-04.json", "2026-11-05.json"], files
    assert json.loads(p.read_text())["day"] == "2026-11-05" and (p.stat().st_mode & 0o777) == 0o600
    try:
        dc.write_result(TMP / "dcdata", dict(res, day="../x"))
        raise AssertionError("bad day accepted")
    except ValueError:
        pass


def test_daily_check_includes_zab() -> None:
    """The daily check's scoreboard: with the ZAB journal it has a ZAB row and the total includes ZAB's P&L (it was
    built without that journal, so the daily file and push line left ZAB out)."""
    from trading_system.live.zab_journal import ZabJournal

    cfg = make_cfg()
    cfg.checks = ChecksSettings()
    cfg.zab.enabled, cfg.zab.trade = True, True
    j, d, c = make_journals("zabcheck")
    z = ZabJournal(TMP / "zab-zabcheck.db")
    tid = z.open_position("2026-11-05", "LONG", "TQQQ", "live", 100, 50.0, 0.05, "10:30")
    z.reduce_or_close_trade(tid, 100, 55.0, "moc_close", commission=10.0)          # +500 - 10
    day = "2026-11-05"
    without = {r["key"]: r for r in dc.run_checks(cfg, j, d, c, day)["scoreboard"]}
    assert "zab" not in without, set(without)
    rows = {r["key"]: r for r in dc.run_checks(cfg, j, d, c, day, zab_journal=z)["scoreboard"]}
    assert approx(rows["zab"]["pnl_total"], 490.0) and approx(rows["zab"]["pnl_today"], 490.0), rows["zab"]
    parts = rows["shorts_total"]["pnl_total"] + rows["zab"]["pnl_total"] + rows["combo"]["pnl_total"]
    assert approx(rows["all"]["pnl_total"], parts), (rows["all"]["pnl_total"], parts)
    assert "ZAB +$490" in dc.push_line({"status": "ok", "counts": {}, "scoreboard": list(rows.values())})
    # the in-service runner passes the journal on
    cfg.data_dir = str(TMP / "zabcheck-data")

    class N:
        async def send(self, *a, **k):
            pass

    run = dc.DailyCheckRunner(cfg, j, d, c, N(), zab_journal=z)
    res = asyncio.new_event_loop().run_until_complete(run.run_once(day))
    assert any(r["key"] == "zab" and approx(r["pnl_total"], 490.0) for r in res["scoreboard"]), res["scoreboard"]


def test_zscore_and_push() -> None:
    navs = [100_000 * (1.001 ** (i + 1)) for i in range(50)]
    z = dc.zscore(navs, 100_000, 0.001, 0.01)
    assert abs(z["z"]) < 1e-6 and z["n"] == 50 and dc.z_status(z["z"]) == "ok"
    navs = [100_000 * (0.99 ** (i + 1)) for i in range(25)]
    z = dc.zscore(navs, 100_000, 0.001, 0.01)
    assert z["z"] < dc.Z_BAD and dc.z_status(z["z"]) == "bad"
    assert dc.z_status(-2.5) == "warn" and dc.z_status(None) == "ok"
    res = {"status": "warn", "counts": {"ok": 5, "warn": 1, "bad": 0},
           "scoreboard": [{"key": "gap", "pnl_today": 120.4}, {"key": "dux", "pnl_today": -40},
                          {"key": "combo", "pnl_today": 0}, {"key": "all", "pnl_today": 80}]}
    line = dc.push_line(res)
    assert line == "Daily check \u26a0 1 warn | Gap +$120, Dux -$40, Golden+3P +$0", line
    res["status"], res["counts"] = "ok", {"ok": 6, "warn": 0, "bad": 0}
    assert dc.push_line(res).startswith("Daily check \u2713 all ok")
    sent = []

    class N:
        async def send(self, title, body, priority="default"):
            sent.append((title, body, priority))

    bad = dict(res, status="bad", counts={"ok": 4, "warn": 0, "bad": 1},
               checks=[{"name": "schedule.gap", "status": "bad", "detail": "not recorded"}])
    asyncio.run(dc.notify(N(), bad, push_daily=False))
    assert len(sent) == 1 and sent[0][2] == "high" and "schedule.gap" in sent[0][1], sent


def test_send_note() -> None:
    t, b = dc.clean_note("  Hello\x07  world ", "line1\r\nline2\x00\x1b")
    assert t == "Hello world" and b == "line1\nline2", (t, b)
    t, b = dc.clean_note("x" * 500, "y" * 10_000)
    assert len(t) == dc.NOTE_MAX_TITLE and len(b) == dc.NOTE_MAX_BODY and b.endswith("\u2026")
    for title, body in (("", "body"), ("title", "  \n ")):
        try:
            dc.clean_note(title, body)
            raise AssertionError("empty note accepted")
        except ValueError:
            pass
    sent = []

    class N:
        async def send(self, title, body, priority="default"):
            sent.append((title, body))

    asyncio.run(dc.send_note(N(), "Review", "all good"))
    assert sent == [("Review", "all good")]


def test_runner_due() -> None:
    cfg = make_cfg()
    cfg.checks = ChecksSettings()
    j, d, c = make_journals("runner")
    run = dc.DailyCheckRunner(cfg, j, d, c, None)
    close = mc.close_time(TODAY)
    after = close + timedelta(minutes=int(cfg.checks.check_minutes_after_close))
    assert not run.due(after - timedelta(minutes=1)) and run.due(after)
    j.set("daily_check_day", TODAY.isoformat())
    assert not run.due(after)
    sat = datetime(2026, 11, 7, 18, 0, tzinfo=mc.NY)
    assert not run.due(sat)
    sent = []

    class N:
        async def send(self, title, body, priority="default"):
            sent.append((title, body, priority))

    async def scenario():
        r = dc.DailyCheckRunner(cfg, j, d, c, N())
        res = await r.run_once("2026-11-05")
        task = asyncio.ensure_future(r.run())
        await asyncio.sleep(0.05)
        r.stop()
        await asyncio.wait_for(task, 2)
        return res

    res = asyncio.run(scenario())
    assert (cfg.data_path / "daily_checks" / "2026-11-05.json").exists()
    assert sent and sent[0][0] == "Daily check" and sent[0][1].startswith("Daily check"), sent
    assert res["status"] == "bad" and any(s[2] == "high" for s in sent)      # nothing recorded that day


def test_config_checks() -> None:
    from trading_system.live.config import _apply

    cfg = LiveConfig()
    assert cfg.checks.enabled and cfg.checks.check_minutes_after_close > 0
    for bad in ({"checks": {"no_such_key": 1}}, {"checks": {"check_minutes_after_close": -5}},
                {"checks": {"combo_exp_sd_daily": 0.0}}):
        try:
            c2 = LiveConfig()
            _apply(c2, bad)
            c2.validate()
            raise AssertionError(f"accepted {bad}")
        except (ValueError, TypeError):
            pass


# ------------------------------------------------------------------------------------------------ API
def test_api() -> None:
    try:
        import fastapi  # noqa: F401
        import httpx  # noqa: F401
        from fastapi.testclient import TestClient
    except Exception:
        print("  skip test_api (fastapi / httpx not installed)")
        return
    from trading_system.live.auth import AuthStore, hash_password
    from trading_system.live.web_server import create_app

    cfg = make_cfg(combo=False)
    j, d, _ = make_journals("api")
    svc = types.SimpleNamespace(journal=j, edge=None, state="running", problem="", paused=False)
    pw = "correct horse battery"
    app = create_app(svc, cfg, AuthStore(j, hash_password(pw)))
    cl = TestClient(app, base_url="https://localhost")
    assert cl.get("/api/scoreboard").status_code == 401
    r = cl.post("/api/login", json={"password": pw})
    assert r.status_code == 200, r.text
    r = cl.get("/api/scoreboard?period=mtd")
    assert r.status_code == 200, r.text
    assert r.json()["period"] == "mtd" and any(x["key"] == "gap" for x in r.json()["rows"])
    assert cl.get("/api/scoreboard?period=bogus").status_code == 400


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    order = ["test_trade_stats", "test_curve_stats", "test_round_trips", "test_periods", "test_build_paper",
             "test_build_shadow_and_status", "test_recompute_combo", "test_daily_check_run", "test_zscore_and_push",
             "test_send_note", "test_runner_due", "test_config_checks", "test_api"]
    tests.sort(key=lambda f: order.index(f.__name__) if f.__name__ in order else 99)
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except Exception as exc:          # report every failure, not just the first
            failed += 1
            import traceback

            traceback.print_exc()
            print(f"FAIL {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
