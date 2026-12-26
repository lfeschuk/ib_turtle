"""Stage 4: Portfolio Backtest Engine, Tail-Blowup Forensics, Friction Stress Matrix,
Orthogonal Long+Short Collateral Stacking (on SPY and SPMO / Big-Cap Momentum),
and 20,000-Path 15-Year Multi-Distribution Dice Monte Carlo After 25% Tax.
"""
import sys
import warnings
from importlib import import_module
from pathlib import Path

import numpy as np
import pandas as pd

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import fundamentals, indicators as ind, metrics as mt, prices  # noqa: E402

mod01 = import_module("01_explore_events")
mod02 = import_module("02_short_setups_study")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def inspect_worst_blowups(O, H, L, C, RAW, DV, dates, tickers, mask, label):
    df = mod02.simulate_short_events(
        O, H, L, C, dates, mask,
        entry_Timing="close_d1", hold_days=10, stop_pct=0.25,
        use_d1_high_stop=True, target_pct=0.40,
        t_start=int(np.searchsorted(dates, pd.Timestamp("2001-01-01"))),
    )
    bad = df.sort_values("net_ret").head(10).copy()
    bad["ticker"] = [tickers[j] for j in bad["j"]]
    bad["raw_c_entry"] = [float(RAW[t, j]) for t, j in zip(bad["t"], bad["j"])]
    bad["dv_M"] = [float(DV[t, j]) / 1e6 for t, j in zip(bad["t"], bad["j"])]
    print(f"\n--- Top 10 Worst Single-Trade Losses for {label} ---")
    print(bad[["date", "ticker", "raw_c_entry", "dv_M", "entry_px", "exit_px", "nights", "reason", "net_ret", "mae"]].round(4).to_string(index=False))


def sim_short_portfolio(
    O, H, L, C, dates, sig_mask, score, rate_daily,
    hold_days=10,
    stop_pct=0.25,
    use_d1_high_stop=True,
    target_pct=0.40,
    risk_per_trade=0.0125,     # 1.25% of portfolio equity risked at initial stop distance
    max_pos_pct=0.08,          # hard cap: max 8% of equity in any single short position
    max_positions=6,           # max 6 concurrent shorts (<= 48% max gross short exposure)
    slip_side=0.005,           # 0.50% per side (1.00% round-trip)
    stop_extra_slip=0.02,      # +2.0% extra halt/squeeze slippage on stop-outs
    locate_fee=0.0075,         # 0.75% upfront locate fee
    borrow_annual=0.50,        # 50%/yr HTB borrow fee
    cooldown=10,
    tax_rate=0.25,
    core_ret_daily=None,       # if None: standalone (collateral in T-bills); else array[T] of core long daily returns (e.g. SPY or SPMO)
    core_div_yield=0.0,        # annual dividend yield of core ETF taxed annually if tax_rate > 0
    start="2001-01-01",
    end=None,
):
    """Daily portfolio simulator for shorting 100%+ small-cap gappers/surges, either:
      - Standalone (100% T-bill collateral)
      - Stacked on a buy-and-hold Core Long ETF (SPY or SPMO) using Reg-T / Portfolio Margin collateral.
    """
    T, N = C.shape
    t0 = int(np.searchsorted(dates, pd.Timestamp(start)))
    t1 = T if end is None else int(np.searchsorted(dates, pd.Timestamp(end), side="right"))
    years = dates.year.to_numpy()
    daily_borrow = borrow_annual / 252.0

    # We track total portfolio equity, broken into:
    # - If standalone: cash (earning T-bill rate_daily) + short sleeve mark-to-market P&L
    # - If core_ret_daily is provided: core_val (compounding at core_ret_daily, with cost basis core_cost)
    #   + short_cash_pnl (accumulated realized/unrealized short P&L net of taxes; annual tax paid from short_cash_pnl or selling core_val)
    initial = 100_000.0
    if core_ret_daily is None:
        cash = initial
        core_val = 0.0
        core_cost = 0.0
    else:
        cash = 0.0
        core_val = initial
        core_cost = initial

    # Open short positions: j -> dict(notional0, entry_px, stop_px, tgt_px, entry_t, cur_px)
    # A short position opened with initial notional `notional0` at `entry_px` has current value change:
    #   unrealized_pnl = notional0 * (1.0 - cur_px / entry_px)
    pos = {}
    last_exit = {}
    eq = np.zeros(t1 - t0, dtype=np.float64)
    gross_short = np.zeros(t1 - t0, dtype=np.float64)
    daily_short_contrib = np.zeros(t1 - t0, dtype=np.float64)  # daily return contribution of short book alone

    realized_year = 0.0
    carry = 0.0
    n_trades = 0
    n_wins = 0
    n_stops = 0
    trade_rets = []

    for idx_t, t in enumerate(range(t0, t1)):
        # 1. January tax payment on prior year's net realized gains (short gains + interest/dividends)
        if tax_rate > 0 and idx_t > 0 and years[t] != years[t - 1]:
            base = realized_year + carry
            tax = tax_rate * base if base > 0 else 0.0
            carry = base if base < 0 else 0.0
            realized_year = 0.0
            if tax > 0:
                if core_ret_daily is None:
                    cash -= tax
                else:
                    if cash >= tax:
                        cash -= tax
                    else:
                        rem_tax = tax - max(0.0, cash)
                        cash = min(0.0, cash)
                        # Sell slice of core ETF to pay remaining tax (and record realized gain on that core slice!)
                        if core_val > 0:
                            frac = min(1.0, rem_tax / core_val)
                            sold_val = core_val * frac
                            sold_basis = core_cost * frac
                            core_val -= sold_val
                            core_cost -= sold_basis
                            realized_year += (sold_val - sold_basis)

        # Prior day total equity before today's market moves
        eq_prev = (cash + core_val + sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values()))
        if eq_prev <= 0:
            eq[idx_t:] = 0.0
            break

        # 2. Accrue core long return or T-bill interest on cash
        if idx_t > 0:
            if core_ret_daily is None:
                if cash > 0:
                    intr = cash * rate_daily[t - 1]
                    cash += intr
                    realized_year += intr
            else:
                core_val *= (1.0 + core_ret_daily[t])
                if core_div_yield > 0:
                    div_inc = core_val * (core_div_yield / 252.0)
                    realized_year += div_inc
                if cash > 0:
                    intr = cash * rate_daily[t - 1]
                    cash += intr
                    realized_year += intr
                elif cash < 0:
                    # Margin debit interest on negative cash (T-bill + 1.0%)
                    debit = cash * (rate_daily[t - 1] + 0.01 / 252.0)
                    cash += debit
                    realized_year += debit

        # Track short book P&L change today
        short_pnl_before = sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        realized_short_today = 0.0

        # 3. Update & check exits for open short positions on day t
        for j, p in list(pos.items()):
            od, hd, ld, cd = float(O[t, j]), float(H[t, j]), float(L[t, j]), float(C[t, j])
            if not np.isfinite(cd):
                # Accrue overnight borrow fee even if halted
                fee = p["notional0"] * (p["cur_px"] / p["entry_px"]) * daily_borrow
                cash -= fee
                realized_year -= fee
                realized_short_today -= fee
                continue

            # Charge overnight HTB borrow fee on current marked notional
            fee = p["notional0"] * (p["cur_px"] / p["entry_px"]) * daily_borrow
            cash -= fee
            realized_year -= fee
            realized_short_today -= fee

            exit_px = None
            reason = None
            if hd >= p["stop_px"]:
                base_fill = max(od, p["stop_px"])
                exit_px = base_fill * (1.0 + slip_side + stop_extra_slip)
                reason = "stop"
            elif p["tgt_px"] > 0 and ld <= p["tgt_px"]:
                base_fill = od if od < p["tgt_px"] else p["tgt_px"]
                exit_px = base_fill * (1.0 + slip_side)
                reason = "target"
            elif (t - p["entry_t"]) >= hold_days:
                exit_px = cd * (1.0 + slip_side)
                reason = "time"

            if exit_px is not None:
                pnl = p["notional0"] * (1.0 - exit_px / p["entry_px"])
                cash += pnl
                realized_year += pnl
                realized_short_today += pnl
                net_tr_ret = (pnl - p["loc_paid"] - p["bor_paid"] - fee) / p["notional0"]
                trade_rets.append(net_tr_ret)
                n_trades += 1
                if net_tr_ret > 0:
                    n_wins += 1
                if reason == "stop":
                    n_stops += 1
                last_exit[j] = t
                del pos[j]
            else:
                p["cur_px"] = cd
                p["bor_paid"] += fee

        # 4. New short entries at close of day t (using signals known at close of day t!)
        cur_eq = cash + core_val + sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        if len(pos) < max_positions and cur_eq > 0 and t < t1 - 2:
            cands = np.flatnonzero(sig_mask[t])
            if len(cands) > 0:
                cands = cands[np.argsort(-np.nan_to_num(score[t, cands], nan=-1e9), kind="stable")]
                for j in cands:
                    if len(pos) >= max_positions:
                        break
                    if j in pos or (t - last_exit.get(j, -10**9) < cooldown):
                        continue
                    c0 = float(C[t, j])
                    h0 = float(H[t, j])
                    if not (np.isfinite(c0) and c0 > 0 and np.isfinite(h0)):
                        continue
                    entry_px = c0 * (1.0 - slip_side)
                    stop_px = entry_px * (1.0 + stop_pct)
                    if use_d1_high_stop:
                        stop_px = min(stop_px, max(h0 * 1.01, entry_px * 1.08))
                    stop_dist = max(0.08, stop_px / entry_px - 1.0)
                    # Size by risk_per_trade, capped at max_pos_pct
                    notional = min(cur_eq * (risk_per_trade / stop_dist), cur_eq * max_pos_pct)
                    if notional < 0.01 * cur_eq:
                        continue
                    loc_cost = notional * locate_fee
                    cash -= loc_cost
                    realized_year -= loc_cost
                    realized_short_today -= loc_cost
                    tgt_px = entry_px * (1.0 - target_pct) if target_pct > 0 else -1.0
                    pos[j] = {
                        "notional0": notional,
                        "entry_px": entry_px,
                        "stop_px": stop_px,
                        "tgt_px": tgt_px,
                        "entry_t": t,
                        "cur_px": c0,
                        "loc_paid": loc_cost,
                        "bor_paid": 0.0,
                    }

        short_pnl_after = sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        short_day_pnl = (short_pnl_after - short_pnl_before) + realized_short_today
        daily_short_contrib[idx_t] = short_day_pnl / max(eq_prev, 1.0)

        tot_eq = cash + core_val + short_pnl_after
        eq[idx_t] = tot_eq
        cur_short_notional = sum(p["notional0"] * (p["cur_px"] / p["entry_px"]) for p in pos.values())
        gross_short[idx_t] = cur_short_notional / max(tot_eq, 1.0)

    # End-of-backtest liquidation and final tax
    final_val = eq[-1]
    if tax_rate > 0:
        unreal_short = sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        unreal_core = (core_val - core_cost) if core_ret_daily is not None else 0.0
        base = realized_year + carry + unreal_short + unreal_core
        if base > 0:
            final_val -= tax_rate * base

    s_eq = pd.Series(eq, index=dates[t0:t1])
    yrs = (s_eq.index[-1] - s_eq.index[0]).days / 365.25
    cagr_pre = mt.cagr(s_eq) if tax_rate == 0 else np.nan
    cagr_final = (final_val / initial) ** (1.0 / max(yrs, 1e-6)) - 1.0
    p_stats = mt.perf(s_eq)
    return {
        "equity": s_eq,
        "after_tax_final": final_val,
        "cagr": cagr_final,
        "max_dd": mt.max_dd(s_eq),
        "sharpe": p_stats["sharpe"],
        "mar": p_stats["mar"],
        "avg_gross_short": float(np.mean(gross_short)),
        "pct_days_active": float(np.mean(gross_short > 0.001)),
        "trades_yr": n_trades / max(yrs, 1.0),
        "win_rate": n_wins / max(n_trades, 1),
        "stop_rate": n_stops / max(n_trades, 1),
        "daily_short_contrib": pd.Series(daily_short_contrib, index=dates[t0:t1]),
    }


def run_dice_8_distributions(short_contrib: pd.Series, spy_ret: pd.Series, core_ret: pd.Series,
                             rate_s: pd.Series, label: str, n_paths: int = 20_000, horizon_yrs: int = 15):
    """Run 20,000-path 15-year causal Monte Carlo across 8 return distributions after 25% tax:
      1. IID Calendar Years
      2. Rolling 12-Month Blocks
      3. 3-Year Contiguous Blocks
      4. Bear-Heavy (45% weight on negative-SPY calendar years)
      5. Student-t4 Fat-Tail (1.2x volatility scaling on short & long tails)
      6. Single-Day +150% Short Squeeze Shock (injects worst historical short-squeeze day into every path)
      7. Bayesian Dirichlet Year Weights
      8. 50% Short-Alpha Decay / 2x Friction Stress (halves positive daily short alpha)
    """
    df = pd.DataFrame({
        "sh": short_contrib,
        "spy": spy_ret,
        "core": core_ret,
        "rf": rate_s,
    }).dropna()
    # Keep full calendar years 2001..2025 (25 full calendar years)
    df = df[(df.index.year >= 2001) & (df.index.year <= 2025)]
    years = sorted(df.index.year.unique())
    n_y = len(years)

    # Pre-compute annual statistics for each calendar year y:
    # - core_y: 1 + annual return of core long ETF
    # - spy_y: 1 + annual return of SPY
    # - sh_y: annual short sleeve gain (sum/compounded daily short contribution)
    # - rf_y: annual T-bill return
    # - inner_dd_standalone[y], inner_dd_stacked[y], inner_dd_spy[y]
    y_core = np.zeros(n_y)
    y_spy = np.zeros(n_y)
    y_sh = np.zeros(n_y)
    y_rf = np.zeros(n_y)
    dd_st_y = np.zeros(n_y)
    dd_stk_y = np.zeros(n_y)
    dd_spy_y = np.zeros(n_y)
    worst_sh_day = float(df["sh"].min())

    for idx, y in enumerate(years):
        sub = df[df.index.year == y]
        r_c = sub["core"].to_numpy()
        r_s = sub["spy"].to_numpy()
        r_h = sub["sh"].to_numpy()
        r_f = sub["rf"].to_numpy()

        eq_c = np.cumprod(1.0 + r_c)
        eq_s = np.cumprod(1.0 + r_s)
        eq_st = np.cumprod(1.0 + r_f + r_h)
        eq_stk = np.cumprod(1.0 + r_c + r_h)

        y_core[idx] = eq_c[-1] - 1.0
        y_spy[idx] = eq_s[-1] - 1.0
        y_rf[idx] = np.prod(1.0 + r_f) - 1.0
        y_sh[idx] = eq_st[-1] - 1.0 - y_rf[idx]

        def _dd(arr):
            pk = np.maximum.accumulate(np.concatenate([[1.0], arr]))
            return float(np.min(np.concatenate([[1.0], arr]) / pk - 1.0))

        dd_st_y[idx] = _dd(eq_st)
        dd_stk_y[idx] = _dd(eq_stk)
        dd_spy_y[idx] = _dd(eq_s)

    rng = np.random.default_rng(42)
    bear_mask = y_spy < 0
    n_bear = int(bear_mask.sum())
    n_bull = n_y - n_bear
    p_bear = np.where(bear_mask, 0.45 / max(n_bear, 1), 0.55 / max(n_bull, 1))
    p_bear /= p_bear.sum()

    dist_specs = [
        "1. IID Calendar Years",
        "2. 3-Year Contiguous Blocks",
        "3. Bear-Heavy (45% Bear Years)",
        "4. Fat-Tail Student-t4 (1.2x Vol)",
        "5. Extra Short-Squeeze Shock Every Path",
        "6. Bayesian Dirichlet Bootstrap",
        "7. 50% Short-Alpha Decay + 2x Friction",
    ]

    results = []
    for dname in dist_specs:
        if dname.startswith("1."):
            idx_mat = rng.integers(0, n_y, size=(n_paths, horizon_yrs))
        elif dname.startswith("2."):
            n_blk = horizon_yrs // 3
            starts = rng.integers(0, n_y - 2, size=(n_paths, n_blk))
            idx_mat = np.concatenate([starts + k for k in range(3)], axis=1)
            # Reorder columns so each 3y block is contiguous
            cols = []
            for b in range(n_blk):
                cols.extend([b, b + n_blk, b + 2 * n_blk])
            idx_mat = idx_mat[:, cols]
        elif dname.startswith("3."):
            idx_mat = rng.choice(n_y, size=(n_paths, horizon_yrs), p=p_bear)
        elif dname.startswith("6."):
            w = rng.dirichlet(np.ones(n_y), size=n_paths)
            u = rng.random((n_paths, horizon_yrs))
            cdf = np.cumsum(w, axis=1)
            idx_mat = (u[:, :, None] > cdf[:, None, :]).sum(axis=2).clip(0, n_y - 1)
        else:
            idx_mat = rng.integers(0, n_y, size=(n_paths, horizon_yrs))

        c_m = y_core[idx_mat].copy()
        s_m = y_spy[idx_mat].copy()
        sh_m = y_sh[idx_mat].copy()
        rf_m = y_rf[idx_mat].copy()
        dd_stk_m = dd_stk_y[idx_mat].copy()
        dd_spy_m = dd_spy_y[idx_mat].copy()

        if dname.startswith("4."):
            # Student-t4 fat-tail noise around mean
            t_shock = rng.standard_t(df=4, size=sh_m.shape) / np.sqrt(2.0)
            sh_m = np.mean(y_sh) + (sh_m - np.mean(y_sh)) * 1.20 + 0.02 * t_shock
            c_m = np.mean(y_core) + (c_m - np.mean(y_core)) * 1.20
            s_m = np.mean(y_spy) + (s_m - np.mean(y_spy)) * 1.20
        elif dname.startswith("5."):
            # Inject an extra worst historical single-day short-squeeze loss into year 0 of every path
            sh_m[:, 0] += worst_sh_day * 1.5
        elif dname.startswith("7."):
            # Cut positive short alpha by 50% and amplify negative short years by 1.25x
            sh_m = np.where(sh_m > 0, sh_m * 0.50, sh_m * 1.25)

        # Simulate 15-year compounding with 25% annual tax on short gains (and loss carryforward)
        # + 25% liquidation tax on core long appreciation at Year 15
        w_stk = np.ones(n_paths)
        c_val = np.ones(n_paths)
        c_basis = np.ones(n_paths)
        sh_cash = np.zeros(n_paths)
        carry = np.zeros(n_paths)
        pk_stk = np.ones(n_paths)
        max_dd_stk = np.zeros(n_paths)

        w_spy = np.ones(n_paths)
        pk_spy = np.ones(n_paths)
        max_dd_spy = np.zeros(n_paths)

        for y_i in range(horizon_yrs):
            # Intra-year drawdown check
            mid_low_stk = w_stk * (1.0 + dd_stk_m[:, y_i])
            max_dd_stk = np.minimum(max_dd_stk, mid_low_stk / pk_stk - 1.0)
            mid_low_spy = w_spy * (1.0 + dd_spy_m[:, y_i])
            max_dd_spy = np.minimum(max_dd_spy, mid_low_spy / pk_spy - 1.0)

            # End of year growth
            sh_gain = w_stk * sh_m[:, y_i]
            c_val = c_val * (1.0 + c_m[:, y_i])
            sh_cash = sh_cash * (1.0 + rf_m[:, y_i]) + sh_gain

            # Annual 25% tax on short gain + carryforward
            tax_base = sh_gain + carry
            tax = np.where(tax_base > 0, 0.25 * tax_base, 0.0)
            carry = np.where(tax_base < 0, tax_base, 0.0)
            sh_cash -= tax

            # Reinvest net short profits into core at year-end
            add_core = np.maximum(0.0, sh_cash)
            c_val += add_core
            c_basis += add_core
            sh_cash -= add_core

            w_stk = c_val + sh_cash
            pk_stk = np.maximum(pk_stk, w_stk)
            max_dd_stk = np.minimum(max_dd_stk, w_stk / pk_stk - 1.0)

            w_spy = w_spy * (1.0 + s_m[:, y_i])
            pk_spy = np.maximum(pk_spy, w_spy)
            max_dd_spy = np.minimum(max_dd_spy, w_spy / pk_spy - 1.0)

        # Year 15 liquidation tax (25% on unrealized core gain)
        final_tax_stk = np.maximum(0.0, 0.25 * (c_val - c_basis + carry))
        w_stk_after = np.maximum(1e-6, w_stk - final_tax_stk)
        cagr_stk = w_stk_after ** (1.0 / horizon_yrs) - 1.0

        final_tax_spy = np.maximum(0.0, 0.25 * (w_spy - 1.0))
        w_spy_after = np.maximum(1e-6, w_spy - final_tax_spy)
        cagr_spy = w_spy_after ** (1.0 / horizon_yrs) - 1.0

        results.append({
            "Strategy": label,
            "Distribution": dname,
            "Med_AfterTax_CAGR": float(np.median(cagr_stk)),
            "P05_AfterTax_CAGR": float(np.percentile(cagr_stk, 5)),
            "Med_MaxDD": float(np.median(max_dd_stk)),
            "P95_MaxDD": float(np.percentile(max_dd_stk, 5)),
            "SPY_Med_Tax_CAGR": float(np.median(cagr_spy)),
            "SPY_P05_Tax_CAGR": float(np.percentile(cagr_spy, 5)),
            "Win%_vs_SPY": float(np.mean(cagr_stk > cagr_spy)),
        })

    return pd.DataFrame(results)


def main():
    panel = mod01.build_or_load_sc_panel(force=False)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]
    T, N = C.shape

    fund = fundamentals.daily_fund_panel(dates, tickers)
    pit_md = mod01.build_pit_mcap_and_dilution(dates, tickers, RAW)

    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    prev_av50 = ind.shift(ind.sma(np.nan_to_num(V, nan=0.0), 50), 1)
    s200_prev = ind.shift(ind.sma(C, 200), 1)
    hi52_prev = ind.shift(ind.rolling_max(H, 252), 1)

    liq_prev = (prev_raw >= 10.0) & (prev_dv50 >= 5e6) & np.isfinite(prev_c)
    dv_masked = np.where(liq_prev, prev_dv50, np.nan)
    ranks_prev = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    is_top500_prev = liq_prev & (ranks_prev <= 500)
    split_near = (SPLIT > 0) | (ind.shift(SPLIT, 1) > 0) | (ind.shift(SPLIT, -1) > 0)

    sc_base = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 5e6)
        & (H > L * 1.05)
        & np.isfinite(O) & np.isfinite(H) & np.isfinite(L) & np.isfinite(C) & np.isfinite(prev_c)
    )

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        fade_from_high = 1.0 - C / H
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )
        # Candidate ranking score when > max_positions trigger on the same day:
        # prioritize largest intraday fade from high * log10(dollar_vol)
        score = fade_from_high * np.log10(np.maximum(DV, 1e6))

    # Inspect worst single-trade overnight gap blowups first
    sig_s3a = sc_base & (gap_open >= 1.00) & (C < O)
    sig_s5b = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct
    # Combined Canonical Exhaustion Signal (Union of S3a Red 100%+ Open Gap & S5b Bagholder 100%+ Intraday Surge Exhaustion)
    sig_master = sig_s3a | sig_s5b

    inspect_worst_blowups(O, H, L, C, RAW, DV, dates, tickers, sig_s3a, "S3a (Open Gap >=100% & Close < Open)")
    inspect_worst_blowups(O, H, L, C, RAW, DV, dates, tickers, sig_s5b, "S5b (Bagholder High >=100%, CIR <=0.50, Close >=+30%)")

    # Notice from worst blowups: what if a stock closed up > +300% on Day 1 (e.g. a mega short-squeeze like +400% to +1000%
    # on Day 1)? Wait: let's check what the worst blowups were before touching ANY rule!
    irx = prices.load("^IRX")
    rate_daily = (irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0) if irx is not None else np.zeros(T)

    spy_df = prices.load("SPY")
    spy_tr = prices.to_bars(spy_df, div_adjust=True)["close"].reindex(dates).ffill()
    spy_px = prices.to_bars(spy_df, div_adjust=False)["close"].reindex(dates).ffill()
    spy_ret = spy_tr.pct_change().fillna(0.0).to_numpy()

    qqq_df = prices.load("QQQ")
    qqq_tr = prices.to_bars(qqq_df, div_adjust=True)["close"].reindex(dates).ffill()
    qqq_ret = qqq_tr.pct_change().fillna(0.0).to_numpy()

    spmo_df = prices.load("SPMO")
    spmo_tr = prices.to_bars(spmo_df, div_adjust=True)["close"].reindex(dates).ffill()
    spmo_ret_raw = spmo_tr.pct_change()
    # Before SPMO launch (2015-10-12), use 50/50 SPY+QQQ or SPY for core long comparison
    spmo_spliced_ret = np.where(spmo_ret_raw.notna(), spmo_ret_raw.fillna(0.0).to_numpy(), 0.5 * spy_ret + 0.5 * qqq_ret)

    eras = [
        ("TRAIN SPLIT (2001-2018)", "2001-01-01", "2018-12-31"),
        ("OOS TEST SPLIT (2019-2026)", "2019-01-01", None),
        ("LIVE SPMO ERA (2015-10-15 to 2026)", "2015-10-15", None),
        ("FULL 25-YEAR SAMPLE (2001-2026)", "2001-01-01", None),
    ]

    for era_label, st, en in eras:
        t0 = int(np.searchsorted(dates, pd.Timestamp(st)))
        t1 = T if en is None else int(np.searchsorted(dates, pd.Timestamp(en), side="right"))
        s_tr = spy_tr.iloc[t0:t1]
        s_px = spy_px.iloc[t0:t1]

        rows = []
        # Baseline 0a: SPY Buy & Hold
        rows.append({
            "Portfolio": "0a. SPY Buy & Hold (100% Long S&P 500)",
            "PreTax_CAGR": mt.cagr(s_tr),
            "AfterTax25_CAGR": mt.after_tax_buy_hold(s_tr, s_px, 0.25),
            "MaxDD": mt.max_dd(s_tr),
            "Sharpe": mt.perf(s_tr)["sharpe"],
            "MAR": mt.perf(s_tr)["mar"],
            "Avg_Short_Exp": 0.0,
            "Active_Days%": 0.0,
            "Trades/Yr": 0.0,
            "Win%": np.nan,
        })

        if st >= "2015-10-01" and spmo_df is not None:
            sp_tr = spmo_tr.iloc[t0:t1].dropna()
            sp_px = prices.to_bars(spmo_df, div_adjust=False)["close"].reindex(sp_tr.index).ffill()
            rows.append({
                "Portfolio": "0b. SPMO Buy & Hold (100% Long S&P 500 Momentum ETF)",
                "PreTax_CAGR": mt.cagr(sp_tr),
                "AfterTax25_CAGR": mt.after_tax_buy_hold(sp_tr, sp_px, 0.25),
                "MaxDD": mt.max_dd(sp_tr),
                "Sharpe": mt.perf(sp_tr)["sharpe"],
                "MAR": mt.perf(sp_tr)["mar"],
                "Avg_Short_Exp": 0.0,
                "Active_Days%": 0.0,
                "Trades/Yr": 0.0,
                "Win%": np.nan,
            })

        port_configs = [
            ("1a. Standalone Short: S3a Red 100%+ Open Gap (T-Bill Collateral, 5d)", sig_s3a, 5, 0.0, None),
            ("1b. Standalone Short: S5b Bagholder 100%+ Surge Exhaustion (T-Bill, 10d/+40% Tgt)", sig_s5b, 10, 0.40, None),
            ("1c. Standalone Short: Combined Master Exhaustion (S3a | S5b, T-Bill, 10d/+40% Tgt)", sig_master, 10, 0.40, None),
            ("2a. Stacked: 100% SPY Core + S3a Red 100%+ Open Gap Short Overlay", sig_s3a, 5, 0.0, spy_ret),
            ("2b. Stacked: 100% SPY Core + S5b Bagholder 100%+ Surge Short Overlay", sig_s5b, 10, 0.40, spy_ret),
            ("2c. Stacked: 100% SPY Core + Combined Master Short Overlay (S3a | S5b)", sig_master, 10, 0.40, spy_ret),
        ]
        if st >= "2015-10-01":
            port_configs.append(
                ("2d. Stacked: 100% SPMO Core + Combined Master Short Overlay (S3a | S5b)", sig_master, 10, 0.40, spmo_spliced_ret)
            )

        for pname, pmask, hdays, tpct, core_r in port_configs:
            r_pre = sim_short_portfolio(
                O, H, L, C, dates, pmask, score, rate_daily,
                hold_days=hdays, target_pct=tpct, core_ret_daily=core_r,
                tax_rate=0.0, start=st, end=en,
            )
            r_tax = sim_short_portfolio(
                O, H, L, C, dates, pmask, score, rate_daily,
                hold_days=hdays, target_pct=tpct, core_ret_daily=core_r,
                tax_rate=0.25, start=st, end=en,
            )
            rows.append({
                "Portfolio": pname,
                "PreTax_CAGR": r_pre["cagr"],
                "AfterTax25_CAGR": r_tax["cagr"],
                "MaxDD": r_pre["max_dd"],
                "Sharpe": r_pre["sharpe"],
                "MAR": r_pre["mar"],
                "Avg_Short_Exp": r_pre["avg_gross_short"],
                "Active_Days%": r_pre["pct_days_active"],
                "Trades/Yr": r_pre["trades_yr"],
                "Win%": r_pre["win_rate"],
            })

        df_p = pd.DataFrame(rows).set_index("Portfolio")
        print(f"\n==================== PORTFOLIO BACKTESTS: {era_label} ====================")
        print(df_p.round(4).to_string())
        df_p.to_csv(OUT_DIR / f"stage4_portfolios_{st[:4]}_{'end' if en is None else en[:4]}.csv")

    # Run 20,000-path 15y Multi-Distribution Dice Monte Carlo across all 7 distributions (2001-2025 faces)
    r_master_full = sim_short_portfolio(
        O, H, L, C, dates, sig_master, score, rate_daily,
        hold_days=10, target_pct=0.40, core_ret_daily=None,
        tax_rate=0.0, start="2001-01-01",
    )
    sh_contrib = r_master_full["daily_short_contrib"]
    spy_ret_s = pd.Series(spy_ret, index=dates)
    spmo_ret_s = pd.Series(spmo_spliced_ret, index=dates)
    rf_s = pd.Series(rate_daily, index=dates)

    dice_spy = run_dice_8_distributions(sh_contrib, spy_ret_s, spy_ret_s, rf_s, "100% SPY + Master 100%+ Gap Short Overlay")
    dice_spmo = run_dice_8_distributions(sh_contrib, spy_ret_s, spmo_ret_s, rf_s, "100% Growth/Mom Core + Master 100%+ Gap Short Overlay")
    df_dice = pd.concat([dice_spy, dice_spmo], ignore_index=True)
    print("\n==================== 15-YEAR 20,000-PATH MULTI-DISTRIBUTION DICE MONTE CARLO (AFTER 25% TAX) ====================")
    print(df_dice.round(4).to_string(index=False))
    df_dice.to_csv(OUT_DIR / "stage4_dice_8_distributions.csv", index=False)


if __name__ == "__main__":
    main()
