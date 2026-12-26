"""Equity-curve, drawdown and yearly-return charts for the report."""

from __future__ import annotations
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from . import metrics as mt  # noqa: E402


def equity_chart(curves: dict, path, title="", log=True):
    fig, (ax, axd) = plt.subplots(2, 1, figsize=(11, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1.2]})
    for name, e in curves.items():
        e = e.dropna()
        e = e / e.iloc[0]
        ax.plot(e.index, e, lw=1.3, label=f"{name} ({mt.cagr(e) * 100:.1f}%/yr)")
        axd.plot(e.index, (e / e.cummax() - 1) * 100, lw=1)
    if log:
        ax.set_yscale("log")
    ax.set_title(title)
    ax.legend(fontsize=8)
    ax.grid(alpha=0.25)
    axd.set_ylabel("drawdown %")
    axd.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


def yearly_chart(curves: dict, path, title=""):
    yr = pd.DataFrame({k: mt.yearly(v) for k, v in curves.items()}) * 100
    fig, ax = plt.subplots(figsize=(12, 4.5))
    w = 0.8 / len(yr.columns)
    x = np.arange(len(yr))
    for j, c in enumerate(yr.columns):
        ax.bar(x + j * w, yr[c], width=w, label=c)
    ax.set_xticks(x + 0.4 - w / 2)
    ax.set_xticklabels(yr.index, rotation=90, fontsize=8)
    ax.axhline(0, color="black", lw=0.6)
    ax.set_ylabel("% return")
    ax.set_title(title)
    ax.legend(fontsize=8)
    ax.grid(alpha=0.25, axis="y")
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)
    return yr


def r_hist(trades: pd.DataFrame, path, title=""):
    fig, ax = plt.subplots(figsize=(8, 4))
    r = trades["R"].clip(-2, 15)
    ax.hist(r, bins=np.arange(-2, 15.5, 0.5), color="#4c72b0")
    ax.axvline(0, color="black", lw=0.8)
    ax.set_xlabel("trade result in R (1R = initial risk)")
    ax.set_ylabel("trades")
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)
