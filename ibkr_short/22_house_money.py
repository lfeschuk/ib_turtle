"""Stage 22: raise the Kelly fraction only when the account is in profit this year ("house money").

Pre-specified designs (round numbers, no search), all with the live 10% cap per short and IBKR margin + 1%-of-volume caps:
  * 1/6 Kelly all the time (the chosen sizing), and 1/5 / 1/4 Kelly all the time (the "just bet more" line);
  * house money: the money the account had on January 1 is bet at 1/6 Kelly, this year's profit at 1/3 or 1/2 Kelly
    (multiplier = 1/6 + (k - 1/6) x profit share of equity; profit measured net of the tax owed);
  * step: 1/4 Kelly while the account is up 25%+ this year, 1/6 Kelly otherwise.
Tested on the same 2019-2026 trades and in the forward 10-year Monte Carlo (edge as backtested and halved).
Besides the usual drop from the peak, it reports the worst drop below the year's starting equity (losing capital).
"""
from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

SCRATCH = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SCRATCH))
k20 = importlib.import_module("20_exposure_caps")
k16, k17, k18 = k20.k16, k20.k17, k20.k18
OUT, NONE = k20.OUT, k20.NONE
B0 = 1 / 6

# name, kind, base multiplier, profit multiplier (house) or step multiplier, step threshold
POLICIES = [
    ("1/6 Kelly (chosen)", "perbet", B0, None, None),
    ("1/5 Kelly", "perbet", 1 / 5, None, None),
    ("1/4 Kelly", "perbet", 1 / 4, None, None),
    ("House money: profit at 1/3 Kelly", "house", B0, 1 / 3, None),
    ("House money: profit at 1/2 Kelly", "house", B0, 1 / 2, None),
    ("Step: 1/4 Kelly while up 25%+ this year", "step", B0, 1 / 4, 0.25),
]


class HouseEngine(k20.ExposureEngine):
    """Per-bet Kelly whose multiplier depends on this year's profit (net of the tax owed)."""

    def __init__(self, cfg, policy, dates, kind, b0, k, thr):
        super().__init__(cfg, policy, 0.10, NONE)
        self.dates, self.kind, self.b0, self.k, self.thr = dates, kind, b0, k, thr
        self.anchor, self.anchor_year = None, None

    def _mult(self, day_idx: int, cur_eq: float) -> float:
        adj = cur_eq - self.tax_liability()
        year = self.dates[day_idx].year
        if self.anchor_year != year:  # first entry of a year before the end-of-day update below
            self.anchor_year, self.anchor = year, adj
        if self.kind == "house":
            return self.b0 + (self.k - self.b0) * max(0.0, adj - self.anchor) / cur_eq
        if self.kind == "step":
            return self.k if adj >= (1.0 + self.thr) * self.anchor else self.b0
        return self.b0

    def position_notional(self, sig, day_idx, cur_eq):
        self.policy.kelly_mult = self._mult(day_idx, cur_eq)
        return super().position_notional(sig, day_idx, cur_eq)

    def on_market_day(self, *args, **kwargs):
        snap = super().on_market_day(*args, **kwargs)
        if snap.date.year != self.anchor_year:
            self.anchor_year, self.anchor = snap.date.year, snap.total_equity - self.tax_liability()
        return snap


def simulate(idx, st, seedP, pols, years, fP0, year_len=252):
    """Stage-18/20 Monte Carlo with the house-money and step multipliers; 10% cap per short."""
    n_paths, horizon = idx.shape
    kinds = np.array([p["kind"] for p in pols])
    b0 = np.array([p["b0"] for p in pols], dtype=float)[:, None]
    kk = np.array([p["k"] if p["k"] is not None else 0.0 for p in pols], dtype=float)[:, None]
    thr = np.array([p["thr"] if p["thr"] is not None else np.inf for p in pols], dtype=float)[:, None]
    pcap = 0.10
    E = np.full((len(pols), n_paths), k17.E0)
    peak, maxdd = E.copy(), np.zeros_like(E)
    year_start, carry, below = E.copy(), np.zeros_like(E), np.zeros_like(E)
    f_sum, f_cnt = np.zeros_like(E), np.zeros_like(E)
    GP = np.zeros((n_paths, k17.GRID.size))
    is_house = (kinds == "house")[:, None]
    is_step = (kinds == "step")[:, None]
    for t in range(horizon):
        d = idx[:, t]
        fP = k17.GRID[np.argmax(seedP[None, :] + GP, axis=1)]
        scale = (fP / fP0)[None, :]
        adj = E - k17.TAX * np.maximum(0.0, (E - year_start) + carry)
        profit_share = np.maximum(0.0, adj - year_start) / np.maximum(E, 1e-12)
        mult = np.where(is_house, b0 + (kk - b0) * profit_share,
                        np.where(is_step, np.where(adj >= (1.0 + thr) * year_start, kk, b0), b0))
        base = mult * scale
        fH = np.minimum(base[:, :, None] * st.w_held[d][None], pcap)
        fE = np.minimum(base[:, :, None] * st.w_entry[d][None], pcap)
        notH = np.minimum(E[:, :, None] * fH, k17.LIQ_CAP * st.dv_held[d][None])
        notE = np.minimum(E[:, :, None] * fE, k17.LIQ_CAP * st.dv_entry[d][None])
        margin = (notH * st.req_held[d][None]).sum(-1)
        ms = np.where(margin > E, E / np.maximum(margin, 1e-12), 1.0)
        pnl = ms * (notH * st.u_held[d][None]).sum(-1) + (notE * st.u_entry[d][None]).sum(-1)
        n_new = (st.dv_entry[d] > 0).sum(axis=1)
        has = n_new > 0
        f_sum += np.where(has[None, :], (notE / np.maximum(E, 1e-12)[:, :, None]).sum(-1) / np.maximum(n_new, 1)[None, :], 0)
        f_cnt += has[None, :]
        E = np.maximum(E * (1.0 + st.rate_prev[d][None, :]) + pnl, 0.0)
        below = np.minimum(below, E / year_start - 1.0)
        if (t + 1) % year_len == 0 or t == horizon - 1:
            b = (E - year_start) + carry
            E = E - k17.TAX * np.maximum(b, 0.0)
            carry = np.minimum(b, 0.0)
            year_start = E.copy()
        peak = np.maximum(peak, E)
        maxdd = np.minimum(maxdd, np.where(peak > 0, E / peak - 1.0, -1.0))
        GP += st.gP[d]
    cagr = np.where(E > 0, (np.maximum(E, 1e-300) / k17.E0) ** (1.0 / years) - 1.0, -1.0)
    return {p["name"]: dict(final=E[i], cagr=cagr[i], maxdd=maxdd[i], below=below[i],
                            avg_f=f_sum[i] / np.maximum(f_cnt[i], 1)) for i, p in enumerate(pols)}


def main():
    t_all = time.time()
    adp = k20.YahooReplayAdapter(use_nasdaq_verified_bars=True, include_edgar_pit=True)
    T = adp.T
    t_tr = int(np.searchsorted(adp.dates, pd.Timestamp(k16.TRAIN_START)))
    t_oos = int(np.searchsorted(adp.dates, pd.Timestamp(k16.OOS_START)))
    cfg = k16.base_cfg()
    p = dict(open=adp.O, high=adp.H, low=adp.L, close=adp.C, volume=adp.V, raw_close=adp.RAW, dollar_vol=adp.DV,
             split_flag=adp.SPLIT)
    s = k20.a01.signals(p)
    clean = (~adp.split_window_clean) & (~adp.bad_vendor_mask) & (adp.prev_raw_vol > 100.0) & (adp.prior_bars >= 5)
    sig_all = k20.signal_outcomes(adp, s["union"] & clean, s["score"], cfg, t_lo=t_tr)
    seed_sig = sig_all[sig_all["exit_day_idx"] < t_oos]
    wf_sig = sig_all[sig_all["exit_day_idx"] >= t_oos]
    model = k20.PerBetKellyModel(T, t_oos, T, seed_sig["score"].to_numpy(), seed_sig["net_return_pct"].to_numpy(),
                                 wf_sig)
    eng_tr = adp.run_replay(cfg, start_date=k16.TRAIN_START, end_date=k16.TRAIN_END)
    eng_oos = adp.run_replay(cfg, start_date=k16.OOS_START)
    tr_df = pd.DataFrame([t.__dict__ for t in eng_tr.closed_trades])
    oos_df = pd.DataFrame([t.__dict__ for t in eng_oos.closed_trades])
    rows_tr, rows_oos = k20.position_day_rows(adp, tr_df), k20.position_day_rows(adp, oos_df)
    u_tr, u_oos = k20.daily_unit_stream(rows_tr, t_tr, t_oos), k20.daily_unit_stream(rows_oos, t_oos, T)
    f_trade, f_port = k20.walk_forward_kelly(T, t_oos, T, tr_df["net_return_pct"].to_numpy(), u_tr, oos_df, u_oos)
    haircut = np.where(f_trade > 0, f_port / np.where(f_trade > 0, f_trade, 1.0), 0.0)
    haircut[:t_oos] = np.nan
    print(f"setup {time.time() - t_all:.0f}s", flush=True)

    kw = dict(margin_cap=True, liquidity_cap_pct=k16.LIQ_CAP)
    rows, yby = [], []
    for name, kind, b0, k, thr in POLICIES:
        res = {}
        for tax in (True, False):
            pol = k20.SizingPolicy(name, kelly_series=haircut, kelly_mult=b0, bet_model=model, **kw)
            e = HouseEngine(k16.with_tax(cfg, tax), pol, adp.dates, kind, b0, k, thr)
            adp.run_replay(e.cfg, start_date=k16.OOS_START, engine=e)
            res[tax] = e
        rt, rp = res[True].summarize_performance(), res[False].summarize_performance()
        eq_t, eq_p = rt["equity_series"], rp["equity_series"]
        yrs = k16.yearly_returns(eq_p)
        start_of_year = eq_t.groupby(eq_t.index.year).transform("first")
        below = float((eq_t / start_of_year - 1.0).min())
        el = pd.DataFrame(res[True].entry_log)
        for y in yrs.index:
            sub = eq_p[eq_p.index.year == y]
            yby.append(dict(Policy=name, Year=int(y), PreTax=float(yrs[y]), InYearDD=float((sub / sub.cummax() - 1).min())))
        rows.append(dict(Policy=name, AfterTax_CAGR=rt["cagr"], MaxDD=rt["maxdd"], Below_Year_Start=below,
                         Avg_Bet=float(el["f_used"].mean()), Max_Bet=float(el["f_used"].max()),
                         Capped_10pct=float((el["f_used"] >= 0.0999).mean())))
        r = rows[-1]
        print(f"{name:42s} after-tax {r['AfterTax_CAGR']:+.1%} maxDD {r['MaxDD']:.1%} below year start "
              f"{r['Below_Year_Start']:.1%} avg bet {r['Avg_Bet']:.1%} at 10% cap {r['Capped_10pct']:.0%}", flush=True)
    hist = pd.DataFrame(rows)
    hist.to_csv(OUT / "stage22_house_money_history.csv", index=False)
    yb = pd.DataFrame(yby)
    yb.to_csv(OUT / "stage22_house_money_year_by_year.csv", index=False)

    a_now, b_now, res_now = k20.fit_edge_model(sig_all["score"].to_numpy(), sig_all["net_return_pct"].to_numpy())
    u_all = np.concatenate([u_tr, u_oos])
    h_now = float(k20.kelly_fraction(u_all[u_all != 0]) /
                  k20.kelly_fraction(np.concatenate([tr_df["net_return_pct"].to_numpy(),
                                                     oos_df["net_return_pct"].to_numpy()])))
    oos_df["score"] = s["score"][oos_df["entry_day_idx"].to_numpy(), oos_df["ticker_idx"].to_numpy()]
    weights = h_now * np.array([k20.kelly_fraction(a_now + b_now * sc + res_now) for sc in oos_df["score"]])
    slots = k18.slot_arrays_with_weights(rows_oos, weights, t_oos, T)
    z = dict(slots, r_oos=oos_df["net_return_pct"].to_numpy(), r_oos_exit_rel=oos_df["exit_day_idx"].to_numpy() - t_oos,
             rate_prev=np.concatenate([[adp.rate_daily[t_oos - 1]], adp.rate_daily[t_oos:T - 1]]))
    seedP = k17.seed_vector(u_all)
    fP0 = float(k17.GRID[np.argmax(seedP)])
    pols = [dict(name=n, kind=kd, b0=b, k=kk, thr=th) for n, kd, b, kk, th in POLICIES]
    rng = np.random.default_rng(20261022)
    idx = k17.block_paths(rng, 4000, 2520, T - t_oos)
    mean_trade = float(oos_df["net_return_pct"].mean())
    tabs = []
    for scenario, decay in (("Edge as backtested", 0.0), ("Edge halved", 0.5 * mean_trade)):
        res = simulate(idx, k18.MCStreams(z, decay), seedP, pols, years=10.0, fP0=fP0)
        for name, r in res.items():
            c, dd = r["cagr"], r["maxdd"]
            tabs.append(dict(Scenario=scenario, Policy=name, Avg_Bet=np.median(r["avg_f"]), CAGR_Median=np.median(c),
                             CAGR_P05=np.percentile(c, 5), MaxDD_Worst5=np.percentile(dd, 5),
                             Below_Start_Worst5=np.percentile(r["below"], 5), P_DD_over_40=np.mean(dd <= -0.4),
                             P_DD_over_50=np.mean(dd <= -0.5)))
    mc = pd.DataFrame(tabs)
    mc.to_csv(OUT / "stage22_house_money_forward_mc.csv", index=False)
    pd.set_option("display.width", 250)
    print("\n--- HISTORY 2019-2026 (after tax) ---")
    print(hist.round(3).to_string(index=False))
    print("\n--- YEAR BY YEAR (pre-tax return / in-year drop) ---")
    piv = yb.assign(cell=(yb.PreTax * 100).round(0).astype(int).astype(str) + " / " +
                    (yb.InYearDD * 100).round(0).astype(int).astype(str)).pivot(index="Policy", columns="Year", values="cell")
    print(piv.loc[[n for n, *_ in POLICIES]].to_string())
    print("\n--- FORWARD 10-YEAR MONTE CARLO (4000 paths, after tax) ---")
    print(mc.round(3).to_string(index=False))
    print(f"done in {time.time() - t_all:.0f}s")


if __name__ == "__main__":
    main()
