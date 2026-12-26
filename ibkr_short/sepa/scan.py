"""Daily SEPA scanner: market status, VCP setups with pivots / stops / share counts, open-position management.

Usage (after the US close):
    .venv/bin/python -m sepa.scan --account 100000 --risk 0.0125 [--positions positions.csv] [--level standard]

Outputs go to out/scan/<date>/: report.md, setups.csv, setups.json and one chart per setup, so you (or an AI
assistant that can read images) can review every candidate before placing orders.
"""

from __future__ import annotations
import argparse
import json
import math
from datetime import timedelta

import numpy as np
import pandas as pd

from . import charts, indicators as ind_mod, prices, signals
from . import vcp as vcp_mod
from .paths import DATA, OUT
from .universe import load_universe

LIVE = DATA / "live"
LEVELS = {
    "loose": {},
    "standard": dict(min_len=25, pivot_max_below=0.10, dlast_max=0.08, vdu_max=1.0, shrink=0.85),
    "strict": dict(min_len=35, min_contr=3, pivot_max_below=0.07, dlast_max=0.07, vdu_max=0.8, shrink=0.8,
                   d1_min=0.10, d1_max=0.35),
}


def md_table(df: pd.DataFrame) -> str:
    """Minimal markdown table (avoids a tabulate dependency)."""
    def fmt(v):
        if isinstance(v, float):
            return "" if v != v else (f"{v:.4g}" if abs(v) < 1000 else f"{v:,.0f}")
        return str(v)
    head = "| " + " | ".join(map(str, df.columns)) + " |"
    sep = "|" + "|".join("---" for _ in df.columns) + "|"
    body = ["| " + " | ".join(fmt(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join([head, sep, *body])


def refresh_live(years: float = 2.2, skip_download: bool = False):
    tick = load_universe()["ticker"].tolist() + ["SPY", "QQQ"]
    if not skip_download:
        start = (pd.Timestamp.today() - timedelta(days=int(years * 365))).strftime("%Y-%m-%d")
        prices.download(tick, start=start, force=True, verbose=False, root=LIVE)
    start = (pd.Timestamp.today() - timedelta(days=int(years * 365))).strftime("%Y-%m-%d")
    return prices.build_panel(tick[:-2], start=start, save=False, root=LIVE, div_adjust=False)


def market_status(base, flags):
    t = -1
    spy = prices.benchmark_series("SPY", base["dates"], root=LIVE)
    return {
        "date": str(base["dates"][t].date()),
        "spy_close": float(spy.iloc[t]),
        "spy_above_200d": bool(spy.iloc[t] > spy.rolling(200).mean().iloc[t]),
        "spy_50d_above_200d": bool(spy.rolling(50).mean().iloc[t] > spy.rolling(200).mean().iloc[t]),
        "breadth_pct_trend_template": float(flags["breadth_pct"][t]),
        "regime_ok": bool(flags["spy_trend"][t]),
    }


def size_position(account, risk, pivot, stop, max_pos_pct=0.25):
    per_share = pivot - stop
    if per_share <= 0:
        return 0
    sh = account * risk / per_share
    sh = min(sh, account * max_pos_pct / pivot)
    return int(math.floor(sh))


def build_setups_table(base, s, fund, names, account, risk, max_stop=0.08, min_stop=0.03, chase=0.05):
    t = len(base["dates"]) - 1
    m, ind = base["m"], base["ind"]
    idx = np.flatnonzero(s["ok"][t])
    rows = []
    for i in idx:
        tk = m["tickers"][i]
        piv = float(s["pivot"][t, i])
        stop = float(s["stop_ref"][t, i]) * 0.995
        stop = min(max(stop, piv * (1 - max_stop)), piv * (1 - min_stop))
        row = {
            "ticker": tk, "name": names.get(tk, ""), "close": float(m["close"][t, i]), "pivot": round(piv, 2),
            "buy_limit": round(piv * (1 + chase), 2), "stop": round(stop, 2), "risk_pct": round(1 - stop / piv, 4),
            "dist_to_pivot": round(piv / float(m["close"][t, i]) - 1, 4),
            "shares": size_position(account, risk, piv, stop), "rs": float(ind["rs"][t, i]),
            "pattern": vcp_mod.describe(s["n_contr"][t, i], s["d1"][t, i], s["dlast"][t, i], s["base_len"][t, i]),
            "vol_dryup": round(float(s["vdu"][t, i]), 2), "avg_dollar_vol_m": round(float(ind["dv50"][t, i]) / 1e6, 1),
        }
        row["position_value"] = round(row["shares"] * piv, 0)
        row["position_pct"] = round(row["position_value"] / account, 3)
        if fund is not None:
            for k in ("eps_q_yoy", "eps_q_yoy_prev", "rev_q_yoy", "fund_age_days"):
                if k in fund:
                    row[k] = float(fund[k][t, i]) if np.isfinite(fund[k][t, i]) else None
        rows.append(row)
    df = pd.DataFrame(rows)
    if len(df):
        df = df.sort_values(["rs"], ascending=False).reset_index(drop=True)
    return df


def manage_positions(base, path, be_r=2.0, trail_ma=50):
    """Stop updates and exit flags for open positions (csv: ticker,entry_date,entry,shares,stop)."""
    pos = pd.read_csv(path)
    m, ind = base["m"], base["ind"]
    tix = {t: j for j, t in enumerate(m["tickers"])}
    t = len(base["dates"]) - 1
    out = []
    for _, p in pos.iterrows():
        j = tix.get(p["ticker"])
        if j is None:
            out.append({**p.to_dict(), "action": "no data"})
            continue
        c = float(m["close"][t, j])
        risk = 1 - p["stop0"] / p["entry"] if "stop0" in p and p["stop0"] == p["stop0"] else 1 - p["stop"] / p["entry"]
        gain = c / p["entry"] - 1
        r_mult = gain / risk if risk > 0 else np.nan
        new_stop = float(p["stop"])
        notes = []
        if r_mult >= be_r and new_stop < p["entry"]:
            new_stop = float(p["entry"])
            notes.append(f"up {r_mult:.1f}R: raise stop to break-even")
        ma = float(ind[f"sma{trail_ma}"][t, j])
        if c < ma:
            notes.append(f"closed below {trail_ma}-day MA ({ma:.2f}): sell at next open")
        if gain >= 0.20:
            notes.append("up 20%+: consider selling part into strength")
        out.append({"ticker": p["ticker"], "close": c, "entry": p["entry"], "gain_pct": round(gain * 100, 1),
                    "R": round(r_mult, 2), "stop_now": round(new_stop, 2), f"sma{trail_ma}": round(ma, 2),
                    "action": "; ".join(notes) or "hold"})
    return pd.DataFrame(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=float, default=100_000)
    ap.add_argument("--risk", type=float, default=0.0125)
    ap.add_argument("--level", default="standard", choices=list(LEVELS))
    ap.add_argument("--positions", default=None)
    ap.add_argument("--skip-download", action="store_true")
    ap.add_argument("--no-charts", action="store_true")
    a = ap.parse_args()

    panel = refresh_live(skip_download=a.skip_download)
    base = signals.load_base(panel)
    # live prices are split-adjusted only; the regime uses the live SPY file
    flags = signals.regime_flags(base, root=LIVE)
    s = signals.build_setups(base, vcp_kw=LEVELS[a.level], regime="spy_trend", flags=flags)
    fund = None
    try:
        from . import fundamentals
        fund = fundamentals.daily_fund_panel(base["dates"][-5:], list(base["m"]["tickers"]))
        fund = {k: np.vstack([np.full((len(base["dates"]) - 5, v.shape[1]), np.nan, np.float32), v])
                for k, v in fund.items()}
    except Exception as e:  # fundamentals are optional for the scan
        print("fundamentals unavailable:", e)

    names = dict(load_universe()[["ticker", "name"]].values)
    status = market_status(base, flags)
    table = build_setups_table(base, s, fund, names, a.account, a.risk)
    day = status["date"]
    outdir = OUT / "scan" / day
    (outdir / "charts").mkdir(parents=True, exist_ok=True)
    table.to_csv(outdir / "setups.csv", index=False)
    with open(outdir / "setups.json", "w") as f:
        json.dump({"market": status, "setups": table.to_dict(orient="records")}, f, indent=1, default=str)

    if not a.no_charts and len(table):
        tix = {t: j for j, t in enumerate(base["m"]["tickers"])}
        kw = {**vcp_mod.DEFAULTS, **LEVELS[a.level]}
        for _, r in table.iterrows():
            df = prices.to_bars(prices.load(r["ticker"], LIVE), div_adjust=False)
            av = df["volume"].rolling(50).mean().to_numpy()
            contr, _ = charts.contractions(df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy(),
                                           df["volume"].to_numpy(), av, len(df) - 1, **kw)
            charts.plot_setup(df, f"{r['ticker']}  {r['pattern']}  RS {r['rs']:.0f}  pivot {r['pivot']}  stop {r['stop']}",
                              outdir / "charts" / f"{r['ticker']}.png", pivot=r["pivot"], stop=r["stop"], contr=contr)

    lines = [f"# SEPA scan {day}", "",
             f"Market: SPY {status['spy_close']:.2f}, above 200d: {status['spy_above_200d']}, "
             f"50d above 200d: {status['spy_50d_above_200d']}, stocks passing the trend template: "
             f"{status['breadth_pct_trend_template'] * 100:.1f}% -> **{'OK to buy' if status['regime_ok'] else 'stay out'}**",
             "", f"Account {a.account:,.0f}, risk per trade {a.risk * 100:.2f}%, VCP level `{a.level}`", ""]
    if len(table):
        cols = ["ticker", "close", "pivot", "buy_limit", "stop", "risk_pct", "shares", "position_pct", "rs", "pattern",
                "vol_dryup"] + [c for c in ("eps_q_yoy", "rev_q_yoy") if c in table]
        lines.append(md_table(table[cols]))
        lines += ["", "Orders: buy-stop at `pivot` with a limit at `buy_limit`; after a fill, a GTC stop-loss at `stop`."]
    else:
        lines.append("No VCP setups today.")
    if a.positions:
        pm = manage_positions(base, a.positions)
        lines += ["", "## Open positions", "", md_table(pm)]
    (outdir / "report.md").write_text("\n".join(lines))
    print("\n".join(lines))
    print("\nwritten to", outdir)


if __name__ == "__main__":
    main()
