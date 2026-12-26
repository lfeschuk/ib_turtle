"""Stage 19: sizing without the drawdown brake - a 1% floor and a quick win ladder back to full size.

Rule (as the user specified it, parameters fixed before looking at results):
  * normal: every new short gets 1/5 of its own per-bet Kelly size (what the brake bets at a fresh peak);
  * if the tax-adjusted account falls 20% below its high (since the last re-arm), switch to defensive;
  * defensive: every new short is max(1%, level/steps x normal size); each winning trade moves the ladder up
    one step, each losing trade one step down (never below the 1% floor);
  * after `steps` net wins (or a new account high) go back to normal; the 20% trigger then counts from there.
`steps` = 3 is the default ("a few wins"); 2 and 4 are shown only as a sensitivity check, not to pick a winner.

Compared on the same 2019-2026 trades (walk-forward per-bet Kelly, IBKR margin + 1%-of-volume caps, the live 10%
cap per short) with fixed 3.5% / 5%, the 20% brake (yearly reset), and constant 1/5 per-bet Kelly (no drawdown
control at all), plus the forward 10-year Monte Carlo with the edge as backtested and halved.
"""
from __future__ import annotations

import importlib
import math
import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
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

CAP = 0.10        # live bot: at most 10% of the account per short
MIN_BET = 0.01    # the user's floor
LIMIT = 0.20      # the user's trigger
NORMAL_MULT = 0.2  # 1/5 per-bet Kelly = what the 20% brake bets at a fresh peak


class CappedEngine(SizedTradingEngine):
    def position_notional(self, sig, day_idx, cur_eq):
        return min(super().position_notional(sig, day_idx, cur_eq), CAP * cur_eq)


class LadderEngine(SizedTradingEngine):
    """1/5 per-bet Kelly; 1% floor after a 20% drop; win ladder back to full size."""

    def __init__(self, cfg, policy, steps: int):
        super().__init__(cfg, policy)
        self.steps = steps
        self.defensive = False
        self.level = 0
        self.ref = self.current_equity()
        self._seen = 0
        self.n_trigger = self.n_rearm = self.n_newhigh = 0
        self.mode_log: list[tuple] = []

    def _update(self, adj: float) -> None:
        while self._seen < len(self.closed_trades):
            tr = self.closed_trades[self._seen]
            self._seen += 1
            if self.defensive:
                self.level = min(self.steps, self.level + 1) if tr.net_return_pct > 0 else max(0, self.level - 1)
                if self.level >= self.steps:
                    self.defensive, self.level, self.ref = False, 0, adj
                    self.n_rearm += 1
        if not self.defensive:
            self.ref = max(self.ref, adj)
            if adj <= (1.0 - LIMIT) * self.ref:
                self.defensive, self.level = True, 0
                self.n_trigger += 1
        elif adj >= self.ref:
            self.defensive, self.level = False, 0
            self.n_newhigh += 1

    def position_notional(self, sig, day_idx, cur_eq):
        self._update(cur_eq - self.tax_liability())
        base = max(0.0, self.policy.target_fraction(day_idx, sig))          # 1/5 per-bet Kelly
        f_target = max(MIN_BET, base * self.level / self.steps) if self.defensive else base
        notional = min(f_target * cur_eq, CAP * cur_eq)
        capped_by = "none"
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
        self.entry_log.append(dict(day_idx=day_idx, ticker=sig.ticker, price=sig.ref_close, dollar_vol=sig.dollar_vol,
                                   equity=cur_eq, f_target=f_target, f_used=notional / cur_eq, notional=notional,
                                   capped_by=capped_by, defensive=self.defensive, level=self.level))
        return notional

    def on_market_day(self, *args, **kwargs):
        snap = super().on_market_day(*args, **kwargs)
        self._update(snap.total_equity - self.tax_liability())
        self.mode_log.append((snap.date, self.defensive, self.level))
        return snap


def simulate(idx, st, seedP, policies, years, fP0, exits, year_len=252):
    """Stage-18 Monte Carlo plus the ladder rule (kind "ladder", value = steps). Held positions are re-sized
    daily to the current rule (the same simplification the stage-18 study used for the brake)."""
    n_paths, horizon = idx.shape
    kinds = np.array([k for _, k, _ in policies])
    vals = np.array([v for _, _, v in policies], dtype=float)[:, None]
    E = np.full((len(policies), n_paths), k17.E0)
    peak, maxdd, min_eq = E.copy(), np.zeros_like(E), E.copy()
    peak_adj, year_start, carry = E.copy(), E.copy(), np.zeros_like(E)
    f_sum, f_cnt, def_days = np.zeros_like(E), np.zeros_like(E), np.zeros_like(E)
    GP = np.zeros((n_paths, k17.GRID.size))
    is_static = (kinds == "static")[:, None]
    is_ddy = (kinds == "perbet_ddy")[:, None]
    is_lad = (kinds == "ladder")[:, None]
    is_bet = np.isin(kinds, ["perbet", "perbet_ddy", "ladder"])[:, None, None]
    steps = np.where(is_lad, vals, 1.0) * np.ones_like(E)
    ref, level = E.copy(), np.zeros_like(E)
    defensive = np.zeros(E.shape, dtype=bool)
    for t in range(horizon):
        d = idx[:, t]
        fP = k17.GRID[np.argmax(seedP[None, :] + GP, axis=1)]
        scale = (fP / fP0)[None, :]
        adj = E - k17.TAX * np.maximum(0.0, (E - year_start) + carry)
        cushion = np.maximum(0.0, (adj - (1.0 - vals) * peak_adj) / np.maximum(E, 1e-12))
        base = np.where(is_static, vals, np.where(is_ddy, scale * cushion, np.where(is_lad, NORMAL_MULT * scale,
                                                                                   vals * scale)))
        wH = np.where(is_bet, st.w_held[d][None], 1.0)
        wE = np.where(is_bet, st.w_entry[d][None], 1.0)
        fH, fE = base[:, :, None] * wH, base[:, :, None] * wE
        lad_def = (is_lad & defensive)[:, :, None]
        ratio = (level / steps)[:, :, None]
        fH = np.where(lad_def, np.maximum(MIN_BET, ratio * fH), fH)
        fE = np.where(lad_def, np.maximum(MIN_BET, ratio * fE), fE)
        tH, tE = E[:, :, None] * fH, E[:, :, None] * fE
        notH = np.minimum(tH, k17.LIQ_CAP * st.dv_held[d][None])
        margin = (notH * st.req_held[d][None]).sum(-1)
        scl = np.where(margin > E, E / np.maximum(margin, 1e-12), 1.0)
        notE = np.minimum(tE, k17.LIQ_CAP * st.dv_entry[d][None])
        pnl = scl * (notH * st.u_held[d][None]).sum(-1) + (notE * st.u_entry[d][None]).sum(-1)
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
        adj_now = E - k17.TAX * np.maximum(0.0, (E - year_start) + carry)
        peak_adj = np.maximum(peak_adj, adj_now)
        maxdd = np.minimum(maxdd, np.where(peak > 0, E / peak - 1.0, -1.0))
        min_eq = np.minimum(min_eq, E)
        R = exits[d]
        for j in range(R.shape[1]):
            r = R[:, j][None, :]
            upd = is_lad & defensive & ~np.isnan(r)
            level = np.where(upd, np.clip(level + np.where(r > 0, 1.0, -1.0), 0.0, steps), level)
            rearm = upd & (level >= steps)
            defensive &= ~rearm
            ref = np.where(rearm, adj_now, ref)
            level = np.where(rearm, 0.0, level)
        normal = is_lad & ~defensive
        ref = np.where(normal, np.maximum(ref, adj_now), ref)
        trig = normal & (adj_now <= (1.0 - LIMIT) * ref)
        defensive |= trig
        level = np.where(trig, 0.0, level)
        defensive &= ~(is_lad & defensive & (adj_now >= ref))
        def_days += defensive
        GP += st.gP[d]
    cagr = np.where(E > 0, (np.maximum(E, 1e-300) / k17.E0) ** (1.0 / years) - 1.0, -1.0)
    return {name: dict(final=E[i], cagr=cagr[i], maxdd=maxdd[i], min_eq=min_eq[i], avg_f=f_sum[i] / np.maximum(f_cnt[i], 1),
                       defensive=def_days[i] / horizon) for i, (name, _, _) in enumerate(policies)}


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

    # ---------------------------------------------------------------- 1. history 2019-2026
    kw = dict(margin_cap=True, liquidity_cap_pct=k16.LIQ_CAP)
    per_bet = dict(kelly_series=haircut, bet_model=model, **kw)
    specs = [
        ("Fixed 3.5%", lambda c: SizedTradingEngine(c, SizingPolicy("s35", static_pct=0.035, **kw))),
        ("Fixed 5%", lambda c: SizedTradingEngine(c, SizingPolicy("s5", static_pct=0.05, **kw))),
        ("Brake 20% (yearly reset)", lambda c: CappedEngine(c, SizingPolicy("b", kelly_mult=1.0, dd_limit=0.20,
                                                                            dd_reset_yearly=True, **per_bet))),
        ("1/5 per-bet Kelly, no brake", lambda c: CappedEngine(c, SizingPolicy("k5", kelly_mult=NORMAL_MULT, **per_bet))),
        ("New rule, 3-win ladder", lambda c: LadderEngine(c, SizingPolicy("l3", kelly_mult=NORMAL_MULT, **per_bet), 3)),
        ("New rule, 2-win ladder", lambda c: LadderEngine(c, SizingPolicy("l2", kelly_mult=NORMAL_MULT, **per_bet), 2)),
        ("New rule, 4-win ladder", lambda c: LadderEngine(c, SizingPolicy("l4", kelly_mult=NORMAL_MULT, **per_bet), 4)),
    ]
    rows, yby, curves, extra = [], [], {}, {}
    for name, make in specs:
        engs = {}
        for tax in (True, False):
            c = k16.with_tax(cfg, tax)
            e = make(c)
            adp.run_replay(c, start_date=k16.OOS_START, engine=e)
            engs[tax] = e
        e_tax, e_pre = engs[True], engs[False]
        rt, rp = e_tax.summarize_performance(), e_pre.summarize_performance()
        el = pd.DataFrame(e_tax.entry_log)
        eq = rp["equity_series"]
        curves[name] = eq
        yrs = k16.yearly_returns(eq)
        for y, r in yrs.items():
            sub = eq[eq.index.year == y]
            yby.append(dict(Policy=name, Year=int(y), PreTax_Return=r, InYear_MaxDD=float((sub / sub.cummax() - 1).min())))
        row = dict(Policy=name, AfterTax_CAGR=rt["cagr"], PreTax_CAGR=rp["cagr"], MaxDD_AfterTax=rt["maxdd"],
                   Sharpe=rt["sharpe"], Worst_Year_PreTax=float(yrs.min()), Worst_Year=int(yrs.idxmin()),
                   Y2026=float(yrs.get(2026, np.nan)), Avg_Bet=float(np.minimum(el["f_used"], CAP).mean()))
        if isinstance(e_tax, LadderEngine):
            ml = pd.DataFrame(e_tax.mode_log, columns=["date", "defensive", "level"])
            row.update(Days_Defensive=float(ml["defensive"].mean()), Triggers=e_tax.n_trigger, Rearms=e_tax.n_rearm,
                       NewHigh_Exits=e_tax.n_newhigh)
            extra[name] = (ml, el)
        rows.append(row)
        print(f"{name:30s} after-tax {row['AfterTax_CAGR']:+.1%}  maxDD {row['MaxDD_AfterTax']:.1%}  "
              f"2026 {row['Y2026']:+.1%}  avg bet {row['Avg_Bet']:.1%}")
    hist = pd.DataFrame(rows)
    hist.to_csv(OUT / "stage19_recovery_sizing_history.csv", index=False)
    df_y = pd.DataFrame(yby)
    df_y.to_csv(OUT / "stage19_recovery_sizing_year_by_year.csv", index=False)
    pd.set_option("display.width", 250)
    print("\n--- HISTORY 2019-2026 (IBKR caps + live 10% cap) ---")
    print(hist.round(3).to_string(index=False))
    print("\n--- YEAR BY YEAR PRE-TAX ---")
    print((df_y.pivot(index="Policy", columns="Year", values="PreTax_Return") * 100).round(1).to_string())
    print("\n--- IN-YEAR MAX DRAWDOWN ---")
    print((df_y.pivot(index="Policy", columns="Year", values="InYear_MaxDD") * 100).round(1).to_string())
    for name, (ml, el) in extra.items():
        spells = ml["defensive"].astype(int).diff().fillna(0)
        starts = ml.loc[spells == 1, "date"].dt.date.tolist()
        ends = ml.loc[spells == -1, "date"].dt.date.tolist()
        print(f"{name}: defensive spells start {starts} end {ends}")

    # ---------------------------------------------------------------- 2. forward 10-year Monte Carlo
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
    n_days = T - t_oos
    exit_rel = z["r_oos_exit_rel"].astype(int)
    kx = int(np.bincount(exit_rel, minlength=n_days).max())
    policies = [("Fixed 3.5%", "static", 0.035), ("Fixed 5%", "static", 0.05),
                ("Brake 20% (yearly reset)", "perbet_ddy", 0.20), ("1/5 per-bet Kelly, no brake", "perbet", NORMAL_MULT),
                ("New rule, 3-win ladder", "ladder", 3), ("New rule, 2-win ladder", "ladder", 2),
                ("New rule, 4-win ladder", "ladder", 4)]
    rng = np.random.default_rng(20261022)
    idx = k17.block_paths(rng, 4000, 2520, n_days)
    mean_trade = float(oos_df["net_return_pct"].mean())
    tables = []
    for scenario, decay in (("Edge as backtested", 0.0), ("Edge halved", 0.5 * mean_trade)):
        exits = np.full((n_days, kx), np.nan)
        fill = np.zeros(n_days, dtype=int)
        for r, dd in zip(z["r_oos"] - decay, exit_rel):
            exits[dd, fill[dd]] = r
            fill[dd] += 1
        st = k18.MCStreams(z, decay)
        res = simulate(idx, st, seedP, policies, years=10.0, fP0=fP0, exits=exits)
        for name, r in res.items():
            c, dd = r["cagr"], r["maxdd"]
            tables.append(dict(Scenario=scenario, Policy=name, Avg_Bet=np.median(r["avg_f"]),
                               CAGR_P05=np.percentile(c, 5), CAGR_Median=np.median(c), CAGR_P95=np.percentile(c, 95),
                               MaxDD_Median=np.median(dd), MaxDD_Worst5=np.percentile(dd, 5),
                               P_DD_over_40=np.mean(dd <= -0.4), P_DD_over_50=np.mean(dd <= -0.5),
                               P_Loss_10y=np.mean(r["final"] < k17.E0), Days_Defensive=np.mean(r["defensive"])))
    mc = pd.DataFrame(tables)
    mc.to_csv(OUT / "stage19_recovery_sizing_forward_mc.csv", index=False)
    print("\n--- FORWARD 10-YEAR MONTE CARLO (4000 paths, after tax) ---")
    print(mc.round(3).to_string(index=False))

    # ---------------------------------------------------------------- 3. chart
    fig, axes = plt.subplots(1, 3, figsize=(20, 5.8))
    colors = {"Fixed 5%": "#2563eb", "Brake 20% (yearly reset)": "#16a34a", "1/5 per-bet Kelly, no brake": "#9333ea",
              "New rule, 3-win ladder": "#ea580c"}
    ax = axes[0]
    for name, c in colors.items():
        ax.plot(curves[name].index, curves[name] / 1000, color=c, lw=1.7, label=name)
    ml, _ = extra["New rule, 3-win ladder"]
    dfn = ml.set_index("date")["defensive"]
    ax.fill_between(dfn.index, 0, 1, where=dfn.values, transform=ax.get_xaxis_transform(), color="#ea580c", alpha=0.12,
                    label="New rule in defensive mode")
    ax.set_yscale("log")
    ax.set_title("2019-2026, before tax (log scale)")
    ax.set_ylabel("Account ($ thousands)")
    ax.legend(fontsize=8, loc="upper left")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax.grid(alpha=0.3, which="both")
    ax = axes[1]
    for name, c in colors.items():
        e = curves[name]
        base = e[e.index < "2026-01-01"].iloc[-1]
        seg = e[e.index >= "2026-01-01"] / base - 1
        ax.plot(seg.index, seg * 100, color=c, lw=1.8, label=f"{name} ({seg.iloc[-1]:+.1%})")
    ax.axhline(0, color="black", lw=0.8)
    ax.set_title("2026 so far (this rule was designed after seeing 2026)")
    ax.set_ylabel("Return since Jan 1 (%)")
    ax.legend(fontsize=8, loc="lower left")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    ax.grid(alpha=0.3)
    ax = axes[2]
    for scen, mk in (("Edge as backtested", "o"), ("Edge halved", "s")):
        sub = mc[(mc["Scenario"] == scen) & mc["Policy"].isin(list(colors) + ["Fixed 3.5%"])]
        for r in sub.itertuples():
            ax.scatter(-r.MaxDD_Worst5 * 100, r.CAGR_Median * 100, marker=mk, s=60,
                       color=colors.get(r.Policy, "#64748b"))
            ax.annotate(f"{r.Policy.split(',')[0]}", (-r.MaxDD_Worst5 * 100, r.CAGR_Median * 100), fontsize=7,
                        xytext=(4, 2), textcoords="offset points")
    ax.set_xlabel("Bad-case drop over 10 years (worst 5% of paths, %)")
    ax.set_ylabel("Typical yearly return after tax (median, %)")
    ax.set_title("10-year simulations: circles = edge as backtested, squares = edge halved")
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(ART / "fig10_recovery_sizing.png", dpi=125)
    print(f"saved chart; done in {time.time() - t_all:.0f}s")


if __name__ == "__main__":
    main()
