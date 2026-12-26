"""Stage 20: does a lower maximum exposure cut the drawdown more cheaply than simply betting smaller?

Base = the no-brake option: 1/5 per-bet Kelly per short (walk-forward, IBKR margin + 1%-of-volume caps, live 10% cap).
Tested on the same 2019-2026 trades and in the forward 10-year Monte Carlo (edge as backtested and halved):
  * total short exposure caps of 40% / 30% / 25% / 20% of the account (new shorts get only the room left);
  * lower caps per short (7.5% / 5%);
  * the "just bet smaller" line: 1/6, 1/7, 1/8, 1/10 per-bet Kelly with no exposure cap;
  * references: fixed 3.5% / 5% and the 20% brake.
The grid is a description of the trade-off, not a search for a winner.
"""
from __future__ import annotations

import importlib
import math
import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

SCRATCH = (Path(__file__).resolve().parent)
AUDIT = (Path(__file__).resolve().parent / 'audit')
ART = (Path(__file__).resolve().parent / 'out')
OUT = SCRATCH / "out"
sys.path.insert(0, str(SCRATCH))
sys.path.insert(0, str(AUDIT))

import a01_event_list as a01  # noqa: E402
from trading_system.adapters import YahooReplayAdapter  # noqa: E402
from trading_system.signal_universe import signal_outcomes  # noqa: E402
from trading_system.sizing import (PerBetKellyModel, SizedTradingEngine, SizingPolicy,  # noqa: E402
                                   daily_unit_stream, fit_edge_model, kelly_fraction, position_day_rows,
                                   short_initial_per_share, walk_forward_kelly)

k16 = importlib.import_module("16_kelly_sizing_backtest")
k17 = importlib.import_module("17_kelly_forward_mc")
k18 = importlib.import_module("18_per_bet_kelly")
NONE = float("inf")


class ExposureEngine(SizedTradingEngine):
    """Study engine plus a cap per short and a cap on total short exposure (new shorts get the room left)."""

    def __init__(self, cfg, policy, per_cap: float, gross_cap: float):
        super().__init__(cfg, policy)
        self.per_cap = per_cap
        self.gross_cap = gross_cap
        self.n_gross_capped = 0

    def position_notional(self, sig, day_idx, cur_eq):
        f = max(0.0, self.policy.target_fraction(day_idx, sig))
        if self.policy.dd_limit is not None:
            adj = cur_eq - self.tax_liability()
            peak = max(self.peak_equity, adj)
            f *= max(0.0, adj - (1.0 - self.policy.dd_limit) * peak) / cur_eq
        notional = min(f, self.per_cap) * cur_eq
        capped_by = "none"
        if math.isfinite(self.gross_cap):
            room = max(0.0, self.gross_cap * cur_eq - self.gross_short())
            if notional > room:
                notional, capped_by = room, "gross"
                self.n_gross_capped += 1
        if self.policy.liquidity_cap_pct is not None and math.isfinite(sig.dollar_vol):
            cap = self.policy.liquidity_cap_pct * sig.dollar_vol
            if notional > cap:
                notional, capped_by = cap, "liquidity"
        if self.policy.margin_cap:
            entry_fill = sig.ref_close * (1.0 - self.cfg.slip_per_side)
            room = max(0.0, cur_eq - self.margin_used())
            cap = room / (short_initial_per_share(sig.ref_close) / entry_fill)
            if notional > cap:
                notional, capped_by = cap, "margin"
        notional = max(notional, self.MIN_NOTIONAL_FRAC * cur_eq)
        self.entry_log.append(dict(day_idx=day_idx, f_target=f, f_used=notional / cur_eq, capped_by=capped_by))
        return notional


def simulate(idx, st, seedP, pols, years, fP0, year_len=252):
    """Stage-18 Monte Carlo with a per-short cap and a total exposure cap per policy (book scaled down when over)."""
    n_paths, horizon = idx.shape
    kinds = np.array([p["kind"] for p in pols])
    vals = np.array([p["val"] for p in pols], dtype=float)[:, None]
    pcap = np.array([p["per_cap"] for p in pols], dtype=float)[:, None, None]
    gcap = np.array([p["gross_cap"] for p in pols], dtype=float)[:, None]
    E = np.full((len(pols), n_paths), k17.E0)
    peak, maxdd, min_eq = E.copy(), np.zeros_like(E), E.copy()
    peak_adj, year_start, carry = E.copy(), E.copy(), np.zeros_like(E)
    f_sum, f_cnt, g_sum = np.zeros_like(E), np.zeros_like(E), np.zeros_like(E)
    GP = np.zeros((n_paths, k17.GRID.size))
    is_static = (kinds == "static")[:, None]
    is_ddy = (kinds == "perbet_ddy")[:, None]
    is_bet = np.isin(kinds, ["perbet", "perbet_ddy"])[:, None, None]
    for t in range(horizon):
        d = idx[:, t]
        fP = k17.GRID[np.argmax(seedP[None, :] + GP, axis=1)]
        scale = (fP / fP0)[None, :]
        adj = E - k17.TAX * np.maximum(0.0, (E - year_start) + carry)
        cushion = np.maximum(0.0, (adj - (1.0 - vals) * peak_adj) / np.maximum(E, 1e-12))
        base = np.where(is_static, vals, np.where(is_ddy, scale * cushion, vals * scale))
        wH = np.where(is_bet, st.w_held[d][None], 1.0)
        wE = np.where(is_bet, st.w_entry[d][None], 1.0)
        fH = np.minimum(base[:, :, None] * wH, pcap)
        fE = np.minimum(base[:, :, None] * wE, pcap)
        notH = np.minimum(E[:, :, None] * fH, k17.LIQ_CAP * st.dv_held[d][None])
        notE = np.minimum(E[:, :, None] * fE, k17.LIQ_CAP * st.dv_entry[d][None])
        gross = notH.sum(-1) + notE.sum(-1)
        gs = np.where(gross > gcap * E, gcap * E / np.maximum(gross, 1e-12), 1.0)
        notH, notE = notH * gs[:, :, None], notE * gs[:, :, None]
        margin = (notH * st.req_held[d][None]).sum(-1)
        ms = np.where(margin > E, E / np.maximum(margin, 1e-12), 1.0)
        pnl = ms * (notH * st.u_held[d][None]).sum(-1) + (notE * st.u_entry[d][None]).sum(-1)
        g_sum += (notH.sum(-1) * ms + notE.sum(-1)) / np.maximum(E, 1e-12)
        n_new = (st.dv_entry[d] > 0).sum(axis=1)
        has = n_new > 0
        f_sum += np.where(has[None, :], (notE / np.maximum(E, 1e-12)[:, :, None]).sum(-1) / np.maximum(n_new, 1)[None, :], 0)
        f_cnt += has[None, :]
        E = np.maximum(E * (1.0 + st.rate_prev[d][None, :]) + pnl, 0.0)
        if (t + 1) % year_len == 0 or t == horizon - 1:
            b = (E - year_start) + carry
            E = E - k17.TAX * np.maximum(b, 0.0)
            carry = np.minimum(b, 0.0)
            year_start = E.copy()
            peak_adj = np.where(is_ddy, E, peak_adj)
        peak = np.maximum(peak, E)
        peak_adj = np.maximum(peak_adj, E - k17.TAX * np.maximum(0.0, (E - year_start) + carry))
        maxdd = np.minimum(maxdd, np.where(peak > 0, E / peak - 1.0, -1.0))
        min_eq = np.minimum(min_eq, E)
        GP += st.gP[d]
    cagr = np.where(E > 0, (np.maximum(E, 1e-300) / k17.E0) ** (1.0 / years) - 1.0, -1.0)
    return {p["name"]: dict(final=E[i], cagr=cagr[i], maxdd=maxdd[i], avg_f=f_sum[i] / np.maximum(f_cnt[i], 1),
                            gross=g_sum[i] / horizon) for i, p in enumerate(pols)}


POLICIES = [  # name, kind, value, cap per short, total exposure cap, group
    ("Fixed 3.5%", "static", 0.035, 0.10, NONE, "reference"),
    ("Fixed 5%", "static", 0.05, 0.10, NONE, "reference"),
    ("Brake 20%", "perbet_ddy", 0.20, 0.10, NONE, "reference"),
    ("No brake (1/5 Kelly)", "perbet", 0.20, 0.10, NONE, "base"),
    ("No brake, total exposure max 40%", "perbet", 0.20, 0.10, 0.40, "total cap"),
    ("No brake, total exposure max 30%", "perbet", 0.20, 0.10, 0.30, "total cap"),
    ("No brake, total exposure max 25%", "perbet", 0.20, 0.10, 0.25, "total cap"),
    ("No brake, total exposure max 20%", "perbet", 0.20, 0.10, 0.20, "total cap"),
    ("No brake, max 7.5% per short", "perbet", 0.20, 0.075, NONE, "per-short cap"),
    ("No brake, max 5% per short", "perbet", 0.20, 0.05, NONE, "per-short cap"),
    ("1/6 Kelly", "perbet", 1 / 6, 0.10, NONE, "bet smaller"),
    ("1/7 Kelly", "perbet", 1 / 7, 0.10, NONE, "bet smaller"),
    ("1/8 Kelly", "perbet", 1 / 8, 0.10, NONE, "bet smaller"),
    ("1/10 Kelly", "perbet", 1 / 10, 0.10, NONE, "bet smaller"),
]


def main():
    t_all = time.time()
    adp = YahooReplayAdapter(use_nasdaq_verified_bars=True, include_edgar_pit=True)
    T = adp.T
    t_tr = int(np.searchsorted(adp.dates, pd.Timestamp(k16.TRAIN_START)))
    t_oos = int(np.searchsorted(adp.dates, pd.Timestamp(k16.OOS_START)))
    cfg = k16.base_cfg()
    p = dict(open=adp.O, high=adp.H, low=adp.L, close=adp.C, volume=adp.V, raw_close=adp.RAW, dollar_vol=adp.DV,
             split_flag=adp.SPLIT)
    s = a01.signals(p)
    clean = (~adp.split_window_clean) & (~adp.bad_vendor_mask) & (adp.prev_raw_vol > 100.0) & (adp.prior_bars >= 5)
    sig_all = signal_outcomes(adp, s["union"] & clean, s["score"], cfg, t_lo=t_tr)
    seed_sig = sig_all[sig_all["exit_day_idx"] < t_oos]
    wf_sig = sig_all[sig_all["exit_day_idx"] >= t_oos]
    model = PerBetKellyModel(T, t_oos, T, seed_sig["score"].to_numpy(), seed_sig["net_return_pct"].to_numpy(), wf_sig)
    eng_tr = adp.run_replay(cfg, start_date=k16.TRAIN_START, end_date=k16.TRAIN_END)
    eng_oos = adp.run_replay(cfg, start_date=k16.OOS_START)
    tr_df = pd.DataFrame([t.__dict__ for t in eng_tr.closed_trades])
    oos_df = pd.DataFrame([t.__dict__ for t in eng_oos.closed_trades])
    rows_tr, rows_oos = position_day_rows(adp, tr_df), position_day_rows(adp, oos_df)
    u_tr, u_oos = daily_unit_stream(rows_tr, t_tr, t_oos), daily_unit_stream(rows_oos, t_oos, T)
    f_trade, f_port = walk_forward_kelly(T, t_oos, T, tr_df["net_return_pct"].to_numpy(), u_tr, oos_df, u_oos)
    haircut = np.where(f_trade > 0, f_port / np.where(f_trade > 0, f_trade, 1.0), 0.0)
    haircut[:t_oos] = np.nan
    print(f"setup {time.time() - t_all:.0f}s")

    kw = dict(margin_cap=True, liquidity_cap_pct=k16.LIQ_CAP)
    rows, yby = [], []
    for name, kind, val, pc, gc, group in POLICIES:
        if kind == "static":
            pol = SizingPolicy(name, static_pct=val, **kw)
        elif kind == "perbet_ddy":
            pol = SizingPolicy(name, kelly_series=haircut, kelly_mult=1.0, bet_model=model, dd_limit=val,
                               dd_reset_yearly=True, **kw)
        else:
            pol = SizingPolicy(name, kelly_series=haircut, kelly_mult=val, bet_model=model, **kw)
        engs = {}
        for tax in (True, False):
            c = k16.with_tax(cfg, tax)
            e = ExposureEngine(c, pol, pc, gc)
            adp.run_replay(c, start_date=k16.OOS_START, engine=e)
            engs[tax] = e
        rt, rp = engs[True].summarize_performance(), engs[False].summarize_performance()
        eq = rp["equity_series"]
        yrs = k16.yearly_returns(eq)
        dd_year = {}
        for y in yrs.index:
            sub = eq[eq.index.year == y]
            dd_year[int(y)] = float((sub / sub.cummax() - 1).min())
            yby.append(dict(Policy=name, Year=int(y), PreTax_Return=float(yrs[y]), InYear_MaxDD=dd_year[int(y)]))
        el = pd.DataFrame(engs[True].entry_log)
        dl = pd.DataFrame(engs[True].daily_log)
        rows.append(dict(Policy=name, Group=group, AfterTax_CAGR=rt["cagr"], MaxDD=rt["maxdd"], Sharpe=rt["sharpe"],
                         Worst_Year=float(yrs.min()), Y2026=float(yrs.get(2026, np.nan)), DD2020=dd_year.get(2020),
                         DD2024=dd_year.get(2024), DD2026=dd_year.get(2026), Avg_Bet=float(el["f_used"].mean()),
                         Avg_Gross=float(dl["gross_short"].mean()), Max_Gross=float(dl["gross_short"].max()),
                         Pct_Entries_Gross_Capped=float((el["capped_by"] == "gross").mean())))
        r = rows[-1]
        print(f"{name:36s} after-tax {r['AfterTax_CAGR']:+.1%} maxDD {r['MaxDD']:.1%} 2026 {r['Y2026']:+.1%} "
              f"avg bet {r['Avg_Bet']:.1%} avg/max exposure {r['Avg_Gross']:.0%}/{r['Max_Gross']:.0%} "
              f"gross-capped {r['Pct_Entries_Gross_Capped']:.0%}")
    hist = pd.DataFrame(rows)
    hist.to_csv(OUT / "stage20_exposure_caps_history.csv", index=False)
    pd.DataFrame(yby).to_csv(OUT / "stage20_exposure_caps_year_by_year.csv", index=False)
    pd.set_option("display.width", 260)
    print("\n--- HISTORY 2019-2026 ---")
    print(hist.round(3).to_string(index=False))

    # forward Monte Carlo with today's per-bet model
    a_now, b_now, res_now = fit_edge_model(sig_all["score"].to_numpy(), sig_all["net_return_pct"].to_numpy())
    u_all = np.concatenate([u_tr, u_oos])
    h_now = float(kelly_fraction(u_all[u_all != 0]) / kelly_fraction(np.concatenate([tr_df["net_return_pct"].to_numpy(),
                                                                                     oos_df["net_return_pct"].to_numpy()])))
    oos_df["score"] = s["score"][oos_df["entry_day_idx"].to_numpy(), oos_df["ticker_idx"].to_numpy()]
    weights = h_now * np.array([kelly_fraction(a_now + b_now * sc + res_now) for sc in oos_df["score"]])
    slots = k18.slot_arrays_with_weights(rows_oos, weights, t_oos, T)
    z = dict(slots, r_oos=oos_df["net_return_pct"].to_numpy(), r_oos_exit_rel=oos_df["exit_day_idx"].to_numpy() - t_oos,
             rate_prev=np.concatenate([[adp.rate_daily[t_oos - 1]], adp.rate_daily[t_oos:T - 1]]))
    seedP = k17.seed_vector(u_all)
    fP0 = float(k17.GRID[np.argmax(seedP)])
    pols = [dict(name=n, kind=k, val=v, per_cap=pc, gross_cap=gc) for n, k, v, pc, gc, _ in POLICIES]
    rng = np.random.default_rng(20261022)
    idx = k17.block_paths(rng, 4000, 2520, T - t_oos)
    mean_trade = float(oos_df["net_return_pct"].mean())
    tabs = []
    for scenario, decay in (("Edge as backtested", 0.0), ("Edge halved", 0.5 * mean_trade)):
        res = simulate(idx, k18.MCStreams(z, decay), seedP, pols, years=10.0, fP0=fP0)
        for name, r in res.items():
            c, dd = r["cagr"], r["maxdd"]
            tabs.append(dict(Scenario=scenario, Policy=name, Avg_Bet=np.median(r["avg_f"]), Avg_Exposure=np.median(r["gross"]),
                             CAGR_P05=np.percentile(c, 5), CAGR_Median=np.median(c), MaxDD_Median=np.median(dd),
                             MaxDD_Worst5=np.percentile(dd, 5), P_DD_over_30=np.mean(dd <= -0.3),
                             P_DD_over_40=np.mean(dd <= -0.4), P_Loss_10y=np.mean(r["final"] < k17.E0)))
    mc = pd.DataFrame(tabs)
    mc.to_csv(OUT / "stage20_exposure_caps_forward_mc.csv", index=False)
    print("\n--- FORWARD 10-YEAR MONTE CARLO (4000 paths, after tax) ---")
    print(mc.round(3).to_string(index=False))

    # chart: return vs drawdown for each group
    groups = {"bet smaller": ("#64748b", "o"), "total cap": ("#ea580c", "s"), "per-short cap": ("#9333ea", "D"),
              "reference": ("#2563eb", "^"), "base": ("#111827", "*")}
    gmap = {n: g for n, _, _, _, _, g in POLICIES}
    short = {n: n.replace("No brake, ", "").replace("total exposure max ", "total ").replace(" (1/5 Kelly)", "")
             for n, *_ in POLICIES}
    fig, axes = plt.subplots(1, 3, figsize=(20, 6))
    panels = [("History 2019-2026 (after tax)", hist.assign(x=-hist["MaxDD"], y=hist["AfterTax_CAGR"]), "Worst drop 2019-2026 (%)",
               "Return per year after tax (%)")]
    for scen in ("Edge as backtested", "Edge halved"):
        sub = mc[mc["Scenario"] == scen]
        panels.append((f"10-year simulations: {scen.lower()}", sub.assign(x=-sub["MaxDD_Worst5"], y=sub["CAGR_Median"]),
                       "Bad-case drop over 10 years (worst 5%, %)", "Typical return per year after tax (%)"))
    for ax, (title, df, xl, yl) in zip(axes, panels):
        line = df[df["Policy"].map(gmap).isin(["bet smaller", "base"])].copy()
        line["order"] = line["x"]
        line = line.sort_values("order")
        ax.plot(line["x"] * 100, line["y"] * 100, color="#94a3b8", lw=1.5, zorder=1, label="Just bet smaller (1/10 ... 1/5 Kelly)")
        for r in df.itertuples():
            c, m = groups[gmap[r.Policy]]
            ax.scatter(r.x * 100, r.y * 100, color=c, marker=m, s=70 if m != "*" else 200, zorder=3)
            ax.annotate(short[r.Policy], (r.x * 100, r.y * 100), fontsize=7, xytext=(4, 3), textcoords="offset points")
        ax.set_title(title)
        ax.set_xlabel(xl)
        ax.set_ylabel(yl)
        ax.grid(alpha=0.3)
    handles = [plt.Line2D([], [], color=c, marker=m, ls="", markersize=8, label=g) for g, (c, m) in groups.items()]
    axes[0].legend(handles=handles + [plt.Line2D([], [], color="#94a3b8", lw=1.5, label="bet-smaller line")], fontsize=8,
                   loc="upper left")
    fig.tight_layout()
    fig.savefig(ART / "fig11_exposure_caps.png", dpi=125)
    print(f"saved chart; done in {time.time() - t_all:.0f}s")


if __name__ == "__main__":
    main()
