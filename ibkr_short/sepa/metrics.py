"""Performance and trade statistics."""

from __future__ import annotations
import numpy as np
import pandas as pd


def cagr(equity: pd.Series) -> float:
    e = equity.dropna()
    yrs = (e.index[-1] - e.index[0]).days / 365.25
    return (e.iloc[-1] / e.iloc[0]) ** (1 / yrs) - 1 if yrs > 0 else np.nan


def max_dd(equity: pd.Series) -> float:
    e = equity.dropna()
    return float((e / e.cummax() - 1).min())


def yearly(equity: pd.Series) -> pd.Series:
    e = equity.dropna()
    ye = e.groupby(e.index.year).last()
    first = e.iloc[0]
    prev = pd.concat([pd.Series([first], index=[ye.index[0] - 1]), ye]).shift(1).iloc[1:]
    return ye / prev - 1


def perf(equity: pd.Series, rf_daily: pd.Series | None = None) -> dict:
    e = equity.dropna()
    r = e.pct_change().dropna()
    ex = r - (rf_daily.reindex(r.index).fillna(0) if rf_daily is not None else 0)
    vol = r.std() * np.sqrt(252)
    down = r[r < 0].std() * np.sqrt(252)
    c = cagr(e)
    dd = max_dd(e)
    return {"cagr": c, "vol": vol, "sharpe": ex.mean() / r.std() * np.sqrt(252) if r.std() > 0 else np.nan,
            "sortino": (ex.mean() * 252) / down if down > 0 else np.nan, "max_dd": dd,
            "mar": c / -dd if dd < 0 else np.nan, "final": e.iloc[-1] / e.iloc[0]}


def trade_stats(tr: pd.DataFrame, years: float) -> dict:
    if tr is None or len(tr) == 0:
        return {"trades": 0}
    w = tr[tr["ret"] > 0]
    lo = tr[tr["ret"] <= 0]
    gross_win = (w["ret"] * w["entry"] * w["shares"]).sum()
    gross_loss = -(lo["ret"] * lo["entry"] * lo["shares"]).sum()
    return {
        "trades": len(tr), "trades_per_year": len(tr) / years, "win_rate": len(w) / len(tr),
        "avg_win": w["ret"].mean() if len(w) else np.nan, "avg_loss": lo["ret"].mean() if len(lo) else np.nan,
        "payoff": (w["ret"].mean() / -lo["ret"].mean()) if len(w) and len(lo) else np.nan,
        "expectancy_R": tr["R"].mean(), "median_R": tr["R"].median(),
        "profit_factor": gross_win / gross_loss if gross_loss > 0 else np.nan,
        "avg_days_win": w["days"].mean() if len(w) else np.nan,
        "avg_days_loss": lo["days"].mean() if len(lo) else np.nan,
        "best": tr["ret"].max(), "worst": tr["ret"].min(), "avg_risk": tr["risk_pct"].mean(),
        "big_winners_20pct": int((tr["ret"] >= 0.20).sum()),
    }


def after_tax_buy_hold(close_tr: pd.Series, close_px: pd.Series, tax: float) -> float:
    """CAGR of buy-and-hold with dividends taxed yearly and the gain taxed at the end."""
    r_tr = close_tr.pct_change().fillna(0)
    r_px = close_px.pct_change().fillna(0)
    r_div = (r_tr - r_px).clip(lower=0)
    v, basis = 1.0, 1.0
    for a, d in zip(r_px.to_numpy(), r_div.to_numpy()):
        div = v * d * (1 - tax)
        v = v * (1 + a) + div
        basis += div
    v_after = v - tax * max(v - basis, 0)
    yrs = (close_tr.index[-1] - close_tr.index[0]).days / 365.25
    return v_after ** (1 / yrs) - 1


def summary_row(name: str, res: dict, rf: pd.Series | None = None) -> dict:
    e = res["equity"]
    yrs = (e.index[-1] - e.index[0]).days / 365.25
    row = {"strategy": name, **perf(e, rf), "exposure": res["gross"].mean(), "avg_positions": res["npos"].mean()}
    row.update(trade_stats(res["trades"], yrs))
    if res.get("config", {}).get("tax_rate", 0) > 0:
        row["after_tax_cagr"] = (res["after_tax_final"] / e.iloc[0]) ** (1 / yrs) - 1
    return row
