"""Stage 10: Strictly Deduplicated Combined Strategy Simulation (S3a + S5b/E1 + I3b)
at Fixed 3.5% and 5.0% Notional Per Short (Zero Double-Counting / Zero Duplicate Ticker Positions).

Evaluates:
  1. Exact Overlap & Deduplication Audit across S3a, S5b (Bagholder), E1 (EDGAR Cash-Burner/Diluter <$500M), and I3b.
  2. Exact Portfolio Backtest (Pre-Tax & After 25% Tax) at:
     - 3.5% Fixed Notional per Short (max 6 concurrent = 21% max gross short; max 8 = 28% max gross short)
     - 5.0% Fixed Notional per Short (max 6 concurrent = 30% max gross short; max 8 = 40% max gross short)
     Across:
     - Train (2001-2018)
     - Out-of-Sample (2019-2026)
     - Full 25-Year History (2001-2026)
     - 2024-2026 True Intraday 60m Bar Combined Engine (Intraday I3b + 4:00 PM S3a + 4:00 PM S5b, strictly 1 position per ticker)
  3. 20,000-Path 15-Year Dice Monte Carlo Expected CAGR & P05 Worst-5% CAGR After 25% Tax.
"""
import pickle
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
mod03 = import_module("03_portfolio_and_dice")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def sim_fixed_notional_portfolio(
    O, H, L, C, dates, sig_mask, score, rate_daily,
    pos_pct=0.05,              # fixed 3.5% (0.035) or 5.0% (0.050) notional per short
    max_positions=6,           # max concurrent distinct tickers short
    hold_days=5,
    stop_pct=0.25,
    use_d1_high_stop=True,
    target_pct=0.35,
    slip_side=0.005,
    stop_extra_slip=0.02,
    locate_fee=0.0075,
    borrow_annual=0.50,
    cooldown=10,               # strict 10-trading-day cooldown after exit before same ticker can be shorted again
    tax_rate=0.25,
    core_ret_daily=None,
    core_div_yield=0.0,
    start="2001-01-01",
    end=None,
    intraday_entries=None,     # optional dict: (t, j) -> (entry_px, stop_px) from intraday I3b trigger on day t
):
    """Strictly deduplicated portfolio simulator:
    - At most ONE active position per ticker j (`if j in pos: continue`).
    - If a ticker triggers multiple strategies on day t (e.g. I3b intraday AND S3a at 4pm AND S5b at 4pm),
      it is entered AT MOST ONCE at fixed `pos_pct` (3.5% or 5.0%) of portfolio equity.
    - Enforces a `cooldown`-day lockout after closing a position in ticker j so multi-day tremors on the same
      stock are never double-entered.
    """
    T, N = C.shape
    t0 = int(np.searchsorted(dates, pd.Timestamp(start)))
    t1 = T if end is None else int(np.searchsorted(dates, pd.Timestamp(end), side="right"))
    years = dates.year.to_numpy()
    daily_borrow = borrow_annual / 252.0

    initial = 100_000.0
    if core_ret_daily is None:
        cash = initial
        core_val = 0.0
        core_cost = 0.0
    else:
        cash = 0.0
        core_val = initial
        core_cost = initial

    pos = {}
    last_exit = {}
    eq = np.zeros(t1 - t0, dtype=np.float64)
    gross_short = np.zeros(t1 - t0, dtype=np.float64)
    daily_short_contrib = np.zeros(t1 - t0, dtype=np.float64)

    realized_year = 0.0
    carry = 0.0
    n_trades = 0
    n_wins = 0
    n_stops = 0
    trade_rets = []
    trade_eq_impacts = []

    for idx_t, t in enumerate(range(t0, t1)):
        # 1. Annual tax payment on prior year's net realized gains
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
                        if core_val > 0:
                            frac = min(1.0, rem_tax / core_val)
                            sold_val = core_val * frac
                            sold_basis = core_cost * frac
                            core_val -= sold_val
                            core_cost -= sold_basis
                            realized_year += (sold_val - sold_basis)

        eq_prev = cash + core_val + sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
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
                    realized_year += core_val * (core_div_yield / 252.0)
                if cash > 0:
                    intr = cash * rate_daily[t - 1]
                    cash += intr
                    realized_year += intr
                elif cash < 0:
                    debit = cash * (rate_daily[t - 1] + 0.01 / 252.0)
                    cash += debit
                    realized_year += debit

        short_pnl_before = sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        realized_short_today = 0.0

        # 3. Update & check exits for open short positions on day t
        for j, p in list(pos.items()):
            od, hd, ld, cd = float(O[t, j]), float(H[t, j]), float(L[t, j]), float(C[t, j])
            fee = p["notional0"] * (p["cur_px"] / p["entry_px"]) * daily_borrow
            cash -= fee
            realized_year -= fee
            realized_short_today -= fee
            if not np.isfinite(cd):
                continue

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
                trade_eq_impacts.append(net_tr_ret * (p["notional0"] / max(p["eq_at_entry"], 1.0)))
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

        # 4. New short entries on day t (strictly deduplicated: 1 position max per ticker j!)
        cur_eq = cash + core_val + sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        if len(pos) < max_positions and cur_eq > 0 and t < t1 - 2:
            cands = np.flatnonzero(sig_mask[t])
            if len(cands) > 0:
                cands = cands[np.argsort(-np.nan_to_num(score[t, cands], nan=-1e9), kind="stable")]
                for j in cands:
                    if len(pos) >= max_positions:
                        break
                    # STRICT DEDUPLICATION: skip if already short ticker j or within cooldown window
                    if j in pos or (t - last_exit.get(j, -10**9) < cooldown):
                        continue
                    c0 = float(C[t, j])
                    h0 = float(H[t, j])
                    if not (np.isfinite(c0) and c0 > 0 and np.isfinite(h0)):
                        continue

                    if intraday_entries is not None and (t, j) in intraday_entries:
                        # Entered intraday via I3b: check if stopped out intraday before 4pm close
                        epx, spx, intra_stopped, intra_xpx = intraday_entries[(t, j)]
                        notional = cur_eq * pos_pct
                        loc_cost = notional * locate_fee
                        cash -= loc_cost
                        realized_year -= loc_cost
                        realized_short_today -= loc_cost
                        if intra_stopped:
                            # Stopped out same day before 4pm close! Record loss immediately and put on cooldown
                            pnl = notional * (1.0 - intra_xpx / epx)
                            cash += pnl
                            realized_year += pnl
                            realized_short_today += pnl
                            net_tr_ret = (pnl - loc_cost) / notional
                            trade_rets.append(net_tr_ret)
                            trade_eq_impacts.append(net_tr_ret * pos_pct)
                            n_trades += 1
                            n_stops += 1
                            last_exit[j] = t
                            continue
                        else:
                            entry_px = epx
                            stop_px = spx
                    else:
                        entry_px = c0 * (1.0 - slip_side)
                        stop_px = entry_px * (1.0 + stop_pct)
                        if use_d1_high_stop:
                            stop_px = min(stop_px, max(h0 * 1.01, entry_px * 1.08))
                        notional = cur_eq * pos_pct
                        loc_cost = notional * locate_fee
                        cash -= loc_cost
                        realized_year -= loc_cost
                        realized_short_today -= loc_cost

                    tgt_px = entry_px * (1.0 - target_pct) if target_pct > 0 else -1.0
                    pos[j] = {
                        "notional0": notional,
                        "eq_at_entry": cur_eq,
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

    final_val = eq[-1]
    if tax_rate > 0:
        unreal_short = sum(p["notional0"] * (1.0 - p["cur_px"] / p["entry_px"]) for p in pos.values())
        unreal_core = (core_val - core_cost) if core_ret_daily is not None else 0.0
        base = realized_year + carry + unreal_short + unreal_core
        if base > 0:
            final_val -= tax_rate * base

    s_eq = pd.Series(eq, index=dates[t0:t1])
    yrs = (s_eq.index[-1] - s_eq.index[0]).days / 365.25
    cagr_final = (final_val / initial) ** (1.0 / max(yrs, 1e-6)) - 1.0
    p_stats = mt.perf(s_eq)
    worst_tr_eq = float(np.min(trade_eq_impacts)) if trade_eq_impacts else 0.0
    p01_tr_eq = float(np.percentile(trade_eq_impacts, 1)) if trade_eq_impacts else 0.0
    return {
        "equity": s_eq,
        "cagr": cagr_final,
        "max_dd": mt.max_dd(s_eq),
        "sharpe": p_stats["sharpe"],
        "mar": cagr_final / max(abs(mt.max_dd(s_eq)), 1e-6),
        "avg_gross_short": float(np.mean(gross_short)),
        "trades_total": n_trades,
        "trades_yr": n_trades / max(yrs, 1.0),
        "win_rate": n_wins / max(n_trades, 1),
        "stop_rate": n_stops / max(n_trades, 1),
        "worst_trade_eq_hit": worst_tr_eq,
        "p01_trade_eq_hit": p01_tr_eq,
        "daily_short_contrib": pd.Series(daily_short_contrib, index=dates[t0:t1]),
    }


def main():
    panel = mod01.build_or_load_sc_panel(force=False)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]
    T, N = C.shape

    prev_c = ind.shift(C, 1)
    prev_raw = ind.shift(RAW, 1)
    prev_dv50 = ind.shift(ind.sma(np.nan_to_num(DV, nan=0.0), 50), 1)
    s200_prev = ind.shift(ind.sma(C, 200), 1)
    hi52_prev = ind.shift(ind.rolling_max(H, 252), 1)

    liq_prev = (prev_raw >= 10.0) & (prev_dv50 >= 5e6) & np.isfinite(prev_c)
    dv_masked = np.where(liq_prev, prev_dv50, np.nan)
    ranks_prev = pd.DataFrame(dv_masked).rank(axis=1, ascending=False, method="first").to_numpy()
    is_top500_prev = liq_prev & (ranks_prev <= 500)
    split_near = (SPLIT > 0) | (ind.shift(SPLIT, 1) > 0) | (ind.shift(SPLIT, -1) > 0)

    with np.errstate(divide="ignore", invalid="ignore"):
        gap_open = O / prev_c - 1.0
        surge_high = H / prev_c - 1.0
        ret_close = C / prev_c - 1.0
        close_in_range = (C - L) / np.maximum(H - L, 1e-6)
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )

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

    # The 3 Strategies:
    # 1. S3a: Open Gap >= +100% & Close < Open (Red Gap-and-Crap Candle)
    sig_S3a = sc_base & (gap_open >= 1.00) & (C < O)

    # 2. S5b: Intraday High >= +100% & Close_in_Range <= 0.50 & Close >= +30% & Bagholder Structure
    sig_S5b = sc_base & (surge_high >= 1.00) & (close_in_range <= 0.50) & (ret_close >= 0.30) & bagholder_struct

    # 3. I3b (Daily-bar & Intraday realization): Open Gap >= +75%, Morning/Intraday Push >= +10% above Open
    #    reaching >= +100% total (H >= 2.0 * prev_c and H >= 1.10 * O), then fails below 9:30 AM Open (C < O) & still up >= +30%
    sig_I3b_daily = sc_base & (gap_open >= 0.75) & (surge_high >= 1.00) & (H >= O * 1.10) & (C < O) & (ret_close >= 0.30)

    # Combined Union Signal Mask (Boolean OR -> never triggers twice on the same (t, j)!)
    sig_combined = sig_S3a | sig_S5b | sig_I3b_daily

    # Priority Score when > max_positions trigger on the same day:
    # Prioritize S3a (highest Sharpe) first, then I3b, then S5b, ranked by surge/fade intensity
    fade_score = (surge_high - ret_close) / np.maximum(surge_high, 0.50)
    priority_score = fade_score + 2.0 * sig_S3a.astype(float) + 1.0 * sig_I3b_daily.astype(float)

    # =========================================================================
    # 1. OVERLAP & STRICT DEDUPLICATION AUDIT
    # =========================================================================
    t_2001 = int(np.searchsorted(dates, pd.Timestamp("2001-01-01")))
    t_2019 = int(np.searchsorted(dates, pd.Timestamp("2019-01-01")))
    for era, a, b in [("Full 2001-2026", t_2001, T), ("OOS 2019-2026", t_2019, T)]:
        n_s3a = int(np.sum(sig_S3a[a:b]))
        n_s5b = int(np.sum(sig_S5b[a:b]))
        n_i3b = int(np.sum(sig_I3b_daily[a:b]))
        n_raw_sum = n_s3a + n_s5b + n_i3b
        n_union = int(np.sum(sig_combined[a:b]))
        only_s3a = int(np.sum(sig_S3a[a:b] & (~sig_S5b[a:b]) & (~sig_I3b_daily[a:b])))
        only_s5b = int(np.sum(sig_S5b[a:b] & (~sig_S3a[a:b]) & (~sig_I3b_daily[a:b])))
        only_i3b = int(np.sum(sig_I3b_daily[a:b] & (~sig_S3a[a:b]) & (~sig_S5b[a:b])))
        overlap_2plus = n_union - (only_s3a + only_s5b + only_i3b)
        print(f"\n=== OVERLAP & DEDUPLICATION AUDIT ({era}) ===")
        print(f"  Raw Signal Counts if Summed Separately: S3a={n_s3a} + S5b={n_s5b} + I3b={n_i3b} = {n_raw_sum} signals")
        print(f"  Same-Day Overlap (Triggered >=2 of the 3 strategies on the same day): {overlap_2plus} events ({n_raw_sum - n_union} duplicates removed!)")
        print(f"  Unique Same-Day Union Signals: {n_union} (Unique S3a-only: {only_s3a}, Unique S5b-only: {only_s5b}, Unique I3b-only: {only_i3b}, Multi-Strategy Overlap: {overlap_2plus})")

    # Load SPY, SPMO, and T-bill rates
    irx = prices.load("^IRX")
    rate_daily = (irx["close"].reindex(dates).ffill().fillna(0.0).to_numpy() / 100.0 / 252.0) if irx is not None else np.zeros(T)

    spy_df = prices.load("SPY")
    spy_tr = prices.to_bars(spy_df, div_adjust=True)["close"].reindex(dates).ffill()
    spy_ret = spy_tr.pct_change().fillna(0.0).to_numpy()

    qqq_df = prices.load("QQQ")
    qqq_tr = prices.to_bars(qqq_df, div_adjust=True)["close"].reindex(dates).ffill()
    qqq_ret = qqq_tr.pct_change().fillna(0.0).to_numpy()

    spmo_df = prices.load("SPMO")
    spmo_tr = prices.to_bars(spmo_df, div_adjust=True)["close"].reindex(dates).ffill()
    spmo_ret_raw = spmo_tr.pct_change()
    spmo_ret_arr = np.where(spmo_ret_raw.notna(), spmo_ret_raw.fillna(0.0).to_numpy(), 0.5 * spy_ret + 0.5 * qqq_ret)

    # =========================================================================
    # 2. PORTFOLIO BACKTESTS AT 3.5% AND 5.0% FIXED NOTIONAL PER SHORT
    # =========================================================================
    configs = [
        ("1. Standalone (T-Bill + Combined Dedup Shorts) @ 3.5%/short (Max 6 = 21% Gross)", 0.035, 6, 5, None, 0.0),
        ("2. Standalone (T-Bill + Combined Dedup Shorts) @ 5.0%/short (Max 6 = 30% Gross)", 0.050, 6, 5, None, 0.0),
        ("3. Standalone (T-Bill + Combined Dedup Shorts) @ 5.0%/short (Max 8 = 40% Gross)", 0.050, 8, 5, None, 0.0),
        ("4. Standalone Fast 3-Day Hold @ 5.0%/short (Max 6 = 30% Gross)",                 0.050, 6, 3, None, 0.0),
        ("5. Stacked: 100% SPY Core + Combined Dedup Shorts @ 3.5%/short (Max 6)",         0.035, 6, 5, spy_ret, 0.015),
        ("6. Stacked: 100% SPY Core + Combined Dedup Shorts @ 5.0%/short (Max 6)",         0.050, 6, 5, spy_ret, 0.015),
        ("7. Stacked: 100% SPMO Core + Combined Dedup Shorts @ 3.5%/short (Max 6)",        0.035, 6, 5, spmo_ret_arr, 0.010),
        ("8. Stacked: 100% SPMO Core + Combined Dedup Shorts @ 5.0%/short (Max 6)",        0.050, 6, 5, spmo_ret_arr, 0.010),
    ]

    for era_name, start_dt, end_dt in [
        ("TRAIN (2001-2018)", "2001-01-01", "2018-12-31"),
        ("OUT-OF-SAMPLE (2019-2026)", "2019-01-01", None),
        ("FULL 25-YEAR (2001-2026)", "2001-01-01", None),
    ]:
        rows = []
        for label, pos_pct, max_p, h_days, core_r, div_y in configs:
            res_pre = sim_fixed_notional_portfolio(
                O, H, L, C, dates, sig_combined, priority_score, rate_daily,
                pos_pct=pos_pct, max_positions=max_p, hold_days=h_days,
                stop_pct=0.25, use_d1_high_stop=True, target_pct=0.35,
                tax_rate=0.0, core_ret_daily=core_r, core_div_yield=div_y,
                start=start_dt, end=end_dt,
            )
            res_tax = sim_fixed_notional_portfolio(
                O, H, L, C, dates, sig_combined, priority_score, rate_daily,
                pos_pct=pos_pct, max_positions=max_p, hold_days=h_days,
                stop_pct=0.25, use_d1_high_stop=True, target_pct=0.35,
                tax_rate=0.25, core_ret_daily=core_r, core_div_yield=div_y,
                start=start_dt, end=end_dt,
            )
            rows.append({
                "Configuration": label,
                "PreTax_CAGR": res_pre["cagr"],
                "After25Tax_CAGR": res_tax["cagr"],
                "AfterTax_MaxDD": res_tax["max_dd"],
                "Sharpe": res_tax["sharpe"],
                "MAR": res_tax["mar"],
                "Avg_Gross_Short": res_tax["avg_gross_short"],
                "Unique_Trades_Total": res_tax["trades_total"],
                "Trades/Yr": res_tax["trades_yr"],
                "Win%": res_tax["win_rate"],
                "Stop%": res_tax["stop_rate"],
                "Worst_Single_Trade_Portfolio_Hit": res_tax["worst_trade_eq_hit"],
                "P01_Single_Trade_Portfolio_Hit": res_tax["p01_trade_eq_hit"],
            })
        df_era = pd.DataFrame(rows).set_index("Configuration")
        print(f"\n==================== COMBINED DEDUPLICATED PORTFOLIO RESULTS: {era_name} ====================")
        print(df_era.round(4).to_string())
        tag = "train" if "TRAIN" in era_name else ("oos" if "OUT-OF-SAMPLE" in era_name else "full")
        df_era.to_csv(OUT_DIR / f"stage10_combined_dedup_{tag}.csv")

    # =========================================================================
    # 3. TRUE 60m INTRADAY COMBINED ENGINE (NOV 2024 - OCT 2026)
    # Verifies combining Intraday I3b + 4:00 PM S3a + 4:00 PM S5b using actual 60m bars!
    # =========================================================================
    with open(OUT_DIR / "bars_1h_cache.pkl", "rb") as f:
        bars_1h = pickle.load(f)

    t_2024 = int(np.searchsorted(dates, pd.Timestamp("2024-11-15")))
    sig_comb_1h = sig_combined.copy()
    intraday_i3b_map = {}
    slip = 0.005
    stop_slip = 0.02

    # Scan 60m bars for intraday I3b triggers (even if they bounced slightly above Open by 4pm!)
    ev_1h_mask = sc_base & (gap_open >= 0.75) & (surge_high >= 1.00)
    ev_1h_mask[:t_2024] = False
    ts_1h, js_1h = np.nonzero(ev_1h_mask)
    for t, j in zip(ts_1h, js_1h):
        sym = tickers[j]
        if sym not in bars_1h:
            continue
        sub = bars_1h[sym]
        day_str = dates[t].strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 4:
            continue
        scale = float(C[t, j]) / float(d1["Close"].iloc[-1])
        o_b = d1["Open"].to_numpy(float) * scale
        h_b = d1["High"].to_numpy(float) * scale
        c_b = d1["Close"].to_numpy(float) * scale
        pc = float(prev_c[t, j])
        cum_high = np.maximum.accumulate(h_b)
        if o_b[0] >= 1.75 * pc and h_b[0] >= o_b[0] * 1.10:
            for b in range(1, len(d1) - 1):
                if cum_high[b] >= 2.0 * pc and c_b[b] < o_b[0] and c_b[b] >= 1.30 * pc:
                    epx = c_b[b] * (1.0 - slip)
                    spx = min(epx * 1.25, max(o_b[0] * 1.05, h_b[b] * 1.01))
                    # Check if stopped out intraday on remaining 1h bars before 4pm
                    intra_stopped = False
                    intra_xpx = c_b[-1]
                    for k in range(b + 1, len(d1)):
                        if h_b[k] >= spx:
                            intra_stopped = True
                            intra_xpx = spx * (1.0 + slip + stop_slip)
                            break
                    intraday_i3b_map[(t, j)] = (epx, spx, intra_stopped, intra_xpx)
                    sig_comb_1h[t, j] = True
                    break

    print(f"\n=== TRUE 60m INTRADAY + 4PM COMBINED ENGINE (NOV 2024 - OCT 2026, {len(intraday_i3b_map)} Intraday I3b Triggers Merged & Deduplicated) ===")
    for pos_pct, max_p in [(0.035, 6), (0.050, 6)]:
        r_st = sim_fixed_notional_portfolio(
            O, H, L, C, dates, sig_comb_1h, priority_score, rate_daily,
            pos_pct=pos_pct, max_positions=max_p, hold_days=4,
            tax_rate=0.25, core_ret_daily=None,
            start="2024-11-15", end=None, intraday_entries=intraday_i3b_map,
        )
        r_spy = sim_fixed_notional_portfolio(
            O, H, L, C, dates, sig_comb_1h, priority_score, rate_daily,
            pos_pct=pos_pct, max_positions=max_p, hold_days=4,
            tax_rate=0.25, core_ret_daily=spy_ret, core_div_yield=0.015,
            start="2024-11-15", end=None, intraday_entries=intraday_i3b_map,
        )
        print(f"  @{pos_pct*100:.1f}%/short (Max {max_p} concurrent) | Standalone After-Tax CAGR: {r_st['cagr']*100:6.2f}% (MaxDD {r_st['max_dd']*100:6.2f}%, Sharpe {r_st['sharpe']:.2f}, Worst Trade Hit {r_st['worst_trade_eq_hit']*100:5.2f}%, {r_st['trades_total']} unique trades)")
        print(f"  @{pos_pct*100:.1f}%/short (Max {max_p} concurrent) | Stacked on 100% SPY After-Tax CAGR: {r_spy['cagr']*100:6.2f}% (MaxDD {r_spy['max_dd']*100:6.2f}%, Sharpe {r_spy['sharpe']:.2f})")

    # =========================================================================
    # 4. 20,000-PATH 15-YEAR DICE MONTE CARLO EXPECTED CAGR AFTER 25% TAX
    # =========================================================================
    for pos_pct, label_sz in [(0.035, "3.5%_Per_Short_Max6"), (0.050, "5.0%_Per_Short_Max6")]:
        res_full_st = sim_fixed_notional_portfolio(
            O, H, L, C, dates, sig_combined, priority_score, rate_daily,
            pos_pct=pos_pct, max_positions=6, hold_days=5,
            tax_rate=0.0, core_ret_daily=None, start="2001-01-01",
        )
        spy_s = pd.Series(spy_ret, index=dates)
        rate_s = pd.Series(rate_daily, index=dates)
        dice_df = mod03.run_dice_8_distributions(
            res_full_st["daily_short_contrib"], spy_s, spy_s, rate_s,
            label=f"Combined_Dedup_{label_sz}", n_paths=20_000, horizon_yrs=15
        )
        dice_df.to_csv(OUT_DIR / f"stage10_dice_{label_sz}.csv")


if __name__ == "__main__":
    main()
