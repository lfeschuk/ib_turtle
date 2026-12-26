"""Per-bet Kelly: every new short sized from its own expected edge (research only; the live bot
keeps static sizing).

For each new bet, using only signals whose outcome was known before that day:
  - expected edge = line of past signal returns on the strategy's ranking score, evaluated at
    this bet's score (every past signal counts, traded or not, so luck in which trades we took
    doesn't drive the estimate),
  - risk = the real outcomes of those signals around that line, including gaps through the stop,
  - Kelly fraction = growth-optimal size for that distribution, recomputed for every bet,
  - scaled down for overlapping shorts (portfolio Kelly / single-trade Kelly), applied to current
    equity, with IBKR margin and 1%-of-dollar-volume caps.
Compared with static 3.5% / 5% and the pooled Kelly from 16_kelly_sizing_backtest.py, on the
2019-2026 history and in a forward 10-year Monte Carlo.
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

SCRATCH_DIR = (Path(__file__).resolve().parent)
AUDIT_DIR = (Path(__file__).resolve().parent / 'audit')
OUT = SCRATCH_DIR / "out"
ARTIFACT_DIR = (Path(__file__).resolve().parent / 'out')
sys.path.insert(0, str(SCRATCH_DIR))
sys.path.insert(0, str(AUDIT_DIR))

import a01_event_list as a01  # noqa: E402
from trading_system.adapters import YahooReplayAdapter  # noqa: E402
from trading_system.signal_universe import signal_outcomes  # noqa: E402
from trading_system.sizing import (  # noqa: E402
    PerBetKellyModel,
    SizingPolicy,
    daily_unit_stream,
    fit_edge_model,
    kelly_fraction,
    position_day_rows,
    walk_forward_kelly,
)

k16 = importlib.import_module("16_kelly_sizing_backtest")
k17 = importlib.import_module("17_kelly_forward_mc")
GRID = k17.GRID

pd.set_option("display.width", 280)
pd.set_option("display.max_columns", 40)

MULTS = [(1.0, "Full"), (0.5, "1/2"), (0.25, "1/4"), (0.125, "1/8")]
DD_LIMITS = [0.20, 0.30, 0.40]  # the user's stated drawdown tolerance is 30-40%


def slot_arrays_with_weights(rows: pd.DataFrame, weights: np.ndarray, t_lo: int, t_hi: int) -> dict:
    """Per-day padded slot arrays (held positions and new entries) plus each slot's per-bet weight."""
    out = k16.slot_arrays(rows, t_lo, t_hi)
    n_days = t_hi - t_lo
    k_h, k_e = out["u_held"].shape[1], out["u_entry"].shape[1]
    out["w_held"] = np.zeros((n_days, k_h))
    out["w_entry"] = np.zeros((n_days, k_e))
    for kind, key in (("held", "w_held"), ("entry", "w_entry")):
        sub = rows[rows["kind"] == kind]
        for day, grp in sub.groupby("day_idx"):
            d = int(day) - t_lo
            out[key][d, :len(grp)] = weights[grp["trade_id"].to_numpy()]
    return out


class MCStreams(k17.Streams):
    def __init__(self, z: dict, decay: float = 0.0):
        super().__init__(z, decay)
        self.w_held = z["w_held"]
        self.w_entry = z["w_entry"]


def simulate(idx, st, seedP, policies, capped, years, fP0, year_len=252):
    """Static, pooled-Kelly and per-bet-Kelly policies on the same bootstrap paths (after tax)."""
    n_paths, horizon = idx.shape
    kinds = np.array([k for _, k, _ in policies])
    vals = np.array([v for _, _, v in policies])[:, None]
    n_pol = len(policies)
    E = np.full((n_pol, n_paths), k17.E0)
    peak, maxdd, min_eq = E.copy(), np.zeros_like(E), E.copy()
    peak_adj = E.copy()  # peak of equity net of the tax owed, for the drawdown cushion
    year_start, carry = E.copy(), np.zeros_like(E)
    f_sum, f_cnt = np.zeros_like(E), np.zeros_like(E)
    GP = np.zeros((n_paths, GRID.size))
    is_static = (kinds == "static")[:, None]
    is_port = (kinds == "port")[:, None]
    is_dd = np.isin(kinds, ["perbet_dd", "perbet_ddy"])[:, None]
    is_reset = (kinds == "perbet_ddy")[:, None]
    is_bet = np.isin(kinds, ["perbet", "perbet_dd", "perbet_ddy"])[:, None, None]
    frozen = np.zeros_like(E)
    mult = np.where(is_dd, 1.0, vals)
    for t in range(horizon):
        d = idx[:, t]
        fP = GRID[np.argmax(seedP[None, :] + GP, axis=1)]
        adj = E - k17.TAX * np.maximum(0.0, (E - year_start) + carry)
        cushion = np.where(is_dd, np.maximum(0.0, (adj - (1.0 - vals) * peak_adj) / np.maximum(E, 1e-12)), 1.0)
        level = np.where(is_static, vals, np.where(is_port, vals * fP[None, :], mult * (fP / fP0)[None, :] * cushion))
        frozen += is_dd & (cushion <= 1e-9)
        wH = np.where(is_bet, st.w_held[d][None], 1.0)
        wE = np.where(is_bet, st.w_entry[d][None], 1.0)
        tH = (level * E)[:, :, None] * wH
        tE = (level * E)[:, :, None] * wE
        if capped:
            notH = np.minimum(tH, k17.LIQ_CAP * st.dv_held[d][None])
            margin = (notH * st.req_held[d][None]).sum(-1)
            scale = np.where(margin > E, E / np.maximum(margin, 1e-12), 1.0)
            notE = np.minimum(tE, k17.LIQ_CAP * st.dv_entry[d][None])
        else:
            notH, notE, scale = tH, tE, 1.0
        pnl = scale * (notH * st.u_held[d][None]).sum(-1) + (notE * st.u_entry[d][None]).sum(-1)
        n_new = (st.dv_entry[d] > 0).sum(axis=1)
        has_entry = n_new > 0
        f_sum += np.where(has_entry[None, :], (notE / np.maximum(E, 1e-12)[:, :, None]).sum(-1) / np.maximum(n_new, 1)[None, :], 0.0)
        f_cnt += has_entry[None, :]
        E = np.maximum(E * (1.0 + st.rate_prev[d][None, :]) + pnl, 0.0)
        if (t + 1) % year_len == 0 or t == horizon - 1:
            base = (E - year_start) + carry
            E = E - k17.TAX * np.maximum(base, 0.0)
            carry = np.minimum(base, 0.0)
            year_start = E.copy()
            peak_adj = np.where(is_reset, E, peak_adj)
        peak = np.maximum(peak, E)
        peak_adj = np.maximum(peak_adj, E - k17.TAX * np.maximum(0.0, (E - year_start) + carry))
        maxdd = np.minimum(maxdd, np.where(peak > 0, E / peak - 1.0, -1.0))
        min_eq = np.minimum(min_eq, E)
        GP += st.gP[d]
    cagr = np.where(E > 0, (np.maximum(E, 1e-300) / k17.E0) ** (1.0 / years) - 1.0, -1.0)
    return {name: dict(final=E[i], cagr=cagr[i], maxdd=maxdd[i], min_eq=min_eq[i], avg_f=f_sum[i] / np.maximum(f_cnt[i], 1),
                       frozen=frozen[i] / horizon) for i, (name, _, _) in enumerate(policies)}


def mc_table(res: dict, scenario: str) -> pd.DataFrame:
    rows = []
    for name, r in res.items():
        c, dd = r["cagr"], r["maxdd"]
        rows.append(dict(Scenario=scenario, Policy=name, Avg_size=np.median(r["avg_f"]),
                         CAGR_P05=np.percentile(c, 5), CAGR_Median=np.median(c), CAGR_P95=np.percentile(c, 95),
                         MaxDD_Median=np.median(dd), MaxDD_Worst5=np.percentile(dd, 5),
                         P_DD_over_50=np.mean(dd <= -0.5), P_Loss_10y=np.mean(r["final"] < k17.E0),
                         Days_Frozen=np.mean(r["frozen"]), P_Frozen_Over_1y=np.mean(r["frozen"] * 10 > 1.0),
                         P_Ruin=np.mean(r["min_eq"] <= 0.01 * k17.E0)))
    return pd.DataFrame(rows)


def main():
    t_all = time.time()
    adp = YahooReplayAdapter(use_nasdaq_verified_bars=True, include_edgar_pit=True)
    T = adp.T
    t_tr = int(np.searchsorted(adp.dates, pd.Timestamp(k16.TRAIN_START)))
    t_oos = int(np.searchsorted(adp.dates, pd.Timestamp(k16.OOS_START)))
    cfg = k16.base_cfg()

    # 1. Every clean-union signal replayed through the bracket rules (traded or not)
    p = dict(open=adp.O, high=adp.H, low=adp.L, close=adp.C, volume=adp.V, raw_close=adp.RAW,
             dollar_vol=adp.DV, split_flag=adp.SPLIT)
    s = a01.signals(p)
    clean = (~adp.split_window_clean) & (~adp.bad_vendor_mask) & (adp.prev_raw_vol > 100.0) & (adp.prior_bars >= 5)
    sig_all = signal_outcomes(adp, s["union"] & clean, s["score"], cfg, t_lo=t_tr)
    seed_sig = sig_all[sig_all["exit_day_idx"] < t_oos]
    wf_sig = sig_all[sig_all["exit_day_idx"] >= t_oos]
    model = PerBetKellyModel(T, t_oos, T, seed_sig["score"].to_numpy(), seed_sig["net_return_pct"].to_numpy(), wf_sig)
    print(f"signals: seed {len(seed_sig)}, walk-forward {len(wf_sig)}; adapter+signals {time.time() - t_all:.1f}s")

    # 2. Traded reference runs -> pooled Kelly and the overlap haircut (portfolio / single-trade Kelly)
    eng_tr = adp.run_replay(cfg, start_date=k16.TRAIN_START, end_date=k16.TRAIN_END)
    eng_oos = adp.run_replay(cfg, start_date=k16.OOS_START)
    tr_df = pd.DataFrame([t.__dict__ for t in eng_tr.closed_trades])
    oos_df = pd.DataFrame([t.__dict__ for t in eng_oos.closed_trades])
    rows_tr, rows_oos = position_day_rows(adp, tr_df), position_day_rows(adp, oos_df)
    u_tr, u_oos = daily_unit_stream(rows_tr, t_tr, t_oos), daily_unit_stream(rows_oos, t_oos, T)
    f_trade, f_port = walk_forward_kelly(T, t_oos, T, tr_df["net_return_pct"].to_numpy(), u_tr, oos_df, u_oos)
    haircut = np.where(f_trade > 0, f_port / np.where(f_trade > 0, f_trade, 1.0), 0.0)
    haircut[:t_oos] = np.nan

    # 3. What per-bet Kelly asked for, by year and by setup score
    oos_df["score"] = s["score"][oos_df["entry_day_idx"].to_numpy(), oos_df["ticker_idx"].to_numpy()]
    oos_df["edge"] = [model.expected_edge(t, sc) for t, sc in zip(oos_df["entry_day_idx"], oos_df["score"])]
    oos_df["kelly_bet"] = [model.fraction(t, sc) for t, sc in zip(oos_df["entry_day_idx"], oos_df["score"])]
    oos_df["haircut"] = haircut[oos_df["entry_day_idx"].to_numpy()]
    oos_df["kelly_used_full"] = oos_df["kelly_bet"] * oos_df["haircut"]
    oos_df["year"] = pd.to_datetime(oos_df["entry_date"]).dt.year
    oos_df["score_third"] = pd.qcut(oos_df["score"], 3, labels=["low score", "mid score", "high score"])
    diag_year = oos_df.groupby("year").agg(trades=("score", "size"), edge_mean=("edge", "mean"),
                                           kelly_min=("kelly_used_full", "min"), kelly_mean=("kelly_used_full", "mean"),
                                           kelly_max=("kelly_used_full", "max"), haircut=("haircut", "mean"),
                                           realized=("net_return_pct", "mean"))
    diag_score = oos_df.groupby("score_third", observed=True).agg(
        trades=("score", "size"), score_mean=("score", "mean"), edge_mean=("edge", "mean"),
        kelly_mean=("kelly_used_full", "mean"), realized_mean=("net_return_pct", "mean"),
        realized_median=("net_return_pct", "median"), stop_rate=("exit_reason", lambda x: np.mean(x == "stop")))
    print("\n--- 1. PER-BET FULL KELLY (after overlap haircut) BY YEAR ---")
    print(diag_year.round(4).to_string())
    print("\n--- 2. PER-BET KELLY BY SETUP SCORE (OOS trades) ---")
    print(diag_score.round(4).to_string())
    diag_year.to_csv(OUT / "stage18_per_bet_kelly_by_year.csv")
    diag_score.to_csv(OUT / "stage18_per_bet_kelly_by_score.csv")
    a_s, b_s, _ = fit_edge_model(seed_sig["score"].to_numpy(), seed_sig["net_return_pct"].to_numpy())
    a_f, b_f, _ = fit_edge_model(sig_all["score"].to_numpy(), sig_all["net_return_pct"].to_numpy())
    print(f"edge per score point: 2001-2018 {b_s:+.4f} (intercept {a_s:+.4f}); 2001-2026 {b_f:+.4f} (intercept {a_f:+.4f})")

    # 4. Engine runs: static, pooled Kelly (portfolio), per-bet Kelly; with and without IBKR limits
    rows, engines = [], {}
    for capped in (True, False):
        kw = dict(margin_cap=capped, liquidity_cap_pct=k16.LIQ_CAP if capped else None)
        pols = [SizingPolicy("Static 3.5%", static_pct=0.035, **kw), SizingPolicy("Static 5.0%", static_pct=0.05, **kw)]
        pols += [SizingPolicy(f"Pooled Kelly {lab}", kelly_series=f_port, kelly_mult=m, **kw) for m, lab in MULTS]
        pols += [SizingPolicy(f"Per-bet Kelly {lab}", kelly_series=haircut, kelly_mult=m, bet_model=model, **kw)
                 for m, lab in MULTS]
        pols += [SizingPolicy(f"Per-bet Kelly, max DD {int(dd * 100)}%", kelly_series=haircut, kelly_mult=1.0,
                              bet_model=model, dd_limit=dd, **kw) for dd in DD_LIMITS]
        pols += [SizingPolicy(f"Per-bet Kelly, max DD {int(dd * 100)}% yearly reset", kelly_series=haircut,
                              kelly_mult=1.0, bet_model=model, dd_limit=dd, dd_reset_yearly=True, **kw)
                 for dd in DD_LIMITS]
        for pol in pols:
            e_tax = k16.run_policy(adp, cfg, pol, tax=True)
            e_pre = k16.run_policy(adp, cfg, pol, tax=False)
            row = k16.summarize(pol.name, e_tax, e_pre)
            el = pd.DataFrame(e_tax.entry_log)
            row["Entries_Frozen"] = float((el["f_target"] <= 1e-9).mean()) if pol.dd_limit is not None else 0.0
            row["Caps"] = "IBKR margin + 1% DV" if capped else "none (theoretical)"
            rows.append(row)
            engines[(pol.name, capped)] = (e_tax, e_pre)
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "stage18_per_bet_kelly_backtest.csv", index=False)
    cols = ["Policy", "Trades", "Avg_f", "Max_f", "PreTax_CAGR", "AfterTax_CAGR", "MaxDD", "Sharpe", "MAR",
            "Worst_Year_PreTax", "Worst_Year", "Worst_Trade_Hit", "Max_Margin_Util", "Days_Margin_Over_100",
            "Pct_Margin_Capped", "Pct_Liq_Capped", "Entries_Frozen", "Ruined", "Final_Equity_AfterTax"]
    for caps in ("IBKR margin + 1% DV", "none (theoretical)"):
        print(f"\n--- 3. OOS 2019-2026, caps: {caps} ---")
        print(k16.fmt_table(df[df["Caps"] == caps][cols]).to_string(index=False))

    # 5. Year by year (with limits)
    yby = []
    for (name, capped), (e_tax, e_pre) in engines.items():
        if not capped:
            continue
        eq = e_pre.summarize_performance()["equity_series"]
        for y, r in k16.yearly_returns(eq).items():
            sub = eq[eq.index.year == y]
            yby.append(dict(Policy=name, Year=int(y), PreTax_Return=r, InYear_MaxDD=float((sub / sub.cummax() - 1).min())))
    df_y = pd.DataFrame(yby)
    df_y.to_csv(OUT / "stage18_per_bet_year_by_year.csv", index=False)
    print("\n--- 4. YEAR BY YEAR PRE-TAX RETURN (with limits) ---")
    print((df_y.pivot(index="Policy", columns="Year", values="PreTax_Return") * 100).round(1).to_string())
    print("\n--- 4b. IN-YEAR MAX DRAWDOWN ---")
    print((df_y.pivot(index="Policy", columns="Year", values="InYear_MaxDD") * 100).round(1).to_string())

    # 6. Forward Monte Carlo with today's per-bet model (fit on all 2001-2026 signals)
    a_now, b_now, res_now = fit_edge_model(sig_all["score"].to_numpy(), sig_all["net_return_pct"].to_numpy())
    h_now = float(kelly_fraction(np.concatenate([u_tr, u_oos])[np.concatenate([u_tr, u_oos]) != 0])
                  / kelly_fraction(np.concatenate([tr_df["net_return_pct"].to_numpy(), oos_df["net_return_pct"].to_numpy()])))
    k_now = np.array([kelly_fraction(a_now + b_now * sc + res_now) for sc in oos_df["score"]])
    weights = h_now * k_now
    print(f"\ntoday's per-bet model: edge = {a_now:+.4f} + {b_now:+.4f} x score; overlap haircut {h_now:.3f}; "
          f"per-bet Kelly after haircut: min {weights.min():.3f} median {np.median(weights):.3f} max {weights.max():.3f}")
    slots = slot_arrays_with_weights(rows_oos, weights, t_oos, T)
    z = dict(slots, r_oos=oos_df["net_return_pct"].to_numpy(), r_oos_exit_rel=oos_df["exit_day_idx"].to_numpy() - t_oos,
             rate_prev=np.concatenate([[adp.rate_daily[t_oos - 1]], adp.rate_daily[t_oos:T - 1]]))
    seedP = k17.seed_vector(np.concatenate([u_tr, u_oos]))
    fP0 = float(GRID[np.argmax(seedP)])
    statics = [0.02, 0.035, 0.05, 0.07, 0.10, 0.14]
    policies = [(f"Static {f * 100:.1f}%", "static", f) for f in statics]
    policies += [(f"Pooled Kelly {lab}", "port", m) for m, lab in MULTS]
    policies += [(f"Per-bet Kelly {lab}", "perbet", m) for m, lab in MULTS]
    policies += [(f"Per-bet Kelly, max DD {int(dd * 100)}%", "perbet_dd", dd) for dd in DD_LIMITS]
    policies += [(f"Per-bet Kelly, max DD {int(dd * 100)}% yearly reset", "perbet_ddy", dd) for dd in DD_LIMITS]
    rng = np.random.default_rng(20261022)
    idx = k17.block_paths(rng, 4000, 2520, T - t_oos)
    mean_trade = float(oos_df["net_return_pct"].mean())
    tables, results = [], {}
    for scenario, decay in (("Edge as backtested", 0.0), ("Edge halved", 0.5 * mean_trade)):
        st = MCStreams(z, decay)
        res = simulate(idx, st, seedP, policies, capped=True, years=10.0, fP0=fP0)
        results[scenario] = res
        tables.append(mc_table(res, scenario))
    df_mc = pd.concat(tables, ignore_index=True)
    df_mc.to_csv(OUT / "stage18_per_bet_forward_mc.csv", index=False)
    for scenario in df_mc["Scenario"].unique():
        sub = df_mc[df_mc["Scenario"] == scenario].drop(columns="Scenario").copy()
        for c in sub.columns[1:]:
            sub[c] = (sub[c] * 100).map(lambda v: f"{v:+.1f}%" if c.startswith(("CAGR", "MaxDD")) else f"{v:.1f}%")
        print(f"\n--- 5. FORWARD 10-YEAR MONTE CARLO (4000 paths, IBKR limits, after tax): {scenario} ---")
        print(sub.to_string(index=False))

    make_frontier_chart(df, df_mc)
    print(f"\ndone in {time.time() - t_all:.1f}s")


def make_frontier_chart(df: pd.DataFrame, df_mc: pd.DataFrame) -> None:
    curve = pd.read_csv(OUT / "stage16_kelly_curve_hindsight.csv")
    curve = curve[curve["capped"] & (curve["fraction"] <= 0.30)]
    fig, axes = plt.subplots(1, 3, figsize=(20, 6.2))
    ax = axes[0]
    ax.plot(-curve["maxdd"] * 100, curve["after_tax_cagr"] * 100, color="black", lw=1.5, label="fixed size 0.5%-30% (same trades)")
    hist = df[df["Caps"] == "IBKR margin + 1% DV"]
    styles = {"Static": ("s", "black"), "Pooled": ("o", "#1f77b4"), "Per-bet": ("D", "#d62728"),
              "DD": ("*", "#2ca02c")}
    for _, r in hist.iterrows():
        key = "DD" if "max DD" in r["Policy"] else r["Policy"].split()[0]
        mk, col = styles[key]
        ax.scatter(-r["MaxDD"] * 100, r["AfterTax_CAGR"] * 100, marker=mk, color=col, s=90 if key == "DD" else 55, zorder=3)
        ax.annotate(r["Policy"].replace(" Kelly", "").replace(", max DD", " DD").replace(" yearly reset", " (yr)"), (-r["MaxDD"] * 100, r["AfterTax_CAGR"] * 100), fontsize=7,
                    xytext=(4, -9), textcoords="offset points")
    ax.set_xlabel("Max drawdown 2019-2026 (%)")
    ax.set_ylabel("After-tax CAGR 2019-2026 (%)")
    ax.set_title("History: return vs. drawdown (IBKR limits)")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8, loc="upper left")
    for ax, scenario in zip(axes[1:], ("Edge as backtested", "Edge halved")):
        sub = df_mc[df_mc["Scenario"] == scenario]
        st = sub[sub["Policy"].str.startswith("Static")]
        ax.plot(-st["MaxDD_Worst5"] * 100, st["CAGR_Median"] * 100, "-s", color="black", label="fixed size 2%-14%")
        for _, r in sub.iterrows():
            key = "DD" if "max DD" in r["Policy"] else r["Policy"].split()[0]
            mk, col = styles[key]
            ax.scatter(-r["MaxDD_Worst5"] * 100, r["CAGR_Median"] * 100, marker=mk, color=col, s=90 if key == "DD" else 55, zorder=3)
            ax.annotate(r["Policy"].replace(" Kelly", "").replace(", max DD", " DD").replace(" yearly reset", " (yr)"), (-r["MaxDD_Worst5"] * 100, r["CAGR_Median"] * 100), fontsize=7,
                        xytext=(4, -9), textcoords="offset points")
        ax.set_xlabel("Worst-5% max drawdown over 10 years (%)")
        ax.set_ylabel("Median 10-year after-tax CAGR (%)")
        ax.set_title(f"Forward Monte Carlo: {scenario.lower()}")
        ax.grid(alpha=0.3)
        ax.legend(fontsize=8, loc="upper left")
    fig.tight_layout()
    fig.savefig(OUT / "fig7_kelly_frontier.png", dpi=130)
    fig.savefig(ARTIFACT_DIR / "fig7_kelly_frontier.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
