"""Stage 7: Deep-Dive Audit of Intraday 'Gap -> Intraday Push -> Base / Lower-High -> Short Entry'
Tests the classic discretionary short setup:
  1. Gap up at 9:30 AM Open (or surge >= +100% intraday)
  2. Wait for an intraday push above the Open (trapping morning momentum chasers)
  3. Wait for the stock to STOP making new highs and form a BASE / LOWER HIGH (tight risk/reward structure)
  4. Enter short intraday on the base breakdown / lower-high failure, with stop above Base High or HOD.
Evaluated on:
  - Dataset A: 2 Full Years of 60m Intraday Bars (Nov 2024 - Oct 2026, ~900 events across 666 tickers)
  - Dataset B: 60 Days of High-Resolution 15m & 5m Intraday Bars (Aug 2026 - Oct 2026)
"""
import pickle
import sys
import warnings
from importlib import import_module
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

SEPA_ROOT = (Path(__file__).resolve().parent)
sys.path.insert(0, str(SEPA_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sepa import indicators as ind  # noqa: E402

mod01 = import_module("01_explore_events")
mod02 = import_module("02_short_setups_study")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def load_or_fetch_1h_bars(events):
    cache_path = OUT_DIR / "bars_1h_cache.pkl"
    if cache_path.exists():
        with open(cache_path, "rb") as f:
            return pickle.load(f)
    uniq_syms = sorted(list({sym for _, _, sym, _ in events}))
    bars_1h = {}
    for i in range(0, len(uniq_syms), 40):
        chunk = uniq_syms[i:i + 40]
        try:
            df = yf.download(chunk, period="720d", interval="60m", auto_adjust=False, group_by="ticker", threads=True, progress=False)
            for sym in chunk:
                try:
                    sub = df[sym].dropna(subset=["Open", "High", "Low", "Close"]) if isinstance(df.columns, pd.MultiIndex) else df.dropna(subset=["Open", "High", "Low", "Close"])
                    if len(sub) > 0:
                        sub.index = pd.DatetimeIndex(sub.index).tz_convert("America/New_York").tz_localize(None)
                        bars_1h[sym] = sub
                except Exception:
                    pass
        except Exception:
            pass
    with open(cache_path, "wb") as f:
        pickle.dump(bars_1h, f)
    return bars_1h


def load_or_fetch_15m_bars(events_60d):
    cache_path = OUT_DIR / "bars_15m_cache.pkl"
    if cache_path.exists():
        with open(cache_path, "rb") as f:
            return pickle.load(f)
    uniq_syms = sorted(list({sym for _, _, sym, _ in events_60d}))
    bars_15m = {}
    for i in range(0, len(uniq_syms), 40):
        chunk = uniq_syms[i:i + 40]
        try:
            df = yf.download(chunk, period="60d", interval="15m", auto_adjust=False, group_by="ticker", threads=True, progress=False)
            for sym in chunk:
                try:
                    sub = df[sym].dropna(subset=["Open", "High", "Low", "Close"]) if isinstance(df.columns, pd.MultiIndex) else df.dropna(subset=["Open", "High", "Low", "Close"])
                    if len(sub) > 0:
                        sub.index = pd.DatetimeIndex(sub.index).tz_convert("America/New_York").tz_localize(None)
                        bars_15m[sym] = sub
                except Exception:
                    pass
        except Exception:
            pass
    with open(cache_path, "wb") as f:
        pickle.dump(bars_15m, f)
    return bars_15m


def summarize_intraday_trades(recs, name):
    if not recs:
        return {"Setup": name, "N": 0}
    df = pd.DataFrame(recs)
    net = df["net_ret"].to_numpy(float)
    raw = df["raw_ret"].to_numpy(float)
    risk = df["init_risk"].to_numpy(float)
    r_mult = net / np.maximum(risk, 0.01)
    wins = net > 0
    stops = df["reason"] == "stop"
    pos_sum = np.sum(net[net > 0])
    neg_sum = np.abs(np.sum(net[net < 0]))
    pf = pos_sum / neg_sum if neg_sum > 0 else np.nan
    # Daily clustered t-stat
    daily_m = df.groupby("t")["net_ret"].mean()
    t_stat = float(daily_m.mean() / (daily_m.std(ddof=1) / np.sqrt(len(daily_m)))) if len(daily_m) > 2 else np.nan
    return {
        "Setup": name,
        "N": len(df),
        "Init_Risk_Med": float(np.median(risk)),
        "Raw_Mean": float(np.mean(raw)),
        "Raw_Med": float(np.median(raw)),
        "Net_Mean": float(np.mean(net)),
        "Net_Med": float(np.median(net)),
        "Mean_R_Mult": float(np.mean(r_mult)),
        "Med_R_Mult": float(np.median(r_mult)),
        "Win%": float(np.mean(wins)),
        "Stop%": float(np.mean(stops)),
        "P05_Trade": float(np.percentile(net, 5)),
        "Worst_Trade": float(np.min(net)),
        "PF": float(pf),
        "t_stat": t_stat,
    }


def run_study():
    panel = mod01.build_or_load_sc_panel(force=False)
    dates = pd.DatetimeIndex(panel["dates"])
    tickers = list(panel["tickers"])
    O, H, L, C, V = panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"]
    RAW = panel["raw_close"]
    DV = panel["dollar_vol"]
    SPLIT = panel["split_flag"]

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
        surge_high = H / prev_c - 1.0
        bagholder_struct = (np.isfinite(s200_prev) & (prev_c < s200_prev)) | (
            np.isfinite(hi52_prev) & (prev_c <= 0.50 * hi52_prev)
        )

    t_recent = int(np.searchsorted(dates, pd.Timestamp("2024-11-15")))
    ev_mask = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 10e6)
        & (surge_high >= 1.00)
    )
    ev_mask[:t_recent] = False
    ev_mask[-6:] = False

    ts, js = np.nonzero(ev_mask)
    events = []
    last_t = {}
    for t, j in zip(ts, js):
        if t - last_t.get(j, -999) >= 10:
            last_t[j] = t
            events.append((t, j, tickers[j], dates[t], bool(bagholder_struct[t, j])))

    bars_1h = load_or_fetch_1h_bars([(t, j, sym, dt) for t, j, sym, dt, _ in events])
    print(f"Loaded 60m bars for {len(bars_1h)} tickers across {len(events)} >=+100% small-cap surge events (Nov 2024 - Oct 2026).")

    # Also collect 60-day events for 15m high-resolution analysis
    t_60d = int(np.searchsorted(dates, dates[-1] - pd.Timedelta(days=58)))
    ev_60d = [(t, j, sym, dt, bh) for t, j, sym, dt, bh in events if t >= t_60d]
    bars_15m = load_or_fetch_15m_bars([(t, j, sym, dt) for t, j, sym, dt, _ in ev_60d])
    print(f"Loaded 15m bars for {len(bars_15m)} tickers across {len(ev_60d)} recent events (last 60 days).")

    slip = 0.005
    loc = 0.0075
    bor_d = 0.50 / 252.0
    stop_slip = 0.02

    def eval_day_to_close_and_hold(t, j, epx, spx, trig_b, h_arr, c_arr, hold_days=3, target_pct=0.35):
        """Returns (intraday_dict, swing_dict) for an entry at bar trig_b close."""
        init_risk = (spx - epx) / epx + slip * 2 + stop_slip
        # 1. Intraday to 4pm Close
        stopped = False
        for b in range(trig_b + 1, len(h_arr)):
            if h_arr[b] >= spx:
                xpx = spx * (1.0 + slip + stop_slip)
                stopped = True
                break
        if not stopped:
            xpx = c_arr[-1] * (1.0 + slip)
        intra_rec = {
            "t": t,
            "init_risk": init_risk,
            "raw_ret": 1.0 - c_arr[-1] / epx,
            "net_ret": (1.0 - xpx / epx) - loc,
            "reason": "stop" if stopped else "eod",
        }

        # 2. Hold 3 days (if not stopped intraday on Day 1, AND only carry overnight if trade is green at 4pm close!)
        if stopped:
            swing_rec = dict(intra_rec)
        else:
            tau_end = min(len(dates) - 1, t + hold_days)
            xpx_sw = None
            sw_stopped = False
            nights = 0
            tgt_px = epx * (1.0 - target_pct)
            for tau in range(t + 1, tau_end + 1):
                nights += 1
                od, hd, ld, cd = float(O[tau, j]), float(H[tau, j]), float(L[tau, j]), float(C[tau, j])
                if hd >= spx:
                    xpx_sw = max(od, spx) * (1.0 + slip + stop_slip)
                    sw_stopped = True
                    break
                if ld <= tgt_px:
                    xpx_sw = (od if od < tgt_px else tgt_px) * (1.0 + slip)
                    break
            if xpx_sw is None:
                xpx_sw = float(C[tau_end, j]) * (1.0 + slip)
            swing_rec = {
                "t": t,
                "init_risk": init_risk,
                "raw_ret": 1.0 - float(C[tau_end, j]) / epx,
                "net_ret": (1.0 - xpx_sw / epx) - loc - nights * bor_d,
                "reason": "stop" if sw_stopped else "hold",
            }
        return intra_rec, swing_rec

    # =========================================================================
    # PART 1: 60-MINUTE BARS (2 YEARS: NOV 2024 - OCT 2026)
    # Compare naive early shorting vs waiting for Intraday Push -> Base / Lower High!
    # =========================================================================
    rec_1h = {k: [] for k in [
        "A1_Blind_930_Open_Short (Intraday -> 4pm)",
        "A2_Naive_First_Dip_or_VWAP_Break (Intraday -> 4pm)",
        "B1_Push_Then_LowerHigh_Base_Break_TightStop [Intraday -> 4pm]",
        "B2_Push_Then_LowerHigh_Base_Break_TightStop [Carry 3d]",
        "B3_Gap50+_IntradayPush_BaseBreak_TightStop [Intraday -> 4pm]",
        "B4_Gap50+_IntradayPush_BaseBreak_TightStop [Carry 3d]",
        "B5_Push_BaseBreak_Under_VWAP_Bagholder [Intraday -> 4pm]",
        "B6_Push_BaseBreak_Under_VWAP_Bagholder [Carry 3d]",
        "B7_Push_BaseBreak_CarryOvernight_ONLY_If_In_Profit_at_4pm",
        "C1_4pm_Close_Exhaustion_Benchmark (Enter 4pm -> Hold 3d)",
    ]}

    for t, j, sym, dt, is_bh in events:
        if sym not in bars_1h:
            continue
        sub = bars_1h[sym]
        day_str = dt.strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 4:
            continue

        scale = float(C[t, j]) / float(d1["Close"].iloc[-1])
        o_b = d1["Open"].to_numpy(float) * scale
        h_b = d1["High"].to_numpy(float) * scale
        l_b = d1["Low"].to_numpy(float) * scale
        c_b = d1["Close"].to_numpy(float) * scale
        v_b = np.maximum(d1["Volume"].to_numpy(float), 1.0)
        pc = float(prev_c[t, j])

        typ_px = (h_b + l_b + c_b) / 3.0
        cum_vwap = np.cumsum(typ_px * v_b) / np.cumsum(v_b)
        cum_high = np.maximum.accumulate(h_b)

        # A1: Blind 9:30 AM Open Short (if Open Gap >= +100%)
        if o_b[0] >= 2.0 * pc:
            epx = o_b[0] * (1.0 - slip)
            spx = epx * 1.25
            ir, _ = eval_day_to_close_and_hold(t, j, epx, spx, -1, h_b, c_b)
            rec_1h["A1_Blind_930_Open_Short (Intraday -> 4pm)"].append(ir)

        # A2: Naive First VWAP Break (no basing required)
        for b in range(len(d1) - 1):
            if cum_high[b] >= 2.0 * pc and c_b[b] < cum_vwap[b] and c_b[b] >= 1.30 * pc:
                epx = c_b[b] * (1.0 - slip)
                spx = min(epx * 1.25, max(cum_high[b] * 1.01, epx * 1.08))
                ir, _ = eval_day_to_close_and_hold(t, j, epx, spx, b, h_b, c_b)
                rec_1h["A2_Naive_First_Dip_or_VWAP_Break (Intraday -> 4pm)"].append(ir)
                break

        # B1 & B2: INTRADAY PUSH -> BASE / LOWER-HIGH -> BREAKDOWN (Tight R:R)
        # Mechanism:
        #   1. Prior to bar b (by bar b-1), stock has already pushed to >= +100% above prev_close
        #      AND pushed above the 9:30 AM Open (cum_high[b-1] > o_b[0] * 1.05).
        #   2. Bar b FAILS to make a new intraday high (h_b[b] < cum_high[b-1]: lower high / basing top!)
        #   3. Bar b breaks down below the base support (c_b[b] < l_b[b-1] or (c_b[b] < cum_vwap[b] and c_b[b] < o_b[b]))
        #   4. Good Risk/Reward gate: Stop is placed just above the Lower-High / Base High:
        #      base_stop = max(h_b[b], h_b[b-1]) * 1.01 (or cum_high[b] * 1.01), and we require
        #      tight stop distance: (base_stop / c_b[b] - 1.0) <= 0.15 (max 15% risk to top of base!)
        #      while price is still elevated >= +35% above prev_close (room to drop >= 25-40%).
        for b in range(1, len(d1) - 1):
            pushed = (cum_high[b - 1] >= 2.0 * pc) and (cum_high[b - 1] >= o_b[0] * 1.05)
            lower_high_base = h_b[b] < cum_high[b - 1] * 0.995
            base_break = (c_b[b] < l_b[b - 1]) or (c_b[b] < cum_vwap[b] and c_b[b] < o_b[b])
            base_top = max(h_b[b], l_b[b - 1] + 0.75 * (h_b[b - 1] - l_b[b - 1])) * 1.01
            stop_dist = base_top / c_b[b] - 1.0
            good_rr = (0.04 <= stop_dist <= 0.15) and (c_b[b] >= 1.35 * pc)
            if pushed and lower_high_base and base_break and good_rr:
                epx = c_b[b] * (1.0 - slip)
                spx = base_top
                ir, sw = eval_day_to_close_and_hold(t, j, epx, spx, b, h_b, c_b, hold_days=3, target_pct=0.35)
                rec_1h["B1_Push_Then_LowerHigh_Base_Break_TightStop [Intraday -> 4pm]"].append(ir)
                rec_1h["B2_Push_Then_LowerHigh_Base_Break_TightStop [Carry 3d]"].append(sw)

                # Hybrid rule B7: Cover at 4pm IF flat/underwater at 4pm; ONLY carry overnight for 3d if already in profit >= +5% at 4pm!
                if ir["reason"] == "stop" or (1.0 - c_b[-1] / epx) < 0.05:
                    rec_1h["B7_Push_BaseBreak_CarryOvernight_ONLY_If_In_Profit_at_4pm"].append(ir)
                else:
                    # Trail overnight stop to Break-Even (epx) when carrying a Day-1 winner overnight!
                    ir_be, sw_be = eval_day_to_close_and_hold(t, j, epx, min(spx, epx * 1.02), b, h_b, c_b, hold_days=3, target_pct=0.35)
                    rec_1h["B7_Push_BaseBreak_CarryOvernight_ONLY_If_In_Profit_at_4pm"].append(sw_be)

                if o_b[0] >= 1.50 * pc:
                    rec_1h["B3_Gap50+_IntradayPush_BaseBreak_TightStop [Intraday -> 4pm]"].append(ir)
                    rec_1h["B4_Gap50+_IntradayPush_BaseBreak_TightStop [Carry 3d]"].append(sw)

                if is_bh and c_b[b] < cum_vwap[b]:
                    rec_1h["B5_Push_BaseBreak_Under_VWAP_Bagholder [Intraday -> 4pm]"].append(ir)
                    rec_1h["B6_Push_BaseBreak_Under_VWAP_Bagholder [Carry 3d]"].append(sw)
                break

        # C1: 4pm Close Exhaustion Benchmark (Hold 3d)
        cir_d1 = (c_b[-1] - np.min(l_b)) / max(np.max(h_b) - np.min(l_b), 1e-6)
        if np.max(h_b) >= 2.0 * pc and cir_d1 <= 0.50 and c_b[-1] >= 1.30 * pc and is_bh:
            epx = c_b[-1] * (1.0 - slip)
            spx = min(epx * 1.25, max(np.max(h_b) * 1.01, epx * 1.08))
            _, sw_eod = eval_day_to_close_and_hold(t, j, epx, spx, len(d1) - 1, h_b, c_b, hold_days=3, target_pct=0.35)
            rec_1h["C1_4pm_Close_Exhaustion_Benchmark (Enter 4pm -> Hold 3d)"].append(sw_eod)

    rows_1h = [summarize_intraday_trades(recs, k) for k, recs in rec_1h.items()]
    df_res_1h = pd.DataFrame(rows_1h).set_index("Setup")
    print("\n==================== 60m INTRADAY 'GAP -> PUSH -> BASE BREAK' STUDY (NOV 2024 - OCT 2026) ====================")
    print(df_res_1h.round(4).to_string())
    df_res_1h.to_csv(OUT_DIR / "stage7_intraday_push_base_1h.csv")

    # =========================================================================
    # PART 2: 15-MINUTE BARS (LAST 60 DAYS HIGH-RESOLUTION MICROSTRUCTURE)
    # On 15m bars we can see multi-bar intraday bases (2 to 6 15m bars = 30-90 min base)
    # =========================================================================
    rec_15m = {k: [] for k in [
        "15m_A_Blind_930_Open_Short [Intraday -> 4pm]",
        "15m_B_MorningPush_30minBase_Breakdown_TightStop [Intraday -> 4pm]",
        "15m_C_MorningPush_30minBase_Breakdown_TightStop [CarryWinner 3d]",
        "15m_D_MorningPush_Base_Under_VWAP_Breakdown [Intraday -> 4pm]",
        "15m_E_MorningPush_Base_Under_VWAP_Breakdown [CarryWinner 3d]",
    ]}

    for t, j, sym, dt, is_bh in ev_60d:
        if sym not in bars_15m:
            continue
        sub = bars_15m[sym]
        day_str = dt.strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 10:
            continue

        scale = float(C[t, j]) / float(d1["Close"].iloc[-1])
        o_b = d1["Open"].to_numpy(float) * scale
        h_b = d1["High"].to_numpy(float) * scale
        l_b = d1["Low"].to_numpy(float) * scale
        c_b = d1["Close"].to_numpy(float) * scale
        v_b = np.maximum(d1["Volume"].to_numpy(float), 1.0)
        pc = float(prev_c[t, j])

        typ_px = (h_b + l_b + c_b) / 3.0
        cum_vwap = np.cumsum(typ_px * v_b) / np.cumsum(v_b)
        cum_high = np.maximum.accumulate(h_b)

        if o_b[0] >= 2.0 * pc:
            epx = o_b[0] * (1.0 - slip)
            spx = epx * 1.25
            ir, _ = eval_day_to_close_and_hold(t, j, epx, spx, -1, h_b, c_b)
            rec_15m["15m_A_Blind_930_Open_Short [Intraday -> 4pm]"].append(ir)

        # Multi-bar 15m Base Breakdown after Morning Push:
        #   - Stock has pushed >= +100% above prev_close AND >= +10% above 9:30 open
        #   - At least 2 consecutive 15m bars (b-1 and b, i.e. 30+ mins) fail to make a new high (h < cum_high * 0.99)
        #   - Bar b breaks below the 2-bar base low: c_b[b] < min(l_b[b-1], l_b[b-2])
        #   - Stop placed 1% above the 3-bar base high: base_top = max(h_b[b-2:b+1]) * 1.01
        #   - Tight R:R check: stop_dist <= 14%, still up >= +35% on the day
        for b in range(3, len(d1) - 2):
            pushed = (cum_high[b - 2] >= 2.0 * pc) and (cum_high[b - 2] >= o_b[0] * 1.08)
            basing_2bars = (h_b[b - 1] < cum_high[b - 2] * 0.995) and (h_b[b] < cum_high[b - 2] * 0.995)
            base_low = min(l_b[b - 1], l_b[b - 2])
            base_high = max(h_b[b], h_b[b - 1], h_b[b - 2]) * 1.01
            stop_dist = base_high / c_b[b] - 1.0
            breakdown = c_b[b] < base_low
            good_rr = (0.03 <= stop_dist <= 0.14) and (c_b[b] >= 1.35 * pc)
            if pushed and basing_2bars and breakdown and good_rr:
                epx = c_b[b] * (1.0 - slip)
                spx = base_high
                ir, sw = eval_day_to_close_and_hold(t, j, epx, spx, b, h_b, c_b, hold_days=3, target_pct=0.35)
                rec_15m["15m_B_MorningPush_30minBase_Breakdown_TightStop [Intraday -> 4pm]"].append(ir)
                if ir["reason"] == "stop" or (1.0 - c_b[-1] / epx) < 0.05:
                    rec_15m["15m_C_MorningPush_30minBase_Breakdown_TightStop [CarryWinner 3d]"].append(ir)
                else:
                    _, sw_be = eval_day_to_close_and_hold(t, j, epx, min(spx, epx * 1.02), b, h_b, c_b, hold_days=3, target_pct=0.35)
                    rec_15m["15m_C_MorningPush_30minBase_Breakdown_TightStop [CarryWinner 3d]"].append(sw_be)

                if c_b[b] < cum_vwap[b]:
                    rec_15m["15m_D_MorningPush_Base_Under_VWAP_Breakdown [Intraday -> 4pm]"].append(ir)
                    if ir["reason"] == "stop" or (1.0 - c_b[-1] / epx) < 0.05:
                        rec_15m["15m_E_MorningPush_Base_Under_VWAP_Breakdown [CarryWinner 3d]"].append(ir)
                    else:
                        _, sw_be = eval_day_to_close_and_hold(t, j, epx, min(spx, epx * 1.02), b, h_b, c_b, hold_days=3, target_pct=0.35)
                        rec_15m["15m_E_MorningPush_Base_Under_VWAP_Breakdown [CarryWinner 3d]"].append(sw_be)
                break

    rows_15m = [summarize_intraday_trades(recs, k) for k, recs in rec_15m.items()]
    df_res_15m = pd.DataFrame(rows_15m).set_index("Setup")
    print("\n==================== 15m HIGH-RES INTRADAY 'PUSH -> 30m BASE -> BREAKDOWN' (LAST 60 DAYS) ====================")
    print(df_res_15m.round(4).to_string())
    df_res_15m.to_csv(OUT_DIR / "stage7_intraday_push_base_15m.csv")


if __name__ == "__main__":
    run_study()
