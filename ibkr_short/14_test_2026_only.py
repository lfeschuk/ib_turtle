"""Stage 14: 2026-Only Out-of-Sample Forensic Audit (2026-01-01 to 2026-10-16).

Evaluates:
  1. Event-level performance in 2026 across all individual and combined deduplicated setups
     (S3a, S5b, I3b, Whale-Proof Share_Turnover >= 30% & MCap $5M-$500M, and IBKR-Shortable with Actual Live IBKR Fee Rates).
  2. Portfolio-level performance in 2026 YTD (reporting BOTH actual unannualized 2026 YTD return and annualized CAGR,
     Pre-Tax and After 25% Tax, MaxDD, Sharpe, Worst Single-Trade Portfolio Hit) at 3.5%/short and 5.0%/short.
  3. Month-by-Month 2026 Return Table (Jan 2026 - Oct 2026).
"""
import pickle
import sys
import warnings
from importlib import import_module
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import fundamentals, indicators as ind, metrics as mt, prices  # noqa: E402

mod01 = import_module("01_explore_events")
mod02 = import_module("02_short_setups_study")
mod10 = import_module("10_combined_dedup_cagr")
mod13 = import_module("13_ibkr_live_borrow_distribution")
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

    fund = fundamentals.daily_fund_panel(dates, tickers)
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
    split_last_60d = ind.rolling_max(SPLIT.astype(float), 60) > 0

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )
        cash_burner = (fund["eps_q"] < 0) | (pit_md["sh_yoy"] >= 0.05) | (fund["rev_q_yoy"] < 0)
        pit_shares_prev = np.where((mcap_prev > 0) & (prev_raw > 0), mcap_prev / prev_raw, np.nan)
        raw_vol_t = np.where(RAW > 0, DV / RAW, np.nan)
        share_turnover = raw_vol_t / pit_shares_prev
        whale_proof = (~np.isfinite(share_turnover)) | ((share_turnover >= 0.30) & (mcap_prev >= 5e6) & (mcap_prev < 500e6))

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
    sig_whale_proof = sig_combined & whale_proof
    sig_edgar_strict = sig_combined & (share_turnover >= 0.30) & (mcap_prev >= 5e6) & (mcap_prev < 500e6) & cash_burner

    # Match against live IBKR usa.txt table
    df_ib, _ = mod13.fetch_ibkr_usa_slb()
    ib_avail_vec = np.array([int(df_ib.loc[sym, "IBKR_Avail_Shares"]) if sym in df_ib.index else 0 for sym in tickers])
    ib_fee_vec = np.array([float(df_ib.loc[sym, "IBKR_FeeRate_Pct"]) if sym in df_ib.index else np.nan for sym in tickers])
    ib_ok_300 = (ib_avail_vec > 0) & np.isfinite(ib_fee_vec) & (ib_fee_vec <= 300.0)
    sig_ibkr_300 = sig_whale_proof & ib_ok_300[None, :]

    priority_score = (surge_high - ret_close) / np.maximum(surge_high, 0.50) + 2.0 * sig_S3a.astype(float) + 1.0 * sig_I3b.astype(float)

    t_2026 = int(np.searchsorted(dates, pd.Timestamp("2026-01-01")))

    # =========================================================================
    # 1. 2026 EVENT-LEVEL BREAKDOWN BY SETUP
    # =========================================================================
    setups_2026 = [
        ("1. S3a Only: Open Gap >= +100% & Close < Open (3d Hold)", sig_S3a, 3),
        ("2. S3a Only: Open Gap >= +100% & Close < Open (5d Hold)", sig_S3a, 5),
        ("3. S5b Only: Bagholder High >= +100% & CIR <= 0.50 (3d Hold)", sig_S5b, 3),
        ("4. I3b Only: Gap >= +75%, Push >= +100%, Break < Open (3d Hold)", sig_I3b, 3),
        ("5. Combined Deduplicated Union (S3a | S5b | I3b, 3d Hold)", sig_combined, 3),
        ("6. Combined + 30% Whale Turnover Gate & MCap $5M-$500M (3d Hold)", sig_whale_proof, 3),
        ("7. Combined + Strict EDGAR Cash-Burner & MCap $5M-$500M (3d Hold)", sig_edgar_strict, 3),
        ("8. Combined + IBKR Shortable (Avail > 0 & IBKR Fee <= 300%/yr, 3d Hold)", sig_ibkr_300, 3),
    ]

    ev_rows = []
    for sname, smask, h_d in setups_2026:
        df_ev = mod02.simulate_short_events(
            O, H, L, C, dates, smask,
            entry_Timing="close_d1", hold_days=h_d, stop_pct=0.25,
            use_d1_high_stop=True, target_pct=0.35,
            t_start=t_2026, t_end=None,
        )
        ev_rows.append(mod02.summarize_events(df_ev, sname))
    df_ev_2026 = pd.DataFrame(ev_rows).set_index("Setup")
    print("\n==================== 2026-ONLY EVENT-LEVEL PERFORMANCE (JAN 2, 2026 - OCT 16, 2026) ====================")
    print(df_ev_2026.round(4).to_string())
    df_ev_2026.to_csv(OUT_DIR / "stage14_2026_only_events.csv")

    # =========================================================================
    # 2. 2026-ONLY PORTFOLIO SIMULATION (PRE-TAX & AFTER 25% TAX, YTD & ANNUALIZED)
    # =========================================================================
    irx = prices.load("^IRX")
    rate_daily = (irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0) if irx is not None else np.zeros(T)
    spy_df = prices.load("SPY")
    spy_tr = prices.to_bars(spy_df, div_adjust=True)["close"].reindex(dates).ffill()
    spy_px = prices.to_bars(spy_df, div_adjust=False)["close"].reindex(dates).ffill()
    spy_ret = spy_tr.pct_change().fillna(0.0).to_numpy()

    spmo_df = prices.load("SPMO")
    spmo_tr = prices.to_bars(spmo_df, div_adjust=True)["close"].reindex(dates).ffill()
    spmo_px = prices.to_bars(spmo_df, div_adjust=False)["close"].reindex(dates).ffill()
    spmo_ret = spmo_tr.pct_change().fillna(0.0).to_numpy()

    # Load 60m intraday I3b triggers for 2026
    with open(OUT_DIR / "bars_1h_cache.pkl", "rb") as f:
        bars_1h = pickle.load(f)
    sig_comb_1h_2026 = sig_whale_proof.copy()
    intraday_i3b_2026 = {}
    slip, stop_slip = 0.005, 0.02
    ev_1h_mask = sc_base & whale_proof & (gap_open >= 0.75) & (surge_high >= 1.00)
    ev_1h_mask[:t_2026] = False
    for t, j in zip(*np.nonzero(ev_1h_mask)):
        sym = tickers[j]
        if sym not in bars_1h:
            continue
        sub = bars_1h[sym]
        day_str = dates[t].strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 4:
            continue
        scale = float(C[t, j]) / float(d1["Close"].iloc[-1])
        o_b, h_b, c_b = d1["Open"].to_numpy(float) * scale, d1["High"].to_numpy(float) * scale, d1["Close"].to_numpy(float) * scale
        pc = float(prev_c[t, j])
        cum_high = np.maximum.accumulate(h_b)
        if o_b[0] >= 1.75 * pc and h_b[0] >= o_b[0] * 1.10:
            for b in range(1, len(d1) - 1):
                if cum_high[b] >= 2.0 * pc and c_b[b] < o_b[0] and c_b[b] >= 1.30 * pc:
                    epx = c_b[b] * (1.0 - slip)
                    spx = min(epx * 1.25, max(o_b[0] * 1.05, h_b[b] * 1.01))
                    intra_stopped, intra_xpx = False, c_b[-1]
                    for k in range(b + 1, len(d1)):
                        if h_b[k] >= spx:
                            intra_stopped = True
                            intra_xpx = spx * (1.0 + slip + stop_slip)
                            break
                    intraday_i3b_2026[(t, j)] = (epx, spx, intra_stopped, intra_xpx)
                    sig_comb_1h_2026[t, j] = True
                    break

    s_spy_2026 = spy_tr.iloc[t_2026:]
    s_spmo_2026 = spmo_tr.iloc[t_2026:]
    spy_ytd_pre = float(s_spy_2026.iloc[-1] / s_spy_2026.iloc[0] - 1.0)
    spmo_ytd_pre = float(s_spmo_2026.iloc[-1] / s_spmo_2026.iloc[0] - 1.0)

    port_configs_2026 = [
        ("1. Standalone (T-Bill + Combined Dedup) @ 3.5%/short (3d Hold)",          sig_whale_proof, 0.035, 6, 3, 0.0075, 0.50, None, 0.0, None),
        ("2. Standalone (T-Bill + Combined Dedup) @ 5.0%/short (3d Hold)",          sig_whale_proof, 0.050, 6, 3, 0.0075, 0.50, None, 0.0, None),
        ("3. Standalone True 60m Intraday I3b + 4pm S3a/S5b @ 3.5%/short (3d Hold)",sig_comb_1h_2026,0.035, 6, 3, 0.0075, 0.50, None, 0.0, intraday_i3b_2026),
        ("4. Standalone True 60m Intraday I3b + 4pm S3a/S5b @ 5.0%/short (3d Hold)",sig_comb_1h_2026,0.050, 6, 3, 0.0075, 0.50, None, 0.0, intraday_i3b_2026),
        ("5. Standalone IBKR-Filtered (Avail>0 & Fee<=300%, 0% Loc + 120% Bor) @ 5%",sig_ibkr_300,    0.050, 6, 3, 0.0000, 1.20, None, 0.0, None),
        ("6. Stacked: 100% SPY Core + Combined Dedup @ 3.5%/short (3d Hold)",       sig_whale_proof, 0.035, 6, 3, 0.0075, 0.50, spy_ret, 0.015, None),
        ("7. Stacked: 100% SPY Core + Combined Dedup @ 5.0%/short (3d Hold)",       sig_whale_proof, 0.050, 6, 3, 0.0075, 0.50, spy_ret, 0.015, None),
        ("8. Stacked: 100% SPMO Core + Combined Dedup @ 3.5%/short (3d Hold)",      sig_whale_proof, 0.035, 6, 3, 0.0075, 0.50, spmo_ret, 0.010, None),
        ("9. Stacked: 100% SPMO Core + Combined Dedup @ 5.0%/short (3d Hold)",      sig_whale_proof, 0.050, 6, 3, 0.0075, 0.50, spmo_ret, 0.010, None),
    ]

    p_rows = [
        {
            "Portfolio_2026": "0a. Benchmark: 100% SPY Buy & Hold (2026 YTD)",
            "YTD_PreTax_Ret": spy_ytd_pre,
            "YTD_After25Tax_Ret": spy_ytd_pre * 0.75 if spy_ytd_pre > 0 else spy_ytd_pre,
            "Annualized_PreTax_CAGR": mt.cagr(s_spy_2026),
            "Annualized_After25Tax_CAGR": mt.after_tax_buy_hold(s_spy_2026, spy_px.iloc[t_2026:], 0.25),
            "2026_MaxDD": mt.max_dd(s_spy_2026),
            "2026_Sharpe": mt.perf(s_spy_2026)["sharpe"],
            "Unique_Trades_2026": 0,
            "Win%": np.nan,
            "Stop%": np.nan,
            "Worst_Trade_Portfolio_Hit": 0.0,
        },
        {
            "Portfolio_2026": "0b. Benchmark: 100% SPMO Buy & Hold (2026 YTD)",
            "YTD_PreTax_Ret": spmo_ytd_pre,
            "YTD_After25Tax_Ret": spmo_ytd_pre * 0.75 if spmo_ytd_pre > 0 else spmo_ytd_pre,
            "Annualized_PreTax_CAGR": mt.cagr(s_spmo_2026),
            "Annualized_After25Tax_CAGR": mt.after_tax_buy_hold(s_spmo_2026, spmo_px.iloc[t_2026:], 0.25),
            "2026_MaxDD": mt.max_dd(s_spmo_2026),
            "2026_Sharpe": mt.perf(s_spmo_2026)["sharpe"],
            "Unique_Trades_2026": 0,
            "Win%": np.nan,
            "Stop%": np.nan,
            "Worst_Trade_Portfolio_Hit": 0.0,
        },
    ]

    eq_curves_2026 = {"SPY": s_spy_2026 / s_spy_2026.iloc[0]}
    for lbl, smask, pos_p, max_p, h_d, loc_f, bor_a, core_r, div_y, intra_map in port_configs_2026:
        r_pre = mod10.sim_fixed_notional_portfolio(
            O, H, L, C, dates, smask, priority_score, rate_daily,
            pos_pct=pos_p, max_positions=max_p, hold_days=h_d,
            locate_fee=loc_f, borrow_annual=bor_a,
            tax_rate=0.0, core_ret_daily=core_r, core_div_yield=div_y,
            start="2026-01-01", intraday_entries=intra_map,
        )
        r_tax = mod10.sim_fixed_notional_portfolio(
            O, H, L, C, dates, smask, priority_score, rate_daily,
            pos_pct=pos_p, max_positions=max_p, hold_days=h_d,
            locate_fee=loc_f, borrow_annual=bor_a,
            tax_rate=0.25, core_ret_daily=core_r, core_div_yield=div_y,
            start="2026-01-01", intraday_entries=intra_map,
        )
        ytd_pre = float(r_pre["equity"].iloc[-1] / 100_000.0 - 1.0)
        ytd_tax = float(ytd_pre * 0.75) if ytd_pre > 0 else ytd_pre
        p_rows.append({
            "Portfolio_2026": lbl,
            "YTD_PreTax_Ret": ytd_pre,
            "YTD_After25Tax_Ret": ytd_tax,
            "Annualized_PreTax_CAGR": r_pre["cagr"],
            "Annualized_After25Tax_CAGR": r_tax["cagr"],
            "2026_MaxDD": r_pre["max_dd"],
            "2026_Sharpe": r_pre["sharpe"],
            "Unique_Trades_2026": r_pre["trades_total"],
            "Win%": r_pre["win_rate"],
            "Stop%": r_pre["stop_rate"],
            "Worst_Trade_Portfolio_Hit": r_pre["worst_trade_eq_hit"],
        })
        if "1. Standalone" in lbl:
            eq_curves_2026["Standalone_3.5%"] = r_pre["equity"] / 100_000.0
        elif "2. Standalone" in lbl:
            eq_curves_2026["Standalone_5.0%"] = r_pre["equity"] / 100_000.0
        elif "7. Stacked: 100% SPY" in lbl:
            eq_curves_2026["SPY+Short_5.0%"] = r_pre["equity"] / 100_000.0

    df_p2026 = pd.DataFrame(p_rows).set_index("Portfolio_2026")
    print("\n==================== 2026-ONLY PORTFOLIO PERFORMANCE (JAN 2, 2026 - OCT 16, 2026) ====================")
    print(df_p2026.round(4).to_string())
    df_p2026.to_csv(OUT_DIR / "stage14_2026_only_portfolios.csv")

    # =========================================================================
    # 3. MONTH-BY-MONTH 2026 BREAKDOWN (JAN 2026 - OCT 2026)
    # =========================================================================
    m_rows = []
    eq_df = pd.DataFrame(eq_curves_2026)
    eq_df["Month"] = eq_df.index.to_period("M")
    prev_vals = {col: 1.0 for col in eq_curves_2026}
    for m, grp in eq_df.groupby("Month"):
        row = {"Month": str(m)}
        for col in eq_curves_2026:
            end_v = float(grp[col].iloc[-1])
            row[col] = end_v / prev_vals[col] - 1.0
            prev_vals[col] = end_v
        m_rows.append(row)
    df_m2026 = pd.DataFrame(m_rows).set_index("Month")
    print("\n==================== 2026 MONTH-BY-MONTH RETURN BREAKDOWN (PRE-TAX) ====================")
    print((df_m2026 * 100.0).round(2).to_string())
    df_m2026.to_csv(OUT_DIR / "stage14_2026_monthly.csv")


if __name__ == "__main__":
    main()
