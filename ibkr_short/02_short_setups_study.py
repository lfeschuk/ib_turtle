"""Stage 3: Forensic Dissection of Canonical Short Setups on 100%+ Small-Cap Gaps & Parabolic Surges.
Evaluates both raw horizon returns, Maximum Adverse Excursion (intraday/overnight squeeze risk),
and path-dependent realistic short trade returns (with hard buy-stops, overnight gap-through penalties,
upfront locate fees, daily hard-to-borrow fees, and bid-ask slippage).

Strictly separates Training Era (2001-2018 / 2011-2018 for EDGAR) from Out-of-Sample Test Era (2019-2026).
"""
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import fundamentals, indicators as ind  # noqa: E402
from importlib import import_module  # noqa: E402

mod01 = import_module("01_explore_events")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def simulate_short_events(
    O, H, L, C, dates, mask,
    entry_Timing="close_d1",       # "open_d1" | "close_d1" | "open_d2" | "d2_stop_break"
    d2_break_mult=0.97,            # for d2_stop_break: trigger short if Day 2 breaks <= d2_break_mult * C[t] (and O[t+1] < 1.15*C[t])
    hold_days=5,
    stop_pct=0.25,                 # hard buy-stop above entry (e.g. +25%)
    use_d1_high_stop=False,        # if True, stop = min(entry*(1+stop_pct), max(H[t]*1.01, entry*1.10))
    target_pct=0.0,                # profit target (e.g. 0.35 = +35% short profit, 0 = hold for hold_days)
    slip_side=0.005,               # 0.50% slippage per side (1.00% round-trip)
    stop_extra_slip=0.02,          # extra +2.0% halt/squeeze slippage when a buy-stop is triggered
    locate_fee=0.0075,             # 0.75% upfront HTB locate fee
    borrow_annual=0.50,            # 50%/yr annualized HTB borrow fee (~0.20%/trading day overnight)
    cooldown=10,
    t_start=0,
    t_end=None,
):
    """Simulate every short event in `mask[t, j]` with full path-dependent intraday highs/lows,
    overnight gap-through stop fills, profit targets, and realistic HTB frictions.
    """
    T, N = C.shape
    if t_end is None:
        t_end = T - hold_days - 3
    else:
        t_end = min(t_end, T - hold_days - 3)

    # Apply per-ticker cooldown
    m = mask.copy()
    m[:t_start] = False
    m[t_end:] = False
    for j in range(N):
        ts = np.flatnonzero(m[t_start:t_end, j]) + t_start
        if len(ts) > 1:
            last = -10**9
            for t in ts:
                if t - last < cooldown:
                    m[t, j] = False
                else:
                    last = t

    ts, js = np.nonzero(m)
    if len(ts) == 0:
        return pd.DataFrame()

    daily_borrow = borrow_annual / 252.0
    records = []

    for t, j in zip(ts, js):
        # Determine entry price and start bar tau0
        if entry_Timing == "open_d1":
            entry_raw = float(O[t, j])
            if not np.isfinite(entry_raw) or entry_raw <= 0:
                continue
            entry_px = entry_raw * (1.0 - slip_side)  # short entry fills lower by slip_side
            stop_px = entry_px * (1.0 + stop_pct)
            tau_start = t
            tau_end = min(T - 1, t + hold_days)
        elif entry_Timing == "close_d1":
            entry_raw = float(C[t, j])
            if not np.isfinite(entry_raw) or entry_raw <= 0:
                continue
            entry_px = entry_raw * (1.0 - slip_side)
            stop_px = entry_px * (1.0 + stop_pct)
            if use_d1_high_stop and np.isfinite(H[t, j]):
                stop_px = min(stop_px, max(float(H[t, j]) * 1.01, entry_px * 1.08))
            tau_start = t + 1
            tau_end = min(T - 1, t + hold_days)
        elif entry_Timing == "open_d2":
            entry_raw = float(O[t + 1, j])
            if not np.isfinite(entry_raw) or entry_raw <= 0:
                continue
            entry_px = entry_raw * (1.0 - slip_side)
            stop_px = entry_px * (1.0 + stop_pct)
            if use_d1_high_stop and np.isfinite(H[t, j]):
                stop_px = min(stop_px, max(float(H[t, j]) * 1.01, entry_px * 1.08))
            tau_start = t + 1
            tau_end = min(T - 1, t + 1 + hold_days)
        elif entry_Timing == "d2_stop_break":
            # Wait on Day t+1 for price to break below d2_break_mult * C[t]; skip if O[t+1] gaps up > +15%
            o1, h1, l1, c1 = float(O[t + 1, j]), float(H[t + 1, j]), float(L[t + 1, j]), float(C[t + 1, j])
            c0 = float(C[t, j])
            if not (np.isfinite(o1) and np.isfinite(l1) and np.isfinite(c0) and c0 > 0):
                continue
            if o1 > c0 * 1.15:
                continue
            trig_px = c0 * d2_break_mult
            if l1 > trig_px:
                continue
            # Triggered on Day t+1: if opened below trig_px, fill at o1; else fill at trig_px
            entry_raw = min(o1, trig_px)
            entry_px = entry_raw * (1.0 - slip_side)
            stop_px = entry_px * (1.0 + stop_pct)
            if use_d1_high_stop:
                stop_px = min(stop_px, max(h1 * 1.01, entry_px * 1.08))
            tau_start = t + 1
            tau_end = min(T - 1, t + 1 + hold_days)
        else:
            raise ValueError(f"Unknown entry_Timing: {entry_Timing}")

        tgt_px = entry_px * (1.0 - target_pct) if target_pct > 0 else -1.0

        # Track raw unstopped return at tau_end and Maximum Adverse Excursion (MAE)
        c_end_raw = float(C[tau_end, j]) if np.isfinite(C[tau_end, j]) else entry_raw
        raw_short_ret = 1.0 - (c_end_raw / entry_raw)
        max_h = np.nanmax(H[tau_start:tau_end + 1, j])
        mae = (float(max_h) / entry_raw - 1.0) if np.isfinite(max_h) else 0.0

        # Step day-by-day through [tau_start, tau_end] for realistic stopped/target trade
        exit_px = None
        exit_tau = tau_end
        reason = "time"
        for tau in range(tau_start, tau_end + 1):
            o_d, h_d, l_d, c_d = float(O[tau, j]), float(H[tau, j]), float(L[tau, j]), float(C[tau, j])
            if not np.isfinite(c_d):
                continue
            # On d2_stop_break entry day (tau == t+1), check if stop was hit after entry
            if h_d >= stop_px:
                # If overnight gap above stop (tau > tau_start or entry was close_d1), fill at max(o_d, stop_px)
                if tau > tau_start or entry_Timing == "close_d1":
                    base_stop_fill = max(o_d, stop_px)
                else:
                    base_stop_fill = stop_px
                exit_px = base_stop_fill * (1.0 + slip_side + stop_extra_slip)
                exit_tau = tau
                reason = "stop"
                break
            if target_pct > 0 and l_d <= tgt_px:
                if (tau > tau_start or entry_Timing == "close_d1") and o_d < tgt_px:
                    base_tgt_fill = o_d
                else:
                    base_tgt_fill = tgt_px
                exit_px = base_tgt_fill * (1.0 + slip_side)
                exit_tau = tau
                reason = "target"
                break

        if exit_px is None:
            # Exit at close of tau_end
            last_v = C[tau_start:tau_end + 1, j]
            valid_v = last_v[np.isfinite(last_v)]
            c_final = float(valid_v[-1]) if len(valid_v) else entry_raw
            exit_px = c_final * (1.0 + slip_side)
            exit_tau = tau_end
            reason = "time"

        nights_held = max(0, exit_tau - (t if entry_Timing in ("open_d1", "close_d1") else t + 1))
        gross_ret = 1.0 - (exit_raw_ratio := (exit_px / entry_px))
        net_ret = (1.0 - exit_px / entry_px) - locate_fee - nights_held * daily_borrow
        # Cap maximum single-trade gain at +100% and allow unlimited loss (< -100% if extreme squeeze)
        records.append({
            "t": int(t),
            "date": dates[t],
            "year": int(dates[t].year),
            "j": int(j),
            "entry_px": entry_px,
            "exit_px": exit_px,
            "nights": nights_held,
            "reason": reason,
            "raw_ret": raw_short_ret,
            "mae": mae,
            "net_ret": net_ret,
        })

    return pd.DataFrame(records)


def summarize_events(df: pd.DataFrame, label: str) -> dict:
    if df.empty:
        return {"Setup": label, "N": 0}
    # Date-clustered mean for t-stat
    by_d = df.groupby("t")["net_ret"].mean()
    mean_net = float(df["net_ret"].mean())
    med_net = float(df["net_ret"].median())
    win_net = float((df["net_ret"] > 0).mean())
    stop_rate = float((df["reason"] == "stop").mean())
    p05_net = float(np.percentile(df["net_ret"], 5))
    p01_net = float(np.percentile(df["net_ret"], 1))
    worst_net = float(df["net_ret"].min())
    mean_raw = float(df["raw_ret"].mean())
    med_raw = float(df["raw_ret"].median())
    p95_mae = float(np.percentile(df["mae"], 95))
    t_stat = float(by_d.mean() / (by_d.std(ddof=1) + 1e-12) * np.sqrt(len(by_d))) if len(by_d) > 2 else 0.0
    # Profit factor (sum of positive net_ret / abs(sum of negative net_ret))
    pos_sum = float(df.loc[df["net_ret"] > 0, "net_ret"].sum())
    neg_sum = float(-df.loc[df["net_ret"] < 0, "net_ret"].sum())
    pf = pos_sum / max(neg_sum, 1e-9)
    return {
        "Setup": label,
        "N": len(df),
        "Days": len(by_d),
        "Raw_Mean": mean_raw,
        "Raw_Med": med_raw,
        "P95_MAE": p95_mae,
        "Net_Mean": mean_net,
        "Net_Med": med_net,
        "Win%": win_net,
        "Stop%": stop_rate,
        "P05_Trade": p05_net,
        "Worst_Trade": worst_net,
        "PF": pf,
        "t_stat": t_stat,
    }


def main():
    panel = mod01.build_or_load_sc_panel(force=False)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]
    T, N = C.shape

    # Load EDGAR point-in-time fundamentals + mcap/dilution
    fund = fundamentals.daily_fund_panel(dates, tickers)
    pit_md = mod01.build_pit_mcap_and_dilution(dates, tickers, RAW)

    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    prev_av50 = ind.shift(ind.sma(np.nan_to_num(V, nan=0.0), 50), 1)
    s200_prev = ind.shift(ind.sma(C, 200), 1)
    s50_prev = ind.shift(ind.sma(C, 50), 1)
    hi52_prev = ind.shift(ind.rolling_max(H, 252), 1)
    c_3d = ind.shift(C, 3)

    liq_prev = (prev_raw >= 10.0) & (prev_dv50 >= 5e6) & np.isfinite(prev_c)
    dv_masked = np.where(liq_prev, prev_dv50, np.nan)
    ranks_prev = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    is_top500_prev = liq_prev & (ranks_prev <= 500)
    split_near = (SPLIT > 0) | (ind.shift(SPLIT, 1) > 0) | (ind.shift(SPLIT, -1) > 0)

    sc_base = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 5e6)
        & (H > L * 1.05)  # excludes pinned cash-buyout M&A gaps where H ~ L
        & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C) & np.isfinite(prev_c)
    )

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        surge_3d = H / c_3d - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        fade_from_high = 1.0 - C / H
        vol_mult = V / np.maximum(prev_av50, 1.0)
        dv_mult = DV / np.maximum(prev_dv50, 1e4)

        # Structural Bagholder / Downtrend filter prior to pump (known at t-1)
        below_s200 = np.isfinite(s200_prev) & (prev_c < s200_prev)
        deep_dd_52w = np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        bagholder_struct = below_s200 | deep_dd_52w

        # EDGAR Cash-Burn / Dilution filter (known at t-1, usable 2011+)
        eps_q = fund["eps_q"]
        ni_yoy = fund["ni_q_yoy"]
        rev_yoy = fund["rev_q_yoy"]
        sh_yoy = pit_md["sh_yoy"]
        mcap_prev = ind.shift(pit_md["mcap"], 1)

        edgar_known = np.isfinite(eps_q) | np.isfinite(sh_yoy)
        cash_burner = (eps_q < 0) | (sh_yoy >= 0.05) | (rev_yoy < 0)
        strong_earner = (eps_q > 0) & (rev_yoy >= 0.20) & (~(sh_yoy >= 0.10))

    # Define canonical short setups (zero tuning, textbook definitions)
    setups = [
        # 1. Naive Open Shorts on +100% Open Gap
        ("S1a. Blind Open Short: Open Gap >=+100%, Hold 1d (Intraday), Stop +25%",
         sc_base & (gap_open >= 1.00), "open_d1", 0, 0.25, False, 0.0),
        ("S1b. Blind Open Short: Open Gap >=+100%, Hold 5d, Stop +25%",
         sc_base & (gap_open >= 1.00), "open_d1", 5, 0.25, False, 0.0),

        # 2. Unconditional Close Shorts on +100% Surge
        ("S2a. Unconditional Close Short: Close Ret >=+100%, Hold 5d, Stop +25%",
         sc_base & (ret_close >= 1.00), "close_d1", 5, 0.25, False, 0.0),
        ("S2b. Unconditional Close Short: High Surge >=+100% (Strong Close CIR>0.7), 5d",
         sc_base & (surge_high >= 1.00) & (close_in_range > 0.70), "close_d1", 5, 0.25, False, 0.0),

        # 3. Canonical Day-1 Exhaustion / Failed Parabolic ("Gap/Surge >=100% & Upper-Wick Fade")
        ("S3a. Day-1 Exhaustion: Open Gap >=+100% & Close < Open (Red Gap & Crap), 5d",
         sc_base & (gap_open >= 1.00) & (C < O), "close_d1", 5, 0.25, True, 0.0),
        ("S3b. Day-1 Exhaustion: High Surge >=+100%, CIR <=0.50 & Close >=+30%, 5d",
         sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30), "close_d1", 5, 0.25, True, 0.0),
        ("S3c. Day-1 Exhaustion: High Surge >=+100%, CIR <=0.40 & Close >=+30% (Next Open Entry), 5d",
         sc_base & (surge_high >= 1.00) & (close_in_range <= 0.40) & (ret_close >= 0.30), "open_d2", 5, 0.25, True, 0.0),

        # 4. Day-2 Breakdown Stop-Entry (Wait for Day 2 to break <= 0.97 * Day 1 Close)
        ("S4a. Day-2 Breakdown Stop: Close Ret >=+100% -> Sell-Stop 0.97*C0 on Day 2, 5d",
         sc_base & (ret_close >= 1.00), "d2_stop_break", 5, 0.25, True, 0.0),
        ("S4b. Day-2 Breakdown Stop: High Surge >=+100% & Close >=+50% -> Sell-Stop 0.97*C0, 5d",
         sc_base & (surge_high >= 1.00) & (ret_close >= 0.50), "d2_stop_break", 5, 0.25, True, 0.0),

        # 5. Structural Bagholder Overhang (< SMA200 or >=50% off 52w High prior to +100% pump)
        ("S5a. Bagholder Pump Exhaustion: High >=+100%, CIR <=0.50, Close >=+30% & Bagholder, 5d",
         sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct,
         "close_d1", 5, 0.25, True, 0.0),
        ("S5b. Bagholder Pump Exhaustion (10d Hold, +40% Target, +25% Stop)",
         sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct,
         "close_d1", 10, 0.25, True, 0.40),
        ("S5c. Bagholder Day-2 Breakdown Stop: High >=+100%, Close >=+50% & Bagholder -> Stop 0.97*C0, 10d",
         sc_base & (surge_high >= 1.00) & (ret_close >= 0.50) & bagholder_struct,
         "d2_stop_break", 10, 0.25, True, 0.40),
        ("S5d. NON-Bagholder (Uptrend >SMA200 & Near 52w High) +100% Surge (Placebo / Contrast), 5d",
         sc_base & (surge_high >= 1.00) & (~bagholder_struct),
         "close_d1", 5, 0.25, True, 0.0),

        # 6. 3-Day Parabolic First-Red-Day / Exhaustion (>=+100% over 3d + Day-t Exhaustion)
        ("S6a. 3-Day Parabolic >=+100% + Exhaustion (CIR <=0.45 & C < O & Bagholder), 10d",
         sc_base & (surge_3d >= 1.00) & (C / c_3d - 1.0 >= 0.50) & (close_in_range <= 0.45) & (C < O) & bagholder_struct,
         "close_d1", 10, 0.25, True, 0.40),
    ]

    t_2001 = int(np.searchsorted(dates, pd.Timestamp("2001-01-01")))
    t_2011 = int(np.searchsorted(dates, pd.Timestamp("2011-01-01")))
    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))

    for era_name, t0, t1 in [
        ("TRAINING SPLIT (2001-2018)", t_2001, t_2019),
        ("OUT-OF-SAMPLE TEST SPLIT (2019-2026)", t_2019, None),
        ("FULL SAMPLE (2001-2026)", t_2001, None),
    ]:
        rows = []
        for label, smask, timing, hdays, spct, d1h, tpct in setups:
            df_ev = simulate_short_events(
                O, H, L, C, dates, smask,
                entry_Timing=timing, hold_days=hdays, stop_pct=spct,
                use_d1_high_stop=d1h, target_pct=tpct,
                t_start=t0, t_end=t1,
            )
            rows.append(summarize_events(df_ev, label))
        res_df = pd.DataFrame(rows).set_index("Setup")
        print(f"\n==================== {era_name} ====================")
        print(res_df.round(4).to_string())
        tag = "train_01_18" if "TRAIN" in era_name else ("test_19_26" if "TEST" in era_name else "full_01_26")
        res_df.to_csv(OUT_DIR / f"stage3_setups_{tag}.csv")

    # Test EDGAR Fundamental Conditioning (2011-2018 Train vs 2019-2026 OOS Test)
    edgar_setups = [
        ("E1. EDGAR Cash-Burn/Dilution + Bagholder Exhaustion (High>=100%, CIR<=0.50, C>=+30%)",
         sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct & cash_burner,
         "close_d1", 10, 0.25, True, 0.40),
        ("E2. EDGAR Cash-Burn/Dilution + Day-2 Breakdown Stop (High>=100%, C>=+50%)",
         sc_base & (surge_high >= 1.00) & (ret_close >= 0.50) & bagholder_struct & cash_burner,
         "d2_stop_break", 10, 0.25, True, 0.40),
        ("E3. EDGAR Profitable Growth Winner (EPS>0 & RevYoY>=20%) +100% Surge (Contrast!)",
         sc_base & (surge_high >= 1.00) & strong_earner,
         "close_d1", 10, 0.25, True, 0.40),
        ("E4. PIT Market Cap < $500M Micro/Small-Cap + Bagholder Exhaustion",
         sc_base & (mcap_prev > 0) & (mcap_prev < 500e6) & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct,
         "close_d1", 10, 0.25, True, 0.40),
    ]
    for era_name, t0, t1 in [
        ("EDGAR TRAIN (2011-2018)", t_2011, t_2019),
        ("EDGAR OOS TEST (2019-2026)", t_2019, None),
    ]:
        rows = []
        for label, smask, timing, hdays, spct, d1h, tpct in edgar_setups:
            df_ev = simulate_short_events(
                O, H, L, C, dates, smask,
                entry_Timing=timing, hold_days=hdays, stop_pct=spct,
                use_d1_high_stop=d1h, target_pct=tpct,
                t_start=t0, t_end=t1,
            )
            rows.append(summarize_events(df_ev, label))
        res_df = pd.DataFrame(rows).set_index("Setup")
        print(f"\n==================== {era_name} ====================")
        print(res_df.round(4).to_string())


if __name__ == "__main__":
    main()
