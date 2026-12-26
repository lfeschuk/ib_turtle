"""Live / Daily Scanner for Small-Cap 100%+ Gap/Surge & D2 (+50%..+99%) Short Setups.

Usage:
  . \
      ./scan_gap_shorts.py \
      --account 100000 --days 10
"""
import argparse
import sys
import warnings
from importlib import import_module
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import fundamentals, indicators as ind  # noqa: E402

mod01 = import_module("01_explore_events")
mod13 = import_module("13_ibkr_live_borrow_distribution")

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def run_scan(account: float = 100_000.0, lookback_days: int = 15, pos_pct: float = 0.05, max_ibkr_fee: float = 350.0):
    try:
        df_ib, ib_ts = mod13.fetch_ibkr_usa_slb()
    except Exception:
        df_ib, ib_ts = pd.DataFrame(), "unavailable"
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

    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    s200_prev = ind.shift(ind.sma(C, 200), 1)
    hi52_prev = ind.shift(ind.rolling_max(H, 252), 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        raw_vol_all = np.where((RAW > 0) & np.isfinite(RAW), DV / RAW, 0.0)
        prev_raw_vol = ind.shift(raw_vol_all, 1)
        prev_surge = ind.shift(H, 1) / ind.shift(C, 2) - 1.0
    valid_bar = np.isfinite(C) & (C > 0) & (raw_vol_all > 100.0)
    prior_bars = ind.shift(pd.DataFrame(valid_bar.astype(np.float32)).cumsum().to_numpy(), 1)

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
        below_sma200 = np.isfinite(s200_prev) & (prev_c < s200_prev)
        bagholder_struct = below_sma200 | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )
        cash_burner = (fund["eps_q"] < 0) | (pit_md["sh_yoy"] >= 0.05) | (fund["rev_q_yoy"] < 0)
        mcap_prev = ind.shift(pit_md["mcap"], 1)
        pit_shares_prev = np.where((mcap_prev > 0) & (prev_raw > 0), mcap_prev / prev_raw, np.nan)
        raw_vol_t = np.where(RAW > 0, DV / RAW, np.nan)
        share_turnover = raw_vol_t / pit_shares_prev  # fraction of total company shares traded on Day 1
        # Enforce 30% Whale Self-Impact Turnover Wall (>=0.30x shares traded) & >=$5M non-cornerable MCap when PIT MCap known
        whale_proof_gate = (~np.isfinite(share_turnover)) | ((share_turnover >= 0.30) & (mcap_prev >= 5e6) & (mcap_prev < 500e6))

    sc_base = sc_base & whale_proof_gate
    sig_s3a = sc_base & (gap_open >= 1.00) & (C < O)
    sig_s5b = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct
    sig_i3b = sc_base & (gap_open >= 0.75) & (surge_high >= 1.00) & (H >= O * 1.10) & (C < O) & (ret_close >= 0.30)
    sig_100 = sig_s3a | sig_s5b | sig_i3b
    sig_d2 = (
        (~sig_100)
        & (~is_top500_prev)
        & (~split_near)
        & (gap_open < 1.00)
        & (surge_high >= 0.50) & (surge_high < 1.00)
        & (np.isnan(prev_surge) | (prev_surge < 1.00))
        & (prior_bars >= 20)
        & (prev_raw_vol >= 1000.0)
        & (prev_raw >= 1.00) & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 10e6)
        & (H > L * 1.01)
        & below_sma200
        & (C < O)
        & (close_in_range <= 0.30)
        & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C) & np.isfinite(prev_c)
    )
    sig_master = sig_100 | sig_d2

    from trading_system.live.live_strategy import PerBetModel
    from trading_system.live.service import PACKAGED_MODEL
    perbet_model = PerBetModel(PACKAGED_MODEL) if PACKAGED_MODEL.exists() else None

    t_start = max(0, T - lookback_days)
    last_trig_t = {}
    rows = []
    for t in range(max(0, t_start - 15), T):
        js = list(np.flatnonzero(sig_master[t]))
        # 100%+ priority ahead of D2, ranked by score
        js.sort(
            key=lambda j: (
                1 if bool(sig_d2[t, j]) else 0,
                -(
                    (float(surge_high[t, j]) - float(ret_close[t, j])) / max(float(surge_high[t, j]), 0.50)
                    + (2.0 if sig_s3a[t, j] else 0.0)
                    + (1.0 if sig_i3b[t, j] else 0.0)
                ),
                int(j),
            )
        )
        for j in js:
            # Strict 10-trading-day per-ticker deduplication cooldown
            if t - last_trig_t.get(j, -999) < 10:
                continue
            last_trig_t[j] = t
            if t < t_start:
                continue
            is_d2 = bool(sig_d2[t, j])
            c0 = float(C[t, j])
            h0 = float(H[t, j])
            raw_c0 = float(RAW[t, j])
            if is_d2:
                stop_px = min(c0 * 1.20, h0 * 1.01)
            else:
                stop_px = min(c0 * 1.25, max(h0 * 1.01, c0 * 1.08))
            stop_pct = stop_px / c0 - 1.0
            score_val = (
                (float(surge_high[t, j]) - float(ret_close[t, j])) / max(float(surge_high[t, j]), 0.50)
                + (2.0 if sig_s3a[t, j] else 0.0)
                + (1.0 if sig_i3b[t, j] else 0.0)
            )
            f_sixth = (
                min(0.10, perbet_model.fraction(score_val, is_d2=is_d2) / 6.0, 0.01 * float(DV[t, j]) / max(account, 1.0))
                if perbet_model is not None
                else pos_pct
            )
            notional_sixth = account * f_sixth
            shares_sixth = int(notional_sixth / max(raw_c0, 0.01))
            tags = []
            if sig_s3a[t, j]:
                tags.append("S3a")
            if sig_s5b[t, j]:
                tags.append("S5b")
            if sig_i3b[t, j]:
                tags.append("I3b")
            if is_d2:
                tags.append("D2")
            setup_type = "+".join(tags)
            mc = float(mcap_prev[t, j]) / 1e6 if np.isfinite(mcap_prev[t, j]) else np.nan
            sym = tickers[j]
            ib_fee = float(df_ib.loc[sym, "IBKR_FeeRate_Pct"]) if (not df_ib.empty and sym in df_ib.index) else np.nan
            ib_avail = int(df_ib.loc[sym, "IBKR_Avail_Shares"]) if (not df_ib.empty and sym in df_ib.index) else 0
            ib_3d = ib_fee * (3.0 / 252.0) if np.isfinite(ib_fee) else np.nan
            rows.append({
                "Date": str(dates[t].date()),
                "Ticker": sym,
                "Triggered": setup_type,
                "Score": round(score_val, 2),
                "Pre_Px": round(float(prev_raw[t, j]), 3),
                "Open_Gap%": round(float(gap_open[t, j]) * 100, 1),
                "High_Surge%": round(float(surge_high[t, j]) * 100, 1),
                "Close_Ret%": round(float(ret_close[t, j]) * 100, 1),
                "CIR": round(float(close_in_range[t, j]), 2),
                "Fade_From_Hi%": round(float(fade_from_high[t, j]) * 100, 1),
                "Day_DV($M)": round(float(DV[t, j]) / 1e6, 1),
                "PIT_MCap($M)": round(mc, 1) if np.isfinite(mc) else np.nan,
                "Turnover(x)": round(float(share_turnover[t, j]), 1) if np.isfinite(share_turnover[t, j]) else np.nan,
                "CashBurn/Dilute": bool(cash_burner[t, j]),
                "IBKR_Fee(%/yr)": round(ib_fee, 1) if np.isfinite(ib_fee) else np.nan,
                "IBKR_3d_Cost%": round(ib_3d, 2) if np.isfinite(ib_3d) else np.nan,
                "IBKR_Avail_Shrs": ib_avail,
                "Short_Entry": round(raw_c0, 3),
                "Hard_Stop": round(raw_c0 * (1.0 + stop_pct), 3),
                "Stop_%": round(stop_pct * 100, 1),
                "Target": "None (3d MOC)" if is_d2 else round(raw_c0 * 0.65, 3),
                "Time_Exit": "Day t+3 Close",
                "1/6_Kelly%": round(f_sixth * 100.0, 2),
                "Shrs@1/6K": shares_sixth,
            })

    df = pd.DataFrame(rows)
    print(f"\n==================== DEDUPLICATED 100%+ & D2 SMALL-CAP SHORT SCANNER (LAST {lookback_days} TRADING DAYS) ====================")
    if df.empty:
        print("No active triggers in the specified window.")
    else:
        print(df.to_string(index=False))
        out_csv = mod01.OUT_DIR / "latest_gap_short_scan.csv"
        df.to_csv(out_csv, index=False)
        print(f"\nSaved {len(df)} strictly deduplicated setups to {out_csv}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=float, default=100_000.0)
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--pos-pct", type=float, default=0.05)
    args = ap.parse_args()
    run_scan(account=args.account, lookback_days=args.days, pos_pct=args.pos_pct)
