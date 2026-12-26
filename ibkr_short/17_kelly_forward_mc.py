"""Forward Monte Carlo for Kelly vs. static sizing (research only).

Bootstraps 10-year futures from the 2019-2026 daily unit-return stream of the clean union
(21-day circular blocks), seeds the Kelly estimators with the full 2001-2026 history (what we
would know if we went live today), keeps re-estimating Kelly every day from the path's own
results, and applies IBKR margin (FINRA 4210) + 1%-of-dollar-volume caps per position.

Scenarios: edge as backtested, and the edge halved (every trade 2.1% worse) while the Kelly
estimator still starts from the backtest.

The simulator is first replayed on the actual 2019-2026 sequence and checked against the
exact engine results from 16_kelly_sizing_backtest.py.
"""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

SCRATCH_DIR = (Path(__file__).resolve().parent)
OUT = SCRATCH_DIR / "out"
ARTIFACT_DIR = (Path(__file__).resolve().parent / 'out')

pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 30)

E0 = 100_000.0
LIQ_CAP = 0.01
TAX = 0.25
GRID = np.round(np.arange(0.0, 1.0001, 0.0025), 6)
POLICIES = [
    ("Static 3.5%", "static", 0.035),
    ("Static 5.0%", "static", 0.05),
    ("Kelly Full (portfolio)", "port", 1.0),
    ("Kelly 1/2 (portfolio)", "port", 0.5),
    ("Kelly 1/4 (portfolio)", "port", 0.25),
    ("Kelly 1/8 (portfolio)", "port", 0.125),
    ("Kelly Full (per-trade)", "trade", 1.0),
    ("Kelly 1/2 (per-trade)", "trade", 0.5),
    ("Kelly 1/4 (per-trade)", "trade", 0.25),
    ("Kelly 1/8 (per-trade)", "trade", 0.125),
]


def log_table(x: np.ndarray) -> np.ndarray:
    """log(1 + f * x) for every grid f; -inf where the bet would wipe out the account."""
    with np.errstate(divide="ignore", invalid="ignore"):
        v = 1.0 + GRID[None, :] * x[:, None]
        return np.where(v > 0, np.log(np.where(v > 0, v, 1.0)), -np.inf)


def per_day_trade_table(r: np.ndarray, exit_rel: np.ndarray, n_days: int) -> np.ndarray:
    out = np.zeros((n_days, GRID.size))
    lt = log_table(r)
    np.add.at(out, exit_rel, lt)
    return out


def seed_vector(x: np.ndarray) -> np.ndarray:
    x = x[x != 0.0]
    return log_table(x).sum(axis=0)


class Streams:
    def __init__(self, z, decay: float = 0.0):
        self.u_held = z["u_held"]
        self.req_held = z["req_held"]
        self.dv_held = z["dv_held"]
        self.dv_entry = z["dv_entry"]
        self.rate_prev = z["rate_prev"]
        entry_mask = (z["dv_entry"] > 0).astype(np.float64)
        self.u_entry = z["u_entry"] - decay * entry_mask
        self.u_day = self.u_held.sum(axis=1) + self.u_entry.sum(axis=1)
        n_days = self.u_day.size
        self.gP = log_table(self.u_day)
        r = z["r_oos"] - decay
        self.gT = per_day_trade_table(r, z["r_oos_exit_rel"].astype(int), n_days)


def simulate(idx: np.ndarray, st: Streams, seedP: np.ndarray, seedT: np.ndarray, capped: bool, tax: bool,
             years: float, policies: list[tuple[str, str, float]] = POLICIES,
             year_len: int = 252) -> dict[str, dict[str, np.ndarray]]:
    """Run every policy on the same day-index paths idx (P x H). Returns per-policy arrays."""
    n_paths, horizon = idx.shape
    kinds = np.array([k for _, k, _ in policies])
    vals = np.array([v for _, _, v in policies])[:, None]
    n_pol = len(policies)
    E = np.full((n_pol, n_paths), E0)
    peak = E.copy()
    maxdd = np.zeros_like(E)
    min_eq = E.copy()
    year_start = E.copy()
    carry = np.zeros_like(E)
    f_sum = np.zeros_like(E)
    f_cnt = np.zeros_like(E)
    GP = np.zeros((n_paths, GRID.size))
    GT = np.zeros((n_paths, GRID.size))
    is_static = (kinds == "static")[:, None]
    is_port = (kinds == "port")[:, None]

    for t in range(horizon):
        d = idx[:, t]
        fP = GRID[np.argmax(seedP[None, :] + GP, axis=1)]
        fT = GRID[np.argmax(seedT[None, :] + GT, axis=1)]
        f = np.where(is_static, vals, vals * np.where(is_port, fP[None, :], fT[None, :]))
        target = (f * E)[:, :, None]
        uH, uE = st.u_held[d][None], st.u_entry[d][None]
        if capped:
            notH = np.minimum(target, LIQ_CAP * st.dv_held[d][None])
            margin = (notH * st.req_held[d][None]).sum(-1)
            scale = np.where(margin > E, E / np.maximum(margin, 1e-12), 1.0)
            notE = np.minimum(target, LIQ_CAP * st.dv_entry[d][None])
        else:
            notH, notE, scale = target, target, 1.0
        pnl = scale * (notH * uH).sum(-1) + (notE * uE).sum(-1)
        has_entry = st.dv_entry[d].sum(axis=1) > 0
        f_sum += np.where(has_entry[None, :], f, 0.0)
        f_cnt += has_entry[None, :]
        E = np.maximum(E * (1.0 + st.rate_prev[d][None, :]) + pnl, 0.0)
        if tax and ((t + 1) % year_len == 0 or t == horizon - 1):
            base = (E - year_start) + carry
            E = E - TAX * np.maximum(base, 0.0)
            carry = np.minimum(base, 0.0)
            year_start = E.copy()
        peak = np.maximum(peak, E)
        maxdd = np.minimum(maxdd, np.where(peak > 0, E / peak - 1.0, -1.0))
        min_eq = np.minimum(min_eq, E)
        GP += st.gP[d]
        GT += st.gT[d]

    cagr = np.where(E > 0, (np.maximum(E, 1e-300) / E0) ** (1.0 / years) - 1.0, -1.0)
    return {name: dict(final=E[i], cagr=cagr[i], maxdd=maxdd[i], min_eq=min_eq[i],
                       avg_f=f_sum[i] / np.maximum(f_cnt[i], 1)) for i, (name, _, _) in enumerate(policies)}


def block_paths(rng: np.random.Generator, n_paths: int, horizon: int, n_days: int, block: int = 21) -> np.ndarray:
    n_blocks = -(-horizon // block)
    starts = rng.integers(0, n_days, size=(n_paths, n_blocks))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]) % n_days
    return idx.reshape(n_paths, -1)[:, :horizon]


def summarize_mc(res: dict, scenario: str) -> pd.DataFrame:
    ref = res["Static 5.0%"]["final"]
    rows = []
    for name, r in res.items():
        c, dd = r["cagr"], r["maxdd"]
        rows.append(dict(
            Scenario=scenario, Policy=name,
            Avg_f=np.median(r["avg_f"]),
            CAGR_P05=np.percentile(c, 5), CAGR_P25=np.percentile(c, 25), CAGR_Median=np.median(c),
            CAGR_P75=np.percentile(c, 75), CAGR_P95=np.percentile(c, 95),
            MaxDD_Median=np.median(dd), MaxDD_P95_Worst=np.percentile(dd, 5),
            P_DD_over_50=np.mean(dd <= -0.5), P_DD_over_80=np.mean(dd <= -0.8),
            P_Loss_10y=np.mean(r["final"] < E0), P_Ruin=np.mean(r["min_eq"] <= 0.01 * E0),
            P_Beats_Static5=np.mean(r["final"] > ref) if name != "Static 5.0%" else np.nan,
        ))
    return pd.DataFrame(rows)


def fmt(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for c in out.columns:
        if c in ("Scenario", "Policy"):
            continue
        out[c] = (out[c] * 100).map(lambda v: "" if pd.isna(v) else f"{v:+.1f}%" if c.startswith(("CAGR", "MaxDD")) else f"{v:.1f}%")
    return out


def main():
    z = np.load(OUT / "stage16_mc_streams_A.npz")
    base = Streams(z, decay=0.0)
    n_days = base.u_day.size
    mean_trade = float(z["r_oos"].mean())
    print(f"OOS days {n_days}, OOS trades {len(z['r_oos'])}, mean trade {mean_trade:+.4f}")

    # 1. Replay check on the real 2019-2026 sequence (Kelly seeded with 2001-2018 only, like the engine)
    dates = pd.to_datetime(z["dates_oos"])
    years_replay = (dates[-1] - dates[0]).days / 365.25
    seedP_tr = seed_vector(z["u_seed_train"])
    seedT_tr = seed_vector(z["r_seed_train"])
    idx_replay = np.arange(n_days)[None, :]
    ref = pd.read_csv(OUT / "stage16_mc_reference_A.csv")
    rows = []
    for capped, caps in ((True, "IBKR margin + 1% DV"), (False, "none (theoretical)")):
        res = simulate(idx_replay, base, seedP_tr, seedT_tr, capped=capped, tax=False, years=years_replay)
        for name, r in res.items():
            m = ref[(ref["Policy"] == name) & (ref["Caps"] == caps)]
            rows.append(dict(Caps=caps, Policy=name, Sim_PreTax_CAGR=float(r["cagr"][0]),
                             Engine_PreTax_CAGR=float(m["PreTax_CAGR"].iloc[0]) if len(m) else np.nan,
                             Sim_MaxDD_PreTax=float(r["maxdd"][0])))
    df_val = pd.DataFrame(rows)
    df_val["Diff_pp"] = (df_val["Sim_PreTax_CAGR"] - df_val["Engine_PreTax_CAGR"]) * 100
    print("\n--- 1. SIMULATOR REPLAY CHECK vs EXACT ENGINE (2019-2026, pre-tax) ---")
    print(df_val.round(4).to_string(index=False))
    df_val.to_csv(OUT / "stage17_mc_replay_validation.csv", index=False)

    # 2. Forward 10-year Monte Carlo seeded with the full 2001-2026 history
    seedP = seed_vector(np.concatenate([z["u_seed_train"], z["u_oos"]]))
    seedT = seed_vector(np.concatenate([z["r_seed_train"], z["r_oos"]]))
    k_live = float(GRID[np.argmax(seedP)])
    print(f"\nKelly at go-live (full history): portfolio {k_live:.4f}, per-trade {GRID[np.argmax(seedT)]:.4f}")
    fwd_policies = POLICIES[:2] + [(f"Static {k_live / 4 * 100:.1f}% (1/4 of today's Kelly, fixed)", "static", k_live / 4)] + POLICIES[2:]
    rng = np.random.default_rng(20261022)
    n_paths, horizon = 5000, 2520
    idx = block_paths(rng, n_paths, horizon, n_days)
    decayed = Streams(z, decay=0.5 * mean_trade)

    tables = []
    results = {}
    for scenario, st, capped in (("Edge as backtested, IBKR caps", base, True),
                                 ("Edge halved, IBKR caps", decayed, True),
                                 ("Edge as backtested, no caps", base, False)):
        res = simulate(idx, st, seedP, seedT, capped=capped, tax=True, years=horizon / 252, policies=fwd_policies)
        results[scenario] = res
        tables.append(summarize_mc(res, scenario))
    df_mc = pd.concat(tables, ignore_index=True)
    df_mc.to_csv(OUT / "stage17_kelly_forward_mc.csv", index=False)
    for scenario in df_mc["Scenario"].unique():
        print(f"\n--- 2. FORWARD 10-YEAR MONTE CARLO ({n_paths} paths, after 25% tax): {scenario} ---")
        print(fmt(df_mc[df_mc["Scenario"] == scenario].drop(columns="Scenario")).to_string(index=False))

    make_chart(results, fwd_policies)


def make_chart(results: dict, policies: list) -> None:
    names = [p[0] for p in policies]
    short = [n.replace(" (portfolio)", "\n(portfolio)").replace(" (per-trade)", "\n(per-trade)")
             .replace(" (1/4 of today's Kelly, fixed)", "\n(1/4 K fixed)") for n in names]
    fig, axes = plt.subplots(2, 2, figsize=(17, 10), sharex=True)
    for col, scenario in enumerate(("Edge as backtested, IBKR caps", "Edge halved, IBKR caps")):
        res = results[scenario]
        cagr = [np.clip(res[n]["cagr"] * 100, -100, None) for n in names]
        dd = [res[n]["maxdd"] * 100 for n in names]
        axes[0, col].boxplot(cagr, whis=(5, 95), showfliers=False)
        axes[1, col].boxplot(dd, whis=(5, 95), showfliers=False)
        axes[0, col].set_title(f"10-year after-tax CAGR: {scenario}")
        axes[1, col].set_title(f"10-year max drawdown: {scenario}")
        axes[0, col].axhline(0, color="black", lw=0.8)
        for r in (0, 1):
            axes[r, col].grid(alpha=0.3)
            axes[r, col].set_xticks(range(1, len(names) + 1))
            axes[r, col].set_xticklabels(short, rotation=0, fontsize=7)
    axes[0, 0].set_ylabel("CAGR (%) - box 25-75%, whiskers 5-95%")
    axes[1, 0].set_ylabel("Max drawdown (%)")
    fig.tight_layout()
    fig.savefig(OUT / "fig6_kelly_forward_mc.png", dpi=130)
    fig.savefig(ARTIFACT_DIR / "fig6_kelly_forward_mc.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    main()
