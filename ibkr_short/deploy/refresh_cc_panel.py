#!/usr/bin/env python3
"""Refresh the slim Coffee-Can price panel the live bot ranks on (`combo.cc_panel_path`, out/sc_panel.npz on the server).

The bot refuses to rank on a panel whose last date is more than 5 calendar days old, so this has to run before the
first Coffee-Can buy and before every quarter-end rebalance.

What it does
  1. takes the ticker list (and its order) from the existing panel, so the universe stays the research universe;
  2. downloads daily Yahoo history for those tickers into a scratch cache (never the research cache);
  3. builds the bars with the research's own functions, read from the research files and not copied here:
     `download` / `_clean` / `load` of sepa/prices.py and `to_bars_sc` (split-adjusted, not dividend-adjusted,
     volume-aware bad-tick filter) of 01_explore_events.py;
  4. writes the last ROWS sessions in the format the server file has: dates, tickers, close, high, low, volume;
  5. compares the overlap with the old panel and prints what changed.

Run on the Mac (needs yfinance), then copy the result to the server:
    python3 deploy/refresh_cc_panel.py --old <old sc_panel.npz> --out /tmp/sc_panel.npz
    scp /tmp/sc_panel.npz leonid@<server>:gapshort/out/sc_panel.npz

Only Yahoo Finance is contacted. The fundamentals file (data/fund_q.pkl, SEC EDGAR) is a separate build.
"""
from __future__ import annotations

import argparse
import ast
import pickle
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
ROWS = 600                      # sessions kept, as in the server file (the ranking reads the last 258)
START = "2024-01-01"            # download from here: ROWS sessions plus slack for the bad-tick filter
FIELDS = ("close", "high", "low", "volume")


def take(path: Path, names: tuple, ns: dict) -> dict:
    """Define the named top-level functions of a research file in `ns`, from its source as it is. Annotations are
    left unevaluated, so files written for a newer Python load on this one."""
    import __future__

    tree = ast.parse(path.read_text())
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    missing = set(names) - {n.name for n in tree.body}
    if missing:
        raise RuntimeError(f"{path.name} has no function {sorted(missing)}")
    exec(compile(tree, str(path), "exec", flags=__future__.annotations.compiler_flag), ns)
    return ns


def last_complete_session() -> pd.Timestamp:
    """Newest date that can have a finished daily bar: today in New York after 16:15, else yesterday."""
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("America/New_York"))
    d = now.date() if (now.hour, now.minute) >= (16, 15) else now.date() - timedelta(days=1)
    return pd.Timestamp(d)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--old", required=True, help="existing panel: gives the tickers and the comparison")
    ap.add_argument("--out", required=True, help="where to write the new panel")
    ap.add_argument("--cache", default="", help="scratch folder for the Yahoo downloads (kept, so a rerun resumes)")
    ap.add_argument("--min-coverage", type=float, default=0.90,
                    help="refuse to write if fewer of the old panel's live tickers have a bar on the last date")
    args = ap.parse_args()

    import yfinance as yf

    cache = Path(args.cache or Path(args.out).with_suffix(".cache"))
    cache.mkdir(parents=True, exist_ok=True)
    px = take(ROOT / "sepa" / "prices.py", ("_path", "_clean", "download", "load"),
              {"np": np, "pd": pd, "yf": yf, "pickle": pickle, "time": time, "PRICES": cache, "START": START})
    sc = take(ROOT / "01_explore_events.py", ("fix_bad_ticks_volume_aware", "to_bars_sc"), {"np": np, "pd": pd})

    old = np.load(args.old, allow_pickle=True)
    tickers = [str(t) for t in old["tickers"]]
    old_dates = pd.DatetimeIndex(old["dates"])
    print(f"old panel: {len(tickers)} tickers, {old_dates[0].date()} .. {old_dates[-1].date()}", flush=True)

    failed = px["download"](["SPY"] + tickers, start=START, root=cache)
    print(f"download done: {len(failed)} of {len(tickers) + 1} without data", flush=True)
    spy = px["load"]("SPY", cache)
    if spy is None:
        print("no SPY history: nothing written", file=sys.stderr)
        return 1
    dates = spy.index[spy.index <= last_complete_session()][-ROWS:]

    cols = {k: np.full((len(dates), len(tickers)), np.nan, np.float32) for k in FIELDS}
    for j, t in enumerate(tickers):
        df = px["load"](t, cache)
        if df is None or len(df) < 5:
            continue
        b = sc["to_bars_sc"](df, div_adjust=False).reindex(dates)
        for k in FIELDS:
            cols[k][:, j] = b[k].to_numpy(np.float32)

    # ---- checks against the old panel
    new_last = np.isfinite(cols["close"][-1])
    k_old = "close" if "close" in old.files else "C"
    old_close = np.asarray(old[k_old], dtype=float)
    old_last = np.isfinite(old_close[-1])
    cover = float((new_last & old_last).sum()) / max(1, int(old_last.sum()))
    print(f"new panel: {dates[0].date()} .. {dates[-1].date()}, {int(new_last.sum())} tickers with a close on the "
          f"last date (old panel: {int(old_last.sum())}); {cover:.1%} of the old panel's live tickers still priced")
    gone = [t for t, a, b_ in zip(tickers, old_last, new_last) if a and not b_]
    print(f"priced in the old panel, not now ({len(gone)}): {' '.join(gone[:60])}{' ...' if len(gone) > 60 else ''}")

    common = old_dates.intersection(dates)
    io, in_ = old_dates.get_indexer(common), dates.get_indexer(common)
    a, b_ = old_close[io], cols["close"][in_].astype(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = b_ / a
    both = np.isfinite(ratio)
    same = np.abs(ratio - 1.0) <= 0.001
    n_cells = int(both.sum())
    print(f"overlap {common[0].date()} .. {common[-1].date()}: {n_cells:,} closes in both, "
          f"{float((same & both).sum()) / max(1, n_cells):.2%} equal within 0.1%")
    med = np.array([np.median(ratio[both[:, j], j]) if both[:, j].any() else np.nan for j in range(len(tickers))])
    moved = [(t, m) for t, m in zip(tickers, med) if np.isfinite(m) and abs(m - 1.0) > 0.02]
    print(f"tickers whose whole history is rescaled, i.e. a split since the old panel ({len(moved)}): "
          + " ".join(f"{t} x{m:.3g}" for t, m in moved[:40]) + (" ..." if len(moved) > 40 else ""))

    if cover < args.min_coverage:
        print(f"coverage {cover:.1%} is below {args.min_coverage:.0%} (Yahoo rate limit?): nothing written; "
              f"run again, the cache resumes", file=sys.stderr)
        return 1
    panel = {k: v for k, v in cols.items()}
    panel["dates"] = np.array(dates.values, dtype="datetime64[ns]")
    panel["tickers"] = np.array(tickers)
    np.savez_compressed(args.out, **panel)
    print(f"wrote {args.out} ({Path(args.out).stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
