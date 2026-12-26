"""Stage 1 & 2: Build volume-aware price panel (preserving real high-volume 100%+ pumps)
and perform comprehensive event-level anatomy of 100%+ small-cap gaps & parabolic surges.
"""
import pickle
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
from sepa import fundamentals, indicators as ind, prices, universe  # noqa: E402

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)

OUT_DIR = (Path(__file__).resolve().parent / 'out')
OUT_DIR.mkdir(parents=True, exist_ok=True)
PANEL_CACHE = OUT_DIR / "sc_panel.npz"


def fix_bad_ticks_volume_aware(df: pd.DataFrame) -> pd.DataFrame:
    """Drop one-day quote errors while PRESERVING genuine high-volume small-cap pump-and-dumps.
    A 1-day >3x spike followed by >60% drop is kept if:
      - traded dollar volume on the spike day is >= $1,000,000
      - volume is >= 3x prior 20-day median volume
      - intraday high > low (real trading range, not a single stale print)
      - no stock split recorded on t or t+1.
    Down-and-up glitches (r1 < 0.33 & r2 > 2.5) and low-volume up-and-down spikes are removed.
    """
    c = df["close"].to_numpy()
    if len(c) < 5:
        return df
    h = df["high"].to_numpy()
    l = df["low"].to_numpy()
    v = df["volume"].to_numpy()
    s = df["splits"].to_numpy()

    r1 = c[1:-1] / c[:-2]
    r2 = c[2:] / c[1:-1]

    # Down-then-up 1-day drops are almost always zero/stale print errors
    bad_down = (r1 < 0.33) & (r2 > 2.5)

    # Up-then-down >3x spikes: check if genuine high-volume pump
    up_spike = (r1 > 3.0) & (r2 < 0.40)
    bad_up = np.zeros_like(up_spike, dtype=bool)
    if up_spike.any():
        for idx in np.flatnonzero(up_spike):
            i = idx + 1  # index in df
            dv = c[i] * v[i]
            med_v = np.median(v[max(0, i - 20):i]) if i >= 5 else v[i]
            has_split = (s[i] != 0) or (s[min(len(s) - 1, i + 1)] != 0)
            real_pump = (dv >= 1e6) and (v[i] >= 3.0 * max(med_v, 1.0)) and (h[i] > l[i] * 1.02) and (not has_split)
            if not real_pump:
                bad_up[idx] = True

    bad = np.zeros(len(c), dtype=bool)
    bad[1:-1] = bad_down | bad_up
    return df[~bad]


def to_bars_sc(df: pd.DataFrame, div_adjust: bool = False) -> pd.DataFrame:
    """Convert raw Yahoo DataFrame to split-adjusted order bars (div_adjust=False for exact split-adj quotes)
    plus raw_close, raw_open, raw_high, raw_low, dollar_vol, and split indicator.
    """
    df = fix_bad_ticks_volume_aware(df)
    f = (df["adj_close"] / df["close"]).clip(0.01, 10.0) if div_adjust else 1.0
    s = df["splits"].replace(0.0, 1.0).to_numpy()
    later = np.ones(len(s))
    later[:-1] = np.cumprod(s[::-1])[::-1][1:]
    out = pd.DataFrame(index=df.index)
    out["open"] = df["open"] * f
    out["high"] = np.maximum(df["high"], df[["open", "close"]].max(axis=1)) * f
    out["low"] = np.minimum(df["low"], df[["open", "close"]].min(axis=1)) * f
    out["close"] = df["close"] * f
    out["volume"] = df["volume"]
    out["raw_close"] = df["close"] * later
    out["dollar_vol"] = df["close"] * df["volume"]
    out["split_flag"] = (df["splits"] != 0.0).astype(np.float32)
    return out


def build_or_load_sc_panel(force: bool = False) -> dict:
    if PANEL_CACHE.exists() and not force:
        z = np.load(PANEL_CACHE, allow_pickle=False)
        return {k: z[k] for k in z.files}

    t0 = time.time()
    tickers = universe.load_universe()["ticker"].tolist()
    spy = prices.load("SPY")
    dates = spy.index[spy.index >= pd.Timestamp("1999-01-01")]
    fields = ("open", "high", "low", "close", "volume", "raw_close", "dollar_vol", "split_flag")
    keep, cols = [], {k: [] for k in fields}
    for t in tickers:
        df = prices.load(t)
        if df is None or len(df) < 60:
            continue
        b = to_bars_sc(df, div_adjust=False).reindex(dates)
        if b["close"].notna().sum() < 60:
            continue
        keep.append(t)
        for k in fields:
            cols[k].append(b[k].to_numpy(np.float32))
    panel = {k: np.column_stack(v).astype(np.float32) for k, v in cols.items()}
    panel["dates"] = np.array(dates.values, dtype="datetime64[ns]")
    panel["tickers"] = np.array(keep)
    np.savez(PANEL_CACHE, **panel)
    print(f"Built sc_panel.npz in {time.time() - t0:.1f}s: shape={panel['close'].shape}")
    return panel


def build_pit_mcap_and_dilution(dates: pd.DatetimeIndex, tickers: list[str], raw_close: np.ndarray) -> dict:
    """Extract point-in-time shares_diluted (adjusted for any split between filing and day t),
    point-in-time market cap ($), and point-in-time YoY share dilution rate from fund_q.pkl.
    """
    fq = fundamentals.load_fund_quarterly()
    T, N = len(dates), len(tickers)
    d_days = dates.to_numpy().astype("datetime64[D]").astype(np.int64)

    mcap = np.full((T, N), np.nan, dtype=np.float32)
    sh_yoy = np.full((T, N), np.nan, dtype=np.float32)

    by_t = {t: g for t, g in fq.groupby("ticker", sort=False)}
    for j, t in enumerate(tickers):
        q = by_t.get(t)
        if q is None or q.empty:
            continue
        # Use earliest filing date where shares or ni/eps is available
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

        # Cross-check shares_diluted scale using net_income / eps_diluted where checkable
        with np.errstate(divide="ignore", invalid="ignore"):
            imp_sh = np.where((np.abs(eps) >= 0.05) & (ni / eps > 0), ni / eps, np.nan)
        for idx in range(len(sh)):
            if np.isfinite(sh[idx]) and sh[idx] > 0:
                if sh[idx] < 1e5 and np.isfinite(imp_sh[idx]) and imp_sh[idx] > 1e6:
                    # Tagged in millions or thousands
                    ratio = imp_sh[idx] / sh[idx]
                    if 5e5 < ratio < 2e6:
                        sh[idx] *= 1e6
                    elif 5e2 < ratio < 2e3:
                        sh[idx] *= 1e3
            elif np.isfinite(imp_sh[idx]) and imp_sh[idx] > 1e5:
                sh[idx] = imp_sh[idx]

        # Build step series at availability dates
        rows = np.flatnonzero(np.isfinite(sh) & (sh > 1e4))
        if not len(rows):
            continue
        ev = np.unique(a[rows])
        ev_sh = np.full(len(ev), np.nan)
        ev_shyoy = np.full(len(ev), np.nan)
        for e_i, e in enumerate(ev):
            known = rows[a[rows] <= e]
            latest = known[np.argmax(qs[known])]
            ev_sh[e_i] = sh[latest]
            # Find ~4 quarters earlier among known
            target_q = qs[latest] - 4
            prev_cands = known[qs[known] == target_q]
            if len(prev_cands):
                prev_idx = prev_cands[-1]
                if sh[prev_idx] > 0:
                    g = sh[latest] / sh[prev_idx] - 1.0
                    # Guard against unadjusted split in shares (>4x jump or <0.25x drop in 1 yr)
                    if -0.50 <= g <= 3.0:
                        ev_shyoy[e_i] = g

        idx_t = np.searchsorted(ev, d_days, side="left") - 1
        ok = idx_t >= 0
        if ok.any():
            sh_t = ev_sh[idx_t[ok]]
            mcap[ok, j] = (sh_t * raw_close[ok, j]).astype(np.float32)
            sh_yoy[ok, j] = ev_shyoy[idx_t[ok]].astype(np.float32)

    return {"mcap": mcap, "sh_yoy": sh_yoy}


def main():
    panel = build_or_load_sc_panel(force=True)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]

    T, N = C.shape
    print(f"Loaded panel: T={T} days ({dates[0].date()} to {dates[-1].date()}), N={N} tickers")

    # Pre-event indicators (strictly at t-1)
    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    prev_av50 = ind.shift(ind.sma(np.nan_to_num(V, nan=0.0), 50), 1)
    s200_prev = ind.shift(ind.sma(C, 200), 1)
    s50_prev = ind.shift(ind.sma(C, 50), 1)
    hi52_prev = ind.shift(ind.rolling_max(H, 252), 1)
    c_3d = ind.shift(C, 3)

    # Top-500 large-cap mask at t-1 to exclude large caps
    liq_prev = (prev_raw >= 10.0) & (prev_dv50 >= 5e6) & np.isfinite(prev_c)
    dv_masked = np.where(liq_prev, prev_dv50, np.nan)
    ranks_prev = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    is_top500_prev = liq_prev & (ranks_prev <= 500)

    # Guard against split dates within +-2 days
    split_near = (SPLIT > 0) | (ind.shift(SPLIT, 1) > 0) | (ind.shift(SPLIT, -1) > 0)

    # Small-cap eligibility at t-1:
    # Not in Top-500 large caps, pre-gap raw price in [$0.50, $30.00] (or [$1.00, $30.00]),
    # pre-gap 50d avg dollar volume < $50M/d, and event-day dollar volume >= $5M
    sc_base = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 5e6)
        & (H > L * 1.03)
        & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C) & np.isfinite(prev_c)
    )

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        surge_3d = H / c_3d - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        fade_from_high = 1.0 - C / H
        intraday_from_open = C / O - 1.0
        squeeze_from_open = H / O - 1.0

    # Define canonical 100%+ event classes
    ev_types = {
        "A. Open Gap >= +100% (O/C[-1] - 1 >= 100%)": sc_base & (gap_open >= 1.00),
        "B. Open Gap >= +50% (O/C[-1] - 1 >= 50%)": sc_base & (gap_open >= 0.50),
        "C. Close Surge >= +100% (C/C[-1] - 1 >= 100%)": sc_base & (ret_close >= 1.00),
        "D. Intraday High Surge >= +100% (H/C[-1] - 1 >= 100%)": sc_base & (surge_high >= 1.00),
        "E. Gap >= +25% & Intraday High >= +100%": sc_base & (gap_open >= 0.25) & (surge_high >= 1.00),
        "F. 3-Day Parabolic High >= +100% & Day Surge >= +40%": sc_base & (surge_3d >= 1.00) & (surge_high >= 0.40),
    }

    print("\n==================== 1. EVENT COUNTS & DAY-1 INTRADAY ANATOMY (2001-2026) ====================")
    t_2001 = int(np.searchsorted(dates, pd.Timestamp("2001-01-01")))
    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))

    anat_rows = []
    for ename, emask in ev_types.items():
        m = emask.copy()
        m[:t_2001] = False
        m[T - 65:] = False
        ts, js = np.nonzero(m)
        n_all = len(ts)
        n_train = int((ts < t_2019).sum())
        n_test = int((ts >= t_2019).sum())

        go = gap_open[ts, js]
        sh = surge_high[ts, js]
        rc = ret_close[ts, js]
        sq_o = squeeze_from_open[ts, js]
        int_o = intraday_from_open[ts, js]
        cir = close_in_range[ts, js]
        ffh = fade_from_high[ts, js]

        # Day 2 overnight gap (O[t+1] / C[t] - 1) and Day 2 high squeeze from Day 1 close (H[t+1] / C[t] - 1)
        n1_gap = O[ts + 1, js] / C[ts, js] - 1.0
        d2_sq = H[ts + 1, js] / C[ts, js] - 1.0

        anat_rows.append({
            "Event Type": ename,
            "N_Total": n_all,
            "N_Train(01-18)": n_train,
            "N_Test(19-26)": n_test,
            "Med_OpenGap": np.nanmedian(go),
            "Med_HighSurge": np.nanmedian(sh),
            "Med_CloseRet": np.nanmedian(rc),
            "Mean_Squeeze_H/O-1": np.nanmean(sq_o),
            "P90_Squeeze_H/O-1": np.nanpercentile(sq_o, 90),
            "Mean_Day1_C/O-1": np.nanmean(int_o),
            "Med_Day1_C/O-1": np.nanmedian(int_o),
            "Pct_Close<Open": np.nanmean(C[ts, js] < O[ts, js]),
            "Med_CloseInRange": np.nanmedian(cir),
            "Mean_Night1_O1/C0-1": np.nanmean(n1_gap),
            "P95_Day2_H1/C0-1": np.nanpercentile(d2_sq, 95),
        })
    df_anat = pd.DataFrame(anat_rows).set_index("Event Type")
    print(df_anat.round(4).to_string())
    df_anat.to_csv(OUT_DIR / "stage1_event_anatomy.csv")


if __name__ == "__main__":
    main()
