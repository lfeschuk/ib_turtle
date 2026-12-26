"""Golden+3P combo bot: pure rule functions (no I/O, no clock, no broker).

Golden sleeve  = S11 safe reserve (IEF / GLD / SGOV by 200-day SMA, set monthly) + 20% TQQQ, trimmed at 28%,
                 January reload with the R1 rule (reload only when QQQ is above its 200-day SMA, else wait for
                 QQQ > 1.03 x SMA200). Replicates the research `g8020_core.sim` event logic exactly.
3-Pillar sleeve = P1 bond month-end cycle (TMF / TMV), P2 gold month start (UGL), P3 VIX term-structure (SVIX).
                 Replicates the research masks of `audit_nomargin.py`.
PCS overlay    = VIX >= 30 XSP 30-delta / 10-delta put credit spread, Black-Scholes with a calibrated skew
                 (research `g8020_pcs.py`). XSP contract multiplier is $100.

Every function takes plain numbers / lists so the same code runs in the live service, the tests and backtests.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

GOLDEN_SYMBOLS = ("TQQQ", "IEF", "GLD", "SGOV")
THREEP_SYMBOLS = ("TMF", "TMV", "UGL", "SVIX")
ALL_SYMBOLS = GOLDEN_SYMBOLS + THREEP_SYMBOLS
SLEEVE_OF = {**{s: "golden" for s in GOLDEN_SYMBOLS}, **{s: "3p" for s in THREEP_SYMBOLS}}
# Reg-T initial margin per $ of market value, the rates of the research stack (`sim_allocation`): 75% on 3x ETFs,
# 50% on the 2x ETF (UGL), the inverse-VIX ETF (SVIX) and plain ETFs. Symbols not listed (Coffee-Can stocks): 50%.
REGT_RATE = {"TQQQ": 0.75, "TMF": 0.75, "TMV": 0.75, "UGL": 0.5, "SVIX": 0.5, "IEF": 0.5, "GLD": 0.5, "SGOV": 0.5}
SAFE_SYMBOLS = ("IEF", "GLD", "SGOV")
XSP_MULTIPLIER = 100.0          # XSP options: $100 per point (the original playbook wrongly used 10 -> 10x too big)


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# ------------------------------------------------------------------------------------------------ helpers
def sma(values: list, n: int):
    """Mean of the last n values, or None when there are fewer than n finite values."""
    if len(values) < n:
        return None
    w = values[-n:]
    if not all(_finite(v) for v in w):
        return None
    return sum(w) / n


def month_calendar(day: date, month_days: list) -> tuple:
    """(tdm, td_rem, dow) of `day`: 1-based trading day of the month, trading days left after it, weekday (0=Mon).
    `month_days` = every trading day of that month (any order)."""
    days = sorted(d for d in month_days if d.year == day.year and d.month == day.month)
    if day not in days:
        raise ValueError(f"{day} is not in its month's trading-day list")
    tdm = days.index(day) + 1
    return tdm, len(days) - tdm, day.weekday()


# ------------------------------------------------------------------------------------------------ Golden / S11
def s11_weights(ief_on: bool, gld_on: bool) -> tuple:
    """Safe-reserve split (IEF, GLD, SGOV)."""
    if ief_on and gld_on:
        return (0.5, 0.5, 0.0)
    if ief_on:
        return (1.0, 0.0, 0.0)
    if gld_on:
        return (0.0, 0.5, 0.5)
    return (0.0, 0.0, 1.0)


def above_sma(closes: list, n: int = 200, mult: float = 1.0):
    """closes[-1] > mult x SMA_n(closes) (closes end at the prior close t-1). None if history is too short."""
    m = sma(closes, n)
    if m is None or not _finite(closes[-1]):
        return None
    return closes[-1] > mult * m


def s11_state(ief_closes: list, gld_closes: list, n: int = 200):
    """S11 state from prior-close history. Returns a dict, or None when IEF or GLD history is too short."""
    i_sma, g_sma = sma(ief_closes, n), sma(gld_closes, n)
    if i_sma is None or g_sma is None:
        return None
    ief_on, gld_on = ief_closes[-1] > i_sma, gld_closes[-1] > g_sma
    return {"ief_on": bool(ief_on), "gld_on": bool(gld_on), "weights": list(s11_weights(ief_on, gld_on)),
            "ief_last": ief_closes[-1], "ief_sma": i_sma, "gld_last": gld_closes[-1], "gld_sma": g_sma}


def golden_step(T: float, I: float, G: float, B: float, state: tuple, pending: bool, new_state: tuple,
                year_start: bool, qqq_up, qqq_up103, tq_weight: float = 0.20, cap: float = 0.28,
                reload_mode: str = "R1") -> dict:
    """One Golden decision, in this priority order (exactly `g8020_core.sim`):
    1 trim if T/G_nav > cap; 2 first day of the year (reload or set pending); 3 pending reload when
    QQQ > 1.03 x SMA200; 4 S11 state change -> reset only the safe reserve. Otherwise hold (drift).
    `new_state` is this month's S11 split; `state` the split currently applied. qqq_up / qqq_up103 may be None
    (unknown) and then count as False (no reload). Returns the new dollar book and the event name (or None)."""
    nav = T + I + G + B
    st = tuple(new_state)
    event = None
    if nav > 0 and T / nav > cap:
        T = tq_weight * nav
        I, G, B = ((nav - T) * w for w in st)
        state, pending, event = st, False, "trim"
    elif year_start:
        tgt = tq_weight * nav
        if T > tgt or reload_mode == "R0" or qqq_up is True:
            T = tgt
            pending, event = False, "year_reset"
        else:
            pending, event = True, "year_pending"
        I, G, B = ((nav - T) * w for w in st)
        state = st
    elif pending and qqq_up103 is True:
        T = tq_weight * nav
        I, G, B = ((nav - T) * w for w in st)
        state, pending, event = st, False, "reload"
    elif tuple(state) != st:
        tot = I + G + B
        I, G, B = (tot * w for w in st)
        state, event = st, "s11_switch"
    return {"T": T, "I": I, "G": G, "B": B, "state": tuple(state), "pending": bool(pending), "event": event}


def golden_rescale(T: float, I: float, G: float, B: float, target_total: float, state: tuple,
                   proportional: bool = False) -> tuple:
    """Inter-sleeve rebalance: resize the Golden sleeve to `target_total`.
    Default (monthly, Golden + 3-Pillar without Coffee-Can): scale the safe reserve only (TQQQ is never bought or
    sold here); keeps the drifted IEF/GLD/SGOV mix and falls back to the S11 split.
    `proportional=True` (quarter-end, 50/50 Golden + Coffee-Can stack): scale all four parts by one factor, TQQQ
    included, as the stack backtest does when it resets the two sleeves to their weights."""
    total = T + I + G + B
    if proportional and total > 1e-9:
        k = max(0.0, target_total) / total
        return T * k, I * k, G * k, B * k
    safe_now = I + G + B
    safe_new = max(0.0, target_total - T)
    if safe_now > 1e-9:
        k = safe_new / safe_now
        return T, I * k, G * k, B * k
    return (T,) + tuple(safe_new * w for w in state)


def golden_initial(g_nav: float, state: tuple, tq_weight: float = 0.20) -> tuple:
    T = tq_weight * g_nav
    return (T,) + tuple((g_nav - T) * w for w in state)


# ------------------------------------------------------------------------------------------------ 3-Pillar
def p1_signal(tdm: int, td_rem: int, rebal_diff):
    """Bond cycle for the holding session: 'TMF', 'TMV' or None. rebal_diff = SPY_MTD - TLT_MTD (None = unknown,
    which counts as not > 0, like a NaN in the research masks)."""
    pos = _finite(rebal_diff) and rebal_diff > 0
    if td_rem <= 1 or (td_rem <= 4 and pos):
        return "TMF"
    if tdm <= 7:
        return "TMV"
    return None


def p1_needs_mtd(tdm: int, td_rem: int) -> bool:
    """True when the P1 decision depends on rebal_diff (td_rem 2..4); elsewhere MTD data is not needed."""
    return 2 <= td_rem <= 4


def p2_signal(tdm: int) -> bool:
    return tdm <= 4


def p3_features(vix9d, vix, vix3m, ratio_hist: list, vixy, vixy_prev, vix_prev):
    """P3 inputs at decision time t. ratio_hist = VIX/VIX3M daily closes for t-9..t-1 (9 values).
    Returns a dict of features, or None when anything is missing."""
    vals = (vix9d, vix, vix3m, vixy, vixy_prev, vix_prev)
    if not all(_finite(v) and v > 0 for v in vals) or len(ratio_hist) < 9 or not all(_finite(r) for r in ratio_hist[-9:]):
        return None
    ts_9_30 = vix9d / vix
    ts_30_90 = vix / vix3m
    window = list(ratio_hist[-9:]) + [ts_30_90]
    ts_vel10 = ts_30_90 / (sum(window) / 10.0)
    r_vixy = vixy / vixy_prev - 1.0
    r_vix = vix / vix_prev - 1.0
    disloc1 = r_vixy - 0.48 * r_vix
    return {"ts_9_30": ts_9_30, "ts_30_90": ts_30_90, "ts_vel10": ts_vel10, "disloc1": disloc1,
            "r_vixy": r_vixy, "r_vix": r_vix}


def p3_base(f: dict) -> bool:
    a = f["disloc1"] > 0 and f["ts_30_90"] < 0.96 and f["ts_vel10"] < 1.00
    b = f["ts_vel10"] < 0.95 and f["ts_30_90"] < 1.00
    return bool((a or b) and f["ts_9_30"] < 0.98)


def p3_signal(f, dow: int) -> bool:
    return f is not None and p3_base(f) and dow in (0, 2, 4)


def threep_weights(p1, p2: bool, p3: bool, w_p1: float = 1.0, w_p2: float = 1.0, w_p3: float = 0.33) -> dict:
    """Sleeve weights per symbol; if the active sum exceeds 1.0 all active weights scale down to sum 1.0."""
    w = {s: 0.0 for s in THREEP_SYMBOLS}
    if p1 in ("TMF", "TMV"):
        w[p1] += w_p1
    if p2:
        w["UGL"] += w_p2
    if p3:
        w["SVIX"] += w_p3
    tot = sum(w.values())
    if tot > 1.0:
        w = {k: v / tot for k, v in w.items()}
    return w


def threep_dose_weights(p1, p2: bool, p3: bool, dose: float = 0.35, svix_mult: float = 0.5,
                        svix_max_pct: float = 0.0) -> dict:
    """Un-normalized 3-Pillar NLV weights at `dose` of the study's 1x sleeve (kappa = 0.24 * dose).
    At dose = 0.35: TMF/TMV = 33.6% NLV, UGL = 43.68% NLV, SVIX = 31.92% NLV (or capped at svix_max_pct, e.g. 12.5%).
    Active pillars are not normalized to sum to 1.0; Reg-T scaling (regt_scale_3p) caps total initial margin."""
    kappa = 0.24 * max(0.0, float(dose))
    w = {s: 0.0 for s in THREEP_SYMBOLS}
    if p1 in ("TMF", "TMV"):
        w[p1] = 4.0 * kappa
    if p2:
        w["UGL"] = 5.2 * kappa
    if p3:
        raw_svix = float(svix_mult) * 7.6 * kappa
        w["SVIX"] = min(raw_svix, float(svix_max_pct)) if (_finite(svix_max_pct) and svix_max_pct > 0) else raw_svix
    return w


def _last(hist: list):
    return hist[-1] if hist else (None, None)


def mtd_return(hist: list, live_px, prev_month_end: str):
    """Return from the last close of the previous month (must be dated `prev_month_end`) to `live_px`.
    hist = [(day_iso, close), ...] oldest first, through t-1. None when the anchor close or the price is missing."""
    if not (_finite(live_px) and live_px > 0):
        return None
    anchor = None
    for d, v in reversed(hist):
        if d[:10] <= prev_month_end:
            anchor = (d[:10], v)
            break
    if anchor is None or anchor[0] != prev_month_end or not (_finite(anchor[1]) and anchor[1] > 0):
        return None
    return live_px / anchor[1] - 1.0


def threep_evaluate(prev_day: str, prev_month_end: str, tdm: int, td_rem: int, dow: int, live: dict, hist: dict,
                    w_p1: float = 1.0, w_p2: float = 1.0, w_p3: float = 0.33, prev_days: list = None,
                    dose: float = 0.0, svix_max_pct: float = 0.0, p3_enabled: bool = True) -> dict:
    """3-Pillar decision at day t for the session t_next (calendar tdm / td_rem / dow are of t_next).
    live = {symbol: price at decision}, hist = {symbol: [(day_iso, close), ...]} NYSE days through t-1 only.
    prev_day = t-1 (NYSE), prev_month_end = last NYSE day of the month before month(t), prev_days = the 9 NYSE
    days t-9..t-1 (when given, the VIX/VIX3M ratio window must cover exactly those days).
    When `dose > 0`, uses un-normalized `threep_dose_weights` (e.g. 35% 3P dose); otherwise normalized `threep_weights`.
    Fail-safe: a pillar whose inputs are missing or stale goes flat, with the reason."""
    out = {"calendar": {"tdm": tdm, "td_rem": td_rem, "dow": dow}}
    # P1
    p1 = {"tdm": tdm, "td_rem": td_rem, "needs_mtd": p1_needs_mtd(tdm, td_rem)}
    rd, reason = None, ""
    spy_mtd = mtd_return(hist.get("SPY") or [], live.get("SPY"), prev_month_end)
    tlt_mtd = mtd_return(hist.get("TLT") or [], live.get("TLT"), prev_month_end)
    if spy_mtd is not None and tlt_mtd is not None:
        rd = spy_mtd - tlt_mtd
    p1.update(spy_mtd=spy_mtd, tlt_mtd=tlt_mtd, rebal_diff=rd)
    if p1["needs_mtd"] and rd is None:
        p1.update(hold=None, on=False, reason="SPY/TLT month-to-date data missing or stale -> flat")
    else:
        hold = p1_signal(tdm, td_rem, rd)
        p1.update(hold=hold, on=hold is not None, reason=reason or (
            "month end (td_rem <= 1)" if hold == "TMF" and td_rem <= 1 else
            "td_rem <= 4 and SPY beat TLT MTD" if hold == "TMF" else
            "first 7 trading days" if hold == "TMV" else "no P1 window"))
    out["P1"] = p1
    # P2
    on2 = p2_signal(tdm)
    out["P2"] = {"on": on2, "tdm": tdm, "reason": "first 4 trading days" if on2 else "tdm > 4"}
    # P3
    p3 = {"dow": dow, "dow_ok": dow in (0, 2, 4)}
    if not p3_enabled:
        p3.update(on=False, base=False, enabled=False, reason="disabled by config (p3_enabled=false)")
    else:
        stale = []
        for s in ("VIX", "VIX3M", "VIXY"):
            d, _ = _last(hist.get(s) or [])
            if d is None or d[:10] != prev_day:
                stale.append(s)
        for s in ("VIX", "VIX9D", "VIX3M", "VIXY"):
            if not (_finite(live.get(s)) and live.get(s) > 0):
                stale.append(s + " live")
        f = None
        if not stale:
            vix_h = {d[:10]: v for d, v in hist["VIX"]}
            pairs = [(d[:10], vix_h[d[:10]] / v) for d, v in hist["VIX3M"] if d[:10] in vix_h and _finite(v) and v > 0][-9:]
            ratio_hist = [r for _, r in pairs]
            if prev_days is not None and [d for d, _ in pairs] != [str(x)[:10] for x in prev_days[-9:]]:
                ratio_hist = []
            f = p3_features(live["VIX9D"], live["VIX"], live["VIX3M"], ratio_hist, live["VIXY"],
                            hist["VIXY"][-1][1], hist["VIX"][-1][1])
            if f is None:
                stale.append("VIX/VIX3M 10-day history")
        if f is None:
            p3.update(on=False, base=False, reason="missing/stale: " + ", ".join(stale) + " -> flat")
        else:
            base = p3_base(f)
            p3.update(f, base=base, on=base and p3["dow_ok"],
                      reason=("term structure OK" if base else "term structure filter off") +
                             ("" if p3["dow_ok"] else "; not a Mon/Wed/Fri session"))
    out["P3"] = p3
    if _finite(dose) and dose > 0:
        out["weights"] = threep_dose_weights(p1["hold"], out["P2"]["on"], p3["on"], float(dose),
                                             svix_max_pct=svix_max_pct)
    else:
        out["weights"] = threep_weights(p1["hold"], out["P2"]["on"], p3["on"], w_p1, w_p2, w_p3)
    return out


def golden_signals(hist: dict, prev_day: str) -> dict:
    """S11 state (IEF/GLD vs SMA200) and QQQ reload flags from prior closes (history through t-1).
    hist = {"IEF": [(day, close)], "GLD": [...], "QQQ": [...]}. Stale or short history -> None fields."""
    out = {"stale": []}
    vals = {}
    for s in ("IEF", "GLD", "QQQ"):
        h = hist.get(s) or []
        if not h or h[-1][0][:10] != prev_day:
            out["stale"].append(s)
            vals[s] = None
        else:
            vals[s] = [v for _, v in h]
    out["s11"] = s11_state(vals["IEF"], vals["GLD"]) if vals["IEF"] and vals["GLD"] else None
    q = vals["QQQ"]
    out["qqq_up"] = above_sma(q, 200) if q else None
    out["qqq_up103"] = above_sma(q, 200, 1.03) if q else None
    out["qqq_last"] = q[-1] if q else None
    out["qqq_sma"] = sma(q, 200) if q else None
    return out


# ------------------------------------------------------------------------------------------------ Coffee-Can 6/18
def is_quarter_end(day: date, next_trading_day: date) -> bool:
    """True when `day` is the last trading day of a calendar quarter (Mar, Jun, Sep, Dec)."""
    return (day.year, (day.month - 1) // 3) != (next_trading_day.year, (next_trading_day.month - 1) // 3)


def _pct_ranks(values: list[float]) -> list[float]:
    """Cross-sectional percentile rank in (0, 1], matching pandas Series.rank(pct=True, method='average')."""
    n = len(values)
    if n == 0:
        return []
    indexed = sorted(enumerate(values), key=lambda iv: iv[1])
    out = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + 1 + j + 1) / 2.0
        pct = avg_rank / n
        for k in range(i, j + 1):
            out[indexed[k][0]] = pct
        i = j + 1
    return out


CC_PANEL_ROWS = 258            # closes t-252..t (253 rows) + 5 older rows, so the 5-row forward fill equals the research's


def _ffill_rows(a, limit: int = 5):
    """Forward-fill NaN down the rows of a 2-D array, at most `limit` rows after a value (pandas `ffill(limit=...)`)."""
    import numpy as np

    out = np.array(a, dtype=np.float64)
    run = np.zeros(out.shape[1], dtype=np.int64)        # NaN rows since the last value
    for i in range(1, out.shape[0]):
        nan = np.isnan(out[i])
        run = np.where(nan, run + 1, 0)
        fill = nan & (run <= limit)
        out[i, fill] = out[i - 1, fill]
    return out


def cc_panel_metrics(symbols: list, close, raw_close, dollar_vol, spy_close, eps_yoy=None, rev_yoy=None,
                     fund_age_days=None) -> list[dict]:
    """Coffee-Can 6/18 features of every symbol on the last row t of a daily panel window, computed exactly as the
    research backtest does (`verify_coffee_can.compute_quarter_features`). numpy only, no I/O.
    close / raw_close / dollar_vol: arrays (rows, symbols), oldest first, last row = t, at least CC_PANEL_ROWS rows
    (adjusted close, unadjusted close, daily dollar volume; NaN = no bar). spy_close: SPY close on the rows t-252..t
    (253 values; only t-252..t-21 are used). eps_yoy / rev_yoy / fund_age_days: one point-in-time value per symbol.
      mom    = C[t-22] / C[t-190] - 1
      fip    = (C[t-21] / C[t-252] - 1) / max(annualised 252-day volatility, 12%) x share of up days in those 252 days
      res_rs = annualised alpha vs SPY over t-251..t-21 / annualised residual volatility
    Closes are forward-filled for up to 5 rows; SMA50, SMA200 and the 50-day average dollar volume need full windows.
    Returns one dict per symbol that has a close and an SMA200, in the order of `symbols` (unknown values are None);
    [] when the window or the SPY history is too short."""
    import numpy as np

    C = _ffill_rows(close)
    spy = np.asarray(spy_close, dtype=np.float64)
    if C.shape[0] < CC_PANEL_ROWS or spy.shape[0] < 253:
        return []
    C, spy = C[-253:], spy[-253:]
    if not (np.isfinite(spy[:232]).all() and (spy[:232] > 0).all()):
        return []
    raw = _ffill_rows(np.asarray(raw_close, dtype=np.float64)[-6:])[-1]
    dv50 = np.nan_to_num(np.asarray(dollar_vol, dtype=np.float64)[-50:], nan=0.0).mean(axis=0)
    sma50, sma200 = C[-50:].mean(axis=0), C[-200:].mean(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        ret = C[1:] / C[:-1] - 1.0                      # daily returns of t-251..t
        ret = np.where(np.isfinite(ret), ret, 0.0)
        mom = C[-23] / C[-191] - 1.0
        vol = np.std(ret, axis=0, ddof=1) * np.sqrt(252.0)
        fip = ((C[-22] / C[0] - 1.0) / np.maximum(vol, 0.12)) * np.mean(ret > 0, axis=0)
        r = ret[:231]                                   # t-251..t-21
        m = spy[1:232] / spy[:231] - 1.0
        m_mean = np.mean(m)
        m_dm = m - m_mean
        r_mean = np.mean(r, axis=0)
        r_dm = r - r_mean[None, :]
        beta = np.sum(m_dm[:, None] * r_dm, axis=0) / max(np.sum(m_dm ** 2), 1e-12)
        resid = r_dm - beta[None, :] * m_dm[:, None]
        resid_vol = np.std(resid, axis=0, ddof=1) * np.sqrt(252.0)
        res_rs = ((r_mean - beta * m_mean) * 252.0) / np.maximum(resid_vol, 1e-6)

    def num(a, j):
        if a is None:
            return None
        x = float(a[j])
        return x if math.isfinite(x) else None

    out = []
    for j in np.flatnonzero(np.isfinite(C[-1]) & np.isfinite(sma200)):
        out.append({"symbol": str(symbols[j]), "close": float(C[-1, j]), "raw_close": num(raw, j),
                    "dv50": num(dv50, j), "sma50": num(sma50, j), "sma200": float(sma200[j]), "mom": num(mom, j),
                    "fip": num(fip, j), "res_rs": num(res_rs, j), "eps_yoy": num(eps_yoy, j),
                    "rev_yoy": num(rev_yoy, j), "fund_age_days": num(fund_age_days, j)})
    return out


def _cc_scores(pool: list[dict], use_fund: bool) -> list:
    """Composite score of each member of `pool` from percentile ranks inside the pool (None when a price factor is
    unknown): 0.30 momentum + 0.30 FIP + 0.20 residual strength + 0.10 EPS YoY + 0.10 revenue YoY, with EPS clipped
    to [-1, 3] and revenue to [-0.5, 2]; an unknown fundamental rank counts as 0. Without fundamentals:
    0.375 momentum + 0.375 FIP + 0.25 residual strength."""
    def pct(key, lo=None, hi=None):
        idx = [i for i, m in enumerate(pool) if _finite(m.get(key))]
        vals = [float(pool[i][key]) for i in idx]
        if lo is not None:
            vals = [min(max(v, lo), hi) for v in vals]
        out = [None] * len(pool)
        for i, p in zip(idx, _pct_ranks(vals)):
            out[i] = p
        return out

    r_mom, r_fip, r_rs = pct("mom"), pct("fip"), pct("res_rs")
    r_eps = pct("eps_yoy", -1.0, 3.0) if use_fund else None
    r_rev = pct("rev_yoy", -0.5, 2.0) if use_fund else None
    scores = []
    for i in range(len(pool)):
        if r_mom[i] is None or r_fip[i] is None or r_rs[i] is None:
            scores.append(None)
        elif use_fund:
            scores.append(0.30 * r_mom[i] + 0.30 * r_fip[i] + 0.20 * r_rs[i]
                          + 0.10 * (r_eps[i] or 0.0) + 0.10 * (r_rev[i] or 0.0))
        else:
            scores.append(0.375 * r_mom[i] + 0.375 * r_fip[i] + 0.25 * r_rs[i])
    return scores


def cc_rank_candidates(metrics: list[dict], held_symbols: set[str] | frozenset[str] = frozenset(),
                       use_fund: bool = True, keep_sma_mult: float = 0.95, universe_n: int = 500,
                       min_price: float = 10.0, min_dv50: float = 5e6) -> dict:
    """Rank Coffee-Can candidates at quarter-end with the research backtest's formula
    (`verify_coffee_can.compute_quarter_features` as used by `prove_cc_and_50_50.build_cc_daily_series`).
    `metrics` = dicts from `cc_panel_metrics` (symbol, close, raw_close, dv50, sma50, sma200, mom, fip, res_rs,
    eps_yoy, rev_yoy, fund_age_days).
    Universe: unadjusted close >= min_price and 50-day average dollar volume >= min_dv50, then the top `universe_n`
    by that volume. New-entry gates: `close > sma200`, `sma50 > sma200`, all three price factors known and, with
    `use_fund`, `eps_yoy >= 15%`, `rev_yoy >= 10%`, filing age <= 150 days.
    CRITICAL KEEP-POOL RULE: Currently held stocks (`held_symbols`) with `close > keep_sma_mult * sma200` join the
    percentile-scoring pool even if a new-entry gate slipped for one quarter, so their top-18 keep rank is evaluated
    fairly. 'ranks' and 'scores' are those of that pool (they decide what is kept); 'eligible_ordered' is the ranking
    of the eligible names among themselves (the order of new buys). Equal scores keep the order of `metrics`.
    Returns {'ranks', 'scores', 'eligible_ordered', 'above_keep_sma'}."""
    valid = []
    above_keep_sma: dict[str, bool] = {}
    for m in metrics:
        sym = m.get("symbol")
        if not sym or not (_finite(m.get("close")) and _finite(m.get("sma200"))):
            continue
        if m["close"] <= 0 or m["sma200"] <= 0:
            continue
        above_keep_sma[sym] = bool(m["close"] > keep_sma_mult * m["sma200"])
        valid.append(m)
    # Top `universe_n` by 50d dollar volume among stocks with unadjusted close >= min_price (ties at the cut stay in)
    univ = [m for m in valid if _finite(m.get("dv50")) and m["dv50"] >= min_dv50
            and _finite(m.get("raw_close", m["close"])) and m.get("raw_close", m["close"]) >= min_price]
    if len(univ) > universe_n:
        cutoff = sorted((m["dv50"] for m in univ), reverse=True)[universe_n - 1]
        univ = [m for m in univ if m["dv50"] >= cutoff]
    in_univ = {m["symbol"] for m in univ}
    eligible, pool = [], []
    for m in valid:
        sym = m["symbol"]
        trend_ok = m["close"] > m["sma200"] and _finite(m.get("sma50")) and m["sma50"] > m["sma200"]
        fund_ok = True
        if use_fund:
            fund_ok = (_finite(m.get("eps_yoy")) and _finite(m.get("rev_yoy")) and _finite(m.get("fund_age_days"))
                       and m["fund_age_days"] <= 150 and m["eps_yoy"] >= 0.15 and m["rev_yoy"] >= 0.10)
        factors_ok = all(_finite(m.get(k)) for k in ("mom", "fip", "res_rs"))
        is_entry = (sym in in_univ) and trend_ok and fund_ok and factors_ok
        if is_entry:
            eligible.append(m)
        if is_entry or ((sym in held_symbols) and above_keep_sma[sym]):
            pool.append(m)

    def ordered(members: list) -> list:
        sc = _cc_scores(members, use_fund)
        return [(members[i], sc[i]) for i in sorted((i for i in range(len(members)) if sc[i] is not None),
                                                    key=lambda i: -sc[i])]

    scored = ordered(pool)
    ranks = {m["symbol"]: idx + 1 for idx, (m, _) in enumerate(scored)}
    scores = {m["symbol"]: sc for m, sc in scored}
    eligible_ordered = [m["symbol"] for m, _ in (scored if len(pool) == len(eligible) else ordered(eligible))]
    return {"ranks": ranks, "scores": scores, "eligible_ordered": eligible_ordered,
            "above_keep_sma": above_keep_sma}


def cc_plan_targets(held_values: dict[str, float], ranks: dict[str, int], eligible_ordered: list[str],
                    above_keep_sma: dict[str, bool], target_sleeve_usd: float, top_n: int = 6,
                    keep_n: int = 18, max_name_pct: float = 0.25, nav: float = 0.0,
                    prev_sleeve_cash: float = 0.0) -> dict:
    """Quarterly Coffee-Can 6/18 target dollar values, sized as the backtest sizes them.
    - Held names with rank <= keep_n and close > 0.95 * SMA200 are kept (never trimmed back to 1/top_n, only rescaled
      with the sleeve's total quarterly allocation and trimmed to max_name_pct of the Coffee-Can sleeve).
    - Dropped names get target 0.0 (full exit).
    - The new names (up to top_n - len(kept), from `eligible_ordered`) share the remaining sleeve cash equally,
      each at most max_name_pct of the sleeve.
    `nav` is accepted for older callers and not used: the cap is a share of the sleeve, not of the account.
    Returns {'targets', 'kept', 'dropped', 'added', 'sleeve_cash'}."""
    target_sleeve_usd = max(0.0, float(target_sleeve_usd))
    max_per_name = (max_name_pct * target_sleeve_usd
                    if (_finite(max_name_pct) and max_name_pct > 0 and target_sleeve_usd > 0) else 1e18)
    active_held = {s: float(v) for s, v in held_values.items() if _finite(v) and v > 0}
    cur_sleeve = sum(active_held.values()) + max(0.0, float(prev_sleeve_cash or 0.0))
    scale = (target_sleeve_usd / cur_sleeve) if cur_sleeve > 1e-9 else 1.0
    targets: dict[str, float] = {}
    kept, dropped, added = [], [], []
    for sym, val in sorted(active_held.items()):
        rk = ranks.get(sym, 999999)
        if rk <= keep_n and bool(above_keep_sma.get(sym, False)):
            targets[sym] = min(val * scale, max_per_name)
            kept.append(sym)
        else:
            targets[sym] = 0.0
            dropped.append(sym)
    kept_sum = sum(targets[s] for s in kept)
    if kept_sum > target_sleeve_usd and kept_sum > 0:
        adj = target_sleeve_usd / kept_sum
        for s in kept:
            targets[s] *= adj
        kept_sum = target_sleeve_usd
    avail_cash = max(0.0, target_sleeve_usd - kept_sum)
    n_open = max(0, int(top_n) - len(kept))
    new = [sym for sym in eligible_ordered if sym not in kept][:n_open]
    if new and avail_cash > 0:
        slot_usd = min(avail_cash / len(new), max_per_name)
        for sym in new:
            targets[sym] = slot_usd
            added.append(sym)
    invested = sum(v for v in targets.values() if v > 0)
    return {"targets": targets, "kept": kept, "dropped": dropped, "added": added,
            "sleeve_cash": max(0.0, target_sleeve_usd - invested)}


# ------------------------------------------------------------------------------------------------ Reg-T guard
def regt_requirement(values: dict, pcs_risk: float = 0.0) -> float:
    return sum(REGT_RATE.get(s, 0.5) * abs(v) for s, v in values.items()) + max(0.0, pcs_risk)


def regt_scale_3p(targets: dict, nav: float, max_util: float = 0.95, pcs_risk: float = 0.0) -> dict:
    """Scale the 3-Pillar targets down until the Reg-T requirement of the target book fits max_util x NAV.
    Golden and Coffee-Can targets are never touched. Returns {'targets', 'scale', 'req_before', 'req_after', 'util_after'}."""
    req = regt_requirement(targets, pcs_risk)
    cap = max_util * nav
    scale = 1.0
    out = dict(targets)
    if req > cap and nav > 0:
        g_req = regt_requirement({s: v for s, v in targets.items() if SLEEVE_OF.get(s) != "3p"}, pcs_risk)
        p_req = regt_requirement({s: v for s, v in targets.items() if SLEEVE_OF.get(s) == "3p"})
        scale = max(0.0, min(1.0, (cap - g_req) / p_req)) if p_req > 0 else 1.0
        out = {s: (v * scale if SLEEVE_OF.get(s) == "3p" else v) for s, v in targets.items()}
    req_after = regt_requirement(out, pcs_risk)
    return {"targets": out, "scale": scale, "req_before": req, "req_after": req_after,
            "util_after": req_after / nav if nav > 0 else None}


# ------------------------------------------------------------------------------------------------ orders
def plan_orders(cur_shares: dict, prices: dict, target_values: dict, nav: float, min_trade_usd: float = 300.0,
                drift_band_pct: float = 0.02, forced: tuple = ()) -> list:
    """Target $ -> whole shares (floor) -> order list, SELLs first. A symbol trades only if
    |delta $| >= max(min_trade_usd, drift_band_pct x NAV), or the target is 0 while shares are held (exits are
    always full), or the symbol is in `forced` (Golden / Coffee-Can event trades always execute)."""
    band = max(min_trade_usd, drift_band_pct * nav)
    out = []
    for sym, tgt in target_values.items():
        px = prices.get(sym)
        cur = int(round(cur_shares.get(sym, 0) or 0))
        if not (_finite(px) and px > 0):
            continue
        tshares = int(math.floor(max(0.0, tgt) / px + 1e-9))
        delta = tshares - cur
        if delta == 0:
            continue
        notional = abs(delta) * px
        exit_full = tshares == 0 and cur > 0
        if exit_full:
            reason = "exit"
        elif sym in forced:
            reason = "event"
        elif notional >= band:
            reason = "drift"
        else:
            continue
        out.append({"symbol": sym, "sleeve": SLEEVE_OF.get(sym, "cc"), "action": "BUY" if delta > 0 else "SELL",
                    "qty": abs(delta), "price": px, "notional": notional, "target_shares": tshares,
                    "target_value": tgt, "reason": reason})
    out.sort(key=lambda o: (o["action"] != "SELL", o["symbol"]))
    return out


def clamp_buys(orders: list, budget: float, rates: dict = None) -> tuple:
    """Scale all BUY quantities by one factor so they fit `budget`. Returns (orders, factor).
    Without `rates` a BUY counts with its full dollar value. With `rates` ({symbol: Reg-T initial rate}, 50% for a
    symbol not listed, as in `regt_requirement`) it counts with the initial margin it needs, which is what a BUY
    takes out of the account's AvailableFunds; the backtest limits margin, not dollar value."""
    buys = [o for o in orders if o["action"] == "BUY"]

    def _need(o) -> float:
        return o["qty"] * o["price"] * (1.0 if rates is None else float(rates.get(o.get("symbol"), 0.5)))

    need = sum(_need(o) for o in buys)
    if need <= budget or need <= 0:
        return orders, 1.0
    f = max(0.0, budget) / need
    out = []
    for o in orders:
        if o["action"] == "BUY":
            q = int(math.floor(o["qty"] * f))
            if q <= 0:
                continue
            o = dict(o, qty=q, notional=q * o["price"], clamped=True)
        out.append(o)
    return out, f


def spread_bps(bid, ask):
    if not (_finite(bid) and _finite(ask)) or bid <= 0 or ask < bid:
        return None
    return (ask - bid) / ((ask + bid) / 2.0) * 1e4


# ------------------------------------------------------------------------------------------------ PCS
_SQ2 = math.sqrt(2.0)


def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / _SQ2))


def bs_put(S: float, K: float, T: float, r: float, q: float, v: float) -> float:
    if T <= 0:
        return max(K - S, 0.0)
    d1 = (math.log(S / K) + (r - q + 0.5 * v * v) * T) / (v * math.sqrt(T))
    d2 = d1 - v * math.sqrt(T)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * math.exp(-q * T) * _ncdf(-d1)


def put_delta(S: float, K: float, T: float, r: float, q: float, v: float) -> float:
    d1 = (math.log(S / K) + (r - q + 0.5 * v * v) * T) / (v * math.sqrt(T))
    return -math.exp(-q * T) * _ncdf(-d1)


def strike_for_delta(S: float, T: float, r: float, q: float, v: float, target: float) -> float:
    lo, hi = S * 0.3, S * 1.2
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if abs(put_delta(S, mid, T, r, q, v)) > target:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def iv_short(vix: float) -> float:
    return (0.923 + 0.0018 * vix) * vix / 100.0


def iv_long(vix: float) -> float:
    return (1.24 - 0.0005 * vix) * vix / 100.0


def pcs_spread_value(S: float, ks: float, kl: float, T: float, r: float, q: float, vix: float) -> float:
    """Model value (per 1x multiplier) of the short-put-spread liability; payoff at T <= 0."""
    if T <= 0:
        return pcs_payoff(S, ks, kl)
    return bs_put(S, ks, T, r, q, iv_short(vix)) - bs_put(S, kl, T, r, q, iv_long(vix))


def pcs_payoff(S: float, ks: float, kl: float) -> float:
    return max(ks - S, 0.0) - max(kl - S, 0.0)


def pcs_plan(S: float, vix: float, T: float, r: float = 0.04, q: float = 0.013, d_short: float = 0.30,
             d_long: float = 0.10, cost_frac: float = 0.02, step=1.0) -> dict:
    """Strikes by model delta (rounded to `step`; None = unrounded like the research), credit after costs."""
    ks = strike_for_delta(S, T, r, q, iv_short(vix), d_short)
    kl = strike_for_delta(S, T, r, q, iv_long(vix), d_long)
    if step:
        ks = round(ks / step) * step
        kl = round(kl / step) * step
        if kl >= ks:
            kl = ks - step
    credit = (bs_put(S, ks, T, r, q, iv_short(vix)) - bs_put(S, kl, T, r, q, iv_long(vix))) * (1 - cost_frac)
    width = ks - kl
    return {"ks": ks, "kl": kl, "credit": credit, "width": width, "risk_per_unit": width - credit, "T": T,
            "delta_short": put_delta(S, ks, T, r, q, iv_short(vix)), "delta_long": put_delta(S, kl, T, r, q, iv_long(vix))}


def pcs_contracts(risk_budget: float, width: float, credit: float, multiplier: float = XSP_MULTIPLIER) -> int:
    per = (width - credit) * multiplier
    if not (_finite(per) and per > 0) or risk_budget <= 0:
        return 0
    return int(math.floor(risk_budget / per + 1e-9))


def synthetic_expiry(today: date, is_trading_day, days: int = 30) -> date:
    d = today + timedelta(days=days)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def choose_expiry(today: date, expirations: list, lo: int = 25, hi: int = 35, target: int = 30):
    """Expiration closest to `target` calendar days, within [lo, hi]; None if none qualifies."""
    best = None
    for e in expirations:
        dte = (e - today).days
        if lo <= dte <= hi and (best is None or abs(dte - target) < abs((best - today).days - target)):
            best = e
    return best


# ------------------------------------------------------------------------------------------------ comparison
def _curve_stats(days: list, eq: list) -> dict:
    rets = [eq[i] / eq[i - 1] - 1.0 for i in range(1, len(eq))]
    peak, mdd = -1e300, 0.0
    for v in eq:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    n = len(rets)
    mean = sum(rets) / n if n else 0.0
    var = sum((r - mean) ** 2 for r in rets) / (n - 1) if n > 1 else 0.0
    sd = math.sqrt(var)
    years = {}
    months = {}
    prev = eq[0]
    last_y, last_m = days[0][:4], days[0][:7]
    y0, m0 = eq[0], eq[0]
    for d, v in zip(days, eq):
        if d[:4] != last_y:
            years[last_y] = prev / y0 - 1.0
            y0, last_y = prev, d[:4]
        if d[:7] != last_m:
            months[last_m] = prev / m0 - 1.0
            m0, last_m = prev, d[:7]
        prev = v
    years[last_y] = prev / y0 - 1.0
    months[last_m] = prev / m0 - 1.0
    return {"total_return": eq[-1] / eq[0] - 1.0, "max_dd": mdd, "ann_vol": sd * math.sqrt(252) if n > 1 else None,
            "sharpe": mean / sd * math.sqrt(252) if sd > 0 else None, "yearly": years, "monthly": months,
            "daily_pnl": [0.0] + [eq[i] - eq[i - 1] for i in range(1, len(eq))]}


def compare_curves(shorts: list, combo: list, base: float = 100_000.0) -> dict:
    """Align the shorts-ledger equity [(day, nav)] and the combo equity [(day, nav[, nav_incl_pcs])] from the
    combo's first recorded day, forward-fill gaps, normalise both to `base`, and compute the stats."""
    combo = sorted((r for r in combo if _finite(r[1]) and r[1] > 0), key=lambda r: r[0])
    shorts = sorted((r for r in shorts if _finite(r[1]) and r[1] > 0), key=lambda r: r[0])
    if not combo or not shorts:
        return {"ok": False, "reason": "need equity rows from both ledgers", "days": []}
    start = combo[0][0]
    s_map = {d: v for d, v in shorts}
    c_map = {r[0]: r for r in combo}
    days = sorted(d for d in set(s_map) | set(c_map) if d >= start)
    s_prev = next((v for d, v in reversed(shorts) if d <= start), None)
    c_prev = None
    rows = []
    for d in days:
        if d in s_map:
            s_prev = s_map[d]
        if d in c_map:
            c_prev = c_map[d]
        if s_prev is None or c_prev is None:
            continue
        incl = c_prev[2] if len(c_prev) > 2 and _finite(c_prev[2]) else c_prev[1]
        rows.append((d, s_prev, c_prev[1], incl))
    if len(rows) < 1:
        return {"ok": False, "reason": "no overlapping days", "days": []}
    s0, c0, i0 = rows[0][1], rows[0][2], rows[0][3]
    days = [r[0] for r in rows]
    s_n = [r[1] / s0 * base for r in rows]
    c_n = [r[2] / c0 * base for r in rows]
    i_n = [r[3] / i0 * base for r in rows]
    comb = [a + b for a, b in zip(s_n, c_n)]
    out = {"ok": True, "start": days[0], "end": days[-1], "base": base, "days": days, "shorts": s_n, "combo": c_n,
           "combo_incl_pcs": i_n, "combined": comb}
    if len(rows) >= 2:
        sr = [s_n[i] / s_n[i - 1] - 1 for i in range(1, len(s_n))]
        cr = [c_n[i] / c_n[i - 1] - 1 for i in range(1, len(c_n))]
        out["correlation"] = _corr(sr, cr)
    else:
        out["correlation"] = None
    out["stats"] = {"shorts": _curve_stats(days, s_n), "combo": _curve_stats(days, c_n),
                    "combo_incl_pcs": _curve_stats(days, i_n), "combined": _curve_stats(days, comb)}
    return out


def _corr(a: list, b: list):
    n = len(a)
    if n < 2:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    sa = math.sqrt(sum((x - ma) ** 2 for x in a))
    sb = math.sqrt(sum((x - mb) ** 2 for x in b))
    if sa == 0 or sb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)
