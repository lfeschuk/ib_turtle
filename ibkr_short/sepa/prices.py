"""Daily OHLCV from Yahoo Finance (cached per ticker) and an aligned array panel for backtests.

Price conventions in the panel:
  open/high/low/close : split- and dividend-adjusted (total-return bars, used for signals and P&L)
  volume              : split-adjusted shares
  raw_close           : the price that actually traded that day (for min-price filters)
  dollar_vol          : traded dollar volume (invariant to split adjustment)
"""

from __future__ import annotations
import pickle
import time

import numpy as np
import pandas as pd
import yfinance as yf

from .paths import DATA, PRICES
from .universe import BENCHMARKS, load_universe

START = "1998-01-01"
PANEL_START = "1999-01-01"
FIELDS = ("open", "high", "low", "close", "volume", "raw_close", "dollar_vol")


def _path(t: str, root=None):
    return (root or PRICES) / f"{t.replace('^', '_')}.pkl"


def _clean(sub: pd.DataFrame) -> pd.DataFrame | None:
    sub = sub.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close",
                              "Adj Close": "adj_close", "Volume": "volume", "Dividends": "dividends",
                              "Stock Splits": "splits"})
    sub = sub.dropna(subset=["open", "high", "low", "close"])
    sub = sub[(sub["close"] > 0) & (sub["open"] > 0) & (sub["low"] > 0)]
    if sub.empty:
        return None
    sub.index = pd.DatetimeIndex(sub.index).tz_localize(None).normalize()
    sub = sub[~sub.index.duplicated(keep="last")]
    for col in ("dividends", "splits"):
        if col not in sub:
            sub[col] = 0.0
    if "adj_close" not in sub:
        sub["adj_close"] = sub["close"]
    return sub[["open", "high", "low", "close", "adj_close", "volume", "dividends", "splits"]].astype("float64")


def download(tickers, start=START, batch=100, pause=0.5, force=False, verbose=True, root=None):
    """Download daily history from `start` for tickers missing from the cache (or all with force)."""
    root = root or PRICES
    root.mkdir(parents=True, exist_ok=True)
    todo = [t for t in tickers if force or not _path(t, root).exists()]
    failed = []
    t0 = time.time()
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        for attempt in range(4):
            try:
                df = yf.download(chunk, start=start, auto_adjust=False, actions=True, group_by="ticker",
                                 threads=True, progress=False)
                break
            except Exception as e:  # rate limits and transient errors
                if verbose:
                    print("retry", attempt, e)
                time.sleep(10 * (attempt + 1))
        else:
            failed += chunk
            continue
        for t in chunk:
            try:
                sub = _clean(df[t].copy()) if isinstance(df.columns, pd.MultiIndex) else _clean(df.copy())
            except KeyError:
                sub = None
            if sub is None:
                failed.append(t)
                continue
            with open(_path(t, root), "wb") as f:
                pickle.dump(sub, f)
        if verbose:
            print(f"{i + len(chunk)}/{len(todo)} done, {len(failed)} failed, {time.time() - t0:.0f}s", flush=True)
        time.sleep(pause)
    return failed


def load(t: str, root=None) -> pd.DataFrame | None:
    p = _path(t, root)
    if not p.exists():
        return None
    with open(p, "rb") as f:
        return pickle.load(f)


def _fix_bad_ticks(df: pd.DataFrame) -> pd.DataFrame:
    """Drop one-day spikes (x3 up then back down, or the reverse) that are data errors."""
    c = df["close"].to_numpy()
    if len(c) < 3:
        return df
    r1 = c[1:-1] / c[:-2]
    r2 = c[2:] / c[1:-1]
    bad = np.zeros(len(c), bool)
    bad[1:-1] = ((r1 > 3) & (r2 < 0.4)) | ((r1 < 0.33) & (r2 > 2.5))
    return df[~bad]


def to_bars(df: pd.DataFrame, div_adjust: bool = True) -> pd.DataFrame:
    """Raw Yahoo frame -> adjusted bars + raw price + dollar volume.

    div_adjust=False keeps Yahoo's split-adjusted prices, which match today's quotes (for orders).
    """
    df = _fix_bad_ticks(df)
    f = (df["adj_close"] / df["close"]).clip(0.01, 10.0) if div_adjust else 1.0
    s = df["splits"].replace(0.0, 1.0).to_numpy()
    later = np.ones(len(s))  # product of split ratios strictly after each date
    later[:-1] = np.cumprod(s[::-1])[::-1][1:]
    out = pd.DataFrame(index=df.index)
    out["open"] = df["open"] * f
    out["high"] = np.maximum(df["high"], df[["open", "close"]].max(axis=1)) * f
    out["low"] = np.minimum(df["low"], df[["open", "close"]].min(axis=1)) * f
    out["close"] = df["close"] * f
    out["volume"] = df["volume"]
    out["raw_close"] = df["close"] * later
    out["dollar_vol"] = df["close"] * df["volume"]
    return out


def build_panel(tickers=None, start=PANEL_START, end=None, save=True, root=None, div_adjust=True):
    """Align every cached ticker on the SPY trading calendar -> dict of float32 [T, N] arrays."""
    if tickers is None:
        tickers = load_universe()["ticker"].tolist()
    spy = load("SPY", root)
    dates = spy.index[(spy.index >= pd.Timestamp(start))]
    if end is not None:
        dates = dates[dates <= pd.Timestamp(end)]
    keep, cols = [], {k: [] for k in FIELDS}
    for t in tickers:
        df = load(t, root)
        if df is None or len(df) < 60:
            continue
        b = to_bars(df, div_adjust).reindex(dates)
        if b["close"].notna().sum() < 60:
            continue
        keep.append(t)
        for k in FIELDS:
            cols[k].append(b[k].to_numpy(np.float32))
    panel = {k: np.column_stack(v).astype(np.float32) for k, v in cols.items()}
    panel["dates"] = np.array(dates.values, dtype="datetime64[ns]")
    panel["tickers"] = np.array(keep)
    if save:
        np.savez(DATA / "panel.npz", **panel)
    return panel


def load_panel(path=None) -> dict:
    z = np.load(path or DATA / "panel.npz", allow_pickle=False)
    return {k: z[k] for k in z.files}


def benchmark_series(t: str, dates, root=None) -> pd.Series:
    """Adjusted close of a benchmark aligned to dates (forward-filled)."""
    df = load(t, root)
    s = to_bars(df)["close"] if not t.startswith("^") else df["close"]
    return s.reindex(pd.DatetimeIndex(dates)).ffill()


def all_tickers() -> list[str]:
    return load_universe()["ticker"].tolist() + BENCHMARKS


if __name__ == "__main__":
    import sys
    tick = all_tickers()
    fails = download(tick, force="--force" in sys.argv)
    print("failed:", len(fails), fails[:50])
    p = build_panel()
    print("panel", p["close"].shape, p["dates"][0], p["dates"][-1])
