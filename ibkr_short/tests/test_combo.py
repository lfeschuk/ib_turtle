"""Tests for the Golden+3P combo bot (rules parity with the research, PCS, Reg-T guard, ledger, two-phase execution,
comparison, config, API and a backtest through the live service).
Runs with plain python (no TWS, no network, no Databento):  python3 tests/test_combo.py
Research data is read from local CSVs only; a test that needs a missing file is skipped.
On a machine without `tomli` (Python < 3.11 and no tomli installed) a tiny stub is injected so the config module
imports; nothing here parses TOML.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import math
import sys
import tempfile
import types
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

from trading_system.live import combo_rules as R  # noqa: E402
from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live.broker import FillInfo, role_for_ref  # noqa: E402
from trading_system.live.combo_broker import FakeComboBroker  # noqa: E402
from trading_system.live.combo_journal import ComboJournal  # noqa: E402
from trading_system.live.combo_service import ComboService  # noqa: E402
from trading_system.live.config import ComboSettings  # noqa: E402

CACHED = Path("/Users/lfesch/work_files/ibkr_kelly_3pillar/data/cached_closes.csv")
DICE = Path("/Users/lfesch/work_files/golden_80_20_vix30/data/dice_daily_1971_2025.csv")
ETFS = Path("/Users/lfesch/.gemini/jetski/brain/f22e8a08-b843-4576-972f-cf5f7478002c/scratch/g8020_etfs.csv")
# vectorized 60/60 reference (combo_margin.combine(0.6, 0.6, f_pcs)) on the same window, computed from local CSVs
REF_2021_2025 = {"pcs10": (40.19, -19.57), "pcs0": (37.78, -19.57)}
REF_2012_2025 = {"pcs10": (36.99, -20.60), "pcs0": (35.65, -19.57)}


# ----------------------------------------------------------------------------------------------------- helpers
def read_cols(path: Path):
    """CSV with a date first column -> (days, {column: [float | None]})."""
    with open(path, newline="") as fh:
        rd = csv.reader(fh)
        head = next(rd)
        cols = {h: [] for h in head[1:]}
        days = []
        for row in rd:
            if not row:
                continue
            days.append(row[0][:10])
            for i, h in enumerate(head[1:], start=1):
                v = row[i].strip() if i < len(row) else ""
                try:
                    x = float(v)
                except ValueError:
                    x = None
                cols[h].append(x if x is not None and math.isfinite(x) else None)
    return days, cols


class Notes:
    def __init__(self):
        self.sent = []

    async def send(self, title, body="", priority="default"):
        self.sent.append((title, body, priority))

    async def heartbeat(self, ok):
        return None


def combo_cfg(mode="paper", **kw):
    c = ComboSettings(enabled=True)
    for k, v in kw.items():
        setattr(c, k, v)
    return SimpleNamespace(mode=mode, combo=c, client_id=17)


def make_service(cfg, broker, journal, shorts_journal=None) -> ComboService:
    """Python 3.9 binds asyncio primitives to the current loop at creation: give each service a fresh loop."""
    asyncio.set_event_loop(asyncio.new_event_loop())
    svc = ComboService(cfg, broker, journal, Notes(), shorts_journal=shorts_journal)
    svc.ORDER_POLL_S = 0.0
    return svc


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def synth_days(start: date, end: date) -> list:
    out, d = [], start
    while d <= end:
        if mc.is_trading_day(d):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


SYN = {"TQQQ": (50.0, 0.002), "QQQ": (400.0, 0.0008), "IEF": (95.0, 0.0002), "GLD": (180.0, 0.0005),
       "SGOV": (100.0, 0.00015), "TMF": (6.0, 0.0), "TMV": (35.0, 0.0), "UGL": (80.0, 0.001), "SVIX": (20.0, 0.001),
       "SPY": (550.0, 0.0005), "TLT": (90.0, 0.0001), "VIXY": (40.0, -0.001), "VIX": (15.0, 0.0),
       "VIX9D": (14.0, 0.0), "VIX3M": (17.0, 0.0), "XSP": (600.0, 0.0004), "SPX": (6000.0, 0.0004)}


def synth_series(days: list, overrides: dict = None) -> dict:
    """Smooth up-trending ETFs (so S11 = IEF+GLD on and QQQ above its SMA200), flat VIX term structure."""
    out = {}
    for s, (p0, g) in SYN.items():
        flat = s in ("VIX", "VIX9D", "VIX3M")
        out[s] = [(d, p0 if flat else round(p0 * (1 + g) ** i * (1 + 0.003 * math.sin(i / 3.0)), 4))
                  for i, d in enumerate(days)]
    for s, by_day in (overrides or {}).items():
        out[s] = [(d, by_day.get(d, v)) for d, v in out[s]]
    return out


def at(day: str, hh: int, mm: int) -> datetime:
    return datetime.combine(date.fromisoformat(day), datetime.min.time()).replace(hour=hh, minute=mm, tzinfo=mc.NY)


DAYS = synth_days(date(2026, 1, 2), date(2026, 12, 31))   # 2026+: inside the NYSE holiday table; >200 days to DEC
DEC = "2026-11-04"          # Wednesday; session Thu 2026-11-05: tdm 4 -> P1 TMV, P2 UGL, P3 off (Thursday)


# ----------------------------------------------------------------------------------------------------- 1
def test_signal_parity_3p() -> None:
    if not CACHED.exists():
        print(f"3-Pillar parity skipped: {CACHED} missing")
        return
    days_all, cols = read_cols(CACHED)
    idx = [i for i, v in enumerate(cols["SPY"]) if v is not None]          # NYSE-only calendar (SPY rows)
    D = [days_all[i] for i in idx]

    def col(name):
        return [cols[name][i] for i in idx]

    spy, tlt, vix, v9, v3, vixy = (col(c) for c in ("SPY", "TLT", "^VIX", "^VIX9D", "^VIX3M", "VIXY"))
    n = len(D)
    months = [d[:7] for d in D]
    cnt, tdm = {}, []
    for m in months:
        cnt[m] = cnt.get(m, 0) + 1
        tdm.append(cnt[m])
    td_rem = [cnt[m] - t for m, t in zip(months, tdm)]
    dow = [date.fromisoformat(d).weekday() for d in D]

    def ok(*xs):
        return all(x is not None for x in xs)

    def mtd(c):     # groupby(month).transform((1+r).cumprod()-1) on NYSE-row pct_change (NaN kept, skipped in the product)
        out, prod, cur = [None] * n, 1.0, None
        for i in range(n):
            if months[i] != cur:
                cur, prod = months[i], 1.0
            r = (c[i] / c[i - 1] - 1.0) if i > 0 and ok(c[i], c[i - 1]) else None
            if r is not None:
                prod *= 1.0 + r
                out[i] = prod - 1.0
        return out

    def gt(a, b):
        return a is not None and a > b

    def lt(a, b):
        return a is not None and a < b

    sm, tm = mtd(spy), mtd(tlt)
    syms_h = {"SPY": spy, "TLT": tlt, "VIX": vix, "VIX3M": v3, "VIXY": vixy}
    syms_l = {"SPY": spy, "TLT": tlt, "VIX": vix, "VIX9D": v9, "VIX3M": v3, "VIXY": vixy}
    mism = {"P1": 0, "P2": 0, "P3": 0}
    examples, checked, on, first = [], 0, {"TMF": 0, "TMV": 0, "P2": 0, "P3": 0}, None
    for j in range(12, n):
        if not ("2012-01-01" <= D[j] <= "2026-11-04"):
            continue
        first = first or D[j]
        # ---- vectorized reference (audit_nomargin): features of t = j-1 decide session j
        rd = sm[j - 1] - tm[j - 1] if ok(sm[j - 1], tm[j - 1]) else None
        tmf = td_rem[j] <= 1 or (td_rem[j] <= 4 and gt(rd, 0))
        tmv = tdm[j] <= 7 and not tmf
        ref_p1 = "TMF" if tmf else ("TMV" if tmv else None)
        ref_p2 = tdm[j] <= 4
        t930 = v9[j - 1] / vix[j - 1] if ok(v9[j - 1], vix[j - 1]) else None
        t3090 = vix[j - 1] / v3[j - 1] if ok(vix[j - 1], v3[j - 1]) else None
        win = [vix[i] / v3[i] if ok(vix[i], v3[i]) else None for i in range(j - 10, j)]
        vel = win[-1] / (sum(win) / 10.0) if all(w is not None for w in win) else None
        dis = ((vixy[j - 1] / vixy[j - 2] - 1) - 0.48 * (vix[j - 1] / vix[j - 2] - 1)
               if ok(vixy[j - 1], vixy[j - 2], vix[j - 1], vix[j - 2]) else None)
        base = (((gt(dis, 0) and lt(t3090, 0.96) and lt(vel, 1.0)) or (lt(vel, 0.95) and lt(t3090, 1.0)))
                and lt(t930, 0.98))
        ref_p3 = bool(base and dow[j] in (0, 2, 4))
        # ---- live rules: history <= t-1, close[t] as the live value
        t = j - 1
        hist = {s: [(D[i], a[i]) for i in range(max(0, t - 45), t) if a[i] is not None] for s, a in syms_h.items()}
        live = {s: a[t] for s, a in syms_l.items() if a[t] is not None}
        k = t
        while k >= 0 and months[k] == months[t]:
            k -= 1
        res = R.threep_evaluate(D[t - 1], D[k], tdm[j], td_rem[j], dow[j], live, hist, 1.0, 1.0, 0.33, D[t - 9:t])
        got = (res["P1"]["hold"], res["P2"]["on"], bool(res["P3"]["on"]))
        checked += 1
        for name, a, b in (("P1", got[0], ref_p1), ("P2", got[1], ref_p2), ("P3", got[2], ref_p3)):
            if a != b:
                mism[name] += 1
                if len(examples) < 5:
                    examples.append((D[j], name, a, b))
        on["TMF"] += ref_p1 == "TMF"
        on["TMV"] += ref_p1 == "TMV"
        on["P2"] += ref_p2
        on["P3"] += ref_p3
    print(f"3-Pillar signal parity: {checked} sessions {first}..2026-11-04, "
          f"mismatches P1 {mism['P1']} / P2 {mism['P2']} / P3 {mism['P3']}; holding days "
          f"TMF {on['TMF']}, TMV {on['TMV']}, UGL {on['P2']}, SVIX {on['P3']}")
    assert checked > 3000 and sum(mism.values()) == 0, (mism, examples)


# ----------------------------------------------------------------------------------------------------- 2
def test_golden_parity() -> None:
    if not DICE.exists():
        print(f"Golden parity skipped: {DICE} missing")
        return
    days, c = read_cols(DICE)
    n = len(days)

    def z(x):
        return 0.0 if x is None else x

    ndx_tr = [(a + max(b, 0.0)) if (a is not None and b is not None) else 0.0 for a, b in zip(c["ndx"], c["ndx_inc"])]
    rf = [z(x) for x in c["rf"]]
    itt = [z(x) for x in c["itt"]]
    gld = [z(x) for x in c["gld"]]
    tq = [max(-0.95, 3 * ndx_tr[i] - 2 * (rf[i] + 0.005 / 252) - 0.0095 / 252) - 0.045 / 252 for i in range(n)]

    def px(r):
        out, p = [], 1.0
        for x in r:
            p *= 1.0 + x
            out.append(p)
        return out

    P_ndx, P_itt, P_gld = px(ndx_tr), px(itt), px(gld)
    years = [d[:4] for d in days]
    mstart = [True] + [days[i][:7] != days[i - 1][:7] for i in range(1, n)]

    # ---- reference: g8020_core (sma_on with shift(1), fillna(True); monthly ffill; sim R1_28, f_pcs = 0)
    def sma_on(p, mult=1.0, first=True):
        out = [first] * n
        for k in range(1, n):
            if k - 1 >= 199:
                m = sum(p[k - 200:k]) / 200.0
                out[k] = p[k - 1] > mult * m
            else:
                out[k] = False
        return out

    def monthly(sig):
        out, cur = [True] * n, True
        for k in range(n):
            if mstart[k]:
                cur = sig[k]
            out[k] = cur
        return out

    IEF_ON, GLD_ON = monthly(sma_on(P_itt)), monthly(sma_on(P_gld))
    up, up103 = sma_on(P_ndx), sma_on(P_ndx, 1.03, first=False)
    sw = R.s11_weights
    off = [k for k in range(n) if "1990" <= years[k] <= "2025"]
    cnt_ref = {"trim": 0, "year_reset": 0, "year_pending": 0, "reload": 0, "s11_switch": 0}

    def ret_step(T, I, G, B, k):
        T *= 1 + tq[k]
        I *= 1 + itt[k]
        G *= 1 + gld[k]
        B = B * (1 + rf[k]) if B >= 0 else B * (1 + rf[k] + 0.015 / 252)
        return T, I, G, B

    st0 = sw(IEF_ON[off[0]], GLD_ON[off[0]])
    T, I, G, B = 0.2, 0.8 * st0[0], 0.8 * st0[1], 0.8 * st0[2]
    state, pending = st0, False
    eq_ref = [1.0]
    for t in range(1, len(off)):
        k = off[t]
        nav = T + I + G + B
        st = sw(IEF_ON[k], GLD_ON[k])
        if T / nav > 0.28:
            T = 0.2 * nav
            I, G, B = ((nav - T) * w for w in st)
            state, pending = st, False
            cnt_ref["trim"] += 1
        elif years[k] != years[k - 1]:
            if T > 0.2 * nav or up[k]:
                T, pending = 0.2 * nav, False
                cnt_ref["year_reset"] += 1
            else:
                pending = True
                cnt_ref["year_pending"] += 1
            I, G, B = ((nav - T) * w for w in st)
            state = st
        elif pending and up103[k]:
            T = 0.2 * nav
            I, G, B = ((nav - T) * w for w in st)
            state, pending = st, False
            cnt_ref["reload"] += 1
        elif st != state:
            tot = I + G + B
            I, G, B = (tot * w for w in st)
            state = st
            cnt_ref["s11_switch"] += 1
        T, I, G, B = ret_step(T, I, G, B, k)
        eq_ref.append(max(T + I + G + B, 1e-9))

    # ---- live rules on the synthetic prices (QQQ proxy = NDX TR, IEF = itt, GLD = gld, SGOV = rf)
    def s11_at(k):
        st = R.s11_state(P_itt[k - 200:k], P_gld[k - 200:k]) if k >= 200 else None
        if st is not None:
            return tuple(st["weights"])
        return sw(k == 0, k == 0)

    cur_state = sw(True, True)
    month_state = {}
    for k in range(n):
        if mstart[k]:
            cur_state = s11_at(k)
        month_state[k] = cur_state
    st0 = month_state[off[0]]
    T, I, G, B = R.golden_initial(1.0, st0, 0.2)
    state, pending = st0, False
    cnt = {key: 0 for key in cnt_ref}
    eq = [1.0]
    for t in range(1, len(off)):
        k = off[t]
        win = P_ndx[k - 200:k] if k >= 200 else []
        res = R.golden_step(T, I, G, B, state, pending, month_state[k], years[k] != years[k - 1],
                            R.above_sma(win, 200) if win else None, R.above_sma(win, 200, 1.03) if win else None,
                            0.20, 0.28, "R1")
        if res["event"]:
            cnt[res["event"]] += 1
        T, I, G, B, state, pending = res["T"], res["I"], res["G"], res["B"], res["state"], res["pending"]
        T, I, G, B = ret_step(T, I, G, B, k)
        eq.append(max(T + I + G + B, 1e-9))
    rel = max(abs(a / b - 1.0) for a, b in zip(eq, eq_ref))
    yrs = len(eq) / 252.0
    print(f"Golden parity 1990-2025: {len(eq)} days, max rel diff {rel:.1e}, final ${eq[-1]:.2f} vs ref "
          f"${eq_ref[-1]:.2f} (CAGR {(eq[-1] ** (1 / yrs) - 1) * 100:.2f}%), events {cnt} vs ref {cnt_ref}")
    assert rel < 1e-6 and cnt == cnt_ref, (rel, cnt, cnt_ref)


# ----------------------------------------------------------------------------------------------------- 3
def _ref_pcs(S, V, T, r, q, d_short=0.30, d_long=0.10, cost_frac=0.02):
    """Transcription of g8020_pcs.py strike / credit formulas."""
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))  # noqa: E731

    def bs_put(K, v):
        d1 = (math.log(S / K) + (r - q + 0.5 * v * v) * T) / (v * math.sqrt(T))
        return K * math.exp(-r * T) * N(-(d1 - v * math.sqrt(T))) - S * math.exp(-q * T) * N(-d1)

    def delta(K, v):
        return -math.exp(-q * T) * N(-(math.log(S / K) + (r - q + 0.5 * v * v) * T) / (v * math.sqrt(T)))

    def k_for(v, tgt):
        lo, hi = S * 0.3, S * 1.2
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if abs(delta(mid, v)) > tgt:
                hi = mid
            else:
                lo = mid
        return 0.5 * (lo + hi)

    vs, vl = (0.923 + 0.0018 * V) * V / 100, (1.24 - 0.0005 * V) * V / 100
    ks, kl = k_for(vs, d_short), k_for(vl, d_long)
    return ks, kl, (bs_put(ks, vs) - bs_put(kl, vl)) * (1 - cost_frac)


def test_pcs(tmp: Path) -> None:
    S, V, T = 500.0, 35.0, 30 / 365.0
    ks, kl, credit = _ref_pcs(S, V, T, 0.04, 0.013)
    p = R.pcs_plan(S, V, T, r=0.04, q=0.013, step=None)
    assert abs(p["ks"] - ks) < 1e-9 and abs(p["kl"] - kl) < 1e-9 and abs(p["credit"] - credit) < 1e-9, (p, ks, kl)
    assert abs(p["delta_short"] + 0.30) < 1e-6 and abs(p["delta_long"] + 0.10) < 1e-6
    pr = R.pcs_plan(S, V, T, r=0.04, q=0.013)            # XSP $1 strikes
    assert pr["ks"] == round(ks) and pr["kl"] == round(kl)
    print(f"PCS model (S 500, VIX 35, 30 DTE): short {ks:.2f} / long {kl:.2f}, width {ks - kl:.2f}, "
          f"credit {credit:.3f} ({credit / (ks - kl):.1%} of width); rounded {pr['ks']:g}/{pr['kl']:g}")
    # sizing: $100k NAV, Golden 0.6 -> $60k, 10% risk -> $6,000 budget; XSP multiplier 100
    budget = 0.10 * 0.6 * 100_000
    assert abs(budget - 6000.0) < 1e-9
    n = R.pcs_contracts(budget, pr["width"], pr["credit"])
    assert n == math.floor(budget / ((pr["width"] - pr["credit"]) * 100.0)) and n >= 1, n
    assert n * (pr["width"] - pr["credit"]) * 100 <= budget
    assert R.pcs_contracts(budget, pr["width"], pr["credit"], multiplier=10.0) >= 10 * n   # the old x10 bug
    assert R.pcs_contracts(1000.0, pr["width"], pr["credit"]) == 0                          # too small
    # settlement payoff
    assert R.pcs_payoff(450.0, 480.0, 440.0) == 30.0 and R.pcs_payoff(500.0, 480.0, 440.0) == 0.0
    assert R.pcs_payoff(430.0, 480.0, 440.0) == 40.0
    assert R.pcs_spread_value(430.0, 480.0, 440.0, 0.0, 0.04, 0.013, 30.0) == 40.0

    # through the service: VIX closed at 35 yesterday -> virtual spread sized off the Golden sleeve
    prev = [d for d in DAYS if d < DEC][-1]
    series = synth_series(DAYS, {"VIX": {prev: 35.0, DEC: 35.0}})
    for cap, label in ((100_000.0, "ok"), (5_000.0, "small")):
        fb = FakeComboBroker(series, calendar_days=DAYS)
        fb.set_now(at(DEC, 15, 46))
        j = ComboJournal(tmp / f"combo-pcs-{label}.db")
        svc = make_service(combo_cfg(trade=False, initial_capital=cap), fb, j)
        run(svc.stage_decision(DEC))
        info = j.last_signals()["pcs"]
        S0 = fb.close_on("XSP", DEC)
        exp = R.synthetic_expiry(date.fromisoformat(DEC), fb.is_trading_day)
        plan = R.pcs_plan(S0, 35.0, (exp - date.fromisoformat(DEC)).days / 365.0, r=0.04)
        g_total = sum(j.last_signals()["golden"]["targets"].values())
        n_exp = R.pcs_contracts(0.10 * g_total, plan["width"], plan["credit"])
        if label == "ok":
            rows = j.pcs_rows(status="open")
            assert n_exp >= 1 and len(rows) == 1 and rows[0]["contracts"] == n_exp and rows[0]["source"] == "virtual", (
                info, rows, n_exp)
            assert rows[0]["max_risk"] <= 0.10 * g_total + 1e-6 if "max_risk" in rows[0] else True
            # settle at expiry below the long strike -> max loss on the virtual book only (cash untouched)
            cash0 = j.cash()
            fb.series["XSP"][0].append(exp.isoformat()) if exp.isoformat() not in fb.series["XSP"][0] else None
            svc._pcs_mark(exp.isoformat(), {"XSP": {"price": rows[0]["k_long"] - 5.0}})
            closed = j.pcs_rows(status="closed")[0]
            loss = (closed["credit"] - closed["width"]) * 100.0 * closed["contracts"]
            assert abs(closed["pnl"] - loss) < 1e-6 and abs(j.cash() - cash0) < 1e-9, closed
            print(f"PCS service: {n_exp}x {plan['ks']:g}/{plan['kl']:g}P on ${g_total:,.0f} Golden "
                  f"(budget ${0.10 * g_total:,.0f}); settles at max loss ${-loss:,.0f}")
        else:
            assert n_exp == 0 and info["action"].startswith("too small") and not j.pcs_rows(), info
    print("PCS pricing, x100 sizing, payoff, too-small ok")


# ----------------------------------------------------------------------------------------------------- 4
def test_regt_guard() -> None:
    # the margin table of the research stack: 75% on 3x ETFs, 50% on the 2x / inverse-VIX / plain ETFs and on stocks
    assert R.REGT_RATE == {"TQQQ": 0.75, "TMF": 0.75, "TMV": 0.75, "UGL": 0.5, "SVIX": 0.5, "IEF": 0.5, "GLD": 0.5,
                           "SGOV": 0.5}
    assert abs(R.regt_requirement({"TQQQ": 100.0, "TMF": 100.0, "TMV": 100.0, "UGL": 100.0, "SVIX": 100.0,
                                   "IEF": 100.0, "NVDA": 100.0}) - 425.0) < 1e-9
    targets = {"TQQQ": 12_000.0, "IEF": 24_000.0, "GLD": 24_000.0, "SGOV": 0.0,
               "TMF": 0.0, "TMV": 40_000.0, "UGL": 40_000.0, "SVIX": 30_000.0}      # Reg-T 33k + 65k > 95k
    for pcs in (0.0, 6_000.0):
        r = R.regt_scale_3p(targets, 100_000.0, 0.95, pcs)
        for s in R.GOLDEN_SYMBOLS:
            assert r["targets"][s] == targets[s]
        assert r["scale"] < 1.0 and r["util_after"] <= 0.95 + 1e-12, r
        assert abs(r["util_after"] - 0.95) < 1e-9
        for s in R.THREEP_SYMBOLS:
            assert abs(r["targets"][s] - targets[s] * r["scale"]) < 1e-9
    small = dict(targets, TMV=0.0, UGL=10_000.0, SVIX=0.0)
    r = R.regt_scale_3p(small, 100_000.0, 0.95)
    assert r["scale"] == 1.0 and r["targets"] == small
    print("Reg-T guard ok (3-Pillar scaled only, util <= 0.95)")


# ----------------------------------------------------------------------------------------------------- 5
def test_ledger(tmp: Path) -> None:
    j = ComboJournal(tmp / "combo-paper.db")
    j.cash_flow("2026-11-02", "deposit", 100_000.0, "initial")
    assert j.book_fill("v1", "2026-11-02", "IEF", "golden", "BUY", 100, 95.0, 0.0, "virtual")
    assert not j.book_fill("v1", "2026-11-02", "IEF", "golden", "BUY", 100, 95.0, 0.0, "virtual")   # once only
    assert j.book_fill("v2", "2026-11-03", "IEF", "golden", "SELL", 40, 96.0, 0.0, "virtual")
    assert abs(j.shares()["IEF"] - 60) < 1e-9 and abs(j.positions()["IEF"]["avg_cost"] - 95.0) < 1e-9
    assert abs(j.cash() - (100_000 - 9_500 + 3_840)) < 1e-6
    # virtual service day: no orders reach the broker, fills are virtual, ledger = cash + shares x price
    fb = FakeComboBroker(synth_series(DAYS), calendar_days=DAYS)
    fb.set_now(at(DEC, 15, 46))
    vj = ComboJournal(tmp / "combo-virtual.db")
    svc = make_service(combo_cfg(trade=False), fb, vj)
    res = run(svc.stage_decision(DEC))
    sig = vj.last_signals()
    assert not fb.orders and res["orders"] > 0 and all(f["source"] == "virtual" for f in vj.fills()), res
    assert res["p1"] == "TMV" and res["p2"] and not res["p3"] and res["golden"] == "initial", res
    assert set(vj.shares()) >= {"TQQQ", "IEF", "GLD", "TMV", "UGL"}
    # Reg-T of the 60/60 book: 9k TQQQ + 24k IEF/GLD + 22.5k TMV + 15k UGL = 70.5% < 95% -> 3-Pillar is not scaled
    assert sig["regt"]["scale"] == 1.0 and abs(sig["regt"]["util_after"] - 0.705) < 1e-9, sig["regt"]
    assert vj.cash() < 0                         # 60/60 -> 1.2x gross: margin loan
    # interest: 3 calendar days on negative cash at the margin rate, then the equity snapshot
    vj.set("interest_day", "2026-11-01")
    cash0 = vj.cash()
    fb.set_now(at(DEC, 16, 20))
    run(svc.stage_reconcile(DEC))
    intr = [r for r in vj.cash_rows(20) if r["kind"] == "interest"]
    assert len(intr) == 1 and abs(intr[0]["amount"] - cash0 * 0.06 * 3 / 365) < 1e-6, intr
    eq = vj.equity()[-1]
    mv = sum(sh * fb.close_on(s, DEC) for s, sh in vj.shares().items())
    assert eq["day"] == DEC and abs(eq["nav"] - (vj.cash() + mv)) < 1e-6, (eq, mv)
    pj = ComboJournal(tmp / "combo-cash.db")
    psvc = make_service(combo_cfg(trade=False), fb, pj)
    psvc._ensure_capital(DEC)
    pj.set("interest_day", "2026-11-01")
    run(psvc.stage_reconcile(DEC))
    intr = [r for r in pj.cash_rows(20) if r["kind"] == "interest"]
    assert abs(intr[0]["amount"] - 100_000 * 0.04 * 3 / 365) < 1e-6, intr
    # separation: own DB file, cb-* refs map to combo-* roles that the other bots ignore
    assert role_for_ref("cb-golden-TQQQ") == "combo-golden" and role_for_ref("cb-3p-SVIX") == "combo-3p"
    assert role_for_ref("cb-pcs-XSP") == "combo-pcs" and not role_for_ref("cb-golden-TQQQ").startswith("dux-")
    try:
        from trading_system.live import main as live_main

        stub = SimpleNamespace(mode="paper", data_path=tmp / "data")
        assert live_main._combo_journal(stub).path.name == "combo-paper.db"
        assert (tmp / "data" / "combo-paper.db").exists() and not (tmp / "data" / "gapshort-paper.db").exists()
    except (ModuleNotFoundError, AttributeError) as exc:     # main imports auth (hashlib.scrypt) at module level
        print(f"journal file-name check skipped: {exc}")
    fills = [FillInfo("C1", "TQQQ", "BOT", 10, 50.0, "2026-11-04", "combo-golden", 1.0),
             FillInfo("C2", "TMV", "SLD", 10, 35.0, "2026-11-04", "combo-3p", 1.0)]
    try:
        from trading_system.live.dux_broker import DuxBroker

        async def ft():
            return fills

        assert run(DuxBroker.dux_fills_today(SimpleNamespace(fills_today=ft))) == []
    except ModuleNotFoundError as exc:
        print(f"Dux fill filter check skipped: {exc}")
    try:
        from trading_system.live.config import LiveConfig
        from trading_system.live.journal import Journal
        from trading_system.live.service import BotService

        class B:
            async def fills_today(self):
                return fills

        gj = Journal(tmp / "gapshort-paper.db")
        gj.record_entry_fill("TMV", "2026-11-03", 35.0, 50, {"notional": 1750})
        gs = BotService(LiveConfig(mode="paper"), B(), gj, Notes(), None)
        asyncio.set_event_loop(asyncio.new_event_loop())
        run(gs._sync_fills())
        t = gj.open_trades()
        assert len(t) == 1 and t[0]["shares"] == 50 and not gj.fill_seen("C1") and not gj.fill_seen("C2")
    except ModuleNotFoundError as exc:
        print(f"gap-short combo-fill check skipped: {exc}")
    print("ledger ok: virtual fills, interest on -/+ cash, equity snapshot, separate DB, other bots ignore cb-* fills")


# ----------------------------------------------------------------------------------------------------- 6
def test_two_phase(tmp: Path) -> None:
    # drift band / exits / forced events (pure)
    o = R.plan_orders({"IEF": 100}, {"IEF": 100.0}, {"IEF": 10_500.0}, 100_000.0, 300.0, 0.02)
    assert o == []                                                       # $500 < max($300, 2% NAV)
    o = R.plan_orders({"IEF": 100}, {"IEF": 100.0}, {"IEF": 10_500.0}, 100_000.0, 300.0, 0.02, forced=("IEF",))
    assert o and o[0]["reason"] == "event" and o[0]["qty"] == 5
    o = R.plan_orders({"SVIX": 1}, {"SVIX": 20.0}, {"SVIX": 0.0}, 100_000.0, 300.0, 0.02)
    assert o and o[0]["action"] == "SELL" and o[0]["qty"] == 1 and o[0]["reason"] == "exit"
    o = R.plan_orders({"IEF": 0, "TMV": 100}, {"IEF": 100.0, "TMV": 35.0}, {"IEF": 20_000.0, "TMV": 0.0}, 100_000.0)
    assert [x["action"] for x in o] == ["SELL", "BUY"]
    clamped, f = R.clamp_buys([{"action": "BUY", "qty": 100, "price": 100.0}, {"action": "SELL", "qty": 5, "price": 1.0}],
                              5_000.0)
    assert f == 0.5 and clamped[0]["qty"] == 50 and clamped[1]["qty"] == 5

    series = synth_series(DAYS)
    prev = [d for d in DAYS if d < DEC][-1]

    def setup(name, funds=None):
        fb = FakeComboBroker(series, calendar_days=DAYS, funds=funds)
        fb.connected = True
        fb.set_now(at(DEC, 15, 46))
        j = ComboJournal(tmp / name)
        svc = make_service(combo_cfg(trade=True), fb, j)
        svc._ensure_capital(prev)
        return fb, j, svc

    # (a) real orders: SELL phase first, spread guard, full exit of a held 3P name
    fb, j, svc = setup("combo-real.db")
    j.book_fill("seed", prev, "SVIX", "3p", "BUY", 100, fb.close_on("SVIX", prev), 0.0, "real")
    fb.account_positions["SVIX"] = 100
    fb.symbol_spread["UGL"] = 200.0
    res = run(svc.stage_decision(DEC))
    acts = [x["action"] for x in fb.orders]
    assert fb.orders[0]["symbol"] == "SVIX" and acts[0] == "SELL" and fb.orders[0]["qty"] == 100, fb.orders
    assert acts == sorted(acts, key=lambda a: a != "SELL"), acts                   # every SELL before every BUY
    assert all(x["ref"].startswith("cb-") for x in fb.orders) and not any(x["symbol"] == "UGL" for x in fb.orders)
    sig = j.last_signals()
    assert any("UGL" in p and "spread" in p for p in sig["problems"]), sig["problems"]
    sh = j.shares()
    assert sh.get("SVIX", 0) == 0 and sh.get("UGL", 0) == 0
    t_tq = sig["targets"]["TQQQ"]
    assert sh["TQQQ"] == math.floor(t_tq / ((fb.close_on("TQQQ", DEC) * (1 - 2e-4) + fb.close_on("TQQQ", DEC) * (1 + 2e-4)) / 2) + 1e-9)
    assert all(fb.account_positions.get(s, 0) == sh.get(s, 0) for s in R.ALL_SYMBOLS), (fb.account_positions, sh)
    assert res["filled"] == res["orders"] and j.get("real_since") == DEC
    # BUY limits are marketable: ask x (1 + 15 bps)
    b = next(x for x in fb.orders if x["action"] == "BUY")
    ask = fb.close_on(b["symbol"], DEC) * (1 + 2e-4)
    assert abs(b["limit"] - ask * 1.0015) < 1e-6
    # (d) flatten in regular hours: sells everything, pauses
    fb.set_now(at("2026-11-05", 11, 0))
    held = [s for s, q in j.shares().items() if q > 0]
    n = run(svc.flatten())
    assert n == len(held) and svc.paused and all(q == 0 for q in j.shares().values()), (n, j.shares())
    assert all(fb.account_positions.get(s, 0) == 0 for s in held)
    # flatten outside regular hours: paused, nothing sent
    fb2, j2, svc2 = setup("combo-flat-night.db")
    run(svc2.stage_decision(DEC))
    k = len(fb2.orders)
    fb2.set_now(at("2026-11-05", 20, 0))
    assert run(svc2.flatten()) == 0 and len(fb2.orders) == k and svc2.paused

    # (b) BUY clamp: the initial margin the BUYs need (dollar value x REGT_RATE) fits AvailableFunds - 5% NLV buffer
    fb, j, svc = setup("combo-clamp.db", funds={"NetLiquidation": 100_000.0, "AvailableFunds": 30_000.0,
                                                "ExcessLiquidity": 30_000.0})
    run(svc.stage_decision(DEC))
    buys = [x for x in fb.orders if x["action"] == "BUY"]
    spent = sum(x["qty"] * fb.close_on(x["symbol"], DEC) * R.REGT_RATE.get(x["symbol"], 0.5) for x in buys)
    assert buys and spent <= 25_000.0 + 1e-6 and spent > 20_000.0, spent
    assert any("BUYs scaled" in e["message"] for e in j.events(50))
    m_clamped, m_f = R.clamp_buys([{"action": "BUY", "symbol": "TQQQ", "qty": 100, "price": 100.0},
                                   {"action": "BUY", "symbol": "IEF", "qty": 100, "price": 100.0}], 6_250.0, R.REGT_RATE)
    assert m_f == 0.5 and [x["qty"] for x in m_clamped] == [50, 50]      # margin need 7,500 + 5,000 vs 6,250

    # (c) pause: signals only
    fb, j, svc = setup("combo-paused.db")
    run(svc.pause())
    res = run(svc.stage_decision(DEC))
    assert not fb.orders and res["orders"] == 0 and j.last_signals()["note"].startswith("paused")
    assert not j.get_json("golden", {})              # Golden state does not advance while paused
    # read-only broker (shadow): orders raise and are journaled as errors, never sent
    fb, j, svc = setup("combo-ro.db")
    fb.readonly = True
    run(svc.stage_decision(DEC))
    assert not fb.orders and all(o["status"] == "error" for o in j.orders())
    print(f"two-phase execution ok: {len(acts)} orders SELL-first, spread guard, exits, clamp: margin ${spent:,.0f} "
          f"<= $25,000, pause, flatten")


# ----------------------------------------------------------------------------------------------------- 7
def test_compare(tmp: Path) -> None:
    days = ["2025-12-30", "2025-12-31", "2026-01-02", "2026-01-05"]
    shorts = list(zip(days, [200.0, 220.0, 198.0, 240.0]))
    combo = list(zip(days, [50.0, 55.0, 49.5, 60.0], [50.0, 56.0, 50.0, 61.0]))
    r = R.compare_curves(shorts, combo)
    assert r["ok"] and r["days"] == days
    assert [round(x, 6) for x in r["shorts"]] == [100_000.0, 110_000.0, 99_000.0, 120_000.0]
    assert [round(x, 6) for x in r["combo"]] == [100_000.0, 110_000.0, 99_000.0, 120_000.0]
    assert abs(r["combined"][-1] - 240_000.0) < 1e-6
    st = r["stats"]["shorts"]
    assert abs(st["max_dd"] - (-0.1)) < 1e-12 and abs(st["yearly"]["2025"] - 0.10) < 1e-12
    assert abs(st["yearly"]["2026"] - (120 / 110 - 1)) < 1e-12 and abs(st["total_return"] - 0.2) < 1e-12
    assert abs(r["correlation"] - 1.0) < 1e-12
    anti = R.compare_curves(shorts, list(zip(days, [100.0, 90.0, 99.0, 81.0])))
    assert anti["correlation"] < -0.9
    # gaps are forward-filled; shorts before the combo's first day are cut
    r = R.compare_curves([("2025-12-29", 1.0)] + shorts[:2] + shorts[3:], combo)
    assert r["days"] == days and abs(r["shorts"][2] - 110_000.0) < 1e-6
    # real combo orders in the shared account: the combo P&L is backed out of the shorts NLV curve
    j = ComboJournal(tmp / "combo-cmp.db")
    for d, v in zip(days, [100_000.0, 101_000.0, 99_000.0, 103_000.0]):
        j.record_equity(d, v, 0.0, 0.0, 0.0, 0.0, 0.0, v)
    j.set("real_since", "2026-01-02")
    sj = SimpleNamespace(equity=lambda limit=100000: [{"day": d, "nlv": 500_000.0 + x} for d, x in
                                                      zip(days, [0.0, 0.0, -2_000.0, 2_000.0])])
    fb = FakeComboBroker(synth_series(DAYS), calendar_days=DAYS)
    svc = make_service(combo_cfg(), fb, j, shorts_journal=sj)
    c = svc.compare()
    assert c["shorts_adjusted_from"] == "2026-01-02" and all(abs(x - 100_000.0) < 1e-6 for x in c["shorts"]), c["shorts"]
    print("compare ok: normalisation, yearly returns, max DD, correlation, ffill, combo P&L backed out of NLV")


# ----------------------------------------------------------------------------------------------------- 8
def test_config_validation() -> None:
    from trading_system.live.config import LiveConfig, _apply

    cfg = LiveConfig()
    assert cfg.combo.enabled is False and cfg.combo.trade is False and cfg.combo.pcs_trade is False
    assert cfg.combo.client_id_offset != cfg.dux.client_id_offset and cfg.combo.initial_capital == 100_000.0
    cfg.validate()
    _apply(cfg, {"combo": {"enabled": True, "golden_weight": 0.5, "threep_weight": 0.5}})
    cfg.validate()
    assert cfg.combo.enabled and cfg.combo.golden_weight == 0.5
    try:
        _apply(LiveConfig(), {"combo": {"no_such_key": 1}})
        raise AssertionError("unknown combo key accepted")
    except ValueError:
        pass
    bad = (("golden_weight", 1.5), ("threep_weight", -0.1), ("tq_cap", 0.15), ("reload_mode", "R2"),
           ("client_id_offset", 1), ("client_id_offset", 0), ("pcs_risk_pct", 0.5), ("regt_max_util", 1.2),
           ("decision_minutes_before_close", 2), ("max_spread_bps", 0.0), ("initial_capital", 0.0),
           ("pcs_vix_threshold", 5.0))
    for name, value in bad:
        cfg = LiveConfig()
        setattr(cfg.combo, name, value)
        try:
            cfg.validate()
        except ValueError:
            continue
        raise AssertionError(f"combo.{name}={value!r} accepted")
    print("combo config validation ok (disabled by default)")


# ----------------------------------------------------------------------------------------------------- 9
def test_combo_api(tmp: Path) -> None:
    from fastapi.testclient import TestClient

    from trading_system.live.auth import CSRF_COOKIE, AuthStore, hash_password
    from trading_system.live.config import LiveConfig
    from trading_system.live.journal import Journal
    from trading_system.live.service import BotService
    from trading_system.live.web_server import create_app

    fb = FakeComboBroker(synth_series(DAYS), calendar_days=DAYS)
    fb.set_now(at(DEC, 15, 46))
    cj = ComboJournal(tmp / "combo-api.db")
    j = Journal(tmp / "gs-api.db")
    svc = make_service(combo_cfg(trade=False), fb, cj, shorts_journal=j)
    run(svc.stage_decision(DEC))
    fb.set_now(at(DEC, 16, 20))
    run(svc.stage_reconcile(DEC))
    gs = BotService(LiveConfig(mode="paper"), fb, j, Notes(), None)
    pw = "correct horse battery staple"
    app = create_app(gs, LiveConfig(mode="paper"), AuthStore(j, hash_password(pw)), combo_service=svc)
    c = TestClient(app, base_url="https://testserver")
    c.get("/")
    csrf = c.cookies.get(CSRF_COOKIE)
    assert c.get("/api/combo/status").status_code == 401
    assert c.get("/api/compare").status_code == 401
    assert c.post("/api/login", json={"password": pw}, headers={"X-CSRF-Token": csrf}).status_code == 200
    csrf = c.cookies.get(CSRF_COOKIE)
    s = c.get("/api/combo/status").json()
    assert s["enabled"] and s["ledger"]["nav"] > 0, s
    assert c.get("/api/compare").status_code == 200
    assert c.post("/api/combo/pause").status_code == 403
    assert c.post("/api/combo/pause", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert c.get("/api/combo/status").json()["paused"] is True
    print("combo API ok")


# ----------------------------------------------------------------------------------------------------- 10
def _cagr(rows, start_value):
    d0 = date.fromisoformat(rows[0][0]) - timedelta(days=1)
    yrs = (date.fromisoformat(rows[-1][0]) - d0).days / 365.25
    return ((rows[-1][1] / start_value) ** (1 / yrs) - 1) * 100


def _maxdd(vals):
    peak, m = -1e300, 0.0
    for v in vals:
        peak = max(peak, v)
        m = min(m, v / peak - 1)
    return m * 100


def test_backtest_smoke(tmp: Path) -> None:
    if not (CACHED.exists() and ETFS.exists()):
        print("backtest smoke test skipped: local CSVs missing")
        return
    d1, c1 = read_cols(CACHED)
    d2, c2 = read_cols(ETFS)
    cal = [d for d, v in zip(d1, c1["SPY"]) if v is not None and "2020-01-02" <= d <= "2026-11-04"]
    calset = set(cal)
    series, notes = {}, []
    for name, sym in (("^VIX9D", "VIX9D"), ("^VIX", "VIX"), ("^VIX3M", "VIX3M"), ("VIXY", "VIXY"), ("SVXY", "SVXY"),
                      ("SVIX", "SVIX"), ("TLT", "TLT"), ("TMF", "TMF"), ("TMV", "TMV"), ("UGL", "UGL"), ("SPY", "SPY")):
        series[sym] = [(d, v) for d, v in zip(d1, c1[name]) if v is not None and d in calset]
    for sym in ("TQQQ", "QQQ", "IEF", "GLD", "SGOV"):
        series[sym] = [(d, v) for d, v in zip(d2, c2[sym]) if v is not None and d in calset]
    # SVIX (listed 2022-03-30): before its first close, synthesize from 2x SVXY daily returns (research convention)
    sv = dict(series["SVIX"])
    first = min(sv)
    svxy = dict(series["SVXY"])
    back = [d for d in cal if d < first and d in svxy]
    p = sv[first]
    nxt = first
    for d in reversed(back):
        r = svxy[nxt] / svxy[d] - 1.0 if nxt in svxy else 0.0
        p = p / max(0.05, 1 + 2 * r)
        sv[d] = p
        nxt = d
    series["SVIX"] = sorted(sv.items())
    notes.append(f"SVIX before {first} = 2x SVXY daily returns")
    series["XSP"] = list(series["SPY"])            # XSP (SPX/10) proxied by SPY: no index CSV locally
    notes.append("XSP spot proxied by SPY")
    del series["SVXY"]
    out = {}
    for pcs in (True,):
        fb = FakeComboBroker(series, calendar_days=cal)
        j = ComboJournal(tmp / "combo-bt.db")
        svc = make_service(combo_cfg(mode="paper", trade=False, pcs_enabled=pcs), fb, j)
        run_days = [d for d in cal if "2021-01-04" <= d <= "2025-12-31"]
        loop = asyncio.get_event_loop()
        for d in run_days:
            close = fb.close_time(date.fromisoformat(d))
            fb.set_now(close - timedelta(minutes=14))
            loop.run_until_complete(svc.tick())
            fb.set_now(close + timedelta(minutes=20))
            loop.run_until_complete(svc.tick())
        eq = j.equity()
        errs = [e["message"] for e in j.events(5000) if e["level"] == "error"]
        assert len(eq) == len(run_days) and not errs, (len(eq), len(run_days), errs[:3])
        nav = [(r["day"], r["nav"]) for r in eq]
        incl = [(r["day"], r["nav_incl_pcs"]) for r in eq]
        out = {"nav": (_cagr(nav, 100_000.0), _maxdd([100_000.0] + [v for _, v in nav])),
               "incl": (_cagr(incl, 100_000.0), _maxdd([100_000.0] + [v for _, v in incl]))}
        pcs_rows = j.pcs_rows(limit=1000)
        sig = [j.signals(d) for d in run_days[-5:]]
        regt = sum(1 for d in run_days if ((j.signals(d) or {}).get("regt") or {}).get("scale", 1.0) < 1.0)
        n_fills = len(j.fills(limit=100000))
        assert sig and pcs_rows, "expected PCS entries in 2022 (VIX >= 30)"
    ref_i, ref_n = REF_2021_2025["pcs10"], REF_2021_2025["pcs0"]
    pnl = [p["pnl"] or 0.0 for p in pcs_rows]
    print(f"backtest through service 2021-01-04..2025-12-31 ({len(eq)} days, {n_fills} virtual fills, "
          f"{len(pcs_rows)} PCS spreads (P&L ${sum(pnl):+,.0f}, {sum(1 for x in pnl if x > 0)} won), "
          f"Reg-T scaled on {regt} days; {'; '.join(notes)}):")
    print(f"   service ETF ledger     CAGR {out['nav'][0]:6.2f}%  MaxDD {out['nav'][1]:6.2f}%   "
          f"| vectorized 60/60 no PCS  CAGR {ref_n[0]:.2f}%  MaxDD {ref_n[1]:.2f}%")
    print(f"   service incl. PCS 10%  CAGR {out['incl'][0]:6.2f}%  MaxDD {out['incl'][1]:6.2f}%   "
          f"| vectorized 60/60 PCS 10% CAGR {ref_i[0]:.2f}%  MaxDD {ref_i[1]:.2f}%")
    assert 10.0 < out["nav"][0] < 80.0 and out["nav"][1] > -45.0, out


def test_coffee_can_and_whatif(tmp: Path) -> None:
    from trading_system.live.broker import IBKRBroker
    from trading_system.live.config import LiveConfig

    # 1) 35% un-normalized 3-Pillar dose weights
    dw = R.threep_dose_weights("TMF", True, True, dose=0.35)
    assert abs(dw["TMF"] - 0.336) < 1e-9 and abs(dw["UGL"] - 0.4368) < 1e-9 and abs(dw["SVIX"] - 0.3192) < 1e-9, dw
    # 2) Quarter-end detection
    assert R.is_quarter_end(date(2026, 3, 31), date(2026, 4, 1))
    assert not R.is_quarter_end(date(2026, 3, 30), date(2026, 3, 31))
    # 3) Coffee-Can ranking + critical held-stock keep-pool rule
    cands = []
    for i in range(25):
        sym = f"C{i:02d}"
        cands.append({
            "symbol": sym, "close": 100.0, "raw_close": 100.0, "dv50": 1e8 - i * 1e6, "sma50": 95.0, "sma200": 80.0,
            "mom": 1.5 - i * 0.04, "fip": 0.8 - i * 0.02, "res_rs": 0.90 - i * 0.01,
            "eps_yoy": 0.40, "rev_yoy": 0.25, "fund_age_days": 30.0,
        })
    # Make C02 a currently-held winner whose EPS YoY dipped to 0.10 and close is 0.97 * SMA200 (above 0.95*SMA200 keep line)
    cands[2]["eps_yoy"] = 0.10
    cands[2]["close"] = 0.97 * cands[2]["sma200"]
    rk_no_held = R.cc_rank_candidates(cands, held_symbols=frozenset(), use_fund=True)
    assert "C02" not in rk_no_held["ranks"] and "C02" not in rk_no_held["eligible_ordered"]
    rk_with_held = R.cc_rank_candidates(cands, held_symbols=frozenset({"C02"}), use_fund=True)
    assert "C02" in rk_with_held["ranks"] and rk_with_held["ranks"]["C02"] <= 18
    assert "C02" not in rk_with_held["eligible_ordered"]  # not eligible as a new buy, but kept in top 18!
    # research score: 0.30 momentum + 0.30 FIP + 0.20 residual strength + 0.10 EPS + 0.10 revenue, percentile ranks
    # inside the pool of 25 (C00 is best on the three price factors; 24 names tie on EPS, all 25 on revenue)
    assert abs(rk_with_held["scores"]["C00"] - (0.30 + 0.30 + 0.20 + 0.10 * 13.5 / 25 + 0.10 * 13 / 25)) < 1e-12
    assert rk_with_held["ranks"]["C00"] == 1 and rk_with_held["ranks"]["C02"] == 4, rk_with_held["ranks"]
    assert rk_no_held["eligible_ordered"][:3] == ["C00", "C01", "C03"]
    # universe and gates: unadjusted close >= $10, 50-day dollar volume >= $5M, filing age <= 150 days,
    # SMA50 > SMA200, and all three price factors known
    gated = [dict(c) for c in cands]
    gated[5]["raw_close"], gated[6]["dv50"], gated[7]["fund_age_days"] = 9.99, 4.9e6, 151.0
    gated[8]["res_rs"], gated[9]["sma50"], gated[10]["rev_yoy"], gated[11]["eps_yoy"] = None, 79.0, 0.09, None
    el = R.cc_rank_candidates(gated)["eligible_ordered"]
    assert len(el) == 17 and not {"C02", "C05", "C06", "C07", "C08", "C09", "C10", "C11"} & set(el), el
    top = [dict(cands[0], symbol=f"U{i:03d}", dv50=1e9 + i) for i in range(600)]         # only the top 500 by volume
    assert len(R.cc_rank_candidates(top + [dict(cands[0], symbol="LOW", dv50=6e6)])["eligible_ordered"]) == 500
    # equal scores keep the given order (the research ranks in panel order), not the alphabet
    tie = R.cc_rank_candidates([dict(cands[0], symbol="ZZ"), dict(cands[0], symbol="AA")])
    assert tie["eligible_ordered"] == ["ZZ", "AA"], tie
    # without fundamentals (use_fund False): 0.375 / 0.375 / 0.25 and no fundamentals gate
    nf = R.cc_rank_candidates(cands, use_fund=False)
    assert "C02" not in nf["ranks"] and abs(nf["scores"]["C00"] - 1.0) < 1e-12 and len(nf["eligible_ordered"]) == 24
    # 4) Coffee-Can target planning: keeps winners without trimming back to 1/6, drops >18, fills open slots
    held = {"C02": 14_000.0, "C00": 10_000.0, "C22": 6_000.0}  # C22 is rank > 18 -> dropped
    plan = R.cc_plan_targets(held, rk_with_held["ranks"], rk_with_held["eligible_ordered"],
                             rk_with_held["above_keep_sma"], target_sleeve_usd=50_000.0, top_n=6, keep_n=18,
                             max_name_pct=0.25, nav=100_000.0, prev_sleeve_cash=20_000.0)
    assert "C02" in plan["kept"] and "C00" in plan["kept"] and "C22" in plan["dropped"]
    # C02 is 28% of the $50k sleeve: trimmed to 25% of the sleeve ($12,500), as the backtest does; C00 (20%) is untouched
    assert abs(plan["targets"]["C02"] - 12_500.0) < 1e-6 and abs(plan["targets"]["C00"] - 10_000.0) < 1e-6
    assert plan["targets"]["C22"] == 0.0
    assert len(plan["kept"]) + len(plan["added"]) == 6
    assert abs(sum(v for v in plan["targets"].values() if v > 0) - 50_000.0) < 1e-6
    # 5) ComboService with 50% Golden + 50% CC + 35% 3P dose + 75% Reg-T cap
    series = synth_series(DAYS)
    for i in range(10):
        sym = f"C{i:02d}"
        series[sym] = [(d, 100.0) for d in DAYS]
    fb = FakeComboBroker(series, calendar_days=DAYS)
    fb.cc_candidates = lambda day: (cands, True)
    fb.set_now(at(DEC, 15, 46))
    j = ComboJournal(tmp / "combo-5050.db")
    cfg = combo_cfg(trade=False, golden_weight=0.50, cc_enabled=True, cc_weight=0.50, threep_dose=0.35,
                    regt_max_util=0.75, pcs_risk_pct=0.15)
    svc = make_service(cfg, fb, j)
    res = run(svc.stage_decision(DEC))
    sig = j.last_signals()
    assert sig["cc"]["enabled"] and sig["cc"]["event"] == "initial" and len(sig["cc"]["added"]) == 6, sig["cc"]
    assert sig["regt"]["util_after"] <= 0.75 + 1e-9, sig["regt"]
    assert role_for_ref("cb-cc-C00") == "combo-cc"
    st = svc.status()
    assert st["ledger"]["cc"] > 45_000.0 and st["weights"]["cc"] == 0.50 and st["weights"]["threep_dose"] == 0.35
    # 6) IBKRBroker.whatif_margin_check
    b_cfg = LiveConfig(mode="paper")
    b = IBKRBroker(b_cfg, readonly=False, borrow=None)
    b.account_id = "DU123"

    class FakeIB:
        def __init__(self, state):
            self._state = state

        async def whatIfOrderAsync(self, contract, order):
            return self._state

        def portfolio(self, acct):
            return []

    b.ib = FakeIB(SimpleNamespace(initMarginBefore="50000", initMarginAfter="90000",
                                  maintMarginBefore="40000", maintMarginAfter="70000",
                                  equityWithLoanAfter="100000"))
    wm = run(b.whatif_margin_check(SimpleNamespace(symbol="TQQQ"), SimpleNamespace(parentId=0, ocaGroup="", transmit=True)))
    # initMarginAfter 90k > 85% of 100k (85k); d_init = 40k, room = 35k -> scale = 35/40 = 0.875
    assert not wm["ok"] and abs(wm["scale"] - 0.875) < 1e-6 and "init" in wm["reason"], wm
    print("Coffee-Can 6/18 keep-pool rule, 50/50 + 35% 3P service integration, and whatIf margin guard ok")


def test_coffee_can_files(tmp: Path) -> None:
    """Coffee-Can from the local files: the research factor formulas, point-in-time fundamentals, and no ranking on a
    stale price panel or a stale fundamentals file (the sleeve holds and the user is told why)."""
    try:
        import numpy as np
        import pandas as pd
    except ModuleNotFoundError as exc:
        print(f"Coffee-Can file test skipped: {exc}")
        return
    from trading_system.live import combo_service as CS

    def weekdays(a: date, b: date) -> list:
        out = []
        while a <= b:
            if a.weekday() < 5:
                out.append(a.isoformat())
            a += timedelta(days=1)
        return out

    def plus(day: str, n: int) -> str:
        return (date.fromisoformat(day) + timedelta(days=n)).isoformat()

    last = [d for d in DAYS if d < DEC][-1]                 # the panel ends at the close before the decision day
    pdays = weekdays(date(2025, 6, 2), date(2025, 12, 31)) + [d for d in DAYS if d <= last]
    T, syms = len(pdays), [f"K{i:02d}" for i in range(10)]
    i = np.arange(T, dtype=float)
    close = np.stack([50.0 * (1.0005 + 0.0002 * k) ** i * (1 + 0.01 * np.sin(i / (3.0 + k))) for k in range(10)], axis=1)
    close[:200, 9] = np.nan                                 # K09: listed too recently for a 200-day average
    raw = close.copy()
    raw[:, 7] = close[:, 7] / 20.0                          # K07: unadjusted price under $10
    dv = np.full((T, 10), 2e7)
    dv[:, 6] = 1e6                                          # K06: too little dollar volume
    spy = 500.0 * 1.0004 ** i * (1 + 0.004 * np.sin(i / 5.0))
    panel, fund, fund_old = tmp / "panel.npz", tmp / "fund_q.pkl", tmp / "fund_old.pkl"
    np.savez(panel, dates=np.array(pdays, dtype="datetime64[ns]"), tickers=np.array(syms), close=close,
             raw_close=raw, dollar_vol=dv)
    rows = []
    for k, sym in enumerate(syms):
        rows.append((sym, 0, plus(last, -120), 1.0, 1e9, 0.50, 0.30))
        rows.append((sym, 1, plus(last, -30), 1.2, 1.2e9, 0.25 + 0.01 * k, 0.20))
    fq = pd.DataFrame(rows, columns=["ticker", "q_seq", "filed", "eps_diluted", "revenue", "eps_yoy", "rev_yoy"])
    fq.loc[(fq.ticker == "K08") & (fq.q_seq == 1), "eps_yoy"] = 0.05           # K08: EPS growth under 15%
    fq.loc[(fq.ticker == "K04") & (fq.q_seq == 1), "eps_yoy"] = np.nan         # K04: latest quarter's growth unknown
    fq.loc[(fq.ticker == "K03") & (fq.q_seq == 1), "eps_diluted"] = np.nan     # K03: no EPS yet -> previous quarter's
    fq = pd.concat([fq, pd.DataFrame([("K05", 2, DEC, 0.1, 1e9, -0.90, -0.50)], columns=fq.columns)],
                   ignore_index=True)                                          # filed on the day itself: not known yet
    fq["filed"] = pd.to_datetime(fq["filed"])
    fq["eps_filed"], fq["rev_filed"] = fq["filed"], fq["filed"]
    fq.to_pickle(fund)
    fq[fq["filed"] <= pd.Timestamp(plus(DEC, -46))].to_pickle(fund_old)

    # point-in-time fundamentals, as the research panel derives them
    eps, rev, age = CS.cc_fundamentals(fq, syms, DEC)
    assert abs(eps[5] - 0.30) < 1e-6 and abs(rev[5] - 0.20) < 1e-6          # K05: the filing of the day is ignored
    assert age[5] == (date.fromisoformat(DEC) - date.fromisoformat(plus(last, -30))).days
    assert math.isnan(eps[4]) and abs(eps[3] - 0.50) < 1e-6 and abs(rev[3] - 0.20) < 1e-6
    assert eps[0] == float(np.float32(0.25)) and CS.cc_fundamentals(fq, ["NOPE"], DEC)[0].tolist() != [0.0]

    series = synth_series(DAYS)
    series["SPY"] = list(zip(pdays, spy.tolist())) + [(d, float(spy[-1])) for d in DAYS if d > last]
    for k, sym in enumerate(syms):
        series[sym] = [(d, 60.0 + k) for d in DAYS]

    def service(name, day, **paths):
        fb = FakeComboBroker(series, calendar_days=DAYS)
        fb.set_now(at(day, 15, 46))
        j = ComboJournal(tmp / name)
        kw = dict(cc_panel_path=str(panel), cc_fund_path=str(fund))
        kw.update(paths)
        return fb, j, make_service(combo_cfg(trade=False, golden_weight=0.50, cc_enabled=True, cc_weight=0.50,
                                             threep_dose=0.35, regt_max_util=0.75, **kw), fb, j)

    # the research formulas on the panel's last row t
    fb, j, svc = service("combo-ccfiles.db", DEC)
    metrics, use_fund, why = run(svc._cc_candidates(DEC))
    assert use_fund and why == "" and [m["symbol"] for m in metrics] == syms[:9], (why, len(metrics))
    m0, c, t = metrics[0], close[:, 0], T - 1
    rets = c[t - 251:t + 1] / c[t - 252:t] - 1.0
    assert abs(m0["mom"] - (c[t - 22] / c[t - 190] - 1.0)) < 1e-12
    fip = (c[t - 21] / c[t - 252] - 1.0) / max(np.std(rets, ddof=1) * math.sqrt(252.0), 0.12) * np.mean(rets > 0)
    assert abs(m0["fip"] - fip) < 1e-12 * max(1.0, abs(fip))
    mkt = spy[t - 251:t - 20] / spy[t - 252:t - 21] - 1.0
    beta, alpha = np.polyfit(mkt, rets[:231], 1)
    res = rets[:231] - (alpha + beta * mkt)
    res_rs = alpha * 252.0 / (np.std(res, ddof=1) * math.sqrt(252.0))
    assert abs(m0["res_rs"] - res_rs) < 1e-6 * max(1.0, abs(res_rs)), (m0["res_rs"], res_rs)
    assert abs(m0["sma200"] - c[-200:].mean()) < 1e-9 and abs(m0["dv50"] - 2e7) < 1e-3 and m0["close"] == c[-1]
    rk = R.cc_rank_candidates(metrics, use_fund=use_fund)
    assert set(rk["eligible_ordered"]) == {"K00", "K01", "K02", "K03", "K05"}, rk["eligible_ordered"]
    run(svc.stage_decision(DEC))
    sig = j.last_signals()
    assert sig["cc"]["event"] == "initial" and set(sig["cc"]["added"]) == set(rk["eligible_ordered"]), sig["cc"]
    assert not any("Coffee-Can" in p for p in sig["problems"]), sig["problems"]

    # stale price panel: 5 calendar days are still fine, 6 are not; the reason names the last date and the file
    assert CS.cc_panel_inputs(panel, fund, plus(last, 5))["why"] == ""
    w = CS.cc_panel_inputs(panel, fund, plus(last, 6))["why"]
    assert "data file is stale" in w and last in w and str(panel) in w, w
    # stale fundamentals: the newest filing is 46 days old
    w = CS.cc_panel_inputs(panel, fund_old, DEC)["why"]
    assert "fundamentals file is stale" in w and str(fund_old) in w and "data file is stale" not in w, w
    # through the service: the sleeve holds what it has and the user's notification says why
    late = [d for d in DAYS if d >= plus(last, 6)][0]
    fb, j, svc = service("combo-ccstale.db", late)
    j.book_fill("seed", DEC, "K00", "cc", "BUY", 10, 60.0, 0.0, "virtual")
    run(svc.stage_decision(late))
    sig = j.last_signals()
    note = sig["cc"]["note"]
    assert sig["cc"]["event"] is None and "data file is stale" in note and last in note and str(panel) in note, note
    assert j.shares().get("K00") == 10 and not any(o["symbol"].startswith("K") for o in j.orders()), j.shares()
    assert any(prio == "high" and note in body for _, body, prio in svc.notifier.sent), svc.notifier.sent
    assert not (j.get_json("cc", {}) or {}).get("initialized")
    # a missing or unreadable file is reported too, never swallowed
    fb, j, svc = service("combo-ccmissing.db", DEC, cc_fund_path=str(tmp / "nope.pkl"))
    assert run(svc._cc_candidates(DEC)) == ([], True, f"the Coffee-Can fundamentals file is missing: {tmp / 'nope.pkl'}")
    (tmp / "bad.npz").write_bytes(b"not a panel")
    fb, j, svc = service("combo-ccbad.db", DEC, cc_panel_path=str(tmp / "bad.npz"))
    metrics, _, why = run(svc._cc_candidates(DEC))
    assert metrics == [] and "could not be read" in why and str(tmp / "bad.npz") in why, why
    # SPY history from the broker too short for the ranking window
    fb, j, svc = service("combo-ccspy.db", DEC)
    fb.series["SPY"] = (fb.series["SPY"][0][-100:], fb.series["SPY"][1][-100:])
    metrics, _, why = run(svc._cc_candidates(DEC))
    assert metrics == [] and "SPY daily bars" in why, why
    print("Coffee-Can files ok: research factors, point-in-time fundamentals, stale / missing / unreadable files "
          "hold the sleeve with the reason")


def test_sgov_as_cash(tmp: Path) -> None:
    """combo.sgov_as_cash: Golden's T-bill reserve is held as cash (no SGOV), keeps its value in the Golden maths,
    and an unfilled SGOV sale is never counted twice."""
    series = synth_series(DAYS)
    series["IEF"] = [(d, round(95.0 * (1 - 0.0006) ** i, 4)) for i, d in enumerate(DAYS)]   # below SMA200 -> S11 = GLD + SGOV
    prev = [d for d in DAYS if d < DEC][-1]
    d2, d3 = [d for d in DAYS if d > DEC][:2]

    def setup(name):
        fb = FakeComboBroker(series, calendar_days=DAYS)
        fb.connected = True
        fb.set_now(at(DEC, 15, 46))
        j = ComboJournal(tmp / name)
        cfg = combo_cfg(trade=True)
        svc = make_service(cfg, fb, j)
        svc._ensure_capital(prev)
        run(svc.stage_decision(DEC))                 # SGOV mode: buys SGOV as usual
        return fb, j, cfg, svc

    fb, j, cfg, svc = setup("combo-sgov.db")
    sgov_sh = j.shares().get("SGOV", 0)
    sgov_val = sgov_sh * fb.close_on("SGOV", DEC)
    assert sgov_sh > 0 and 20_000 < sgov_val < 28_000, (sgov_sh, sgov_val)   # 60k Golden: 12k TQQQ, 24k GLD, 24k SGOV
    regt_before = j.last_signals()["regt"]["req_after"]
    # switch to cash mode: the next decision sells all SGOV once and remembers the reserve
    cfg.combo.sgov_as_cash = True
    k = len(fb.orders)
    fb.set_now(at(d2, 15, 46))
    run(svc.stage_decision(d2))
    new = fb.orders[k:]
    assert any(o["symbol"] == "SGOV" and o["action"] == "SELL" and o["qty"] == sgov_sh for o in new), new
    assert not any(o["symbol"] == "SGOV" and o["action"] == "BUY" for o in new)
    assert j.shares().get("SGOV", 0) == 0 and fb.account_positions.get("SGOV", 0) == 0
    g = j.last_signals()["golden"]
    assert abs(g["b_cash"] - sgov_val) < 0.01 * sgov_val and g["targets"]["SGOV"] == 0.0, g
    assert abs(j.get_json("golden", {})["b_cash"] - g["b_cash"]) < 1e-6
    assert j.last_signals()["regt"]["req_after"] < regt_before          # 50% Reg-T on SGOV is gone
    # the day after: nothing to do in SGOV, the reserve still counts at full value in the Golden sleeve
    k = len(fb.orders)
    fb.set_now(at(d3, 15, 46))
    run(svc.stage_decision(d3))
    g3 = j.last_signals()["golden"]
    assert not any(o["symbol"] == "SGOV" for o in fb.orders[k:]), fb.orders[k:]
    assert abs(g3["values"]["SGOV"] - g["b_cash"]) < 1e-6 and g3["event"] is None, g3
    assert 55_000 < sum(g3["values"].values()) < 66_000, g3["values"]
    # failure path: the SGOV sale is skipped (wide spread) -> held SGOV and the remembered reserve are NOT added up
    fb, j, cfg, svc = setup("combo-sgov-skip.db")
    cfg.combo.sgov_as_cash = True
    fb.symbol_spread["SGOV"] = 200.0
    fb.set_now(at(d2, 15, 46))
    run(svc.stage_decision(d2))
    assert j.shares().get("SGOV", 0) > 0                                 # still held
    fb.set_now(at(d3, 15, 46))
    run(svc.stage_decision(d3))
    v = j.last_signals()["golden"]["values"]["SGOV"]
    assert v < 1.05 * sgov_val, (v, sgov_val)                             # was 2x before the fix
    del fb.symbol_spread["SGOV"]
    d4 = [d for d in DAYS if d > d3][0]
    fb.set_now(at(d4, 15, 46))
    run(svc.stage_decision(d4))                                           # spread normal again: sold now
    assert j.shares().get("SGOV", 0) == 0
    print(f"SGOV-as-cash ok: {sgov_sh:g} SGOV (${sgov_val:,.0f}) sold once, reserve kept at ${g['b_cash']:,.0f}, "
          f"skipped sale not double counted")


def main() -> None:
    logging.disable(logging.CRITICAL)      # expected service warnings/errors are asserted; results are printed
    test_signal_parity_3p()
    test_golden_parity()
    with tempfile.TemporaryDirectory() as d:
        test_pcs(Path(d))
    test_regt_guard()
    with tempfile.TemporaryDirectory() as d:
        test_ledger(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_two_phase(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_compare(Path(d))
    test_config_validation()
    with tempfile.TemporaryDirectory() as d:
        test_coffee_can_and_whatif(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_coffee_can_files(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_sgov_as_cash(Path(d))
    with tempfile.TemporaryDirectory() as d:
        try:
            test_combo_api(Path(d))
        except (ModuleNotFoundError, AttributeError) as exc:   # no fastapi / no hashlib.scrypt (LibreSSL)
            print(f"combo API test skipped: {exc}")
        except RuntimeError as exc:                             # starlette TestClient without httpx
            if "httpx" not in str(exc):
                raise
            print("combo API test skipped: pip install httpx to run it")
    with tempfile.TemporaryDirectory() as d:
        test_backtest_smoke(Path(d))
    print("all combo tests passed")


if __name__ == "__main__":
    main()
