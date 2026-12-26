"""Stage 13: Empirical Distribution of Interactive Brokers (IBKR) Borrowing Costs (FEERATE)
and Shortable Share Availability (AVAILABLE) from IBKR's Official SLB FTP Feed (ftp2.interactivebrokers.com/usa.txt).
"""
import ftplib
import io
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
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def fetch_ibkr_usa_slb(cache_file=None):
    if cache_file is None:
        cache_file = OUT_DIR / "ibkr_usa_slb.txt"
    txt = None
    for host in ["ftp2.interactivebrokers.com", "ftp3.interactivebrokers.com"]:
        try:
            ftp = ftplib.FTP(host, timeout=10)
            ftp.login("shortstock", "")
            buf = io.BytesIO()
            ftp.retrbinary("RETR usa.txt", buf.write)
            ftp.quit()
            txt = buf.getvalue().decode("utf-8", errors="replace")
            cache_file.write_text(txt, encoding="utf-8")
            break
        except Exception as e:
            print(f"FTP warning ({host}): {e}")
    if txt is None and cache_file.exists():
        txt = cache_file.read_text(encoding="utf-8")
    if txt is None:
        raise RuntimeError("Could not fetch IBKR usa.txt")

    rows = []
    header_ts = ""
    for line in txt.splitlines():
        if line.startswith("#BOF"):
            header_ts = line
            continue
        if line.startswith("#") or not line.strip():
            continue
        parts = line.split("|")
        if len(parts) < 8:
            continue
        sym = parts[0].strip()
        cur = parts[1].strip()
        if cur != "USD":
            continue
        reb_s, fee_s, avail_s = parts[5].strip(), parts[6].strip(), parts[7].strip()
        try:
            fee = float(fee_s) if fee_s != "NA" else np.nan
        except ValueError:
            fee = np.nan
        try:
            reb = float(reb_s) if reb_s != "NA" else np.nan
        except ValueError:
            reb = np.nan
        avail_clean = avail_s.replace(">", "").strip()
        try:
            avail = int(avail_clean) if avail_clean.isdigit() else 0
        except ValueError:
            avail = 0
        rows.append({"Ticker": sym, "IBKR_FeeRate_Pct": fee, "IBKR_Rebate_Pct": reb, "IBKR_Avail_Shares": avail})

    df_ib = pd.DataFrame(rows).drop_duplicates(subset=["Ticker"], keep="first").set_index("Ticker")
    return df_ib, header_ts


def summarize_fee_dist(df_sub, label):
    sub = df_sub.dropna(subset=["IBKR_FeeRate_Pct"]).copy()
    n_tot = len(df_sub)
    n_matched = len(sub)
    if n_matched == 0:
        return {"Cohort": label, "N_Events": n_tot, "N_IBKR_Matched": 0}
    fees = sub["IBKR_FeeRate_Pct"].to_numpy(float)
    avail = sub["IBKR_Avail_Shares"].to_numpy(float)
    avail_dlr = sub["IBKR_Avail_Dollar"].to_numpy(float)
    cost_3d = fees * (3.0 / 252.0)  # 3-day hold total borrow cost %
    return {
        "Cohort": label,
        "N": n_matched,
        "Has_Borrow%(>0_Shrs)": float(np.mean(avail > 0) * 100.0),
        "Avail>=$5k_Pos%": float(np.mean(avail_dlr >= 5000.0) * 100.0),
        "Med_Avail_Shares": float(np.median(avail)),
        "Fee_P10(%/yr)": float(np.percentile(fees, 10)),
        "Fee_P25(%/yr)": float(np.percentile(fees, 25)),
        "Fee_Med_P50(%/yr)": float(np.percentile(fees, 50)),
        "Fee_Mean(%/yr)": float(np.mean(fees)),
        "Fee_P75(%/yr)": float(np.percentile(fees, 75)),
        "Fee_P90(%/yr)": float(np.percentile(fees, 90)),
        "Fee_P95(%/yr)": float(np.percentile(fees, 95)),
        "3Day_Cost_Med%": float(np.median(cost_3d)),
        "3Day_Cost_Mean%": float(np.mean(cost_3d)),
        "3Day_Cost_P90%": float(np.percentile(cost_3d, 90)),
        "Pct_Fee<=50%/yr": float(np.mean(fees <= 50.0) * 100.0),
        "Pct_Fee<=150%/yr": float(np.mean(fees <= 150.0) * 100.0),
        "Pct_Fee<=300%/yr": float(np.mean(fees <= 300.0) * 100.0),
    }


def main():
    df_ib, header_ts = fetch_ibkr_usa_slb()
    print(f"Fetched live IBKR US SLB table ({header_ts}): {len(df_ib)} USD symbols.")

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

    sig_s3a = sc_base & (gap_open >= 1.00) & (C < O)
    sig_s5b = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct
    sig_i3b = sc_base & (gap_open >= 0.75) & (surge_high >= 1.00) & (H >= O * 1.10) & (C < O) & (ret_close >= 0.30)
    sig_comb = sig_s3a | sig_s5b | sig_i3b

    # Build event table for all triggers in last 252 trading days (1 year: Oct 2025 - Oct 2026)
    t_1y = max(0, T - 252)
    ev_rows = []
    last_t = {}
    for t in range(t_1y, T):
        for j in np.flatnonzero(sig_comb[t]):
            if t - last_t.get(j, -999) < 10:
                continue
            last_t[j] = t
            sym = tickers[j]
            raw_px = float(RAW[t, j])
            mc = float(mcap_prev[t, j]) / 1e6 if np.isfinite(mcap_prev[t, j]) else np.nan
            sh_m = float(pit_shares_prev[t, j]) / 1e6 if np.isfinite(pit_shares_prev[t, j]) else np.nan
            to_x = float(share_turnover[t, j]) if np.isfinite(share_turnover[t, j]) else np.nan
            fee = float(df_ib.loc[sym, "IBKR_FeeRate_Pct"]) if sym in df_ib.index else np.nan
            avail = int(df_ib.loc[sym, "IBKR_Avail_Shares"]) if sym in df_ib.index else 0
            ev_rows.append({
                "t": t,
                "days_ago": (T - 1) - t,
                "Date": str(dates[t].date()),
                "Ticker": sym,
                "Raw_Close": raw_px,
                "Day_DV_M": float(DV[t, j]) / 1e6,
                "PIT_MCap_M": mc,
                "PIT_Shares_M": sh_m,
                "Turnover_x": to_x,
                "No_RS_60d": not bool(split_last_60d[t, j]),
                "IBKR_FeeRate_Pct": fee,
                "IBKR_Avail_Shares": avail,
                "IBKR_Avail_Dollar": avail * raw_px,
            })
    df_ev = pd.DataFrame(ev_rows)

    # Also build snapshot of all active small-cap universe stocks at T-1
    univ_rows = []
    for j, sym in enumerate(tickers):
        if (~is_top500_prev[T - 1, j]) and (0.50 <= RAW[T - 1, j] <= 30.0) and ( sym in df_ib.index ):
            raw_px = float(RAW[T - 1, j])
            avail = int(df_ib.loc[sym, "IBKR_Avail_Shares"])
            univ_rows.append({
                "Ticker": sym,
                "IBKR_FeeRate_Pct": float(df_ib.loc[sym, "IBKR_FeeRate_Pct"]),
                "IBKR_Avail_Shares": avail,
                "IBKR_Avail_Dollar": avail * raw_px,
            })
    df_univ = pd.DataFrame(univ_rows)

    cohorts = [
        ("1. Entire Small-Cap Universe ($0.50-$30, Non-Top-500 Baseline)", df_univ),
        ("2. Active 100%+ Short Triggers (Last 10 Trading Days — Live Acute HTB Spike)", df_ev[df_ev["days_ago"] <= 10]),
        ("3. Recent 100%+ Short Triggers (Last 30 Trading Days)", df_ev[df_ev["days_ago"] <= 30]),
        ("4. Recent 100%+ Short Triggers (Last 60 Trading Days)", df_ev[df_ev["days_ago"] <= 60]),
        ("5. Full Year 100%+ Short Triggers (Last 252 Trading Days, 2025-2026)", df_ev),
        ("6. Triggers w/ Micro Share Count (< 5M Shares Out — Hardest to Borrow)", df_ev[df_ev["PIT_Shares_M"] < 5.0]),
        ("7. Triggers w/ Medium Share Count (5M - 15M Shares Out & No RS 60d)", df_ev[(df_ev["PIT_Shares_M"] >= 5.0) & (df_ev["PIT_Shares_M"] < 15.0) & df_ev["No_RS_60d"]]),
        ("8. Triggers w/ High Share Count (>= 15M Shares Out & No RS 60d — SYEP Rich)", df_ev[(df_ev["PIT_Shares_M"] >= 15.0) & df_ev["No_RS_60d"]]),
        ("9. Triggers w/ PIT Market Cap $15M - $500M & No RS 60d", df_ev[(df_ev["PIT_MCap_M"] >= 15.0) & (df_ev["PIT_MCap_M"] < 500.0) & df_ev["No_RS_60d"]]),
    ]

    dist_df = pd.DataFrame([summarize_fee_dist(d, name) for name, d in cohorts]).set_index("Cohort")
    print("\n==================== EMPIRICAL IBKR BORROW COST (FEERATE) & AVAILABILITY DISTRIBUTION ====================")
    print(dist_df.round(2).to_string())
    dist_df.to_csv(OUT_DIR / "stage13_ibkr_live_borrow_distribution.csv")

    print("\n=== LIVE IBKR BORROW RATES & SHORTABLE SHARES ON MOST RECENT 25 TRIGGERS (LAST 20 TRADING DAYS) ===")
    recent = df_ev[df_ev["days_ago"] <= 20].copy()
    recent["3d_Borrow_Cost%"] = recent["IBKR_FeeRate_Pct"] * (3.0 / 252.0)
    cols = ["Date", "Ticker", "Raw_Close", "Day_DV_M", "PIT_MCap_M", "PIT_Shares_M", "Turnover_x",
            "IBKR_FeeRate_Pct", "3d_Borrow_Cost%", "IBKR_Avail_Shares", "IBKR_Avail_Dollar"]
    print(recent[cols].round(2).to_string(index=False))


if __name__ == "__main__":
    main()
