"""Candlestick charts of setups and trades for visual review (by you or a multimodal model)."""

from __future__ import annotations
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from . import vcp as vcp_mod  # noqa: E402


def contractions(h, l, c, v, av50, t, **kw):
    """Re-run the detector at day t and return the merged contraction list [(hi, hv, li, lv), ...]."""
    p = {**vcp_mod.DEFAULTS, **kw}
    n = int(p["lookback"]) + 3
    bufs = [np.empty(n, np.int64), np.empty(n), np.empty(n, np.int64), np.empty(n),
            np.empty(n, np.int64), np.empty(n), np.empty(n, np.int64), np.empty(n)]
    res = np.zeros(vcp_mod.NRES)
    f = lambda a: np.ascontiguousarray(a, dtype=np.float64)  # noqa: E731
    vcp_mod.vcp_at(f(h), f(l), f(c), f(v), f(av50), t, int(p["lookback"]), int(p["min_len"]), float(p["theta"]),
                   int(p["min_contr"]), float(p["d1_min"]), float(p["d1_max"]), float(p["dlast_max"]),
                   float(p["shrink"]), float(p["pivot_max_below"]), res, *bufs)
    if res[vcp_mod.OK] < 0.5:
        return [], res
    ns = int(res[vcp_mod.NCONTR])
    sh_i, sh_v, sl_i, sl_v = bufs[4], bufs[5], bufs[6], bufs[7]
    return [(int(sh_i[k]), sh_v[k], int(sl_i[k]), sl_v[k]) for k in range(ns)], res


def plot_setup(df: pd.DataFrame, title: str, path, pivot=None, stop=None, entry=None, exit_=None,
               contr=None, days: int = 260):
    """df: daily frame with open/high/low/close/volume indexed by date (split-adjusted)."""
    d = df.iloc[-days:].copy()
    full = df["close"]
    for n in (50, 150, 200):
        d[f"sma{n}"] = full.rolling(n).mean().reindex(d.index)
    d["av50"] = df["volume"].rolling(50).mean().reindex(d.index)
    x = np.arange(len(d))
    fig, (ax, axv) = plt.subplots(2, 1, figsize=(12, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    up = d["close"] >= d["open"]
    ax.vlines(x, d["low"], d["high"], color=np.where(up, "#26a69a", "#ef5350"), lw=0.8)
    ax.bar(x, (d["close"] - d["open"]).abs().clip(lower=d["close"] * 0.001), bottom=d[["open", "close"]].min(axis=1),
           color=np.where(up, "#26a69a", "#ef5350"), width=0.7)
    for n, col in ((50, "#1f77b4"), (150, "#ff7f0e"), (200, "#7f7f7f")):
        ax.plot(x, d[f"sma{n}"], color=col, lw=1, label=f"SMA{n}")
    if pivot:
        ax.axhline(pivot, color="green", ls="--", lw=1, label=f"pivot {pivot:.2f}")
        ax.axhline(pivot * 1.05, color="green", ls=":", lw=0.8, label="pivot +5%")
    if stop:
        ax.axhline(stop, color="red", ls="--", lw=1, label=f"stop {stop:.2f}")
    if contr:
        off = len(df) - len(d)
        for k, (hi, hv, li, lv) in enumerate(contr):
            xs = [hi - off, li - off]
            if xs[0] >= 0:
                ax.plot(xs, [hv, lv], color="purple", lw=1.5)
                ax.annotate(f"-{(1 - lv / hv) * 100:.0f}%", (xs[1], lv), textcoords="offset points", xytext=(0, -12),
                            ha="center", fontsize=8, color="purple")
    for when, px, mk, col in ((entry, None, "^", "green"), (exit_, None, "v", "black")):
        if when is not None and when[0] in d.index:
            ax.scatter([d.index.get_loc(when[0])], [when[1]], marker=mk, color=col, s=80, zorder=5)
    axv.bar(x, d["volume"], color=np.where(up, "#26a69a", "#ef5350"), width=0.7)
    axv.plot(x, d["av50"], color="black", lw=1)
    ticks = np.linspace(0, len(d) - 1, 8).astype(int)
    axv.set_xticks(ticks)
    axv.set_xticklabels([d.index[i].strftime("%Y-%m-%d") for i in ticks], fontsize=8)
    ax.set_title(title, fontsize=10)
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(alpha=0.2)
    fig.tight_layout()
    fig.savefig(path, dpi=90)
    plt.close(fig)
