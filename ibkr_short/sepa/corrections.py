"""Market correction episodes: ex-post zigzag legs and real-time recovery signals (incl. O'Neil follow-through days)."""

from __future__ import annotations
import numpy as np
import pandas as pd


def zigzag_legs(close: pd.Series, down: float = 0.10, up: float | None = None) -> pd.DataFrame:
    """Decline legs of at least `down` from a peak, each confirmed by a rally of `up` off the trough.

    Returns one row per leg: peak, trough and confirmation dates/indices and the depth. The trough is only
    known in hindsight (it is confirmed `up` later), so use it for ex-post analysis only.
    """
    up = down if up is None else up
    x = close.to_numpy(float)
    legs = []
    state, pk, tr = "up", 0, 0
    for i in range(1, len(x)):
        if not np.isfinite(x[i]):
            continue
        if state == "up":
            if x[i] > x[pk]:
                pk = i
            elif x[i] <= x[pk] * (1 - down):
                state, tr = "down", i
        else:
            if x[i] < x[tr]:
                tr = i
            elif x[i] >= x[tr] * (1 + up):
                legs.append((pk, tr, i))
                state, pk = "up", i
    if state == "down":
        legs.append((pk, tr, -1))
    d = close.index
    rows = [{"peak_i": p, "trough_i": t, "confirm_i": c, "peak": d[p], "trough": d[t],
             "confirm": d[c] if c >= 0 else pd.NaT, "depth": 1 - x[t] / x[p], "days_down": t - p}
            for p, t, c in legs]
    return pd.DataFrame(rows)


def realtime_signals(close: pd.Series, volume: pd.Series | None = None, theta: float = 0.10, rule: str = "ftd",
                     up: float = 0.10, ftd_gain: float = 0.0125, ftd_day: int = 4, ma: int = 50) -> pd.DataFrame:
    """Corrections detected as they happen and the first recovery signal after each low.

    A correction starts when the close is `theta` below the running peak. While in it, the low is the lowest close.
    Recovery rules:
      "pct":  close >= low * (1 + up)
      "ma":   first close above the `ma`-day average after the low
      "ftd":  follow-through day: on day >= ftd_day of a rally attempt (day 1 = first higher close after the low),
              a gain >= ftd_gain on higher volume than the prior day; a close below the low resets the attempt.
    After a signal the peak tracking restarts from the signal day.
    """
    x = close.to_numpy(float)
    v = volume.to_numpy(float) if volume is not None else None
    sma = close.rolling(ma).mean().to_numpy(float)
    rows = []
    in_corr = False
    pk = 0
    low = attempt_day = 0
    for i in range(1, len(x)):
        if not np.isfinite(x[i]):
            continue
        if not in_corr:
            if x[i] > x[pk]:
                pk = i
            elif x[i] <= x[pk] * (1 - theta):
                in_corr, low, attempt_day = True, i, 0
            continue
        if x[i] < x[low]:
            low, attempt_day = i, 0
            continue
        if i == low:
            continue
        if attempt_day == 0:
            if x[i] > x[i - 1]:
                attempt_day = 1
        else:
            attempt_day += 1
        sig = False
        if rule == "pct":
            sig = x[i] >= x[low] * (1 + up)
        elif rule == "ma":
            sig = np.isfinite(sma[i]) and x[i] > sma[i]
        elif rule == "ftd":
            sig = (attempt_day >= ftd_day and x[i] / x[i - 1] - 1 >= ftd_gain
                   and v is not None and v[i] > v[i - 1])
        if sig:
            rows.append({"peak_i": pk, "low_i": low, "signal_i": i, "peak": close.index[pk], "low": close.index[low],
                         "signal": close.index[i], "depth": 1 - x[low] / x[pk], "off_low": x[i] / x[low] - 1})
            in_corr, pk = False, i
    return pd.DataFrame(rows)
