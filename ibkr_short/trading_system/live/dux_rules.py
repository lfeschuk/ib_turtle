"""Steven Dux setups for the live bot: pure rule functions (no broker, no I/O) so they can be unit-tested and replayed.

Two setups (research: ib_turtle/dux_v2, results in dux_v2_results.md):

GAP  — Gap-up short. Universe decided at the 9:30 open: open >= +100% above the prior close, open >= $3,
       prior close <= $60, 50-day average dollar volume < $150M (not a liquid large name), clean split history.
       Live entry: market short at 10:00 ET, stop = min(high-of-day-so-far x 1.02, entry x 1.25) (never closer
       than +3%), cover near the close (live: market order at 15:44; research: the close). No Dux sector / market-cap / float filters (they did not help
       out-of-sample); pre-market volume and other Dux criteria are recorded in the trace for later study.
FRD  — First Red Day, "dollar block" version. Climax day t = a run of >= 3 green closes with rising dollar volume
       and a >= 150% range (or 2 days and >= 400%), where day t's dollar volume reached the dollar block for the
       stock's initial market cap (<= $50M -> $1B, <= $150M -> $3B, <= $300M -> $5B, else $10B). Next morning:
       short at the open unless the open already gave back > 50% of the run; stop = max(open x 1.15,
       min(climax high x 1.02, open x 1.25)); cover at the close.

Every decision is returned with a trace: one row per rule with the measured value, the threshold and pass/fail.
`simulate_variants` replays one day of 1-minute bars through all research entry variants for the shadow book.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

FRIC_INTRA = 0.010       # round-trip slippage + commissions assumed by the research (net returns)
STOP_SLIP = 0.010        # extra slippage on every stop fill in the research model
LAST_ENTRY_MIN = 15 * 60

SETUP_GAP = "GAP"
SETUP_FRD = "FRD"

# Live gap-short variant (what places real orders); the shadow book records all of VARIANTS_GAP.
LIVE_GAP_VARIANT = "X_T1_cap25"
VARIANTS_GAP = ("A0_open", "A1_0931", "T1_1000", "T2_1030", "T3_1100", "R5", "R15", "R30", "V1_vwap",
                "D1_dux", "D2_dux_tgt25", "X_T1_cap25", "X_V1_cap25")
VARIANTS_FRD = ("F0_open", "F1_0931")
# Backtest expectations (net per trade, 2024-26 minute study / 2019-26 daily for FRD) for the live edge check.
EXPECTED_NET = {"X_T1_cap25": 0.0547, "T1_1000": 0.0533, "V1_vwap": 0.0553, "A0_open": 0.0294, "R15": 0.0549,
                "F0_open": 0.132}


@dataclass
class MinuteBar:
    minute: int          # minutes after midnight ET (570 = 9:30)
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Trace:
    """Rule-by-rule record of one decision."""
    rows: list = field(default_factory=list)

    def check(self, rule: str, value, threshold, passed: bool, note: str = "") -> bool:
        self.rows.append({"rule": rule, "value": _clean(value), "threshold": _clean(threshold),
                          "passed": bool(passed), "note": note})
        return bool(passed)

    def info(self, rule: str, value, note: str = "") -> None:
        self.rows.append({"rule": rule, "value": _clean(value), "threshold": None, "passed": None, "note": note})

    @property
    def ok(self) -> bool:
        return all(r["passed"] is not False for r in self.rows)

    def failed(self) -> list:
        return [r["rule"] for r in self.rows if r["passed"] is False]


def _clean(x):
    if isinstance(x, float):
        return None if not math.isfinite(x) else round(x, 6)
    return x


def _finite(*xs) -> bool:
    return all(isinstance(x, (int, float)) and math.isfinite(x) for x in xs)


# ----------------------------------------------------------------------------------------------------- GAP rules
@dataclass
class GapRules:
    min_gap: float = 1.00
    min_open: float = 3.00
    max_prev_close: float = 60.0
    max_dv50: float = 150e6
    premarket_watch_gap: float = 0.50     # pre-market gap that puts a symbol on the 9:25 watch list


def dollar_vol(bar) -> float:
    dv = getattr(bar, "dollar_vol", None)
    if dv is not None and _finite(dv) and dv > 0:
        return float(dv)
    return float(bar.close) * float(bar.volume)


def eval_gap_open(symbol: str, prior_bars: list, open_px: float, rules: GapRules, split_flag: bool = False,
                  premarket: dict | None = None) -> Trace:
    """Universe check at the 9:30 open. `prior_bars` are completed daily bars before today (oldest first)."""
    t = Trace()
    if not prior_bars:
        t.check("history", 0, ">= 1 prior daily bar", False)
        return t
    prev_close = float(prior_bars[-1].close)
    gap = open_px / prev_close - 1.0 if prev_close > 0 and _finite(open_px) else float("nan")
    t.check("gap_open", gap, f">= {rules.min_gap:.2f}", _finite(gap) and gap >= rules.min_gap,
            f"open {open_px:.4g} vs prior close {prev_close:.4g}")
    t.check("open_price", open_px, f">= {rules.min_open}", _finite(open_px) and open_px >= rules.min_open)
    t.check("prior_close", prev_close, f"<= {rules.max_prev_close}", prev_close <= rules.max_prev_close)
    last50 = prior_bars[-50:]
    dv50 = sum(dollar_vol(b) for b in last50) / len(last50)
    t.check("avg_dollar_vol_50d", dv50, f"< {rules.max_dv50:.0f}", dv50 < rules.max_dv50, "proxy for 'not top-500'")
    t.check("split_clean", not split_flag, "quote close matches history", not split_flag)
    if premarket:
        for k in ("pm_last", "pm_gap", "pm_volume", "pm_high", "pm_dollar_vol"):
            if k in premarket:
                t.info(k, premarket[k], "Dux: pre-market volume > 50M shares = crowded (recorded, not a filter)"
                       if k == "pm_volume" else "")
    return t


def gap_entry_plan(bars_before: list, ref_px: float) -> tuple[dict, Trace]:
    """10:00 entry plan from the 1-minute bars 9:30..9:59 and the current price `ref_px`."""
    t = Trace()
    if not bars_before:
        t.check("minute_bars", 0, ">= 1 bar before 10:00", False)
        return {}, t
    hod = max(b.high for b in bars_before)
    open_px = bars_before[0].open
    dv_before = sum(b.close * b.volume for b in bars_before)
    stop = max(min(hod * 1.02, ref_px * 1.25), ref_px * 1.03)
    t.info("open_930", open_px)
    t.info("high_of_day_before_entry", hod)
    t.info("ref_price_at_entry", ref_px)
    t.info("dollar_vol_before_entry", dv_before)
    t.info("price_vs_hod", ref_px / hod - 1.0 if hod > 0 else None,
           "recorded only: the backtested X_T1_cap25 entry does not filter on it")
    t.info("stop", stop, "min(HOD x1.02, entry x1.25), at least entry x1.03")
    return {"stop": stop, "hod": hod, "open": open_px, "dv_before": dv_before}, t


# ----------------------------------------------------------------------------------------------------- FRD rules
@dataclass
class FrdRules:
    min_streak: int = 3
    min_range_3d: float = 1.50
    min_range_2d: float = 4.00
    blocks: tuple = ((50e6, 1e9), (150e6, 3e9), (300e6, 5e9), (float("inf"), 10e9))
    max_giveback: float = 0.50
    min_price: float = 2.50
    max_prev_close: float = 60.0      # research universe (dux_v2/events._base_masks), known before the climax day
    max_dv50: float = 150e6


def dollar_block(init_mcap: float | None, rules: FrdRules) -> float:
    if init_mcap is None or not _finite(init_mcap) or init_mcap <= 0:
        return rules.blocks[0][1]          # unknown market cap -> the smallest block
    for cap, block in rules.blocks:
        if init_mcap <= cap:
            return block
    return rules.blocks[-1][1]


def eval_frd_climax(symbol: str, bars: list, init_mcap_now: float | None, rules: FrdRules) -> tuple[dict, Trace]:
    """Is the last completed daily bar in `bars` a climax day? `init_mcap_now` = market cap at today's close
    (scaled back to the day before the run with the price ratio). Returns (plan for tomorrow, trace)."""
    t = Trace()
    if len(bars) < 6:
        t.check("history", len(bars), ">= 6 daily bars", False)
        return {}, t
    n = 0
    for k in range(len(bars) - 1, 0, -1):
        if bars[k].close > bars[k - 1].close and dollar_vol(bars[k]) > dollar_vol(bars[k - 1]):
            n += 1
        else:
            break
    base = bars[-1 - n] if n < len(bars) else bars[0]
    climax = bars[-1]
    rng = climax.high / base.close - 1.0 if base.close > 0 else float("nan")
    t.info("green_streak_rising_dv", n)
    t.info("base_close", base.close, f"close before the run ({base.day[:10]})")
    ok_run = (n >= rules.min_streak and rng >= rules.min_range_3d) or (n == 2 and rng >= rules.min_range_2d)
    t.check("run", f"{n} days, range {rng:.0%}" if _finite(rng) else f"{n} days",
            f">= {rules.min_streak} days & >= {rules.min_range_3d:.0%}, or 2 days & >= {rules.min_range_2d:.0%}",
            bool(ok_run))
    t.check("price", climax.close, f">= {rules.min_price}", climax.close >= rules.min_price)
    prev = bars[-2]
    t.check("prior_close", prev.close, f"<= {rules.max_prev_close}", prev.close <= rules.max_prev_close,
            "close the day before the climax day")
    before = bars[-51:-1]
    dv50 = sum(dollar_vol(b) for b in before) / len(before)
    t.check("avg_dollar_vol_50d", dv50, f"< {rules.max_dv50:.0f}", dv50 < rules.max_dv50,
            f"{len(before)} days before the climax day; proxy for 'not top-500'")
    init = None
    if init_mcap_now is not None and _finite(init_mcap_now) and climax.close > 0:
        init = init_mcap_now * base.close / climax.close
    block = dollar_block(init, rules)
    dv = dollar_vol(climax)
    t.info("initial_mcap", init, "market cap the day before the run (now x base/close); None = unknown -> $1B block")
    t.check("dollar_block", dv, f">= {block:.0f}", dv >= block, "climax-day dollar volume vs block for initial mcap")
    plan = {"climax_day": climax.day[:10], "climax_high": climax.high, "climax_close": climax.close,
            "base_close": base.close, "streak": n, "range": rng, "block": block, "dollar_vol": dv, "init_mcap": init}
    return plan, t


def frd_entry_plan(plan: dict, open_px: float, rules: FrdRules) -> tuple[dict, Trace]:
    t = Trace()
    hc, base = plan["climax_high"], plan["base_close"]
    gain = hc - base
    give = (hc - open_px) / gain if gain > 0 else float("inf")
    t.info("open_930", open_px)
    t.check("not_over_gapped", give, f"<= {rules.max_giveback:.0%} of the run given back at the open",
            give <= rules.max_giveback and open_px <= hc * 1.05)
    stop = max(open_px * 1.15, min(hc * 1.02, open_px * 1.25))
    t.info("stop", stop, "max(open x1.15, min(climax high x1.02, open x1.25))")
    return {"stop": stop}, t


# ------------------------------------------------------------------------------------------------ shadow variants
def _run_short(o, h, l, c, k0: int, stop: float, target: float = float("nan")) -> tuple[float, str, int]:
    e = o[k0]
    for k in range(k0, len(o)):
        if k > k0 and o[k] >= stop:
            return 1.0 - o[k] * (1 + STOP_SLIP) / e, "jump-stop", k
        if h[k] >= stop:
            fill = max(stop, o[k]) if k > k0 else stop
            return 1.0 - fill * (1 + STOP_SLIP) / e, "stop", k
        if _finite(target) and l[k] <= target:
            return 1.0 - target / e, "target", k
    return 1.0 - c[-1] / e, "close", len(o) - 1


def simulate_variants(bars: list, setup: str = SETUP_GAP, frd_plan: dict | None = None) -> dict:
    """Replay one day of 1-minute RTH bars (oldest first) through every research variant.

    Returns {variant: {"entry_min", "entry_px", "stop", "reason", "gross", "net"}} (net = gross - FRIC_INTRA);
    variants that never trigger get reason "none". Mirrors ib_turtle/dux_v2/minute_sim.py (parity-tested).
    """
    out: dict = {}
    if len(bars) < 30 or bars[0].minute > 9 * 60 + 35:
        return out
    m = [b.minute for b in bars]
    o = [b.open for b in bars]
    h = [b.high for b in bars]
    l = [b.low for b in bars]
    c = [b.close for b in bars]
    v = [b.volume for b in bars]
    n = len(bars)
    hod, run = [], -1e18
    for x in h:
        run = max(run, x)
        hod.append(run)

    def at(minute: int):
        for k, mm in enumerate(m):
            if mm >= minute:
                return k
        return None

    def rec(name, k0, stop, target=float("nan")):
        if k0 is None or k0 >= n or m[k0] >= LAST_ENTRY_MIN or not _finite(stop):
            out[name] = {"entry_min": None, "entry_px": None, "stop": None, "reason": "none", "gross": None,
                         "net": None}
            return
        stop = max(stop, o[k0] * 1.03)
        g, why, _ = _run_short(o, h, l, c, k0, stop, target)
        out[name] = {"entry_min": m[k0], "entry_px": o[k0], "stop": stop, "reason": why, "gross": g,
                     "net": g - FRIC_INTRA}

    if setup == SETUP_FRD:
        if not frd_plan:
            return out
        hc = frd_plan["climax_high"]
        for name, k0 in (("F0_open", 0), ("F1_0931", at(571))):
            if k0 is None:
                continue
            e = o[k0]
            rec(name, k0, max(e * 1.15, min(hc * 1.02, e * 1.25)))
        return out

    rec("A0_open", 0, o[0] * 1.25)
    k = at(571)
    rec("A1_0931", k, o[k] * 1.25 if k is not None else float("nan"))
    for name, minute in (("T1_1000", 600), ("T2_1030", 630), ("T3_1100", 660)):
        k = at(minute)
        rec(name, k, hod[k - 1] * 1.02 if k else float("nan"))
    for name, nmin in (("R5", 5), ("R15", 15), ("R30", 30)):
        end = at(570 + nmin)
        if end is None or end == 0:
            rec(name, None, float("nan"))
            continue
        or_lo, or_hi = min(l[:end]), max(h[:end])
        trig = next((k for k in range(end, n - 1) if c[k] < or_lo), None)
        rec(name, None if trig is None else trig + 1, or_hi * 1.01)
    cum_pv, cum_v, vw = 0.0, 0.0, []
    for k in range(n):
        cum_pv += (h[k] + l[k] + c[k]) / 3.0 * v[k]
        cum_v += v[k]
        vw.append(cum_pv / max(cum_v, 1e-9))
    start = at(585)
    vtrig = None if start is None else next((k for k in range(start, n - 1) if c[k] < vw[k]), None)
    rec("V1_vwap", None if vtrig is None else vtrig + 1, hod[vtrig] * 1.02 if vtrig is not None else float("nan"))
    k1030 = at(630) or n
    d_entry, d_stop = None, float("nan")
    k_start = at(600)
    if k_start is not None:
        for k in range(k_start, n - 1):
            if m[k] > 690:
                break
            if hod[min(k, k1030) - 1] < o[0] * 1.20:
                continue
            w0 = at(m[k] - 30)
            if w0 is None or w0 >= k or m[k] - m[w0] < 30:
                continue
            wl, wh = min(l[w0:k]), max(h[w0:k])
            if wh / wl - 1.0 <= 0.15 and c[k] < wl:
                d_entry, d_stop = k + 1, wh * 1.01
                break
    rec("D1_dux", d_entry, d_stop)
    rec("D2_dux_tgt25", d_entry, d_stop, o[d_entry] * 0.75 if d_entry is not None and d_entry < n else float("nan"))
    k = at(600)
    rec("X_T1_cap25", k, min(hod[k - 1] * 1.02, o[k] * 1.25) if k else float("nan"))
    if vtrig is not None and vtrig + 1 < n:
        rec("X_V1_cap25", vtrig + 1, min(hod[vtrig] * 1.02, o[vtrig + 1] * 1.25))
    else:
        rec("X_V1_cap25", None, float("nan"))
    return out
