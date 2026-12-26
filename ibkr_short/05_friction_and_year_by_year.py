"""Stage 6: Multi-Horizon Decay Curve (1d to 21d), Friction & Borrow-Fee Stress Matrix,
and Complete Year-by-Year Performance Audit (2001-2026).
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
from sepa import indicators as ind, metrics as mt, prices  # noqa: E402

mod01 = import_module("01_explore_events")
mod02 = import_module("02_short_setups_study")
mod03 = import_module("03_portfolio_and_dice")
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

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        fade_from_high = 1.0 - C / H
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )
        score = fade_from_high * np.log10(np.maximum(DV, 1e6))

    sig_s3a = sc_base & (gap_open >= 1.00) & (C < O)
    sig_s5b = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct
    sig_master = sig_s3a | sig_s5b

    t_2001 = int(np.searchsorted(dates, pd.Timestamp("2001-01-01")))
    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))

    # 1. Multi-Horizon Decay Profile (1d, 2d, 3d, 5d, 10d, 15d, 21d) on Train vs OOS Test
    for era_name, t0, t1 in [("TRAIN (2001-2018)", t_2001, t_2019), ("OOS TEST (2019-2026)", t_2019, None)]:
        h_rows = []
        for h in (1, 2, 3, 5, 10, 15, 21):
            df_ev = mod02.simulate_short_events(
                O, H, L, C, dates, sig_master,
                entry_Timing="close_d1", hold_days=h, stop_pct=0.25,
                use_d1_high_stop=True, target_pct=0.40 if h >= 5 else 0.0,
                t_start=t0, t_end=t1,
            )
            h_rows.append(mod02.summarize_events(df_ev, f"Hold {h:2d}d (Target {'+40%' if h>=5 else 'None'}, Stop +25%)"))
        df_h = pd.DataFrame(h_rows).set_index("Setup")
        print(f"\n==================== MULTI-HORIZON DECAY CURVE: {era_name} ====================")
        print(df_h.round(4).to_string())
        df_h.to_csv(OUT_DIR / f"stage6_horizons_{'train' if 'TRAIN' in era_name else 'test'}.csv")

    # 2. Friction & Borrow-Fee Stress Matrix (on Full 2001-2026 and OOS 2019-2026)
    irx = prices.load("^IRX")
    rate_daily = (irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0) if irx is not None else np.zeros(T)
    spy_df = prices.load("SPY")
    spy_tr = prices.to_bars(spy_df, div_adjust=True)["close"].reindex(dates).ffill()
    spy_ret = spy_tr.pct_change().fillna(0.0).to_numpy()

    stress_scenarios = [
        ("1. Low Friction (0.25%/side slip, +1% stop slip, 0.25% locate, 25%/yr borrow)", 0.0025, 0.01, 0.0025, 0.25),
        ("2. BASELINE Realistic HTB (0.50%/side slip, +2% stop slip, 0.75% locate, 50%/yr borrow)", 0.0050, 0.02, 0.0075, 0.50),
        ("3. Heavy HTB Borrow (0.50%/side slip, +2% stop slip, 1.00% locate, 100%/yr borrow)", 0.0050, 0.02, 0.0100, 1.00),
        ("4. Extreme HTB Borrow (0.50%/side slip, +2% stop slip, 1.50% locate, 150%/yr borrow)", 0.0050, 0.02, 0.0150, 1.50),
        ("5. Severe Halt/Squeeze Slippage (0.75%/side slip, +4% stop slip, 1.00% locate, 75%/yr borrow)", 0.0075, 0.04, 0.0100, 0.75),
        ("6. Ultra-Hostile Stress (1.00%/side slip, +5% stop slip, 2.00% locate, 150%/yr borrow)", 0.0100, 0.05, 0.0200, 1.50),
    ]

    stress_rows = []
    for sname, slp, stp_slp, loc, bor in stress_scenarios:
        df_ev_oos = mod02.simulate_short_events(
            O, H, L, C, dates, sig_master,
            entry_Timing="close_d1", hold_days=10, stop_pct=0.25,
            use_d1_high_stop=True, target_pct=0.40,
            slip_side=slp, stop_extra_slip=stp_slp, locate_fee=loc, borrow_annual=bor,
            t_start=t_2019,
        )
        ev_sum = mod02.summarize_events(df_ev_oos, sname)
        r_stk_tax = mod03.sim_short_portfolio(
            O, H, L, C, dates, sig_master, score, rate_daily,
            hold_days=10, target_pct=0.40, core_ret_daily=spy_ret,
            slip_side=slp, stop_extra_slip=stp_slp, locate_fee=loc, borrow_annual=bor,
            tax_rate=0.25, start="2019-01-01",
        )
        r_st_tax = mod03.sim_short_portfolio(
            O, H, L, C, dates, sig_master, score, rate_daily,
            hold_days=10, target_pct=0.40, core_ret_daily=None,
            slip_side=slp, stop_extra_slip=stp_slp, locate_fee=loc, borrow_annual=bor,
            tax_rate=0.25, start="2019-01-01",
        )
        stress_rows.append({
            "Scenario": sname,
            "OOS_Trade_Mean": ev_sum["Net_Mean"],
            "OOS_Trade_Med": ev_sum["Net_Med"],
            "OOS_Win%": ev_sum["Win%"],
            "OOS_PF": ev_sum["PF"],
            "OOS_t_stat": ev_sum["t_stat"],
            "OOS_Standalone_AfterTax_CAGR": r_st_tax["cagr"],
            "OOS_Stacked_SPY_AfterTax_CAGR": r_stk_tax["cagr"],
            "OOS_Stacked_MaxDD": r_stk_tax["max_dd"],
        })
    df_stress = pd.DataFrame(stress_rows).set_index("Scenario")
    print("\n==================== FRICTION & HTB BORROW STRESS MATRIX (OOS 2019-2026) ====================")
    print(df_stress.round(4).to_string())
    df_stress.to_csv(OUT_DIR / "stage6_friction_stress_matrix.csv")

    # 3. Year-by-Year Breakdown (2001-2026)
    r_st_pre = mod03.sim_short_portfolio(
        O, H, L, C, dates, sig_master, score, rate_daily,
        hold_days=10, target_pct=0.40, core_ret_daily=None,
        tax_rate=0.0, start="2001-01-01",
    )
    r_stk_pre = mod03.sim_short_portfolio(
        O, H, L, C, dates, sig_master, score, rate_daily,
        hold_days=10, target_pct=0.40, core_ret_daily=spy_ret,
        tax_rate=0.0, start="2001-01-01",
    )
    df_all_ev = mod02.simulate_short_events(
        O, H, L, C, dates, sig_master,
        entry_Timing="close_d1", hold_days=10, stop_pct=0.25,
        use_d1_high_stop=True, target_pct=0.40,
        t_start=t_2001,
    )

    eq_st = r_st_pre["equity"]
    eq_stk = r_stk_pre["equity"]
    eq_spy = spy_tr.reindex(eq_st.index)

    y_rows = []
    for y in sorted(eq_st.index.year.unique()):
        s_st = eq_st[eq_st.index.year == y]
        s_stk = eq_stk[eq_stk.index.year == y]
        s_spy = eq_spy[eq_spy.index.year == y]
        ev_y = df_all_ev[df_all_ev["year"] == y]

        ret_st = s_st.iloc[-1] / s_st.iloc[0] - 1.0
        ret_stk = s_stk.iloc[-1] / s_stk.iloc[0] - 1.0
        ret_spy = s_spy.iloc[-1] / s_spy.iloc[0] - 1.0
        y_rows.append({
            "Year": y,
            "Trades": len(ev_y),
            "Win%": float((ev_y["net_ret"] > 0).mean()) if len(ev_y) else np.nan,
            "Med_Trade": float(ev_y["net_ret"].median()) if len(ev_y) else np.nan,
            "Mean_Trade": float(ev_y["net_ret"].mean()) if len(ev_y) else np.nan,
            "Standalone_Short_Ret": ret_st,
            "SPY_Ret": ret_spy,
            "Stacked_SPY+Short_Ret": ret_stk,
            "Short_Alpha_Added": ret_stk - ret_spy,
        })
    df_y = pd.DataFrame(y_rows).set_index("Year")
    print("\n==================== YEAR-BY-YEAR PERFORMANCE (2001-2026) ====================")
    print(df_y.round(4).to_string())
    df_y.to_csv(OUT_DIR / "stage6_year_by_year.csv")


if __name__ == "__main__":
    main()
