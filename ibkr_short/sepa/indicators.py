"""Moving averages, 52-week range, IBD-style RS rating and Minervini's 8-point Trend Template.

All functions take/return float32 arrays shaped [T, N] (dates x tickers). Every value at row t
uses data up to and including day t only.
"""

from __future__ import annotations
import numpy as np
import pandas as pd


def ffill(a: np.ndarray, limit: int = 5) -> np.ndarray:
    return pd.DataFrame(a).ffill(limit=limit).to_numpy(np.float32)


def sma(a: np.ndarray, n: int) -> np.ndarray:
    return pd.DataFrame(a).rolling(n, min_periods=n).mean().to_numpy(np.float32)


def rolling_max(a: np.ndarray, n: int, min_periods: int | None = None) -> np.ndarray:
    return pd.DataFrame(a).rolling(n, min_periods=min_periods or n).max().to_numpy(np.float32)


def rolling_min(a: np.ndarray, n: int, min_periods: int | None = None) -> np.ndarray:
    return pd.DataFrame(a).rolling(n, min_periods=min_periods or n).min().to_numpy(np.float32)


def shift(a: np.ndarray, k: int) -> np.ndarray:
    out = np.full_like(a, np.nan)
    out[k:] = a[:-k]
    return out


def rs_rating(close: np.ndarray) -> np.ndarray:
    """IBD-style relative strength: weighted 3/6/9/12-month performance ranked 1-99 each day.

    The last quarter gets double weight (it appears in all four horizons plus 0.2 extra).
    """
    raw = (0.4 * (close / shift(close, 63)) + 0.2 * (close / shift(close, 126))
           + 0.2 * (close / shift(close, 189)) + 0.2 * (close / shift(close, 252)))
    pct = pd.DataFrame(raw).rank(axis=1, pct=True).to_numpy(np.float32)
    return np.clip(np.floor(pct * 99.0), 1, 99).astype(np.float32) * np.where(np.isnan(pct), np.nan, 1.0)


def compute_indicators(panel: dict) -> dict:
    """Shared indicator set used by the scanner and the backtest."""
    c = ffill(panel["close"])
    h = ffill(panel["high"])
    l = ffill(panel["low"])
    out = {
        "close_ff": c,
        "sma10": sma(c, 10), "sma20": sma(c, 20), "sma50": sma(c, 50),
        "sma150": sma(c, 150), "sma200": sma(c, 200),
        "hi52": rolling_max(h, 252), "lo52": rolling_min(l, 252),
        "rs": rs_rating(c),
        "avgvol50": sma(np.nan_to_num(panel["volume"], nan=0.0), 50),
        "dv50": sma(np.nan_to_num(panel["dollar_vol"], nan=0.0), 50),
        "raw_close_ff": ffill(panel["raw_close"]),
    }
    out["sma200_prev"] = shift(out["sma200"], 21)
    return out


def trend_template(ind: dict, rs_min: float = 70.0, ma200_up_days: int = 21,
                   above_low: float = 0.30, near_high: float = 0.25) -> tuple[np.ndarray, dict]:
    """Minervini's 8 conditions. Returns (all_pass, {condition_name: bool array})."""
    c, s50, s150, s200 = ind["close_ff"], ind["sma50"], ind["sma150"], ind["sma200"]
    s200_prev = ind["sma200_prev"] if ma200_up_days == 21 else shift(s200, ma200_up_days)
    with np.errstate(invalid="ignore"):
        conds = {
            "c1_price_above_150_200": (c > s150) & (c > s200),
            "c2_150_above_200": s150 > s200,
            "c3_200_rising": s200 > s200_prev,
            "c4_50_above_150_200": (s50 > s150) & (s50 > s200),
            "c5_price_above_50": c > s50,
            "c6_30pct_above_low": c >= (1.0 + above_low) * ind["lo52"],
            "c7_within_25pct_high": c >= (1.0 - near_high) * ind["hi52"],
            "c8_rs": ind["rs"] >= rs_min,
        }
    allp = np.ones_like(c, dtype=bool)
    for v in conds.values():
        allp &= v
    return allp, conds


def liquidity_mask(ind: dict, min_price: float = 10.0, min_dollar_vol: float = 5e6) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        return (ind["raw_close_ff"] >= min_price) & (ind["dv50"] >= min_dollar_vol)
