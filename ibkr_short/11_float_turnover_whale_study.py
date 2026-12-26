"""Stage 11: Empirical Test of the '30% Float / Whale Self-Impact Threshold' & Share Turnover Ratio.

Addresses two critical microstructure questions:
  1. 'How do we know it is retail vs. institutional/whale accumulation?'
     We cannot observe account-type tags on daily/intraday OHLCV tape. However, we CAN observe exact
     Point-in-Time Share Turnover = Day_Volume[t] / PIT_Shares_Out[t-1] (and Day_DV[t] / PIT_MCap[t-1])
     from SEC EDGAR 10-Q/10-K share counts!
  2. 'Do we use the fact that big whales cannot put/hold >30% of the float of a stock without playing against themselves?'
     - Institutional/whale buyers face hard structural walls between 5%-30% of float:
       * 5% ownership triggers mandatory SEC Schedule 13D/13G disclosure.
       * 10% ownership triggers SEC Section 16(b) short-swing profit disgorgement (any profit from buying & selling within 6 months is forfeited to the issuer!).
       * >20%-30% of float creates severe market-impact self-cannibalization ('playing against themselves' — exiting a >30% float position in an illiquid small-cap crashes the price against their own book).
     - Therefore:
       * When a stock surges >= +100% on LOW share turnover (< 30% of shares outstanding), a fundamental whale/institution COULD actually be accumulating a real <5%-10% position.
       * When a stock surges >= +100% on HIGH share turnover (>= 30% to >= 100%+ of total shares outstanding traded in a single day) AND fails to hold the highs (Close < Open or CIR <= 0.50), it is mathematically impossible for that volume to be buy-and-hold whale accumulation — any whale buying >30% of the float would be playing against themselves. That volume is strictly hot-potato intraday churn + issuer ATM/shelf distribution!
       * Conversely, what if a nano-cap float is so tiny (PIT Market Cap < $10M, where 30% of the company costs < $3M) that a single squeeze syndicate CAN corner >30% of the float? Let's test both!
"""
import sys
import warnings
from importlib import import_module
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import fundamentals, indicators as ind, prices  # noqa: E402

mod01 = import_module("01_explore_events")
mod02 = import_module("02_short_setups_study")
mod10 = import_module("10_combined_dedup_cagr")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def main():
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

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )
        # Point-in-Time Share Turnover Ratio:
        # PIT Shares Outstanding on day t-1 = mcap_prev / prev_raw
        # Unadjusted shares traded on day t ~ DV[t] / (RAW[t] * (O[t]+H[t]+L[t]+C[t])/(4*C[t]))
        # Even simpler and split-invariant:
        #   Share_Turnover_At_PreGap_Mcap = DV[t] / mcap_prev
        #   Share_Turnover_Exact_Shares = (DV[t] / RAW[t]) / (mcap_prev / prev_raw) = (DV[t] / mcap_prev) * (prev_raw / RAW[t])
        pit_shares_prev = np.where((mcap_prev > 0) & (prev_raw > 0), mcap_prev / prev_raw, np.nan)
        raw_vol_t = np.where(RAW > 0, DV / RAW, np.nan)
        share_turnover = raw_vol_t / pit_shares_prev  # fraction of total shares outstanding traded on Day 1!
        dv_to_mcap = np.where(mcap_prev > 0, DV / mcap_prev, np.nan)

    # Relaxed base (DV >= $1M so we can see what happens when Share Turnover < 30% vs >= 30%!)
    sc_broad = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 1e6)
        & (H > L * 1.05)
        & (mcap_prev > 0)
        & np.isfinite(share_turnover)
        & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C) & np.isfinite(prev_c)
    )

    sig_s3a_broad = sc_broad & (gap_open >= 1.00) & (C < O)
    sig_s5b_broad = sc_broad & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct
    sig_i3b_broad = sc_broad & (gap_open >= 0.75) & (surge_high >= 1.00) & (H >= O * 1.10) & (C < O) & (ret_close >= 0.30)
    sig_comb_broad = sig_s3a_broad | sig_s5b_broad | sig_i3b_broad

    t_2011 = int(np.searchsorted(dates, pd.Timestamp("2011-01-01")))
    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))

    # Print distribution of Day-1 Share Turnover (Volume / PIT Shares Outstanding) on >=+100% events
    to_vals = share_turnover[sig_comb_broad]
    dv_mc_vals = dv_to_mcap[sig_comb_broad]
    print("\n=== DISTRIBUTION OF DAY-1 SHARE TURNOVER (Day_Volume / PIT_Shares_Out) ON 100%+ EXHAUSTION EVENTS ===")
    for p in (10, 25, 50, 75, 90, 95):
        print(f"  P{p:02d}: Share_Turnover = {np.nanpercentile(to_vals, p)*100:6.1f}% of total company shares | Day_DV / Pre_MCap = {np.nanpercentile(dv_mc_vals, p)*100:6.1f}%")
    print(f"  Fraction of events trading > 30% of total shares in 1 day:  {np.mean(to_vals >= 0.30)*100:5.1f}%")
    print(f"  Fraction of events trading > 100% of total shares in 1 day: {np.mean(to_vals >= 1.00)*100:5.1f}%")

    slices = [
        ("1. Low Turnover (< 30% of Shares Traded: Whale Accumulation Possible)",
         sig_comb_broad & (share_turnover < 0.30)),
        ("2. Past 30% Whale Self-Impact Wall (Turnover >= 30% of Shares)",
         sig_comb_broad & (share_turnover >= 0.30)),
        ("3. Full Float Churn (Turnover >= 100% of Total Shares Traded in 1 Day)",
         sig_comb_broad & (share_turnover >= 1.00)),
        ("4. Extreme Hot-Potato Churn (Turnover >= 200% of Total Shares in 1 Day)",
         sig_comb_broad & (share_turnover >= 2.00)),
        ("5. Tiny Nano-Cap Float (PIT MCap < $5M: Whale Can Corner 30% w/ <$1.5M)",
         sig_comb_broad & (mcap_prev < 5e6)),
        ("6. Sweet-Spot Whale-Proof Zone: Turnover >= 30% AND PIT MCap $10M-$500M",
         sig_comb_broad & (share_turnover >= 0.30) & (mcap_prev >= 10e6) & (mcap_prev < 500e6)),
        ("7. Sweet-Spot + Full Float Rotation: Turnover >= 100% AND PIT MCap $5M-$500M",
         sig_comb_broad & (share_turnover >= 1.00) & (mcap_prev >= 5e6) & (mcap_prev < 500e6)),
    ]

    for era_name, t0, t1 in [
        ("EDGAR TRAIN (2011-2018)", t_2011, t_2019),
        ("EDGAR OOS TEST (2019-2026)", t_2019, None),
        ("FULL EDGAR SAMPLE (2011-2026)", t_2011, None),
    ]:
        rows = []
        for sname, smask in slices:
            df_ev = mod02.simulate_short_events(
                O, H, L, C, dates, smask,
                entry_Timing="close_d1", hold_days=3, stop_pct=0.25,
                use_d1_high_stop=True, target_pct=0.35,
                t_start=t0, t_end=t1,
            )
            rows.append(mod02.summarize_events(df_ev, sname))
        res_df = pd.DataFrame(rows).set_index("Setup")
        print(f"\n==================== 30% FLOAT / WHALE TURNOVER WALL AUDIT (3-DAY HOLD): {era_name} ====================")
        print(res_df.round(4).to_string())
        tag = "train" if "TRAIN" in era_name else ("oos" if "OOS" in era_name else "full")
        res_df.to_csv(OUT_DIR / f"stage11_whale_float_turnover_{tag}.csv")


if __name__ == "__main__":
    main()
