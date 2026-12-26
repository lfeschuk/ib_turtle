"""Dice view: resample calendar years (IID) into 15-year paths -> median and worst-5% CAGR."""

from __future__ import annotations
import numpy as np
import pandas as pd


def dice(yearly: pd.DataFrame, years: int = 15, paths: int = 100_000, seed: int = 0) -> pd.DataFrame:
    """yearly: DataFrame of calendar-year returns (rows = years, columns = strategies), full years only."""
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(yearly), size=(paths, years))
    out = {}
    for c in yearly.columns:
        g = np.log1p(yearly[c].to_numpy())[idx].sum(axis=1) / years
        cagr = np.expm1(g)
        out[c] = {"median_cagr": np.median(cagr), "worst5_cagr": np.quantile(cagr, 0.05),
                  "p_beat_first": None}
        out[c]["_path"] = cagr
    first = yearly.columns[-1]
    for c in yearly.columns:
        out[c]["p_beat_first"] = float((out[c]["_path"] > out[first]["_path"]).mean())
    return pd.DataFrame({c: {k: v for k, v in d.items() if k != "_path"} for c, d in out.items()}).T
