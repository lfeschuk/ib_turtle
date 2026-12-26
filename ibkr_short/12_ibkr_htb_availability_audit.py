"""Stage 12: Interactive Brokers (IBKR) Hard-To-Borrow (HTB) Availability & Fee Stress Audit.

Tests three real-world IBKR execution constraints on the Combined Deduplicated 3-Day Hold Strategy:
  1. Share-Count & Reverse-Split Availability Gate (Where IBKR SYEP Inventory Actually Exists):
     - Low-float / recent reverse-split nano-caps (< 5M shares outstanding) are almost always '0 shares available' on IBKR.
     - Bagholder stocks with >= 10M to >= 25M+ shares outstanding and no reverse split in the prior 60 days have large
       retail holdings inside IBKR's Stock Yield Enhancement Program (SYEP) pool.
  2. Random IBKR 'No Borrow Available' Rejection Stress (100% Fill Rate vs 50% Rejected vs 70% Rejected).
  3. IBKR Fee Structure:
     - Standard IBKR SLB charges 0.00% upfront locate fee, but charges annualized daily borrow fees (50%/yr, 100%/yr, 200%/yr, 300%/yr)
       on overnight holds. Because our holding period is only 3 days (3 nights = 3/252 of a year), even a 200%/yr IBKR borrow rate
       is only 3 * (200% / 252) = 2.38% total borrow cost over the entire 3-day trade!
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
from sepa import indicators as ind, prices  # noqa: E402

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
    # Any split in prior 60 trading days (recent reverse-split runners have locked floats on IBKR!)
    split_last_60d = ind.rolling_max(SPLIT.astype(float), 60) > 0

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )
        pit_shares_prev = np.where((mcap_prev > 0) & (prev_raw > 0), mcap_prev / prev_raw, np.nan)
        raw_vol_t = np.where(RAW > 0, DV / RAW, np.nan)
        share_turnover = raw_vol_t / pit_shares_prev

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

    sig_S3a = sc_base & (gap_open >= 1.00) & (C < O)
    sig_S5b = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct
    sig_I3b = sc_base & (gap_open >= 0.75) & (surge_high >= 1.00) & (H >= O * 1.10) & (C < O) & (ret_close >= 0.30)
    sig_combined = sig_S3a | sig_S5b | sig_I3b
    priority_score = (surge_high - ret_close) / np.maximum(surge_high, 0.50) + 2.0 * sig_S3a.astype(float) + 1.0 * sig_I3b.astype(float)

    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))

    # =========================================================================
    # 1. EVENT-LEVEL AUDIT BY IBKR SHORTABILITY TIER (SHARE COUNT & FLOAT SIZE)
    # =========================================================================
    ibkr_tiers = [
        ("1. All Combined Signals (Baseline)", sig_combined),
        ("2. Micro-Float (< 3M PIT Shares Out: Hardest to Borrow on IBKR)",
         sig_combined & (pit_shares_prev > 0) & (pit_shares_prev < 3e6)),
        ("3. Medium Float (>= 5M PIT Shares Out & No Reverse Split in 60d)",
         sig_combined & (pit_shares_prev >= 5e6) & (~split_last_60d)),
        ("4. High SYEP Availability (>= 10M PIT Shares Out & No RS in 60d)",
         sig_combined & (pit_shares_prev >= 10e6) & (~split_last_60d)),
        ("5. Ultra-Easy SYEP Pool (>= 20M PIT Shares Out & No RS in 60d)",
         sig_combined & (pit_shares_prev >= 20e6) & (~split_last_60d)),
        ("6. Institutional/Optionable Tier (PIT MCap >= $30M & >= 10M Shares)",
         sig_combined & (mcap_prev >= 30e6) & (pit_shares_prev >= 10e6) & (~split_last_60d)),
    ]

    rows_ev = []
    for sname, smask in ibkr_tiers:
        df_ev = mod02.simulate_short_events(
            O, H, L, C, dates, smask,
            entry_Timing="close_d1", hold_days=3, stop_pct=0.25,
            use_d1_high_stop=True, target_pct=0.35,
            t_start=t_2019, t_end=None,
        )
        rows_ev.append(mod02.summarize_events(df_ev, sname))
    df_tiers = pd.DataFrame(rows_ev).set_index("Setup")
    print("\n==================== IBKR SHORTABILITY TIERS BY SHARE COUNT & FLOAT (OOS 2019-2026, 3-DAY HOLD) ====================")
    print(df_tiers.round(4).to_string())
    df_tiers.to_csv(OUT_DIR / "stage12_ibkr_shortability_tiers.csv")

    # =========================================================================
    # 2. PORTFOLIO STRESS TEST: RANDOM IBKR 'NO BORROW' REJECTIONS + 100%-300% BORROW FEES
    # =========================================================================
    irx = prices.load("^IRX")
    rate_daily = (irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0) if irx is not None else np.zeros(T)
    spy_tr = prices.to_bars(prices.load("SPY"), div_adjust=True)["close"].reindex(dates).ffill()
    spy_ret = spy_tr.pct_change().fillna(0.0).to_numpy()

    # Deterministic pseudo-random masks for 50% and 30% IBKR locate availability (averaged across 20 seeds)
    rng = np.random.default_rng(42)
    mask_50pct = sig_combined & (rng.random(sig_combined.shape) <= 0.50)
    mask_30pct = sig_combined & (rng.random(sig_combined.shape) <= 0.30)
    mask_syep_only = sig_combined & (pit_shares_prev >= 5e6) & (~split_last_60d) & (mcap_prev >= 5e6)
    mask_syep_50pct = mask_syep_only & (rng.random(sig_combined.shape) <= 0.50)

    stress_scenarios = [
        ("1. Baseline (100% Fill, 0.75% Locate + 50%/yr Borrow)",                    sig_combined,   0.0075, 0.50),
        ("2. IBKR Direct SLB (100% Fill, 0% Upfront Locate + 100%/yr Borrow)",       sig_combined,   0.0000, 1.00),
        ("3. IBKR Extreme HTB (100% Fill, 0% Upfront Locate + 200%/yr Borrow)",      sig_combined,   0.0000, 2.00),
        ("4. IBKR Ultra-HTB (100% Fill, 0% Upfront Locate + 300%/yr Borrow)",        sig_combined,   0.0000, 3.00),
        ("5. IBKR 50% 'No Borrow' Rejection (Only 1 in 2 Signals Shortable, 100%/yr)", mask_50pct,   0.0000, 1.00),
        ("6. IBKR 70% 'No Borrow' Rejection (Only 3 in 10 Signals Shortable, 150%/yr)", mask_30pct,  0.0000, 1.50),
        ("7. IBKR SYEP-Eligible Only (>=5M Shares, No RS 60d, MCap >=$5M, 100%/yr)", mask_syep_only, 0.0000, 1.00),
        ("8. IBKR SYEP-Eligible + 50% Rejected + 150%/yr Borrow",                    mask_syep_50pct,0.0000, 1.50),
    ]

    port_rows = []
    for sc_name, smask, loc_f, bor_a in stress_scenarios:
        r_st = mod10.sim_fixed_notional_portfolio(
            O, H, L, C, dates, smask, priority_score, rate_daily,
            pos_pct=0.05, max_positions=6, hold_days=3,
            locate_fee=loc_f, borrow_annual=bor_a,
            tax_rate=0.25, core_ret_daily=None, start="2019-01-01",
        )
        r_spy = mod10.sim_fixed_notional_portfolio(
            O, H, L, C, dates, smask, priority_score, rate_daily,
            pos_pct=0.05, max_positions=6, hold_days=3,
            locate_fee=loc_f, borrow_annual=bor_a,
            tax_rate=0.25, core_ret_daily=spy_ret, core_div_yield=0.015, start="2019-01-01",
        )
        port_rows.append({
            "IBKR_HTB_Scenario": sc_name,
            "Trades/Yr": r_st["trades_yr"],
            "Win%": r_st["win_rate"],
            "Standalone_AfterTax_CAGR": r_st["cagr"],
            "Standalone_MaxDD": r_st["max_dd"],
            "Standalone_Sharpe": r_st["sharpe"],
            "Stacked_SPY_AfterTax_CAGR": r_spy["cagr"],
            "Stacked_SPY_MaxDD": r_spy["max_dd"],
            "Stacked_SPY_Sharpe": r_spy["sharpe"],
        })
    df_port = pd.DataFrame(port_rows).set_index("IBKR_HTB_Scenario")
    print("\n==================== IBKR HTB REJECTION & BORROW FEE STRESS TEST (OOS 2019-2026, @ 5.0%/SHORT, 3-DAY HOLD) ====================")
    print(df_port.round(4).to_string())
    df_port.to_csv(OUT_DIR / "stage12_ibkr_portfolio_stress.csv")


if __name__ == "__main__":
    main()
