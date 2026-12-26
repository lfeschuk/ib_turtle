"""Stage 15: Surgical Bad-Data Recalculation (Zero Overfitting / Zero Parameter Changes).

Strictly fixes the 4 factual data bugs identified in the audit without changing a single strategy parameter:
  Bug 1 (Split Guard): `sepa.indicators.shift(SPLIT, -1)` returned NaN for negative shifts.
         Fix: properly guard against recorded splits in [t-2 .. t+3] (around event and during 3d hold).
  Bug 2 (Vendor-Corrupted Bars): Cross-check against Nasdaq.com historical API:
         Remove events with corrupted Yahoo bars (>5% ratio mismatch vs Nasdaq: SMX 2026-05-11 fake +1972%
         reverse-split gap, AUC 2021-08-30 fake +445% reverse-split gap, DGNX 2025-01-23, BQ 2025-07-11),
         and use Nasdaq-verified prices where available.
  Bug 3 (Zero-Volume / Fake Pre-IPO Prior Close): Remove events where `V[t-1] <= 100` shares (zero-volume
         carry-forward bar or SNTG 2021-07-09 fake 100-share $5 pre-IPO print before $214.95 IPO) or `< 5`
         lifetime prior bars (IPO week with no prior trading baseline).
  Bug 4 (EDGAR Share-Count Split & Staleness Bug): Adjust point-in-time 10-Q/10-K share counts for any
         splits occurring between the filing date and day t-1, and expire dead/stale filings older than
         365 days (e.g. TOPS carrying a 2014 share count into 2025).
"""
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
AUDIT_DIR = (Path(__file__).resolve().parent / 'audit')
OUT_DIR = (Path(__file__).resolve().parent / 'out')

sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(AUDIT_DIR))
from sepa import fundamentals, prices  # noqa: E402
import a01_event_list as a01  # noqa: E402
import eng  # noqa: E402
from a06_overfit import cooldown_events  # noqa: E402

pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def build_pit_mcap_and_dilution_split_fixed(dates: pd.DatetimeIndex, tickers: list[str],
                                            close_adj: np.ndarray, raw_close: np.ndarray,
                                            max_stale_days: int = 365) -> dict:
    """Point-in-time shares_diluted and market cap with exact split adjustment between the
    10-Q/10-K filing date and day t, expiring stale filings older than `max_stale_days`.
    """
    fq = fundamentals.load_fund_quarterly()
    T, N = len(dates), len(tickers)
    d_days = dates.to_numpy().astype("datetime64[D]").astype(np.int64)

    with np.errstate(divide="ignore", invalid="ignore"):
        later = np.where((close_adj > 0) & np.isfinite(close_adj) & np.isfinite(raw_close),
                         raw_close / close_adj, np.nan)

    mcap = np.full((T, N), np.nan, dtype=np.float32)
    pit_shares = np.full((T, N), np.nan, dtype=np.float32)
    sh_yoy = np.full((T, N), np.nan, dtype=np.float32)

    by_t = {t: g for t, g in fq.groupby("ticker", sort=False)}
    for j, t in enumerate(tickers):
        q = by_t.get(t)
        if q is None or q.empty:
            continue
        f_dates = q["filed"].to_numpy()
        valid = ~np.isnat(f_dates)
        if not valid.any():
            continue
        q = q.loc[valid]
        a = q["filed"].to_numpy().astype("datetime64[D]").astype(np.int64)
        sh = q["shares_diluted"].to_numpy(float).copy()
        ni = q["net_income"].to_numpy(float)
        eps = q["eps_diluted"].to_numpy(float)
        qs = q["q_seq"].to_numpy(int)

        with np.errstate(divide="ignore", invalid="ignore"):
            imp_sh = np.where((np.abs(eps) >= 0.05) & (ni / eps > 0), ni / eps, np.nan)
        for idx in range(len(sh)):
            if np.isfinite(sh[idx]) and sh[idx] > 0:
                if sh[idx] < 1e5 and np.isfinite(imp_sh[idx]) and imp_sh[idx] > 1e6:
                    ratio = imp_sh[idx] / sh[idx]
                    if 5e5 < ratio < 2e6:
                        sh[idx] *= 1e6
                    elif 5e2 < ratio < 2e3:
                        sh[idx] *= 1e3
            elif np.isfinite(imp_sh[idx]) and imp_sh[idx] > 1e5:
                sh[idx] = imp_sh[idx]

        rows = np.flatnonzero(np.isfinite(sh) & (sh > 1e4))
        if not len(rows):
            continue

        lat_j = pd.Series(later[:, j]).ffill().bfill().to_numpy(float)
        if not np.isfinite(lat_j).any():
            continue

        ev = np.unique(a[rows])
        ev_sh_today_basis = np.full(len(ev), np.nan)
        ev_shyoy = np.full(len(ev), np.nan)
        ev_filed_day = np.full(len(ev), np.nan)

        for e_i, e in enumerate(ev):
            known = rows[a[rows] <= e]
            latest = known[np.argmax(qs[known])]
            f_idx = int(np.clip(np.searchsorted(d_days, a[latest], side="right") - 1, 0, T - 1))
            sh_today = sh[latest] * lat_j[f_idx]
            ev_sh_today_basis[e_i] = sh_today
            ev_filed_day[e_i] = a[latest]

            target_q = qs[latest] - 4
            prev_cands = known[qs[known] == target_q]
            if len(prev_cands):
                prev_idx = prev_cands[-1]
                f_prev_idx = int(np.clip(np.searchsorted(d_days, a[prev_idx], side="right") - 1, 0, T - 1))
                sh_prev_today = sh[prev_idx] * lat_j[f_prev_idx]
                if sh_prev_today > 0:
                    g = sh_today / sh_prev_today - 1.0
                    if -0.50 <= g <= 5.0:
                        ev_shyoy[e_i] = g

        idx_t = np.searchsorted(ev, d_days, side="left") - 1
        ok = idx_t >= 0
        if ok.any():
            age_t = d_days[ok] - ev_filed_day[idx_t[ok]]
            fresh = age_t <= max_stale_days
            ok_idx = np.flatnonzero(ok)[fresh]
            if len(ok_idx):
                sh_tod = ev_sh_today_basis[idx_t[ok_idx]]
                pit_shares[ok_idx, j] = (sh_tod / np.maximum(lat_j[ok_idx], 1e-12)).astype(np.float32)
                mcap[ok_idx, j] = (sh_tod * close_adj[ok_idx, j]).astype(np.float32)
                sh_yoy[ok_idx, j] = ev_shyoy[idx_t[ok_idx]].astype(np.float32)

    return {"mcap": mcap, "pit_shares": pit_shares, "sh_yoy": sh_yoy}


def main():
    p = a01.load_panel()
    dates = pd.DatetimeIndex(p["dates"])
    tick = list(p["tickers"])
    col = {t: i for i, t in enumerate(tick)}
    O, H, L, C = (p[k].astype(np.float64) for k in ("open", "high", "low", "close"))
    V, RAW, DV, SPLIT = p["volume"], p["raw_close"], p["dollar_vol"], p["split_flag"]
    T, N = C.shape

    zn = np.load(AUDIT_DIR / "out" / "nasdaq_panel.npz")
    On_sub, Hn_sub, Ln_sub, Cn_sub, Vn_sub = zn["O"], zn["H"], zn["L"], zn["C"], zn["V"]
    tk_n = list(zn["tickers"])
    col_n = {t: i for i, t in enumerate(tk_n)}

    cmp_df = pd.read_csv(AUDIT_DIR / "out" / "a05_yahoo_vs_nasdaq_events.csv")
    s_orig = a01.signals(p)

    # Bug 1: Recorded split within [t-2 .. t+3]
    split_window = np.zeros_like(SPLIT, dtype=bool)
    for k in (-3, -2, -1, 0, 1, 2, 3):
        split_window |= (a01.shift(SPLIT, k) > 0)

    # Bug 2: Corrupted Yahoo bars identified by Nasdaq cross-check (>5% ratio diff)
    bad_vendor_mask = np.zeros((T, N), dtype=bool)
    for _, r in cmp_df.iterrows():
        ti, ji = int(r["t"]), int(r["j"])
        if r["status"] == "ok" and float(r["max_ratio_diff"]) > 0.05:
            bad_vendor_mask[ti, ji] = True
    for sym, jn in col_n.items():
        j = col[sym]
        cn = Cn_sub[:, jn]
        hn = Hn_sub[:, jn]
        ok_n = np.isfinite(cn) & np.isfinite(a01.shift(cn, 1)) & (a01.shift(cn, 1) > 0) & np.isfinite(hn)
        n_surge = np.where(ok_n, hn / a01.shift(cn, 1) - 1.0, np.nan)
        bad_vendor_mask[:, j] |= (ok_n & (s_orig["surge"][:, j] >= 1.0) & (n_surge < 0.50))

    # Bug 3: Zero-volume / fake 100-share pre-IPO print on t-1 (`raw_vol[t-1] <= 100` shares or `< 5` prior bars)
    with np.errstate(divide="ignore", invalid="ignore"):
        raw_vol = np.where((RAW > 0) & np.isfinite(RAW), DV / RAW, 0.0)
    prev_raw_vol = a01.shift(raw_vol, 1)
    valid_bar = np.isfinite(C) & (C > 0) & (raw_vol > 100.0)
    prior_bars = a01.shift(pd.DataFrame(valid_bar.astype(np.float32)).cumsum().to_numpy(), 1)
    real_prior_close = (prev_raw_vol > 100.0) & (prior_bars >= 5)

    # Surgical clean-data mask (Fixes 1 + 2 + 3)
    surgical_clean = (~split_window) & (~bad_vendor_mask) & real_prior_close

    t19 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))
    tend = T - 13
    u_orig = s_orig["union"].copy()
    u_orig[:t19] = False
    u_orig[tend:] = False

    print("==================== SURGICAL BAD-DATA AUDIT (OOS 2019-2026) ====================")
    print(f"Original OOS Union Signals: {int(u_orig.sum())}")
    print(f"  - Bug 1 (Split in [t-2..t+3], missed by broken shift(-1)): {int((u_orig & split_window).sum())}")
    print(f"  - Bug 2 (Nasdaq-confirmed corrupted Yahoo bar >5% diff):   {int((u_orig & bad_vendor_mask).sum())}")
    print(f"  - Bug 3 (Zero-volume t-1 bar or <5 prior IPO bars):        {int((u_orig & ~real_prior_close).sum())}")
    print(f"  - Total unique bad-data events removed:                    {int((u_orig & ~surgical_clean).sum())}")
    print(f"  - Remaining Clean OOS Union Signals:                       {int((u_orig & surgical_clean).sum())}")

    dts, djs = np.nonzero(u_orig & (~surgical_clean))
    drows = []
    for t, j in zip(dts, djs):
        why = []
        if split_window[t, j]:
            why.append("split[t-2..t+3]")
        if bad_vendor_mask[t, j]:
            why.append("corrupt_yahoo_bar")
        if not real_prior_close[t, j]:
            why.append(f"fake_t-1(vol={prev_raw_vol[t,j]:.0f},bars={prior_bars[t,j]:.0f})")
        drows.append(dict(date=str(dates[t].date()), ticker=tick[j],
                          gap=round(float(s_orig["gap"][t, j]), 3),
                          surge=round(float(s_orig["surge"][t, j]), 3),
                          rc=round(float(s_orig["rc"][t, j]), 3),
                          bug="+".join(why)))
    print("\nAll removed bad-data events:")
    print(pd.DataFrame(drows).to_string(index=False))

    # Hybrid verified price panel (Nasdaq official bars where available, clean Yahoo otherwise)
    O_hyb, H_hyb, L_hyb, C_hyb = O.copy(), H.copy(), L.copy(), C.copy()
    for sym, jn in col_n.items():
        j = col[sym]
        ok_n = np.isfinite(Cn_sub[:, jn]) & np.isfinite(On_sub[:, jn]) & np.isfinite(Hn_sub[:, jn]) & np.isfinite(Ln_sub[:, jn])
        O_hyb[ok_n, j] = On_sub[ok_n, jn]
        H_hyb[ok_n, j] = Hn_sub[ok_n, jn]
        L_hyb[ok_n, j] = Ln_sub[ok_n, jn]
        C_hyb[ok_n, j] = Cn_sub[ok_n, jn]

    # Pure Nasdaq signal mask + surgical clean
    z_ns = np.load(AUDIT_DIR / "out" / "nasdaq_signals.npz")
    u_nas_full = np.zeros((T, N), dtype=bool)
    u_nas_full[:, z_ns["jy"]] = z_ns["union"]
    u_nas_full &= surgical_clean

    # Bug 4: Split-fixed & non-stale EDGAR MCap / Turnover
    pit_fixed = build_pit_mcap_and_dilution_split_fixed(dates, tick, C, RAW, max_stale_days=365)
    mcap_prev_fixed = a01.shift(pit_fixed["mcap"], 1)
    sh_prev_fixed = a01.shift(pit_fixed["pit_shares"], 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        to_fixed = raw_vol / sh_prev_fixed

    u_clean = s_orig["union"] & surgical_clean
    whale_fixed_gate = (~np.isfinite(to_fixed)) | ((to_fixed >= 0.30) & (mcap_prev_fixed >= 5e6) & (mcap_prev_fixed < 500e6))
    u_clean_whale = u_clean & whale_fixed_gate

    irx = prices.load("^IRX")
    rate = irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0

    datasets = [
        ("1. Raw Original Union (unfiltered, with data bugs)", O, H, L, C, s_orig["union"]),
        ("2. Surgical Clean Union (Bugs 1-3 fixed, no MCap gate)", O_hyb, H_hyb, L_hyb, C_hyb, u_clean),
        ("3. Pure Nasdaq-Detected & Simulated Clean Union", O_hyb, H_hyb, L_hyb, C_hyb, u_nas_full),
        ("4. Clean Union + Split-Fixed Whale Gate (Bug 4 fixed)", O_hyb, H_hyb, L_hyb, C_hyb, u_clean_whale),
    ]

    cost_models = [
        ("Baseline (0.75% loc, 50% bor, 0.5% slip)", dict(locate=0.0075, borrow=0.50, slip=0.005)),
        ("IBKR Limit (0% loc, 150% bor, 0.5% slip)", dict(locate=0.0, borrow=1.50, slip=0.005)),
        ("IBKR Mkt (0% loc, 150% bor, 1.0% slip)", dict(locate=0.0, borrow=1.50, slip=0.010)),
    ]

    print("\n==================== OOS 2019-2026 PORTFOLIO SUMMARY (3.5% & 5.0% PER SHORT) ====================")
    sum_rows = []
    for pos_pct in (0.035, 0.050):
        for dname, o_m, h_m, l_m, c_m, sig_m in datasets:
            for cname, ckw in cost_models:
                pr = eng.portfolio(o_m, h_m, l_m, c_m, dates, sig_m, s_orig["score"], rate,
                                   pos_pct=pos_pct, tax=0.0, start="2019-01-01", **ckw)
                pa = eng.portfolio(o_m, h_m, l_m, c_m, dates, sig_m, s_orig["score"], rate,
                                   pos_pct=pos_pct, tax=0.25, start="2019-01-01", **ckw)
                sum_rows.append(dict(
                    Size=f"{pos_pct*100:.1f}%", Dataset=dname, Costs=cname, Trades=pr["n"],
                    Win=round(pr["win"], 4), Stop=round(pr["stop"], 4),
                    CAGR_Pre=round(pr["cagr"], 4), CAGR_Tax=round(pa["cagr"], 4),
                    MaxDD_Pre=round(pr["maxdd"], 4), Sharpe=round(pr["sharpe"], 2)
                ))
    df_sum = pd.DataFrame(sum_rows)
    print(df_sum.to_string(index=False))
    df_sum.to_csv(OUT_DIR / "stage15_clean_portfolio_summary.csv", index=False)

    # Year-by-year table at 3.5%/short for all 4 datasets
    all_y = []
    for dname, o_m, h_m, l_m, c_m, sig_m in datasets:
        print(f"\n==================== YEAR-BY-YEAR (2019-2026, 3.5%/short Pre-Tax): {dname} ====================")
        y_dict = {}
        for cname, ckw in cost_models:
            pr = eng.portfolio(o_m, h_m, l_m, c_m, dates, sig_m, s_orig["score"], rate,
                               pos_pct=0.035, tax=0.0, start="2019-01-01", **ckw)
            eq = pr["equity"]
            ye = eq.groupby(eq.index.year).last()
            yr = ye / ye.shift(1) - 1
            yr.iloc[0] = ye.iloc[0] / 100_000.0 - 1
            dd = eq.groupby(eq.index.year).apply(lambda e: float((e / e.cummax() - 1).min()))
            tr = pr["trades"].copy()
            tr["year"] = dates[tr["t"].to_numpy()].year
            g_tr = tr.groupby("year")
            short_lbl = cname.split(" (")[0]
            if "Baseline" in short_lbl:
                y_dict["Trades"] = g_tr.size()
                y_dict["Win%"] = g_tr["net"].apply(lambda x: (x > 0).mean())
                y_dict["Stop%"] = g_tr["reason"].apply(lambda x: (x == "stop").mean())
            y_dict[f"{short_lbl}_Mean/Tr"] = g_tr["net"].mean()
            y_dict[f"{short_lbl}_Ret"] = yr
            y_dict[f"{short_lbl}_MaxDD"] = dd
        df_y = pd.DataFrame(y_dict)
        print(df_y.round(4).to_string())
        df_y_out = df_y.copy()
        df_y_out["Dataset"] = dname
        all_y.append(df_y_out.reset_index())
    pd.concat(all_y, ignore_index=True).to_csv(OUT_DIR / "stage15_clean_year_by_year.csv", index=False)

    # Event-level & Non-Boom-Year (Ex-2023 & Ex-2025) statistical significance audit on Clean Data
    print("\n==================== NON-BOOM-YEAR (EX-2023 & EX-2025) & BAD-YEAR EDGE AUDIT ====================")
    bad_rows = []
    for dname, o_m, h_m, l_m, c_m, sig_m in datasets[1:]:
        a, b = cooldown_events(sig_m, t19, tend)
        for cname, ckw in cost_models:
            tr = eng.sim_trades(o_m, h_m, l_m, c_m, a, b, hold=3, target=0.35, **ckw)
            tr["year"] = dates[tr["t"].to_numpy()].year
            for sub_name, sub_df in [
                ("All OOS (2019-2026, 8 yrs)", tr),
                ("Ex-2023 & Ex-2025 (6 non-boom yrs)", tr[~tr["year"].isin([2023, 2025])]),
                ("Worst 3 yrs (2020, 2021, 2026)", tr[tr["year"].isin([2020, 2021, 2026])]),
                ("Worst 2 yrs (2021 & 2026 only)", tr[tr["year"].isin([2021, 2026])]),
            ]:
                st = eng.stats(sub_df)
                tm = eng.cluster_t(sub_df, dates)
                bad_rows.append(dict(
                    Dataset=dname.split(" (")[0],
                    Costs=cname.split(" (")[0],
                    Subset=sub_name,
                    N=st["N"],
                    Mean=round(st["mean"], 4),
                    Median=round(st["median"], 4),
                    Win=round(st["win"], 4),
                    Stop=round(st["stop"], 4),
                    PF=round(st["pf"], 2),
                    t_date=round(st["t_date"], 2),
                    t_month=round(tm, 2),
                ))
    df_bad = pd.DataFrame(bad_rows)
    print(df_bad.to_string(index=False))
    df_bad.to_csv(OUT_DIR / "stage15_clean_bad_years_audit.csv", index=False)


if __name__ == "__main__":
    main()
