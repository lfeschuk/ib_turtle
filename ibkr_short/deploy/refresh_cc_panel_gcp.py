#!/usr/bin/env python3
"""Self-contained quarterly Coffee-Can price panel refresher for the GCP bot VM.

Uses ONLY public Yahoo Finance via `yfinance` (ZERO Databento). Designed to run from a
low-priority systemd user timer (`cc-panel-refresh.timer`) on the last 5 days of Mar/Jun/Sep/Dec:

  1. Uses `trading_system.live.market_calendar` to find the exact last NYSE trading day of the
     current quarter (`q_end_day`), and exits quietly (no Yahoo traffic) unless today is within
     `--window-days` (default 4) calendar days of `q_end_day` (or `--force` is passed).
  2. Skips downloading if `sc_panel.npz` is already fresh enough for `q_end_day`
     (`(q_end_day - last_panel_date).days <= --skip-if-age`, default 2) unless `--force`.
  3. Checks `fund_q.pkl` newest filing date against `q_end_day` and alerts via `Notifier`
     (ntfy / Telegram / WebPush from config.toml) if it is approaching the 45-day limit.
  4. Downloads Yahoo daily OHLCV + splits in small low-memory batches (streaming directly into
     float32 arrays so peak RAM stays well below 400 MB alongside IB Gateway), using the exact
     `_clean`, `fix_bad_ticks_volume_aware`, and `to_bars_sc(div_adjust=False)` math of the
     research pipeline.
  5. Validates live ticker coverage (`>= 90%`) and overlap parity against the existing panel.
     If Yahoo's latest trading session has `< 90%` coverage (late-night corporate-action settle lag),
     automatically falls back 1 session (`T-1`) provided it stays well inside the 5-day freshness
     limit for `q_end_day`.
  6. Backs up the previous panel to `<panel>.prev`, writes atomically via `os.replace`, cleans up
     its temporary download cache, and sends a status notification via `Notifier`.
"""
from __future__ import annotations

import argparse
import gc
import os
import pickle
import shutil
import sys
import time
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from trading_system.live import market_calendar as mc  # noqa: E402
from trading_system.live.combo_service import CC_FUND_MAX_AGE_DAYS, CC_PANEL_MAX_AGE_DAYS  # noqa: E402
from trading_system.live.config import load_config, load_secrets  # noqa: E402
from trading_system.live.notify import Notifier  # noqa: E402

ROWS = 600
FIELDS = ("close", "high", "low", "volume")
QUARTER_END_MONTHS = (3, 6, 9, 12)


# ---------------------------------------------------------------------------
# Exact research bar cleaning & bad-tick filter (sepa/prices.py + 01_explore_events.py)
# ---------------------------------------------------------------------------
def _clean(sub: pd.DataFrame) -> pd.DataFrame | None:
    sub = sub.rename(columns={
        "Open": "open", "High": "high", "Low": "low", "Close": "close",
        "Adj Close": "adj_close", "Volume": "volume", "Dividends": "dividends",
        "Stock Splits": "splits",
    })
    if not {"open", "high", "low", "close"}.issubset(sub.columns):
        return None
    sub = sub.dropna(subset=["open", "high", "low", "close"])
    sub = sub[(sub["close"] > 0) & (sub["open"] > 0) & (sub["low"] > 0)]
    if sub.empty:
        return None
    sub.index = pd.DatetimeIndex(sub.index).tz_localize(None).normalize()
    sub = sub[~sub.index.duplicated(keep="last")]
    for col in ("dividends", "splits", "volume"):
        if col not in sub:
            sub[col] = 0.0
    if "adj_close" not in sub:
        sub["adj_close"] = sub["close"]
    return sub[["open", "high", "low", "close", "adj_close", "volume", "dividends", "splits"]].astype("float64")


def fix_bad_ticks_volume_aware(df: pd.DataFrame) -> pd.DataFrame:
    c = df["close"].to_numpy()
    if len(c) < 5:
        return df
    h = df["high"].to_numpy()
    l = df["low"].to_numpy()
    v = df["volume"].to_numpy()
    s = df["splits"].to_numpy()

    r1 = c[1:-1] / c[:-2]
    r2 = c[2:] / c[1:-1]
    bad_down = (r1 < 0.33) & (r2 > 2.5)
    up_spike = (r1 > 3.0) & (r2 < 0.40)
    bad_up = np.zeros_like(up_spike, dtype=bool)
    if up_spike.any():
        for idx in np.flatnonzero(up_spike):
            i = idx + 1
            dv = c[i] * v[i]
            med_v = np.median(v[max(0, i - 20):i]) if i >= 5 else v[i]
            has_split = (s[i] != 0) or (s[min(len(s) - 1, i + 1)] != 0)
            real_pump = (
                (dv >= 1e6)
                and (v[i] >= 3.0 * max(med_v, 1.0))
                and (h[i] > l[i] * 1.02)
                and (not has_split)
            )
            if not real_pump:
                bad_up[idx] = True

    bad = np.zeros(len(c), dtype=bool)
    bad[1:-1] = bad_down | bad_up
    return df[~bad]


def to_bars_sc(df: pd.DataFrame, div_adjust: bool = False) -> pd.DataFrame:
    df = fix_bad_ticks_volume_aware(df)
    f = (df["adj_close"] / df["close"]).clip(0.01, 10.0) if div_adjust else 1.0
    out = pd.DataFrame(index=df.index)
    out["high"] = np.maximum(df["high"], df[["open", "close"]].max(axis=1)) * f
    out["low"] = np.minimum(df["low"], df[["open", "close"]].min(axis=1)) * f
    out["close"] = df["close"] * f
    out["volume"] = df["volume"]
    return out


# ---------------------------------------------------------------------------
# Quarter-end calendar helpers
# ---------------------------------------------------------------------------
def quarter_end_trading_day(year: int, month: int) -> date | None:
    """Return the last NYSE trading day of `month` if it is a quarter-end month, else None."""
    if month not in QUARTER_END_MONTHS:
        return None
    nxt = date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
    d = nxt - timedelta(days=1)
    while not mc.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def prev_trading_day(d: date) -> date:
    d = d - timedelta(days=1)
    while not mc.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def last_complete_session(now_ny: datetime) -> pd.Timestamp:
    d = now_ny.date() if (now_ny.hour, now_ny.minute) >= (16, 15) else now_ny.date() - timedelta(days=1)
    while not mc.is_trading_day(d):
        d -= timedelta(days=1)
    return pd.Timestamp(d)


def _panel_last_date(panel_path: Path) -> date | None:
    if not panel_path.is_file():
        return None
    z = np.load(panel_path, allow_pickle=True)
    dates = z["dates"]
    if len(dates) == 0:
        return None
    return date.fromisoformat(str(dates[-1])[:10])


def _fund_newest_date(fund_path: Path) -> date | None:
    if not fund_path.is_file():
        return None
    fq = pd.read_pickle(fund_path)
    newest = fq["filed"].max()
    del fq
    gc.collect()
    return None if pd.isna(newest) else newest.date()


def _notify(notifier: Notifier | None, title: str, text: str, priority: str = "default") -> None:
    print(f"[NOTIFY {priority}] {title}: {text}", flush=True)
    if notifier is not None and notifier.enabled:
        notifier._send_blocking(title, text, priority)


# ---------------------------------------------------------------------------
# Yahoo download (resumable small-batch cache, deleted on success)
# ---------------------------------------------------------------------------
def _cache_file(cache_dir: Path, ticker: str) -> Path:
    return cache_dir / f"{ticker.replace('^', '_').replace('/', '_')}.pkl"


def _download_missing(tickers: list[str], start: str, cache_dir: Path, batch: int = 80, pause: float = 0.75) -> list[str]:
    import yfinance as yf

    cache_dir.mkdir(parents=True, exist_ok=True)
    todo = [t for t in tickers if not _cache_file(cache_dir, t).is_file()]
    failed: list[str] = []
    t0 = time.time()
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        df = None
        for attempt in range(4):
            try:
                df = yf.download(
                    chunk,
                    start=start,
                    auto_adjust=False,
                    actions=True,
                    group_by="ticker",
                    threads=4,
                    progress=False,
                )
                break
            except Exception as exc:
                print(f"retry {attempt + 1} for chunk {i}: {type(exc).__name__}: {exc}", flush=True)
                time.sleep(10 * (attempt + 1))
        if df is None:
            failed.extend(chunk)
            continue
        is_multi = isinstance(df.columns, pd.MultiIndex)
        for t in chunk:
            try:
                sub = _clean(df[t].copy()) if is_multi else _clean(df.copy())
            except KeyError:
                sub = None
            if sub is None:
                failed.append(t)
                continue
            with open(_cache_file(cache_dir, t), "wb") as fp:
                pickle.dump(sub, fp, protocol=pickle.HIGHEST_PROTOCOL)
        del df
        if (i // batch) % 10 == 0:
            gc.collect()
        print(f"{min(i + len(chunk), len(todo))}/{len(todo)} done, {len(failed)} failed, {time.time() - t0:.0f}s", flush=True)
        time.sleep(pause)
    return failed


def _load_cached(cache_dir: Path, ticker: str) -> pd.DataFrame | None:
    p = _cache_file(cache_dir, ticker)
    if not p.is_file():
        return None
    with open(p, "rb") as fp:
        return pickle.load(fp)


def main() -> int:
    ap = argparse.ArgumentParser(description="Quarterly Coffee-Can sc_panel.npz refresher for GCP")
    ap.add_argument("--config", default="~/.config/gapshort/config.toml", help="Path to live config.toml")
    ap.add_argument("--window-days", type=int, default=3, help="Calendar days before quarter-end to trigger")
    ap.add_argument("--skip-if-age", type=int, default=3, help="Skip refresh if panel is within N days of q_end")
    ap.add_argument("--min-coverage", type=float, default=0.90, help="Minimum fraction of prior live tickers priced")
    ap.add_argument("--cache-dir", default="/tmp/cc_panel_refresh_cache", help="Temp cache dir (removed on success)")
    ap.add_argument("--force", action="store_true", help="Refresh even outside the quarter-end window / if fresh")
    ap.add_argument("--check-only", action="store_true", help="Inspect schedule & file freshness without downloading")
    ap.add_argument("--no-notify", action="store_true", help="Do not send ntfy/Telegram notifications")
    args = ap.parse_args()

    cfg = load_config(Path(args.config).expanduser())
    notifier = None if args.no_notify else Notifier(cfg, load_secrets(cfg))
    panel_path = Path(cfg.combo.cc_panel_path).expanduser()
    fund_path = Path(cfg.combo.cc_fund_path).expanduser()

    now_ny = mc.now_ny()
    today = now_ny.date()
    q_end = quarter_end_trading_day(today.year, today.month)
    panel_last = _panel_last_date(panel_path)
    fund_last = _fund_newest_date(fund_path)

    print(
        f"now_ny={now_ny.isoformat(timespec='minutes')} q_end={q_end} "
        f"panel_last={panel_last} ({panel_path}) fund_last={fund_last} ({fund_path})",
        flush=True,
    )

    last_closed = last_complete_session(now_ny).date()
    in_window = (
        q_end is not None
        and mc.is_trading_day(today)
        and 0 <= (q_end - today).days <= args.window_days
        and (q_end - last_closed).days <= CC_PANEL_MAX_AGE_DAYS - 1
    )
    target_day = q_end if q_end is not None else today
    panel_age_at_qend = (target_day - panel_last).days if panel_last else 9999
    fund_age_at_qend = (target_day - fund_last).days if fund_last else 9999

    if args.check_only:
        print(
            f"check-only: in_window={in_window} panel_age_at_qend={panel_age_at_qend}d "
            f"(limit {CC_PANEL_MAX_AGE_DAYS}d) fund_age_at_qend={fund_age_at_qend}d "
            f"(limit {CC_FUND_MAX_AGE_DAYS}d) notifier_enabled={bool(notifier and notifier.enabled)}",
            flush=True,
        )
        return 0

    if not args.force and not in_window:
        print(f"Outside quarter-end window (today={today}, q_end={q_end}): nothing to do.", flush=True)
        return 0

    # Warn early if fund_q.pkl will be stale (or close to stale) on quarter-end
    if fund_last is None or fund_age_at_qend > CC_FUND_MAX_AGE_DAYS - 5:
        _notify(
            notifier,
            "Coffee-Can fundamentals check",
            f"fund_q.pkl newest filing is {fund_last} ({fund_age_at_qend}d old on {target_day}, "
            f"limit {CC_FUND_MAX_AGE_DAYS}d). Run refresh_fund_q.py from Mac before {target_day} 15:46 ET.",
            priority="high",
        )

    if not args.force and panel_last is not None and panel_age_at_qend <= args.skip_if_age:
        print(
            f"sc_panel.npz already fresh for {target_day} (last={panel_last}, age={panel_age_at_qend}d <= {args.skip_if_age}d): skipping.",
            flush=True,
        )
        return 0

    if not panel_path.is_file():
        _notify(notifier, "Coffee-Can panel refresh FAILED", f"Existing panel missing: {panel_path}", priority="high")
        return 1

    old = np.load(panel_path, allow_pickle=True)
    tickers = [str(t) for t in old["tickers"]]
    old_dates = pd.DatetimeIndex(old["dates"])
    k_old = "close" if "close" in old.files else "C"
    old_close = np.asarray(old[k_old], dtype=np.float32)
    old_last = np.isfinite(old_close[-1])
    old_live_n = int(old_last.sum())
    del old
    gc.collect()

    # Download ~3 years of daily history (600 sessions + slack for bad-tick filter)
    start_str = (today - timedelta(days=1020)).isoformat()
    cache_dir = Path(args.cache_dir)
    # Invalidate stale cache from an earlier quarter/day
    stamp = cache_dir / ".run_date"
    if cache_dir.exists() and (not stamp.is_file() or stamp.read_text().strip() != today.isoformat()):
        shutil.rmtree(cache_dir, ignore_errors=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    stamp.write_text(today.isoformat())

    print(f"Refreshing {len(tickers)} tickers from Yahoo Finance (start={start_str})...", flush=True)
    failed = _download_missing(["SPY"] + tickers, start=start_str, cache_dir=cache_dir)
    print(f"Download done: {len(failed)} of {len(tickers) + 1} without data", flush=True)

    spy = _load_cached(cache_dir, "SPY")
    if spy is None or len(spy) < ROWS:
        _notify(notifier, "Coffee-Can panel refresh FAILED", "Could not download SPY history from Yahoo.", priority="high")
        return 1

    all_spy_dates = spy.index[spy.index <= last_complete_session(now_ny)]
    # Build panel ending at the latest complete session, with 1-session fallback for Yahoo settlement lag
    chosen_dates = None
    chosen_cols = None
    chosen_cover = 0.0
    for drop_tail in (0, 1):
        cand_dates = all_spy_dates[: len(all_spy_dates) - drop_tail][-ROWS:]
        if len(cand_dates) < 260:
            continue
        cand_end = cand_dates[-1].date()
        if (target_day - cand_end).days > CC_PANEL_MAX_AGE_DAYS:
            print(f"Candidate end {cand_end} would be stale on {target_day} (>{CC_PANEL_MAX_AGE_DAYS}d): skipping", flush=True)
            continue
        cols = {k: np.full((len(cand_dates), len(tickers)), np.nan, np.float32) for k in FIELDS}
        for j, t in enumerate(tickers):
            df = _load_cached(cache_dir, t)
            if df is None or len(df) < 5:
                continue
            b = to_bars_sc(df, div_adjust=False).reindex(cand_dates)
            for k in FIELDS:
                cols[k][:, j] = b[k].to_numpy(np.float32)
        new_last = np.isfinite(cols["close"][-1])
        cover = float((new_last & old_last).sum()) / max(1, old_live_n)
        print(
            f"Candidate end={cand_end}: {int(new_last.sum())} live tickers (old {old_live_n}), cover={cover:.2%}",
            flush=True,
        )
        if cover >= args.min_coverage:
            chosen_dates, chosen_cols, chosen_cover = cand_dates, cols, cover
            break
        del cols
        gc.collect()

    if chosen_dates is None or chosen_cols is None:
        _notify(
            notifier,
            "Coffee-Can panel refresh FAILED",
            f"Coverage below {args.min_coverage:.0%} for both latest and prior session (Yahoo rate limit?). "
            f"Existing panel ({panel_last}) left untouched.",
            priority="high",
        )
        return 1

    # Overlap parity check
    common = old_dates.intersection(chosen_dates)
    io, in_ = old_dates.get_indexer(common), chosen_dates.get_indexer(common)
    a = old_close[io].astype(np.float64)
    b_ = chosen_cols["close"][in_].astype(np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = b_ / a
    both = np.isfinite(ratio)
    same = np.abs(ratio - 1.0) <= 0.001
    parity = float((same & both).sum()) / max(1, int(both.sum()))
    del a, b_, ratio, both, same
    gc.collect()

    if parity < 0.95:
        _notify(
            notifier,
            "Coffee-Can panel refresh FAILED",
            f"Overlap parity {parity:.2%} < 95% vs previous panel; refusing to overwrite {panel_path}.",
            priority="high",
        )
        return 1

    # Backup previous & atomic replace
    prev_path = panel_path.with_suffix(".npz.prev")
    shutil.copy2(panel_path, prev_path)
    tmp_path = panel_path.with_suffix(".npz.tmp")
    panel = dict(chosen_cols)
    panel["dates"] = np.array(chosen_dates.values, dtype="datetime64[ns]")
    panel["tickers"] = np.array(tickers)
    with open(tmp_path, "wb") as fp:
        np.savez_compressed(fp, **panel)
    os.replace(tmp_path, panel_path)
    size_mb = panel_path.stat().st_size / 1e6

    # Clean temp download cache on success
    shutil.rmtree(cache_dir, ignore_errors=True)

    end_iso = str(chosen_dates[-1].date())
    msg = (
        f"Refreshed sc_panel.npz through {end_iso} ({int(np.isfinite(chosen_cols['close'][-1]).sum())} live tickers, "
        f"{chosen_cover:.1%} coverage, {parity:.2%} overlap parity, {size_mb:.1f} MB). "
        f"fund_q.pkl newest={fund_last} ({fund_age_at_qend}d at {target_day})."
    )
    _notify(notifier, "Coffee-Can panel refreshed", msg, priority="default")
    return 0


if __name__ == "__main__":
    sys.exit(main())
