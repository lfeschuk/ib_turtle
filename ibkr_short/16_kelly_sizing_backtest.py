"""Kelly vs. static position sizing for the small-cap gap-short system (research only; the live
bot keeps its static sizing).

1. Static reference runs per dataset: train 2001-2018 (Kelly seed) and OOS 2019-2026.
2. Rebuild each trade's daily P&L per $1 (checked against the engine) -> daily unit stream.
3. Kelly estimates: full-sample (hindsight, context only) and walk-forward (causal).
4. Hindsight Kelly curve: static fraction sweep through the engine (illustration, not a selection).
5. Walk-forward Kelly (1, 1/2, 1/4, 1/8; portfolio and per-trade estimators) vs. static 3.5% / 5%,
   with and without IBKR margin + liquidity caps, plus year by year.
6. Model risk: Kelly estimated on IBKR-cost trades but executed with harsher costs.
Saves the daily streams used by the forward Monte Carlo (17_kelly_forward_mc.py).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

SCRATCH_DIR = (Path(__file__).resolve().parent)
OUT = SCRATCH_DIR / "out"
ARTIFACT_DIR = (Path(__file__).resolve().parent / 'out')
sys.path.insert(0, str(SCRATCH_DIR))

from trading_system.adapters import YahooReplayAdapter  # noqa: E402
from trading_system.models import EngineConfig  # noqa: E402
from trading_system.sizing import (  # noqa: E402
    SizedTradingEngine,
    SizingPolicy,
    classic_kelly_formula,
    daily_unit_stream,
    kelly_fraction,
    position_day_rows,
    walk_forward_kelly,
)

pd.set_option("display.width", 280)
pd.set_option("display.max_columns", 40)

TRAIN_START, TRAIN_END, OOS_START = "2001-01-01", "2018-12-31", "2019-01-01"
LIQ_CAP = 0.01  # max 1% of the entry day's dollar volume per position
KELLY_MULTS = [(1.0, "Full"), (0.5, "1/2"), (0.25, "1/4"), (0.125, "1/8")]
INITIAL = 100_000.0


def base_cfg(**kw) -> EngineConfig:
    d = dict(pos_pct=0.035, locate_fee_pct=0.0, borrow_annual=1.50, slip_per_side=0.005, tax_rate=0.25,
             enforce_clean_data=True, enforce_whale_gate=False)
    d.update(kw)
    return EngineConfig(**d)


DATASETS = {
    "A": ("Clean union, IBKR costs (150%/yr borrow, 0.5% slip)", base_cfg()),
    "B": ("Clean union, harsh costs (150%/yr borrow, 1.0% slip)", base_cfg(slip_per_side=0.010)),
    "C": ("Clean union + whale gate, IBKR costs", base_cfg(enforce_whale_gate=True)),
}


def with_tax(cfg: EngineConfig, tax: bool) -> EngineConfig:
    return EngineConfig(**{**cfg.__dict__, "tax_rate": 0.25 if tax else 0.0})


def run_policy(adp: YahooReplayAdapter, cfg: EngineConfig, policy: SizingPolicy, tax: bool) -> SizedTradingEngine:
    c = with_tax(cfg, tax)
    eng = SizedTradingEngine(c, policy)
    adp.run_replay(c, start_date=OOS_START, engine=eng)
    return eng


def yearly_returns(eq: pd.Series) -> pd.Series:
    yr_end = eq.groupby(eq.index.year).last()
    prev = yr_end.shift(1).fillna(INITIAL)
    return yr_end / prev - 1.0


def summarize(name: str, eng_tax: SizedTradingEngine, eng_pre: SizedTradingEngine) -> dict:
    rt, rp = eng_tax.summarize_performance(), eng_pre.summarize_performance()
    el, dl = pd.DataFrame(eng_tax.entry_log), pd.DataFrame(eng_tax.daily_log)
    tr = rt["trades_df"]
    yr_pre = yearly_returns(rp["equity_series"])
    eq = rt["equity_series"]
    return dict(
        Policy=name,
        Trades=rt["n_trades"],
        Avg_f=el["f_used"].mean(),
        Max_f=el["f_used"].max(),
        PreTax_CAGR=rp["cagr"],
        AfterTax_CAGR=rt["cagr"],
        MaxDD=rt["maxdd"],
        Sharpe=rt["sharpe"],
        MAR=rt["cagr"] / abs(rt["maxdd"]) if rt["maxdd"] < 0 else np.nan,
        Worst_Year_PreTax=yr_pre.min(),
        Worst_Year=int(yr_pre.idxmin()),
        Worst_Trade_Hit=float((tr["net_return_pct"] * tr["weight_at_entry"]).min()) if len(tr) else np.nan,
        Max_Gross_Short=dl["gross_short"].max(),
        Max_Margin_Util=dl["margin_util"].replace(np.inf, np.nan).max(),
        Days_Margin_Over_100=int((dl["margin_util"] > 1.0).sum()),
        Pct_Margin_Capped=(el["capped_by"] == "margin").mean(),
        Pct_Liq_Capped=(el["capped_by"] == "liquidity").mean(),
        Ruined=bool(eq.min() <= 0.01 * INITIAL),
        Final_Equity_AfterTax=rt["final_equity"],
    )


def fmt_table(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for c in ["Avg_f", "Max_f", "PreTax_CAGR", "AfterTax_CAGR", "MaxDD", "Worst_Year_PreTax", "Worst_Trade_Hit",
              "Max_Gross_Short", "Max_Margin_Util", "Pct_Margin_Capped", "Pct_Liq_Capped"]:
        if c in out:
            out[c] = (out[c] * 100).map(lambda v: f"{v:+.1f}%" if c in ("PreTax_CAGR", "AfterTax_CAGR", "MaxDD", "Worst_Year_PreTax", "Worst_Trade_Hit") else f"{v:.1f}%")
    for c in ["Sharpe", "MAR"]:
        if c in out:
            out[c] = out[c].map(lambda v: f"{v:.2f}")
    if "Final_Equity_AfterTax" in out:
        out["Final_Equity_AfterTax"] = out["Final_Equity_AfterTax"].map(lambda v: f"${v:,.0f}")
    return out


def build_policies(f_trade: np.ndarray, f_port: np.ndarray, capped: bool) -> list[SizingPolicy]:
    kw = dict(margin_cap=capped, liquidity_cap_pct=LIQ_CAP if capped else None)
    pols = [SizingPolicy("Static 3.5%", static_pct=0.035, **kw), SizingPolicy("Static 5.0%", static_pct=0.05, **kw)]
    for m, lab in KELLY_MULTS:
        pols.append(SizingPolicy(f"Kelly {lab} (portfolio)", kelly_series=f_port, kelly_mult=m, **kw))
    for m, lab in KELLY_MULTS:
        pols.append(SizingPolicy(f"Kelly {lab} (per-trade)", kelly_series=f_trade, kelly_mult=m, **kw))
    return pols


def slot_arrays(rows: pd.DataFrame, t_lo: int, t_hi: int) -> dict[str, np.ndarray]:
    """Per-day padded arrays (held positions and new entries) for the forward Monte Carlo."""
    n_days = t_hi - t_lo
    held = rows[rows["kind"] == "held"]
    entry = rows[rows["kind"] == "entry"]
    k_h = int(held.groupby("day_idx").size().max())
    k_e = int(entry.groupby("day_idx").size().max())
    out = {name: np.zeros((n_days, k), dtype=np.float64) for name, k in
           [("u_held", k_h), ("req_held", k_h), ("dv_held", k_h), ("u_entry", k_e), ("dv_entry", k_e)]}
    out["n_entries"] = np.zeros(n_days, dtype=np.float64)
    for (day, grp) in held.groupby("day_idx"):
        d = int(day) - t_lo
        n = len(grp)
        out["u_held"][d, :n] = grp["u"].to_numpy()
        out["req_held"][d, :n] = grp["req"].to_numpy()
        out["dv_held"][d, :n] = grp["dv"].to_numpy()
    for (day, grp) in entry.groupby("day_idx"):
        d = int(day) - t_lo
        n = len(grp)
        out["u_entry"][d, :n] = grp["u"].to_numpy()
        out["dv_entry"][d, :n] = grp["dv"].to_numpy()
        out["n_entries"][d] = n
    return out


def main():
    t_all = time.time()
    adp = YahooReplayAdapter(use_nasdaq_verified_bars=True, include_edgar_pit=True)
    t_tr = int(np.searchsorted(adp.dates, pd.Timestamp(TRAIN_START)))
    t_oos = int(np.searchsorted(adp.dates, pd.Timestamp(OOS_START)))
    T = adp.T
    print(f"adapter ready in {time.time() - t_all:.1f}s; OOS days {T - t_oos}")

    ds_data: dict[str, dict] = {}
    est_rows = []
    for key, (label, cfg) in DATASETS.items():
        eng_tr = adp.run_replay(cfg, start_date=TRAIN_START, end_date=TRAIN_END)
        eng_oos = adp.run_replay(cfg, start_date=OOS_START)
        tr_df = pd.DataFrame([t.__dict__ for t in eng_tr.closed_trades])
        oos_df = pd.DataFrame([t.__dict__ for t in eng_oos.closed_trades])
        rows_tr, rows_oos = position_day_rows(adp, tr_df), position_day_rows(adp, oos_df)
        u_tr = daily_unit_stream(rows_tr, t_tr, t_oos)
        u_oos = daily_unit_stream(rows_oos, t_oos, T)
        f_trade, f_port = walk_forward_kelly(T, t_oos, T, tr_df["net_return_pct"].to_numpy(), u_tr, oos_df, u_oos)
        ds_data[key] = dict(label=label, cfg=cfg, tr_df=tr_df, oos_df=oos_df, rows_oos=rows_oos, u_tr=u_tr,
                            u_oos=u_oos, f_trade=f_trade, f_port=f_port)

        r_all = np.concatenate([tr_df["net_return_pct"].to_numpy(), oos_df["net_return_pct"].to_numpy()])
        u_all = np.concatenate([u_tr, u_oos])
        k_port_full = kelly_fraction(u_all[u_all != 0])
        est_rows.append(dict(
            Dataset=key,
            Trades_2001_2026=len(r_all),
            Mean_Trade=r_all.mean(),
            Worst_Trade=r_all.min(),
            Worst_Day_Unit=u_all.min(),
            Classic_Formula=classic_kelly_formula(r_all),
            Kelly_PerTrade=kelly_fraction(r_all),
            Kelly_Portfolio=k_port_full,
            Static35_as_Kelly_Mult=0.035 / k_port_full,
            Static50_as_Kelly_Mult=0.05 / k_port_full,
            WF_Port_Min=np.nanmin(f_port), WF_Port_Max=np.nanmax(f_port),
            WF_Trade_Min=np.nanmin(f_trade), WF_Trade_Max=np.nanmax(f_trade),
        ))

    df_est = pd.DataFrame(est_rows)
    print("\n--- 1. KELLY ESTIMATES (full sample 2001-2026 = hindsight; WF = walk-forward range over 2019-2026) ---")
    print(df_est.round(4).to_string(index=False))
    df_est.to_csv(OUT / "stage16_kelly_estimates.csv", index=False)

    a = ds_data["A"]
    wf = pd.DataFrame({"f_trade": a["f_trade"][t_oos:], "f_port": a["f_port"][t_oos:]}, index=adp.dates[t_oos:])
    wf_year = wf.groupby(wf.index.year).agg(["first", "min", "max", "last"]).round(4)
    print("\n--- 2. WALK-FORWARD KELLY ESTIMATE BY YEAR (dataset A) ---")
    print(wf_year.to_string())
    wf.to_csv(OUT / "stage16_kelly_walkforward_series_A.csv")

    # 3. Hindsight Kelly curve (static fractions), dataset A
    fracs = np.round(np.arange(0.005, 0.5001, 0.005), 4)
    curve_rows = []
    for capped in (False, True):
        for f in fracs:
            pol = SizingPolicy(f"Static {f:.3f}", static_pct=float(f), margin_cap=capped,
                               liquidity_cap_pct=LIQ_CAP if capped else None)
            e_tax = run_policy(adp, a["cfg"], pol, tax=True)
            e_pre = run_policy(adp, a["cfg"], pol, tax=False)
            rt, rp = e_tax.summarize_performance(), e_pre.summarize_performance()
            curve_rows.append(dict(capped=capped, fraction=f, pre_tax_cagr=rp["cagr"], after_tax_cagr=rt["cagr"],
                                   maxdd=rt["maxdd"], maxdd_pre=rp["maxdd"], sharpe=rt["sharpe"]))
    df_curve = pd.DataFrame(curve_rows)
    df_curve.to_csv(OUT / "stage16_kelly_curve_hindsight.csv", index=False)
    pk = df_curve.loc[df_curve.groupby("capped")["pre_tax_cagr"].idxmax()]
    print("\n--- 3. HINDSIGHT GROWTH-OPTIMAL STATIC FRACTION (dataset A, illustration only) ---")
    print(pk.round(4).to_string(index=False))
    print(df_curve[df_curve["fraction"].isin([0.01, 0.02, 0.035, 0.05, 0.075, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5])]
          .round(4).to_string(index=False))

    # 4. Walk-forward Kelly vs static, every dataset, capped and uncapped
    main_rows = []
    engines_A: dict[tuple[str, bool], tuple[SizedTradingEngine, SizedTradingEngine]] = {}
    for key, d in ds_data.items():
        for capped in (True, False):
            for pol in build_policies(d["f_trade"], d["f_port"], capped):
                e_tax = run_policy(adp, d["cfg"], pol, tax=True)
                e_pre = run_policy(adp, d["cfg"], pol, tax=False)
                row = summarize(pol.name, e_tax, e_pre)
                row.update(Dataset=key, Caps="IBKR margin + 1% DV" if capped else "none (theoretical)")
                main_rows.append(row)
                if key == "A":
                    engines_A[(pol.name, capped)] = (e_tax, e_pre)
    df_main = pd.DataFrame(main_rows)
    df_main.to_csv(OUT / "stage16_kelly_vs_static_backtest.csv", index=False)
    cols = ["Policy", "Trades", "Avg_f", "Max_f", "PreTax_CAGR", "AfterTax_CAGR", "MaxDD", "Sharpe", "MAR",
            "Worst_Year_PreTax", "Worst_Year", "Worst_Trade_Hit", "Max_Gross_Short", "Max_Margin_Util",
            "Days_Margin_Over_100", "Pct_Margin_Capped", "Pct_Liq_Capped", "Ruined", "Final_Equity_AfterTax"]
    for key in ds_data:
        for caps in ("IBKR margin + 1% DV", "none (theoretical)"):
            sub = df_main[(df_main["Dataset"] == key) & (df_main["Caps"] == caps)][cols]
            print(f"\n--- 4. OOS 2019-2026 | dataset {key}: {ds_data[key]['label']} | caps: {caps} ---")
            print(fmt_table(sub).to_string(index=False))

    # 5. Year by year (dataset A, capped), pre-tax returns and in-year drawdown
    yby = []
    for (name, capped), (e_tax, e_pre) in engines_A.items():
        if not capped:
            continue
        eq = e_pre.summarize_performance()["equity_series"]
        yr = yearly_returns(eq)
        for y, r in yr.items():
            s = eq[eq.index.year == y]
            yby.append(dict(Policy=name, Year=int(y), PreTax_Return=r,
                            InYear_MaxDD=float((s / s.cummax() - 1.0).min())))
    df_yby = pd.DataFrame(yby)
    df_yby.to_csv(OUT / "stage16_kelly_vs_static_year_by_year.csv", index=False)
    piv = df_yby.pivot(index="Policy", columns="Year", values="PreTax_Return")
    piv["Ex-2023&2025 geo/yr"] = (
        (1 + piv[[c for c in piv.columns if c not in (2023, 2025)]]).prod(axis=1) ** (1 / 5.79) - 1.0
    )
    print("\n--- 5. YEAR BY YEAR PRE-TAX RETURN (dataset A, IBKR caps) ---")
    print((piv * 100).round(1).to_string())
    piv_dd = df_yby.pivot(index="Policy", columns="Year", values="InYear_MaxDD")
    print("\n--- 5b. IN-YEAR MAX DRAWDOWN (dataset A, IBKR caps) ---")
    print((piv_dd * 100).round(1).to_string())

    # 6. Model risk: Kelly estimated from dataset A (backtest costs), executed under dataset B (harsh costs)
    b = ds_data["B"]
    stress_rows = []
    for m, lab in KELLY_MULTS:
        for est_key, series in (("A (backtest costs)", a["f_port"]), ("B (own harsh costs)", b["f_port"])):
            pol = SizingPolicy(f"Kelly {lab} (portfolio), estimated on {est_key}", kelly_series=series, kelly_mult=m,
                               margin_cap=True, liquidity_cap_pct=LIQ_CAP)
            e_tax = run_policy(adp, b["cfg"], pol, tax=True)
            e_pre = run_policy(adp, b["cfg"], pol, tax=False)
            stress_rows.append(summarize(pol.name, e_tax, e_pre))
    for pct in (0.035, 0.05):
        pol = SizingPolicy(f"Static {pct * 100:.1f}%", static_pct=pct, margin_cap=True, liquidity_cap_pct=LIQ_CAP)
        stress_rows.append(summarize(pol.name, run_policy(adp, b["cfg"], pol, True), run_policy(adp, b["cfg"], pol, False)))
    df_stress = pd.DataFrame(stress_rows)
    df_stress.to_csv(OUT / "stage16_kelly_model_risk_stress.csv", index=False)
    print("\n--- 6. MODEL RISK: executed with harsh costs (1% slip), Kelly estimated on backtest vs own costs ---")
    print(fmt_table(df_stress[cols]).to_string(index=False))

    # 7. Save streams for the forward Monte Carlo (dataset A)
    slots = slot_arrays(a["rows_oos"], t_oos, T)
    rate_prev = np.concatenate([[adp.rate_daily[t_oos - 1]], adp.rate_daily[t_oos:T - 1]])
    oos_df = a["oos_df"]
    np.savez(
        OUT / "stage16_mc_streams_A.npz",
        u_seed_train=a["u_tr"],
        r_seed_train=a["tr_df"]["net_return_pct"].to_numpy(),
        u_oos=a["u_oos"],
        r_oos=oos_df["net_return_pct"].to_numpy(),
        r_oos_exit_rel=(oos_df["exit_day_idx"].to_numpy() - t_oos),
        rate_prev=rate_prev,
        dates_oos=np.array([str(d.date()) for d in adp.dates[t_oos:T]]),
        **slots,
    )
    # Reference values for validating the Monte Carlo simulator in replay mode
    ref = df_main[(df_main["Dataset"] == "A")][["Policy", "Caps", "PreTax_CAGR", "AfterTax_CAGR", "MaxDD"]]
    ref.to_csv(OUT / "stage16_mc_reference_A.csv", index=False)

    # 8. Charts
    make_charts(df_curve, wf, engines_A, df_est)
    print(f"\ndone in {time.time() - t_all:.1f}s")


def make_charts(df_curve: pd.DataFrame, wf: pd.DataFrame, engines_A: dict, df_est: pd.DataFrame) -> None:
    k_full = float(df_est.loc[df_est["Dataset"] == "A", "Kelly_Portfolio"].iloc[0])

    # Kelly curve
    fig, axes = plt.subplots(1, 2, figsize=(15, 5.6))
    for capped, ls, lab in ((False, "--", "no caps"), (True, "-", "IBKR margin + 1% DV caps")):
        s = df_curve[df_curve["capped"] == capped]
        axes[0].plot(s["fraction"] * 100, s["pre_tax_cagr"] * 100, ls, color="#1f77b4", label=f"pre-tax, {lab}")
        axes[0].plot(s["fraction"] * 100, s["after_tax_cagr"] * 100, ls, color="#2ca02c", label=f"after-tax, {lab}")
        axes[1].plot(s["fraction"] * 100, s["maxdd"] * 100, ls, color="#d62728", label=f"max drawdown, {lab}")
    for ax in axes:
        for x, lab, c in ((3.5, "3.5%", "black"), (5.0, "5%", "black"), (k_full * 25, "1/4 K", "#9467bd"),
                          (k_full * 50, "1/2 K", "#9467bd"), (k_full * 100, "full K", "#9467bd")):
            ax.axvline(x, color=c, alpha=0.35, lw=1)
            ax.text(x, ax.get_ylim()[1] if ax is axes[0] else -2, f" {lab}", rotation=90, va="top", fontsize=8, color=c)
        ax.set_xlabel("Size of each short (% of equity)")
        ax.grid(alpha=0.3)
    axes[0].set_ylabel("CAGR 2019-2026 (%)")
    axes[0].set_title("Growth vs. bet size (same trades, hindsight sweep)")
    axes[1].set_ylabel("Max drawdown (%)")
    axes[1].set_title("Max drawdown vs. bet size")
    axes[0].legend(fontsize=8)
    axes[1].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(OUT / "fig4_kelly_curve.png", dpi=130)
    fig.savefig(ARTIFACT_DIR / "fig4_kelly_curve.png", dpi=130)
    plt.close(fig)

    # Walk-forward estimate, equity curves and drawdowns (capped)
    fig, axes = plt.subplots(3, 1, figsize=(14, 13), sharex=True, gridspec_kw=dict(height_ratios=[1, 1.6, 1]))
    axes[0].plot(wf.index, wf["f_port"] * 100, label="Walk-forward Kelly, portfolio estimator", color="#9467bd")
    axes[0].plot(wf.index, wf["f_trade"] * 100, label="Walk-forward Kelly, per-trade estimator", color="#8c564b", alpha=0.7)
    axes[0].axhline(3.5, color="black", ls=":", label="static 3.5%")
    axes[0].axhline(5.0, color="black", ls="--", label="static 5%")
    axes[0].set_ylabel("% of equity per short")
    axes[0].set_title("What full Kelly asked for each day (estimated only from earlier trades)")
    axes[0].legend(fontsize=8, ncol=2)
    axes[0].grid(alpha=0.3)
    palette = {"Static 3.5%": "black", "Static 5.0%": "#7f7f7f", "Kelly 1/8 (portfolio)": "#17becf",
               "Kelly 1/4 (portfolio)": "#2ca02c", "Kelly 1/2 (portfolio)": "#ff7f0e", "Kelly Full (portfolio)": "#d62728"}
    for name, color in palette.items():
        e_tax, _ = engines_A[(name, True)]
        eq = e_tax.summarize_performance()["equity_series"]
        axes[1].plot(eq.index, eq.clip(lower=1.0), label=name, color=color, lw=1.3)
        axes[2].plot(eq.index, (eq / eq.cummax() - 1.0) * 100, color=color, lw=1.0)
    axes[1].set_yscale("log")
    axes[1].set_ylabel("Equity after tax ($, log)")
    axes[1].set_title("Equity, dataset A with IBKR margin + 1% DV caps")
    axes[1].legend(fontsize=8, ncol=3)
    axes[1].grid(alpha=0.3, which="both")
    axes[2].set_ylabel("Drawdown (%)")
    axes[2].grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(OUT / "fig5_kelly_walkforward.png", dpi=130)
    fig.savefig(ARTIFACT_DIR / "fig5_kelly_walkforward.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
