"""Assemble market arrays, filters, VCP setups and regime flags for the backtest and the scanner."""

from __future__ import annotations
import numpy as np
import pandas as pd

from . import indicators as ind_mod
from . import prices
from . import vcp as vcp_mod
from .paths import DATA


def load_base(panel: dict | None = None, rs_min: float = 70.0, min_price: float = 10.0,
              min_dollar_vol: float = 5e6) -> dict:
    """Panel + indicators + trend template + liquidity, all [T, N]."""
    panel = panel or prices.load_panel()
    ind = ind_mod.compute_indicators(panel)
    tt, conds = ind_mod.trend_template(ind, rs_min=rs_min)
    liq = ind_mod.liquidity_mask(ind, min_price=min_price, min_dollar_vol=min_dollar_vol)
    dates = pd.DatetimeIndex(panel["dates"])

    irx = prices.load("^IRX")
    rate = (irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0) if irx is not None \
        else np.zeros(len(dates))

    m = {k: panel[k] for k in ("open", "high", "low", "close", "volume")}
    m.update(dates=panel["dates"], tickers=panel["tickers"], cash_rate=rate,
             avgvol50=ind["avgvol50"], sma10=ind["sma10"], sma20=ind["sma20"], sma50=ind["sma50"])
    spy_df = prices.load("SPY")
    if spy_df is not None:
        spy = prices.to_bars(spy_df)["close"].reindex(dates).ffill()
        m["spy_ret"] = spy.pct_change().fillna(0.0).to_numpy()
    return {"panel": panel, "ind": ind, "tt": tt, "conds": conds, "liq": liq, "m": m, "dates": dates}


def regime_flags(base: dict, root=None) -> dict[str, np.ndarray]:
    """Market-direction filters, each a bool[T] known at the close of day t."""
    dates = base["dates"]
    spy = prices.benchmark_series("SPY", dates, root=root)
    s50 = spy.rolling(50).mean()
    s200 = spy.rolling(200).mean()
    tt, liq = base["tt"], base["liq"]
    n_liq = np.maximum(liq.sum(axis=1), 1)
    breadth = (tt & liq).sum(axis=1) / n_liq
    breadth_s = pd.Series(breadth, index=dates)
    flags = {
        "none": np.ones(len(dates), bool),
        "spy200": (spy > s200).to_numpy(),
        "spy_trend": ((spy > s200) & (s50 > s200)).to_numpy(),
        "spy50": (spy > s50).to_numpy(),
        "breadth": (breadth_s.rolling(5).mean() >= 0.15).to_numpy(),
    }
    flags["breadth_pct"] = breadth
    return flags


def build_setups(base: dict, vcp_kw: dict | None = None, regime: str = "spy_trend",
                 fund: dict | None = None, fund_cfg: dict | None = None, rank_by: str = "rs",
                 cache_key: str | None = None, flags: dict | None = None) -> dict:
    """VCP setups on trend-template + liquid names, optional fundamental gate, ranking score."""
    p = base["panel"]
    ind = base["ind"]
    mask = base["tt"] & base["liq"]
    kw = {**vcp_mod.DEFAULTS, **(vcp_kw or {})}
    path = DATA / f"vcp_{cache_key}.npz" if cache_key else None
    if path is not None and path.exists():
        z = np.load(path)
        v = {k: z[k] for k in z.files}
    else:
        high = ind_mod.ffill(p["high"])
        low = ind_mod.ffill(p["low"])
        v = vcp_mod.detect_vcp(high, low, ind["close_ff"], np.nan_to_num(p["volume"], nan=0.0),
                               ind["avgvol50"], mask, **kw)
        if path is not None:
            np.savez(path, **v)
    ok = v["ok"].astype(bool)
    if fund is not None and fund_cfg:
        ok &= fund_gate(fund, **fund_cfg)
    flags = flags if flags is not None else regime_flags(base)
    if rank_by == "rs":
        score = ind["rs"]
    elif rank_by == "tight":
        score = -v["dlast"]
    else:
        score = ind["rs"] - 100 * v["dlast"]
    s = {"ok": ok, "pivot": v["pivot"], "stop_ref": v["stop_ref"], "score": score,
         "regime": flags[regime], "n_contr": v["n_contr"], "d1": v["d1"], "dlast": v["dlast"],
         "base_len": v["base_len"], "vdu": v["vdu"], "rs": ind["rs"]}
    return s


def fund_gate(fund: dict, eps_min: float = 0.20, rev_min: float | None = None, accel: bool = False,
              allow_turnaround: bool = True, require_data: bool = True, max_age_days: int = 200) -> np.ndarray:
    """Minervini-style earnings filter on point-in-time quarterly data."""
    g = fund["eps_q_yoy"]
    with np.errstate(invalid="ignore"):
        ok = g >= eps_min
        if allow_turnaround and "eps_turnaround" in fund:
            ok |= fund["eps_turnaround"] > 0.5
        if rev_min is not None:
            ok &= fund["rev_q_yoy"] >= rev_min
        if accel:
            ok &= g > fund["eps_q_yoy_prev"]
        if max_age_days:
            ok &= fund["fund_age_days"] <= max_age_days
    if not require_data:
        ok |= np.isnan(g)
    return ok
