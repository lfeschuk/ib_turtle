"""Stage 5: Intraday Microstructure Verification (15m / 60m Yahoo Bars on 2024-2026 100%+ Gappers)
and Price-Tier / Dollar-Volume / Market-Cap / Reverse-Split Survivorship Sensitivity Audit.
"""
import sys
import warnings
from importlib import import_module
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import fundamentals, indicators as ind  # noqa: E402

mod01 = import_module("01_explore_events")
mod02 = import_module("02_short_setups_study")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def run_tier_and_survivorship_audit():
    panel = mod01.build_or_load_sc_panel(force=False)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]
    T, N = C.shape

    pit_md = mod01.build_pit_mcap_and_dilution(dates, tickers, RAW)
    mcap_prev = ind.shift(pit_md["mcap"], 1)

    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    s200_prev = ind.shift(ind.sma(C, 200), 1)
    hi52_prev = ind.shift(ind.rolling_max(H, 252), 1)

    liq_prev = (prev_raw >= 10.0) & (prev_dv50 >= 5e6) & np.isfinite(prev_c)
    dv_masked = np.where(liq_prev, prev_dv50, np.nan)
    ranks_prev = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    is_top500_prev = liq_prev & (ranks_prev <= 500)
    split_near = (SPLIT > 0) | (ind.shift(SPLIT, 1) > 0) | (ind.shift(SPLIT, -1) > 0)

    # Cumulative future reverse-split ratio from day t to end of sample:
    # raw_close[t] / close[t] (since close[t] = raw_close[t] / later_splits)
    with np.errstate(divide="ignore", invalid="ignore"):
        later_split_factor = RAW / np.maximum(C, 1e-9)
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )

    sc_base = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 5e6)
        & (H > L * 1.05)
        & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C) & np.isfinite(prev_c)
    )

    # Canonical Bagholder Exhaustion Setup (S5b): High >= +100%, CIR <= 0.50, Close >= +30%, Bagholder
    core_sig = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct

    t_2001 = int(np.searchsorted(dates, pd.Timestamp("2001-01-01")))
    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))

    sub_slices = [
        ("1. Full Baseline (Pre-Price $0.50-$30, Event DV >= $5M)", core_sig),
        ("2. Pre-Gap Raw Price >= $1.00 (Excludes sub-$1 pennies)", core_sig & (prev_raw >= 1.00)),
        ("3. Pre-Gap Raw Price >= $2.00 (Excludes <$2 stocks)", core_sig & (prev_raw >= 2.00)),
        ("4. Pre-Gap Raw Price >= $3.00 (Excludes <$3 stocks)", core_sig & (prev_raw >= 3.00)),
        ("5. Event-Day Dollar Vol >= $15M (High Liquidity)", core_sig & (DV >= 15e6)),
        ("6. Event-Day Dollar Vol >= $30M (Institutional Liquidity)", core_sig & (DV >= 30e6)),
        ("7. Event-Day Dollar Vol >= $50M (Mega-Volume Pumps)", core_sig & (DV >= 50e6)),
        ("8. ZERO Future Reverse Splits (later_split_factor ~ 1.0, No RS survivors)",
         core_sig & (later_split_factor >= 0.80) & (later_split_factor <= 1.25)),
        ("9. Future Reverse-Split Stocks Only (later_split_factor < 0.80)",
         core_sig & (later_split_factor < 0.80)),
        ("10. PIT EDGAR Market Cap < $100M (Micro-Cap)",
         core_sig & (mcap_prev > 0) & (mcap_prev < 100e6)),
        ("11. PIT EDGAR Market Cap $100M - $1B (Small-Cap)",
         core_sig & (mcap_prev >= 100e6) & (mcap_prev < 1000e6)),
    ]

    for era_name, t0, t1 in [
        ("TRAIN (2001-2018)", t_2001, t_2019),
        ("OOS TEST (2019-2026)", t_2019, None),
    ]:
        rows = []
        for sname, smask in sub_slices:
            df_ev = mod02.simulate_short_events(
                O, H, L, C, dates, smask,
                entry_Timing="close_d1", hold_days=10, stop_pct=0.25,
                use_d1_high_stop=True, target_pct=0.40,
                t_start=t0, t_end=t1,
            )
            rows.append(mod02.summarize_events(df_ev, sname))
        res_df = pd.DataFrame(rows).set_index("Setup")
        print(f"\n==================== TIER & SURVIVORSHIP AUDIT: {era_name} ====================")
        print(res_df.round(4).to_string())
        tag = "train" if "TRAIN" in era_name else "test"
        res_df.to_csv(OUT_DIR / f"stage5_tier_audit_{tag}.csv")


def run_intraday_1h_verification():
    """Download actual 1-hour (60m) intraday bars from Yahoo Finance (available for the past ~730 days:
    Oct 2024 - Oct 2026) on 100%+ small-cap gap/surge events to test true intraday entry mechanics
    with ZERO daily-bar ordering ambiguity!
    """
    panel = mod01.build_or_load_sc_panel(force=False)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]

    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    liq_prev = (prev_raw >= 10.0) & (prev_dv50 >= 5e6) & np.isfinite(prev_c)
    dv_masked = np.where(liq_prev, prev_dv50, np.nan)
    ranks_prev = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    is_top500_prev = liq_prev & (ranks_prev <= 500)
    split_near = (SPLIT > 0) | (ind.shift(SPLIT, 1) > 0) | (ind.shift(SPLIT, -1) > 0)

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0

    # Events in last 700 calendar days (Nov 2024 - Oct 2026) where Yahoo 60m intraday data exists
    t_recent = int(np.searchsorted(dates, pd.Timestamp("2024-11-15")))
    ev_mask = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 10e6)
        & (surge_high >= 1.00)
    )
    ev_mask[:t_recent] = False
    ev_mask[-15:] = False

    ts, js = np.nonzero(ev_mask)
    # Deduplicate cooldown 10d per ticker
    events = []
    last_t = {}
    for t, j in zip(ts, js):
        if t - last_t.get(j, -999) >= 10:
            last_t[j] = t
            events.append((t, j, tickers[j], dates[t]))

    print(f"\nFound {len(events)} recent 100%+ small-cap surge events (DV >= $10M, Nov 2024 - Oct 2026) for 1-hour intraday audit...")
    uniq_syms = sorted(list({sym for _, _, sym, _ in events}))

    # Download 60m bars in batches of 40
    bars_1h = {}
    for i in range(0, len(uniq_syms), 40):
        chunk = uniq_syms[i:i + 40]
        try:
            df = yf.download(chunk, period="720d", interval="60m", auto_adjust=False, group_by="ticker", threads=True, progress=False)
            for sym in chunk:
                try:
                    sub = df[sym].dropna(subset=["Open", "High", "Low", "Close"]) if isinstance(df.columns, pd.MultiIndex) else df.dropna(subset=["Open", "High", "Low", "Close"])
                    if len(sub) > 0:
                        sub.index = pd.DatetimeIndex(sub.index).tz_convert("America/New_York").tz_localize(None)
                        bars_1h[sym] = sub
                except Exception:
                    pass
        except Exception as e:
            print("1h download batch warning:", e)

    print(f"Downloaded 60m intraday bars for {len(bars_1h)}/{len(uniq_syms)} tickers.")

    # Compare 4 causal intraday strategies on Day 1 using true chronological 1-hour bars:
    # 1. Blind 9:30 AM Open Short (Bar 0 Open -> Day 1 16:00 Close, +25% intraday stop)
    # 2. Intraday VWAP Breakdown After >=+100% Spike (Wait for cumulative intraday High >= 2.0 * prev_close,
    #    then short at close of first 1h bar that closes below cumulative intraday VWAP; stop at intraday High * 1.02
    #    capped at +25%, cover at Day 1 Close OR hold to Day 5 Close)
    # 3. Intraday First-Red-Hour After >=+100% Spike (Wait for cumulative intraday High >= 2.0 * prev_close,
    #    then short at close of first 1h bar with Close < Open and Close <= 0.85 * cum_high; cover at Day 1 Close or Day 5 Close)
    # 4. Afternoon 3:30 PM / 4:00 PM Exhaustion Entry (Confirm full-day CIR <= 0.50 at final hour, hold to Day 5 Close)
    strat_records = {k: [] for k in ("1_Blind_930_Open_to_Close", "2_VWAP_Break_Intraday_to_Close",
                                     "3_VWAP_Break_Hold_5d", "4_First_Red_Hour_After_100pct_to_Close",
                                     "5_EOD_Exhaustion_CIR50_Hold_5d")}

    for t, j, sym, dt in events:
        if sym not in bars_1h:
            continue
        sub = bars_1h[sym]
        day_str = dt.strftime("%Y-%m-%d")
        d1_bars = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1_bars) < 3:
            continue

        # Scale 1h bars to match split-adjusted panel on date t if needed
        scale = float(C[t, j]) / float(d1_bars["Close"].iloc[-1])
        o_1h = d1_bars["Open"].to_numpy(float) * scale
        h_1h = d1_bars["High"].to_numpy(float) * scale
        l_1h = d1_bars["Low"].to_numpy(float) * scale
        c_1h = d1_bars["Close"].to_numpy(float) * scale
        v_1h = np.maximum(d1_bars["Volume"].to_numpy(float), 1.0)
        pc = float(prev_c[t, j])

        # Cumulative intraday VWAP and High
        typ_px = (h_1h + l_1h + c_1h) / 3.0
        cum_vwap = np.cumsum(typ_px * v_1h) / np.cumsum(v_1h)
        cum_high = np.maximum.accumulate(h_1h)

        slip = 0.005
        loc = 0.0075
        bor_d = 0.50 / 252.0

        # 1. Blind 9:30 Open Short (if Open Gap >= +100% or all >=+100% surges at open)
        if o_1h[0] / pc - 1.0 >= 1.00:
            epx = o_1h[0] * (1.0 - slip)
            spx = epx * 1.25
            stopped = False
            for b in range(len(d1_bars)):
                if h_1h[b] >= spx:
                    xpx = spx * (1.0 + slip + 0.02)
                    stopped = True
                    break
            if not stopped:
                xpx = c_1h[-1] * (1.0 + slip)
            strat_records["1_Blind_930_Open_to_Close"].append(
                {"t": t, "net_ret": (1.0 - xpx / epx) - loc, "reason": "stop" if stopped else "eod",
                 "raw_ret": 1.0 - c_1h[-1] / o_1h[0], "mae": np.max(h_1h) / o_1h[0] - 1.0}
            )

        # 2 & 3. Intraday VWAP Breakdown after cumulative High >= 2.0 * prev_close (+100%)
        trig_b = None
        for b in range(len(d1_bars) - 1):  # must trigger before final 4pm close to be an intraday entry
            if cum_high[b] >= 2.0 * pc and c_1h[b] < cum_vwap[b] and c_1h[b] >= 1.30 * pc:
                trig_b = b
                break
        if trig_b is not None:
            epx = c_1h[trig_b] * (1.0 - slip)
            spx = min(epx * 1.25, max(cum_high[trig_b] * 1.01, epx * 1.08))
            # Intraday to 4pm Close
            stopped = False
            for b in range(trig_b + 1, len(d1_bars)):
                if h_1h[b] >= spx:
                    xpx = spx * (1.0 + slip + 0.02)
                    stopped = True
                    break
            if not stopped:
                xpx = c_1h[-1] * (1.0 + slip)
            rem_max_h = np.max(h_1h[trig_b + 1:]) if trig_b + 1 < len(d1_bars) else c_1h[trig_b]
            strat_records["2_VWAP_Break_Intraday_to_Close"].append(
                {"t": t, "net_ret": (1.0 - xpx / epx) - loc, "reason": "stop" if stopped else "eod",
                 "raw_ret": 1.0 - c_1h[-1] / c_1h[trig_b], "mae": rem_max_h / c_1h[trig_b] - 1.0}
            )
            # Hold up to 5 days (+35% target)
            if not stopped:
                # Continue through days t+1 .. t+5
                tau_end = min(len(dates) - 1, t + 5)
                xpx5 = None
                nights = 0
                tgt_px = epx * (1.0 - 0.35)
                for tau in range(t + 1, tau_end + 1):
                    nights += 1
                    od, hd, ld, cd = float(O[tau, j]), float(H[tau, j]), float(L[tau, j]), float(C[tau, j])
                    if hd >= spx:
                        xpx5 = max(od, spx) * (1.0 + slip + 0.02)
                        stopped = True
                        break
                    if ld <= tgt_px:
                        xpx5 = (od if od < tgt_px else tgt_px) * (1.0 + slip)
                        break
                if xpx5 is None:
                    xpx5 = float(C[tau_end, j]) * (1.0 + slip)
                strat_records["3_VWAP_Break_Hold_5d"].append(
                    {"t": t, "net_ret": (1.0 - xpx5 / epx) - loc - nights * bor_d,
                     "reason": "stop" if stopped else "hold5d",
                     "raw_ret": 1.0 - float(C[tau_end, j]) / c_1h[trig_b],
                     "mae": max(rem_max_h, float(np.nanmax(H[t + 1:tau_end + 1, j]))) / c_1h[trig_b] - 1.0}
                )
            else:
                strat_records["3_VWAP_Break_Hold_5d"].append(
                    {"t": t, "net_ret": (1.0 - xpx / epx) - loc, "reason": "stop",
                     "raw_ret": 1.0 - c_1h[-1] / c_1h[trig_b], "mae": rem_max_h / c_1h[trig_b] - 1.0}
                )

        # 4. First Red Hour after >=+100% spike (c_1h[b] < o_1h[b] and >=15% off cum_high[b])
        trig_r = None
        for b in range(len(d1_bars) - 1):
            if cum_high[b] >= 2.0 * pc and c_1h[b] < o_1h[b] and c_1h[b] <= 0.85 * cum_high[b] and c_1h[b] >= 1.30 * pc:
                trig_r = b
                break
        if trig_r is not None:
            epx = c_1h[trig_r] * (1.0 - slip)
            spx = min(epx * 1.25, max(cum_high[trig_r] * 1.01, epx * 1.08))
            stopped = False
            for b in range(trig_r + 1, len(d1_bars)):
                if h_1h[b] >= spx:
                    xpx = spx * (1.0 + slip + 0.02)
                    stopped = True
                    break
            if not stopped:
                xpx = c_1h[-1] * (1.0 + slip)
            rem_max_h = np.max(h_1h[trig_r + 1:]) if trig_r + 1 < len(d1_bars) else c_1h[trig_r]
            strat_records["4_First_Red_Hour_After_100pct_to_Close"].append(
                {"t": t, "net_ret": (1.0 - xpx / epx) - loc, "reason": "stop" if stopped else "eod",
                 "raw_ret": 1.0 - c_1h[-1] / c_1h[trig_r], "mae": rem_max_h / c_1h[trig_r] - 1.0}
            )

        # 5. EOD Exhaustion (CIR <= 0.50 at 4pm close) -> Hold 5d (+35% target, +25% stop)
        cir_d1 = (c_1h[-1] - np.min(l_1h)) / max(np.max(h_1h) - np.min(l_1h), 1e-6)
        if np.max(h_1h) >= 2.0 * pc and cir_d1 <= 0.50 and c_1h[-1] >= 1.30 * pc:
            epx = c_1h[-1] * (1.0 - slip)
            spx = min(epx * 1.25, max(np.max(h_1h) * 1.01, epx * 1.08))
            tau_end = min(len(dates) - 1, t + 5)
            xpx5 = None
            stopped = False
            nights = 0
            tgt_px = epx * (1.0 - 0.35)
            for tau in range(t + 1, tau_end + 1):
                nights += 1
                od, hd, ld, cd = float(O[tau, j]), float(H[tau, j]), float(L[tau, j]), float(C[tau, j])
                if hd >= spx:
                    xpx5 = max(od, spx) * (1.0 + slip + 0.02)
                    stopped = True
                    break
                if ld <= tgt_px:
                    xpx5 = (od if od < tgt_px else tgt_px) * (1.0 + slip)
                    break
            if xpx5 is None:
                xpx5 = float(C[tau_end, j]) * (1.0 + slip)
            strat_records["5_EOD_Exhaustion_CIR50_Hold_5d"].append(
                {"t": t, "net_ret": (1.0 - xpx5 / epx) - loc - nights * bor_d,
                 "reason": "stop" if stopped else "hold5d",
                 "raw_ret": 1.0 - float(C[tau_end, j]) / c_1h[-1],
                 "mae": float(np.nanmax(H[t + 1:tau_end + 1, j])) / c_1h[-1] - 1.0}
            )

    rows = []
    for k, recs in strat_records.items():
        rows.append(mod02.summarize_events(pd.DataFrame(recs), k))
    df_1h = pd.DataFrame(rows).set_index("Setup")
    print("\n==================== 1-HOUR INTRADAY MICROSTRUCTURE AUDIT (NOV 2024 - OCT 2026) ====================")
    print(df_1h.round(4).to_string())
    df_1h.to_csv(OUT_DIR / "stage5_intraday_1h_audit.csv")


if __name__ == "__main__":
    run_tier_and_survivorship_audit()
    run_intraday_1h_verification()
