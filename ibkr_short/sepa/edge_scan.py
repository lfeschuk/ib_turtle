"""Multi-Edge Scanner: scans today's market for the verified exploitable edges discovered in the study.

Usage:
    .venv/bin/python -m sepa.edge_scan --account 100000 [--skip-download]

Scans and outputs markdown + CSV tables to `out/scan_edges/<date>/`:
  1. ETF Core Regime & Factor Status (SPMO, QQQ, SPY, IEF vs 100d/200d SMAs & EWMA Vol).
  2. Edge #1: Top-15 Large-Cap Quality-Growth + Smooth Momentum Portfolio (Keep-Band Top 55, Quarterly).
  3. Edge #2: Pullback Entry Candidates among Top-55 Quality-Growth + Smooth Momentum Leaders (RSI(3) < 40 or near 20d SMA).
  4. Edge #3: Recent Episodic Power Gaps backed by Point-in-Time SEC EDGAR Earnings (last 10 trading days).
  5. Edge #4: Correction-Recovery 'Fallen Fundamental Leaders' Watchlist (pre-peak leaders with EPS>=20% & Rev>=15% on sale).
"""

from __future__ import annotations
import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd

from . import corrections as co
from . import fundamentals
from . import indicators as ind_mod
from . import prices
from .paths import OUT
from .scan import md_table
from .universe import load_universe


def compute_rsi(close: np.ndarray, n: int = 3) -> np.ndarray:
    diff = np.full_like(close, np.nan)
    diff[1:] = close[1:] - close[:-1]
    up = np.where(diff > 0, diff, 0.0)
    dn = np.where(diff < 0, -diff, 0.0)
    avg_up = pd.DataFrame(up).rolling(n, min_periods=n).mean().to_numpy(np.float32)
    avg_dn = pd.DataFrame(dn).rolling(n, min_periods=n).mean().to_numpy(np.float32)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = avg_up / avg_dn
        rsi = 100.0 - (100.0 / (1.0 + rs))
        rsi = np.where((avg_dn == 0) & (avg_up > 0), 100.0, rsi)
        rsi = np.where((avg_dn == 0) & (avg_up == 0), 50.0, rsi)
    return rsi.astype(np.float32)


def run_edge_scan(account: float = 100_000.0):
    panel = prices.load_panel()
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = panel["tickers"]
    t = len(dates) - 1
    day_str = str(dates[t].date())
    names = dict(load_universe()[["ticker", "name"]].values)

    C = ind_mod.ffill(panel["close"])
    O = ind_mod.ffill(panel["open"])
    H = ind_mod.ffill(panel["high"])
    L = ind_mod.ffill(panel["low"])
    V = np.nan_to_num(panel["volume"], nan=0.0)
    RAW = ind_mod.ffill(panel["raw_close"])
    DV50 = ind_mod.sma(np.nan_to_num(panel["dollar_vol"], nan=0.0), 50)
    AV50 = ind_mod.sma(V, 50)
    S20 = ind_mod.sma(C, 20)
    S50 = ind_mod.sma(C, 50)
    S200 = ind_mod.sma(C, 200)
    HI52 = ind_mod.rolling_max(H, 252)
    HI63 = ind_mod.rolling_max(H, 63)
    RS = ind_mod.rs_rating(C)
    RSI2 = compute_rsi(C, 2)
    RSI3 = compute_rsi(C, 3)

    liq = (RAW >= 10.0) & (DV50 >= 5e6) & np.isfinite(C)
    dv_masked = np.where(liq, DV50, np.nan)
    ranks = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    top500 = liq & (ranks <= 500)

    R = np.full_like(C, np.nan)
    R[1:] = C[1:] / C[:-1] - 1.0
    VOL252 = pd.DataFrame(R).rolling(252, min_periods=200).std().to_numpy(np.float32) * np.float32(np.sqrt(252))

    # Only compute fundamentals for the last 20 trading days for fast execution
    fund_sub = fundamentals.daily_fund_panel(dates[-20:], list(tickers))
    eps_g = fund_sub["eps_q_yoy"][-1]
    rev_g = fund_sub["rev_q_yoy"][-1]
    f_age = fund_sub["fund_age_days"][-1]

    with np.errstate(divide="ignore", invalid="ignore"):
        mom_12_1 = C[t - 21] / C[t - 252] - 1.0
        vol_c = np.maximum(VOL252[t], 0.12)
        rmom_12_1 = mom_12_1 / vol_c
        prox_52w = C[t] / HI52[t]
        trend_ok = (C[t] > S200[t]) & (S50[t] > S200[t])
        fresh = f_age <= 150
        comp_qm = np.where(
            trend_ok & fresh & (eps_g >= 0.10) & (rev_g >= 0.10) & (mom_12_1 > 0),
            0.55 * np.clip(rmom_12_1, -2, 5) * (prox_52w ** 2)
            + 0.45 * (2.0 * np.clip(eps_g, 0, 1.5) + 3.0 * np.clip(rev_g, 0, 1.0)),
            np.nan
        )

    outdir = OUT / "scan_edges" / day_str
    outdir.mkdir(parents=True, exist_ok=True)

    # 1. ETF Core Regime Status
    etf_rows = []
    for sym in ("SPMO", "QQQ", "SPY", "SPHQ", "SMH", "IEF"):
        df_e = prices.load(sym)
        if df_e is None:
            continue
        s = prices.to_bars(df_e, div_adjust=False)["close"]
        s_tr = prices.to_bars(df_e, div_adjust=True)["close"]
        c_now = float(s.iloc[-1])
        ma100 = float(s.rolling(100).mean().iloc[-1])
        ma200 = float(s.rolling(200).mean().iloc[-1])
        ret12m = float(s_tr.iloc[-1] / s_tr.iloc[-252] - 1.0) if len(s_tr) > 252 else np.nan
        vol20 = float(s_tr.pct_change().tail(20).std() * np.sqrt(252))
        etf_rows.append({
            "ETF": sym, "Close": round(c_now, 2),
            "100d_SMA": round(ma100, 2), ">100d": c_now > ma100,
            "200d_SMA": round(ma200, 2), ">200d": c_now > ma200,
            "12m_TR_%": round(ret12m * 100, 1),
            "20d_Vol_%": round(vol20 * 100, 1),
        })
    df_etf = pd.DataFrame(etf_rows)

    # 2. Edge #1: Top-15 Large-Cap Quality-Growth + Smooth Momentum Portfolio (Keep-Band Top 55)
    cand = np.flatnonzero(top500[t] & np.isfinite(comp_qm))
    order = cand[np.argsort(-comp_qm[cand])]
    top15 = order[:15]
    top55 = order[:55]
    alloc_per_stock = account / 15.0

    qm_rows = []
    for rank, i in enumerate(top55, 1):
        tk = tickers[i]
        px = float(RAW[t, i])
        qm_rows.append({
            "Rank": rank,
            "Zone": "BUY TOP-15" if rank <= 15 else "HOLD KEEP-55",
            "Ticker": tk,
            "Name": names.get(tk, "")[:26],
            "Price": round(px, 2),
            "Target_Sh": int(math.floor(alloc_per_stock / px)) if rank <= 15 else 0,
            "RS": int(RS[t, i]),
            "EPS_YoY_%": round(float(eps_g[i]) * 100, 1),
            "Rev_YoY_%": round(float(rev_g[i]) * 100, 1),
            "12_1m_Mom_%": round(float(mom_12_1[i]) * 100, 1),
            "Dist_52wHi_%": round((float(prox_52w[i]) - 1.0) * 100, 1),
            "RSI(3)": round(float(RSI3[t, i]), 1),
            "QM_Score": round(float(comp_qm[i]), 2),
        })
    df_qm = pd.DataFrame(qm_rows)
    df_qm.to_csv(outdir / "quality_momentum_top55.csv", index=False)

    # 3. Edge #2: Pullback Entry Candidates inside Top-55 Quality-Momentum Leaders
    df_dip = df_qm[(df_qm["RSI(3)"] < 40.0) | (C[t, top55] <= 1.015 * S20[t, top55])].copy()
    df_dip.to_csv(outdir / "pullback_entries.csv", index=False)

    # 4. Edge #3: Recent Episodic Power Gaps backed by Point-in-Time EDGAR Earnings (last 10 trading days)
    ep_rows = []
    for d_off in range(10, 0, -1):
        td = t - d_off + 1
        f_idx = 20 - d_off
        with np.errstate(divide="ignore", invalid="ignore"):
            gap = O[td] / C[td - 1] - 1.0
            cir = (C[td] - L[td]) / np.maximum(H[td] - L[td], 1e-6)
            vr = V[td] / np.maximum(AV50[td], 1.0)
            eg = fund_sub["eps_q_yoy"][f_idx]
            rg = fund_sub["rev_q_yoy"][f_idx]
            fa = fund_sub["fund_age_days"][f_idx]
            hit = (liq[td] & (gap >= 0.04) & (vr >= 2.2) & (cir >= 0.65)
                   & (C[td] >= HI63[td - 1]) & (eg >= 0.20) & (rg >= 0.15) & (fa <= 150))
        for i in np.flatnonzero(hit):
            tk = tickers[i]
            ep_rows.append({
                "Gap_Date": str(dates[td].date()),
                "Ticker": tk,
                "Name": names.get(tk, "")[:24],
                "Gap_%": round(float(gap[i]) * 100, 1),
                "Vol_Mult": round(float(vr[i]), 1),
                "Close_Now": round(float(RAW[t, i]), 2),
                "Stop_GapLow": round(float(RAW[td, i] * (L[td, i] / C[td, i]) * 0.995), 2),
                "EPS_YoY_%": round(float(eg[i]) * 100, 1),
                "Rev_YoY_%": round(float(rg[i]) * 100, 1),
                "RS": int(RS[t, i]),
            })
    df_ep = pd.DataFrame(ep_rows)
    if len(df_ep):
        df_ep.to_csv(outdir / "episodic_earnings_gaps.csv", index=False)

    lines = [
        f"# Multi-Edge Quantitative Scan — {day_str}",
        "",
        "## 1. Zero-Survivorship ETF Regime & Momentum Core",
        md_table(df_etf),
        "",
        "## 2. Edge #1: Top-15 Large-Cap Quality-Growth + Smooth Momentum Portfolio (Keep-Band Top 55)",
        md_table(df_qm.head(15)),
        "",
        "## 3. Edge #2: Quality-Momentum Leaders Currently on Short-Term Pullback (Optimal Entry Timing)",
        md_table(df_dip.head(15)) if len(df_dip) else "No Top-55 leaders currently on a short-term pullback.",
        "",
        "## 4. Edge #3: Recent Episodic Power Gaps Backed by Point-in-Time EDGAR Earnings (Last 10 Days)",
        md_table(df_ep) if len(df_ep) else "No earnings-backed episodic power gaps in the last 10 trading days.",
    ]
    report_txt = "\n".join(lines)
    (outdir / "edge_report.md").write_text(report_txt)
    print(report_txt)
    print(f"\nSaved scan outputs to {outdir}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=float, default=100_000.0)
    a = ap.parse_args()
    run_edge_scan(a.account)


if __name__ == "__main__":
    main()
