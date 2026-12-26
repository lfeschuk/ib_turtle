"""Stage 9: Testing 'Upper-Shelf Basing Near the Peak of the Intraday Push (Stop = HOD)'
vs 'Chasing Breakdowns After a -30% Flush' on 60m (2 Years, 967 Events) and 5m/15m (Last 60 Days).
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
mod07 = import_module("07_intraday_push_base_study")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


def load_or_fetch_5m_bars(syms):
    cache_path = OUT_DIR / "bars_5m_cache.pkl"
    if cache_path.exists():
        with open(cache_path, "rb") as f:
            return pickle.load(f)
    bars_5m = {}
    for i in range(0, len(syms), 40):
        chunk = syms[i:i + 40]
        try:
            df = yf.download(chunk, period="60d", interval="5m", auto_adjust=False, group_by="ticker", threads=True, progress=False)
            for sym in chunk:
                try:
                    sub = df[sym].dropna(subset=["Open", "High", "Low", "Close"]) if isinstance(df.columns, pd.MultiIndex) else df.dropna(subset=["Open", "High", "Low", "Close"])
                    if len(sub) > 0:
                        sub.index = pd.DatetimeIndex(sub.index).tz_convert("America/New_York").tz_localize(None)
                        bars_5m[sym] = sub
                except Exception:
                    pass
        except Exception:
            pass
    with open(cache_path, "wb") as f:
        pickle.dump(bars_5m, f)
    return bars_5m


def main():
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

    with open(OUT_DIR / "bars_1h_cache.pkl", "rb") as f:
        bars_1h = pickle.load(f)

    slip = 0.005
    loc = 0.0075
    bor_d = 0.50 / 252.0
    stop_slip = 0.02

    def sim_trade(t, j, epx, spx, trig_b, h_b, l_b, c_b, hold_days=3, target_pct=0.35, intra_target=None):
        init_risk = (spx - epx) / epx + slip * 2 + stop_slip
        stopped = False
        hit_tgt = False
        xpx = None
        for b in range(trig_b + 1, len(h_b)):
            if h_b[b] >= spx:
                xpx = spx * (1.0 + slip + stop_slip)
                stopped = True
                break
            if intra_target is not None and l_b[b] <= epx * (1.0 - intra_target):
                xpx = epx * (1.0 - intra_target) * (1.0 + slip)
                hit_tgt = True
                break
        if xpx is None:
            xpx = c_b[-1] * (1.0 + slip)
        intra = {
            "t": t, "init_risk": init_risk,
            "raw_ret": 1.0 - c_b[-1] / epx,
            "net_ret": (1.0 - xpx / epx) - loc,
            "reason": "stop" if stopped else ("tgt" if hit_tgt else "eod"),
        }
        if stopped or hit_tgt:
            swing = dict(intra)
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
            swing = {
                "t": t, "init_risk": init_risk,
                "raw_ret": 1.0 - float(C[tau_end, j]) / epx,
                "net_ret": (1.0 - xpx_sw / epx) - loc - nights * bor_d,
                "reason": "stop" if sw_stopped else "hold",
            }
        return intra, swing

    # =========================================================================
    # TEST ON 2-YEAR 60m BARS: WHERE IN THE PUSH/BASE DOES R:R ACTUALLY WORK?
    # =========================================================================
    strats = {k: [] for k in [
        "1_UpperShelf_Base_Within_15pct_of_HOD_StopAtHOD [Intraday -> 4pm]",
        "2_UpperShelf_Base_Within_15pct_of_HOD_StopAtHOD [Hold 3d]",
        "3_UpperShelf_Base_Within_20pct_of_HOD_Bagholder [Intraday -> 4pm]",
        "4_UpperShelf_Base_Within_20pct_of_HOD_Bagholder [Hold 3d]",
        "5_Chased_Late_Breakdown_Already_Down_25pct_From_HOD [Intraday -> 4pm]",
        "6_Chased_Late_Breakdown_Already_Down_25pct_From_HOD [Hold 3d]",
        "7_Gap_MorningPush_UpperBase_Break_Below_Open_StopAtHOD [Intraday -> 4pm]",
        "8_Gap_MorningPush_UpperBase_Break_Below_Open_StopAtHOD [Hold 3d]",
        "9_Wait_For_400PM_Close_Exhaustion_S3a_Benchmark [Hold 3d]",
    ]}

    for t, j, sym, dt, is_bh in events:
        if sym not in bars_1h:
            continue
        sub = bars_1h[sym]
        day_str = dt.strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 5:
            continue

        scale = float(C[t, j]) / float(d1["Close"].iloc[-1])
        o_b = d1["Open"].to_numpy(float) * scale
        h_b = d1["High"].to_numpy(float) * scale
        l_b = d1["Low"].to_numpy(float) * scale
        c_b = d1["Close"].to_numpy(float) * scale
        v_b = np.maximum(d1["Volume"].to_numpy(float), 1.0)
        pc = float(prev_c[t, j])
        cum_high = np.maximum.accumulate(h_b)

        # 1 & 2: Upper-Shelf Base Near Peak of Push (Within 15% of HOD! Stop = HOD * 1.01, so true HOD stop is <= 16% away!)
        #   - Prior bar(s) pushed to >= +100% (cum_high[b-1] >= 2.0 * pc) and pushed above 9:30 Open
        #   - Current bar b stalls / bases (h_b[b] < cum_high[b-1]) WITHOUT having already crashed:
        #     c_b[b] is within 15% of cum_high[b-1] (0.85 * cum_high[b-1] <= c_b[b] <= 0.96 * cum_high[b-1])
        #   - Stop is placed right above actual HOD (cum_high[b-1] * 1.01), giving 5% - 18% risk to TRUE HOD!
        for b in range(1, len(d1) - 1):
            pushed = (cum_high[b - 1] >= 2.0 * pc) and (cum_high[b - 1] >= o_b[0] * 1.05)
            stalled = h_b[b] < cum_high[b - 1]
            dist_to_hod = cum_high[b - 1] / c_b[b] - 1.0
            if pushed and stalled and (0.04 <= dist_to_hod <= 0.16):
                epx = c_b[b] * (1.0 - slip)
                spx = cum_high[b - 1] * 1.01
                ir, sw = sim_trade(t, j, epx, spx, b, h_b, l_b, c_b)
                strats["1_UpperShelf_Base_Within_15pct_of_HOD_StopAtHOD [Intraday -> 4pm]"].append(ir)
                strats["2_UpperShelf_Base_Within_15pct_of_HOD_StopAtHOD [Hold 3d]"].append(sw)
                break

        # 3 & 4: Upper-Shelf Base Within 20% of HOD on Bagholder + Red Stall Bar (c_b[b] < o_b[b])
        for b in range(1, len(d1) - 1):
            pushed = (cum_high[b - 1] >= 2.0 * pc) and (cum_high[b - 1] >= o_b[0] * 1.05)
            stalled_red = (h_b[b] < cum_high[b - 1]) and (c_b[b] < o_b[b])
            dist_to_hod = cum_high[b - 1] / c_b[b] - 1.0
            if is_bh and pushed and stalled_red and (0.05 <= dist_to_hod <= 0.22):
                epx = c_b[b] * (1.0 - slip)
                spx = cum_high[b - 1] * 1.01
                ir, sw = sim_trade(t, j, epx, spx, b, h_b, l_b, c_b)
                strats["3_UpperShelf_Base_Within_20pct_of_HOD_Bagholder [Intraday -> 4pm]"].append(ir)
                strats["4_UpperShelf_Base_Within_20pct_of_HOD_Bagholder [Hold 3d]"].append(sw)
                break

        # 5 & 6: Contrast with Chasing a Breakdown AFTER Stock Already Dropped >= 25% from HOD
        for b in range(1, len(d1) - 1):
            pushed = (cum_high[b - 1] >= 2.0 * pc) and (cum_high[b - 1] >= o_b[0] * 1.05)
            stalled = h_b[b] < cum_high[b - 1]
            drop_from_hod = 1.0 - c_b[b] / cum_high[b - 1]
            if pushed and stalled and (drop_from_hod >= 0.25) and (c_b[b] >= 1.35 * pc):
                epx = c_b[b] * (1.0 - slip)
                spx = max(h_b[b], l_b[b - 1] + 0.5 * (h_b[b - 1] - l_b[b - 1])) * 1.01
                ir, sw = sim_trade(t, j, epx, spx, b, h_b, l_b, c_b)
                strats["5_Chased_Late_Breakdown_Already_Down_25pct_From_HOD [Intraday -> 4pm]"].append(ir)
                strats["6_Chased_Late_Breakdown_Already_Down_25pct_From_HOD [Hold 3d]"].append(sw)
                break

        # 7 & 8: Gap >= +80%, Moderate Morning Push (5%-25% above Open, hitting >=+100%), Stalls & Fails Below Open (Stop = True HOD <= 22% away!)
        if o_b[0] >= 1.80 * pc:
            for b in range(1, len(d1) - 1):
                pushed = (cum_high[b] >= 2.0 * pc) and (cum_high[b] > o_b[0] * 1.03)
                dist_to_hod = cum_high[b] / c_b[b] - 1.0
                if pushed and (c_b[b] < o_b[0]) and (dist_to_hod <= 0.22) and (c_b[b] >= 1.35 * pc):
                    epx = c_b[b] * (1.0 - slip)
                    spx = cum_high[b] * 1.01
                    ir, sw = sim_trade(t, j, epx, spx, b, h_b, l_b, c_b)
                    strats["7_Gap_MorningPush_UpperBase_Break_Below_Open_StopAtHOD [Intraday -> 4pm]"].append(ir)
                    strats["8_Gap_MorningPush_UpperBase_Break_Below_Open_StopAtHOD [Hold 3d]"].append(sw)
                    break

        # 9: S3a 4:00 PM Close Benchmark
        if o_b[0] >= 2.0 * pc and c_b[-1] < o_b[0]:
            epx = c_b[-1] * (1.0 - slip)
            spx = min(epx * 1.25, np.max(h_b) * 1.01)
            _, sw = sim_trade(t, j, epx, spx, len(d1) - 1, h_b, l_b, c_b)
            strats["9_Wait_For_400PM_Close_Exhaustion_S3a_Benchmark [Hold 3d]"].append(sw)

    rows = [mod07.summarize_intraday_trades(recs, k) for k, recs in strats.items()]
    df_s9 = pd.DataFrame(rows).set_index("Setup")
    print("\n==================== UPPER-SHELF BASE (STOP AT HOD) VS LATE BREAKDOWN (60m BARS, 2024-2026) ====================")
    print(df_s9.round(4).to_string())
    df_s9.to_csv(OUT_DIR / "stage9_upper_shelf_vs_late_1h.csv")

    # =========================================================================
    # NOW TEST ON 5-MINUTE (5m) BARS OVER THE LAST 60 DAYS (AUG 2026 - OCT 2026)
    # Include all small-cap gappers/surges >= +60% in last 60 days so we have ~150-200 5m events
    # =========================================================================
    t_60d = int(np.searchsorted(dates, dates[-1] - pd.Timedelta(days=58)))
    ev_5m_mask = (
        (~is_top500_prev)
        & (~split_near)
        & (prev_raw >= 0.50)
        & (prev_raw <= 30.0)
        & (prev_dv50 < 50e6)
        & (DV >= 5e6)
        & (surge_high >= 0.75)
    )
    ev_5m_mask[:t_60d] = False
    ev_5m_mask[-4:] = False
    ts5, js5 = np.nonzero(ev_5m_mask)
    ev_5m = []
    last_t5 = {}
    for t, j in zip(ts5, js5):
        if t - last_t5.get(j, -999) >= 5:
            last_t5[j] = t
            ev_5m.append((t, j, tickers[j], dates[t], bool(bagholder_struct[t, j])))

    uniq_5m_syms = sorted(list({sym for _, _, sym, _, _ in ev_5m}))
    bars_5m = load_or_fetch_5m_bars(uniq_5m_syms)
    print(f"\nLoaded 5-minute (5m) bars for {len(bars_5m)}/{len(uniq_5m_syms)} tickers across {len(ev_5m)} recent >=+75% surge events (last 60 days).")

    rec_5m = {k: [] for k in [
        "5m_1_Blind_930_Open_Short [Intraday -> 4pm]",
        "5m_2_UpperShelf_Base_3to6Bars_Near_HOD_StopHOD [Intraday -> 4pm]",
        "5m_3_UpperShelf_Base_3to6Bars_Near_HOD_StopHOD [Hold 3d]",
        "5m_4_Chased_Late_BaseBreak_Already_Down_25pct [Intraday -> 4pm]",
        "5m_5_Afternoon_Base_Below_VWAP_After_MorningSpike [Hold 3d]",
    ]}

    for t, j, sym, dt, is_bh in ev_5m:
        if sym not in bars_5m:
            continue
        sub = bars_5m[sym]
        day_str = dt.strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 20:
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

        if o_b[0] >= 1.75 * pc:
            epx = o_b[0] * (1.0 - slip)
            spx = epx * 1.25
            ir, _ = sim_trade(t, j, epx, spx, -1, h_b, l_b, c_b)
            rec_5m["5m_1_Blind_930_Open_Short [Intraday -> 4pm]"].append(ir)

        # 5m Upper-Shelf Base (15-30 mins = 3 to 6 5m bars stalling below HOD without making new high,
        # then breaking the 3-bar base low while still within 15% of TRUE HOD! Stop = True HOD * 1.01)
        for b in range(4, len(d1) - 6):
            pushed = (cum_high[b - 3] >= 1.75 * pc) and (cum_high[b - 3] >= o_b[0] * 1.08)
            stalled_15m = (h_b[b - 2] < cum_high[b - 3]) and (h_b[b - 1] < cum_high[b - 3]) and (h_b[b] < cum_high[b - 3])
            base_low = min(l_b[b - 2], l_b[b - 1])
            dist_to_hod = cum_high[b - 3] / c_b[b] - 1.0
            if pushed and stalled_15m and (c_b[b] < base_low) and (0.04 <= dist_to_hod <= 0.16):
                epx = c_b[b] * (1.0 - slip)
                spx = cum_high[b - 3] * 1.01
                ir, sw = sim_trade(t, j, epx, spx, b, h_b, l_b, c_b)
                rec_5m["5m_2_UpperShelf_Base_3to6Bars_Near_HOD_StopHOD [Intraday -> 4pm]"].append(ir)
                rec_5m["5m_3_UpperShelf_Base_3to6Bars_Near_HOD_StopHOD [Hold 3d]"].append(sw)
                break

        # 5m Chased Late Breakdown (already down >= 25% from HOD when breaking base low)
        for b in range(4, len(d1) - 6):
            pushed = (cum_high[b - 3] >= 1.75 * pc) and (cum_high[b - 3] >= o_b[0] * 1.08)
            stalled_15m = (h_b[b - 2] < cum_high[b - 3]) and (h_b[b - 1] < cum_high[b - 3]) and (h_b[b] < cum_high[b - 3])
            base_low = min(l_b[b - 2], l_b[b - 1])
            drop_from_hod = 1.0 - c_b[b] / cum_high[b - 3]
            if pushed and stalled_15m and (c_b[b] < base_low) and (drop_from_hod >= 0.25) and (c_b[b] >= 1.25 * pc):
                epx = c_b[b] * (1.0 - slip)
                spx = max(h_b[b - 2:b + 1]) * 1.01
                ir, _ = sim_trade(t, j, epx, spx, b, h_b, l_b, c_b)
                rec_5m["5m_4_Chased_Late_BaseBreak_Already_Down_25pct [Intraday -> 4pm]"].append(ir)
                break

        # 5m Afternoon Base Below VWAP (2:30 PM = bar index ~60 of 78)
        if len(d1) >= 65:
            b_aft = 60
            cir_so_far = (c_b[b_aft] - np.min(l_b[:b_aft + 1])) / max(cum_high[b_aft] - np.min(l_b[:b_aft + 1]), 1e-6)
            if cum_high[b_aft] >= 1.75 * pc and c_b[b_aft] < cum_vwap[b_aft] and cir_so_far <= 0.50 and c_b[b_aft] >= 1.25 * pc:
                epx = c_b[b_aft] * (1.0 - slip)
                spx = min(epx * 1.25, max(h_b[b_aft - 12:b_aft + 1]) * 1.02)
                _, sw = sim_trade(t, j, epx, spx, b_aft, h_b, l_b, c_b)
                rec_5m["5m_5_Afternoon_Base_Below_VWAP_After_MorningSpike [Hold 3d]"].append(sw)

    rows_5m = [mod07.summarize_intraday_trades(recs, k) for k, recs in rec_5m.items()]
    df_s9_5m = pd.DataFrame(rows_5m).set_index("Setup")
    print("\n==================== 5-MINUTE (5m) HIGH-RES INTRADAY BASE AUDIT (LAST 60 DAYS) ====================")
    print(df_s9_5m.round(4).to_string())
    df_s9_5m.to_csv(OUT_DIR / "stage9_intraday_5m.csv")


if __name__ == "__main__":
    main()
