"""Stage 21: how growth and drawdown change with the Kelly fraction (no brake).

Per-bet Kelly at 1/10 ... full Kelly, walk-forward, IBKR margin + 1%-of-volume caps, with and without the live
10% cap per short. Same 2019-2026 trades and the same forward 10-year Monte Carlo (edge as backtested and halved)
as stage 20. The sweep describes the trade-off; it is not a search for a winner.
"""
from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

SCRATCH = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SCRATCH))
k20 = importlib.import_module("20_exposure_caps")
k16, k17, k18 = k20.k16, k20.k17, k20.k18
ART, OUT, NONE = k20.ART, k20.OUT, k20.NONE

FRACS = [(1 / 10, "1/10"), (1 / 8, "1/8"), (1 / 6, "1/6"), (1 / 5, "1/5"), (1 / 4, "1/4"), (1 / 3, "1/3"),
         (1 / 2, "1/2"), (2 / 3, "2/3"), (1.0, "1")]
POLICIES = [("Fixed 5%", "static", 0.05, 0.10, NONE, "ref", np.nan),
            ("Brake 20%", "perbet_ddy", 0.20, 0.10, NONE, "ref", np.nan)]
for f, lab in FRACS:
    POLICIES.append((f"{lab} Kelly", "perbet", f, NONE, NONE, "no cap", f))
    POLICIES.append((f"{lab} Kelly, 10% cap", "perbet", f, 0.10, NONE, "10% cap", f))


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
    rows = []
    for name, kind, val, pc, gc, group, frac in POLICIES:
        t0 = time.time()
        if kind == "static":
            pol = k20.SizingPolicy(name, static_pct=val, **kw)
        elif kind == "perbet_ddy":
            pol = k20.SizingPolicy(name, kelly_series=haircut, kelly_mult=1.0, bet_model=model, dd_limit=val,
                                   dd_reset_yearly=True, **kw)
        else:
            pol = k20.SizingPolicy(name, kelly_series=haircut, kelly_mult=val, bet_model=model, **kw)
        e = k20.ExposureEngine(k16.with_tax(cfg, True), pol, pc, gc)
        adp.run_replay(e.cfg, start_date=k16.OOS_START, engine=e)
        rt = e.summarize_performance()
        el = pd.DataFrame(e.entry_log)
        tr = pd.DataFrame([t.__dict__ for t in e.closed_trades])
        eq = rt["equity_series"]
        # worst single trade as a share of the account at entry
        worst_hit = float(np.min(tr["weight_at_entry"].to_numpy() * tr["net_return_pct"].to_numpy()))
        rows.append(dict(Policy=name, Group=group, Frac=frac, AfterTax_CAGR=rt["cagr"], MaxDD=rt["maxdd"],
                         Avg_Bet=float(el["f_used"].mean()), Max_Bet=float(el["f_used"].max()),
                         Margin_Capped=float((el["capped_by"] == "margin").mean()),
                         Worst_Trade_Hit=worst_hit, End_Equity=float(eq.iloc[-1])))
        r = rows[-1]
        print(f"{name:22s} after-tax {r['AfterTax_CAGR']:+.1%} maxDD {r['MaxDD']:.1%} avg/max bet "
              f"{r['Avg_Bet']:.1%}/{r['Max_Bet']:.1%} margin-capped {r['Margin_Capped']:.0%} "
              f"worst trade {r['Worst_Trade_Hit']:+.1%} ({time.time() - t0:.0f}s)", flush=True)
    hist = pd.DataFrame(rows)
    hist.to_csv(OUT / "stage21_kelly_fraction_history.csv", index=False)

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
    pols = [dict(name=n, kind=k, val=v, per_cap=pc, gross_cap=gc) for n, k, v, pc, gc, _, _ in POLICIES]
    rng = np.random.default_rng(20261022)
    idx = k17.block_paths(rng, 4000, 2520, T - t_oos)
    mean_trade = float(oos_df["net_return_pct"].mean())
    tabs = []
    for scenario, decay in (("Edge as backtested", 0.0), ("Edge halved", 0.5 * mean_trade)):
        t0 = time.time()
        res = k20.simulate(idx, k18.MCStreams(z, decay), seedP, pols, years=10.0, fP0=fP0)
        for (name, _, _, _, _, group, frac) in POLICIES:
            r = res[name]
            c, dd = r["cagr"], r["maxdd"]
            tabs.append(dict(Scenario=scenario, Policy=name, Group=group, Frac=frac, Avg_Bet=np.median(r["avg_f"]),
                             CAGR_Median=np.median(c), CAGR_P05=np.percentile(c, 5), MaxDD_Worst5=np.percentile(dd, 5),
                             P_DD_over_40=np.mean(dd <= -0.4), P_DD_over_50=np.mean(dd <= -0.5),
                             P_Loss_10y=np.mean(r["final"] < k17.E0), P_Lose_90pct=np.mean(r["final"] < 0.1 * k17.E0)))
        print(f"MC {scenario}: {time.time() - t0:.0f}s", flush=True)
    mc = pd.DataFrame(tabs)
    mc.to_csv(OUT / "stage21_kelly_fraction_forward_mc.csv", index=False)
    pd.set_option("display.width", 260)
    print("\n--- HISTORY 2019-2026 (after tax) ---")
    print(hist.round(3).to_string(index=False))
    print("\n--- FORWARD 10-YEAR MONTE CARLO (4000 paths, after tax) ---")
    print(mc.round(3).to_string(index=False))

    # chart: growth (left) and bad-case drop (right) vs the Kelly fraction
    fig, axes = plt.subplots(1, 2, figsize=(15, 5.8))
    series = [("History 2019-2026", "#111827"), ("Simulations: edge as backtested", "#16a34a"),
              ("Simulations: edge halved", "#f59e0b")]
    for group, ls, lw in (("no cap", "-", 2.4), ("10% cap", "--", 1.4)):
        h = hist[hist["Group"] == group].sort_values("Frac")
        sub = {sc: mc[(mc["Group"] == group) & (mc["Scenario"] == sc)].sort_values("Frac")
               for sc in ("Edge as backtested", "Edge halved")}
        ys_g = [h["AfterTax_CAGR"], sub["Edge as backtested"]["CAGR_Median"], sub["Edge halved"]["CAGR_Median"]]
        ys_d = [-h["MaxDD"], -sub["Edge as backtested"]["MaxDD_Worst5"], -sub["Edge halved"]["MaxDD_Worst5"]]
        xs = [h["Frac"], sub["Edge as backtested"]["Frac"], sub["Edge halved"]["Frac"]]
        for (lab, col), x, yg, yd in zip(series, xs, ys_g, ys_d):
            suffix = "" if group == "no cap" else " (live 10% cap per short)"
            axes[0].plot(x, yg * 100, ls=ls, lw=lw, color=col, marker="o", ms=4, label=lab + suffix)
            axes[1].plot(x, yd * 100, ls=ls, lw=lw, color=col, marker="o", ms=4, label=lab + suffix)
    axes[1].axhspan(30, 40, color="#fecaca", alpha=0.5, label="Your drop limit (30-40%)")
    for ax in axes:
        for f, lab in FRACS:
            if lab in ("1/6", "1/4", "1/2", "1"):
                ax.axvline(f, color="#cbd5e1", lw=0.8, zorder=0)
        ax.set_xlabel("Bet size as a fraction of the per-bet Kelly size")
        ax.set_xticks([f for f, _ in FRACS])
        ax.set_xticklabels([lab for _, lab in FRACS], fontsize=8)
        ax.grid(alpha=0.3)
    axes[0].set_title("Growth: return per year after tax\n(history; median of 4,000 ten-year simulations)")
    axes[0].set_ylabel("% per year")
    axes[1].set_title("Worst drop\n(history; worst 5% of simulations)")
    axes[1].set_ylabel("% below the peak")
    axes[0].legend(fontsize=7.5, loc="upper left")
    axes[1].legend(fontsize=7.5, loc="lower right")
    fig.tight_layout()
    fig.savefig(ART / "fig13_kelly_fraction_curve.png", dpi=125)
    print(f"saved chart; done in {time.time() - t_all:.0f}s")


if __name__ == "__main__":
    main()
