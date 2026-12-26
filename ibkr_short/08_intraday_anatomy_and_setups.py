"""Stage 8: Complete Intraday Anatomy of 100%+ Small-Cap Gappers & All Intraday Short Entry Archetypes
Using the cached 60m bars (1,236 events, Nov 2024 - Oct 2026) and 15m bars (last 60 days):
1. Map the exact hour-by-hour intraday trajectory of a 100%+ gapper/runner:
   - When is HOD (High of Day) set? (Hour 1: 9:30-10:30, Hour 2: 10:30-11:30, ..., Hour 7: 15:30-16:00)
   - How much of the fade from HOD happens BEFORE an intraday base/breakdown signal vs AFTER?
2. Test 8 distinct Intraday Entry Archetypes after a Gap + Intraday Push:
   - I1: Short the First Push Stall (Bar 1 pushes >=+15% above Open & hits >=+100%, Bar 2 fails to make new high -> short Bar 2 close)
   - I2: Short the VWAP Bounce / Lower-High Retest (Push >=+100%, flush below VWAP, then bounce/base near VWAP without breaking HOD -> short the lower-high bounce)
   - I3: Short the 'Green-to-Red' Open-Price Breakdown (Gap >=+75%, pushes >=+15% above Open in morning, then breaks BACK BELOW the 9:30 AM Open price intraday!)
   - I4: Short the Midday Base Breakdown (tight stop 10-15% above base vs structural stop above HOD)
   - I5: Short the Afternoon Base / Lower-High (1:30 PM - 3:30 PM: HOD already set in morning, stock bases below VWAP in afternoon -> enter short 1:30-2:30 PM)
   - I6: Wait for 3:55-4:00 PM Close Confirmation (S3a / S5b benchmark)
   For each archetype, compare:
   - (a) Intraday-Only (Cover at 4:00 PM Close)
   - (b) Multi-Day Swing (Hold to Day 3 / Day 5 Close with +35% target)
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
from sepa import indicators as ind  # noqa: E402

mod01 = import_module("01_explore_events")
mod07 = import_module("07_intraday_push_base_study")
OUT_DIR = mod01.OUT_DIR

warnings.filterwarnings("ignore")
pd.set_option("display.width", 260)
pd.set_option("display.max_columns", 40)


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

    # 1. Hour-by-Hour Intraday Anatomy of 100%+ Surges
    hod_hour_counts = np.zeros(7, dtype=int)
    already_faded_at_trig = []

    slip = 0.005
    loc = 0.0075
    bor_d = 0.50 / 252.0
    stop_slip = 0.02

    def sim_trade(t, j, epx, spx, trig_b, h_b, c_b, hold_days=3, target_pct=0.35):
        init_risk = (spx - epx) / epx + slip * 2 + stop_slip
        stopped = False
        for b in range(trig_b + 1, len(h_b)):
            if h_b[b] >= spx:
                xpx = spx * (1.0 + slip + stop_slip)
                stopped = True
                break
        if not stopped:
            xpx = c_b[-1] * (1.0 + slip)
        intra = {
            "t": t, "init_risk": init_risk,
            "raw_ret": 1.0 - c_b[-1] / epx,
            "net_ret": (1.0 - xpx / epx) - loc,
            "reason": "stop" if stopped else "eod",
        }
        if stopped:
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

    archetypes = {k: [] for k in [
        "I1a_MorningPush_Bar2_Stall_HODStop [Intraday -> 4pm]",
        "I1b_MorningPush_Bar2_Stall_HODStop [Hold 3d]",
        "I2a_Push_Flush_Then_LowerHigh_Bounce_Near_VWAP [Intraday -> 4pm]",
        "I2b_Push_Flush_Then_LowerHigh_Bounce_Near_VWAP [Hold 3d]",
        "I3a_Gap_MorningPush_Then_Break_Below_930_Open [Intraday -> 4pm]",
        "I3b_Gap_MorningPush_Then_Break_Below_930_Open [Hold 3d]",
        "I4a_Midday_Base_Breakdown_TightStop_12pct [Intraday -> 4pm]",
        "I4b_Midday_Base_Breakdown_WideHODStop_25pct [Intraday -> 4pm]",
        "I4c_Midday_Base_Breakdown_WideHODStop_25pct [Hold 3d]",
        "I5a_Afternoon_230PM_Base_Below_VWAP [Intraday 2:30->4pm]",
        "I5b_Afternoon_230PM_Base_Below_VWAP [Hold 3d]",
        "I6a_400PM_Close_RedGap_S3a [Hold 3d Benchmark]",
        "I6b_400PM_Close_Exhaustion_S5b [Hold 3d Benchmark]",
    ]}

    valid_events = 0
    for t, j, sym, dt, is_bh in events:
        if sym not in bars_1h:
            continue
        sub = bars_1h[sym]
        day_str = dt.strftime("%Y-%m-%d")
        d1 = sub.loc[(sub.index >= pd.Timestamp(day_str + " 09:30:00")) & (sub.index <= pd.Timestamp(day_str + " 16:00:00"))]
        if len(d1) < 5:
            continue
        valid_events += 1

        scale = float(C[t, j]) / float(d1["Close"].iloc[-1])
        o_b = d1["Open"].to_numpy(float) * scale
        h_b = d1["High"].to_numpy(float) * scale
        l_b = d1["Low"].to_numpy(float) * scale
        c_b = d1["Close"].to_numpy(float) * scale
        v_b = np.maximum(d1["Volume"].to_numpy(float), 1.0)
        pc = float(prev_c[t, j])

        hod_idx = min(int(np.argmax(h_b)), 6)
        hod_hour_counts[hod_idx] += 1

        typ_px = (h_b + l_b + c_b) / 3.0
        cum_vwap = np.cumsum(typ_px * v_b) / np.cumsum(v_b)
        cum_high = np.maximum.accumulate(h_b)

        # I1: Morning Push (Bar 0 pushes >=+10% above Open & reaches >=2.0*pc by Bar 0 or Bar 1),
        #     then stalls (fails to make new high & closes in lower half of bar or red) with HOD stop <= 25%
        if len(d1) >= 4:
            for b in (1, 2):
                if cum_high[b - 1] >= 2.0 * pc and h_b[0] >= o_b[0] * 1.10 and h_b[b] < cum_high[b - 1] and c_b[b] < o_b[b] and c_b[b] >= 1.35 * pc:
                    epx = c_b[b] * (1.0 - slip)
                    spx = min(epx * 1.25, cum_high[b] * 1.01)
                    ir, sw = sim_trade(t, j, epx, spx, b, h_b, c_b)
                    archetypes["I1a_MorningPush_Bar2_Stall_HODStop [Intraday -> 4pm]"].append(ir)
                    archetypes["I1b_MorningPush_Bar2_Stall_HODStop [Hold 3d]"].append(sw)
                    break

        # I2: Short the Lower-High Bounce / Base INTO Resistance (VWAP or Mid-Range) AFTER Initial Flush from >=+100% Push!
        #     Why: Instead of shorting the bottom of a breakdown bar, wait for a green/basing bar that bounces toward VWAP
        #     (c_b[b] >= cum_vwap[b] * 0.95) while staying well below HOD (h_b[b] <= cum_high[b-1] * 0.95), giving a tight stop above HOD or bounce high!
        for b in range(2, len(d1) - 1):
            if cum_high[b - 1] >= 2.0 * pc and l_b[b - 1] < cum_vwap[b - 1]:
                # Bar b is a basing / lower-high bounce bar (fails to reach within 5% of HOD, closes near/below VWAP)
                if h_b[b] <= cum_high[b - 1] * 0.95 and c_b[b] >= 1.35 * pc and (cum_high[b - 1] / c_b[b] - 1.0) <= 0.25:
                    epx = c_b[b] * (1.0 - slip)
                    spx = cum_high[b - 1] * 1.01
                    ir, sw = sim_trade(t, j, epx, spx, b, h_b, c_b)
                    archetypes["I2a_Push_Flush_Then_LowerHigh_Bounce_Near_VWAP [Intraday -> 4pm]"].append(ir)
                    archetypes["I2b_Push_Flush_Then_LowerHigh_Bounce_Near_VWAP [Hold 3d]"].append(sw)
                    break

        # I3: Gap >= +75%, Morning Intraday Push >= +10% above Open (hitting >= +100% total),
        #     then breaks BACK BELOW the 9:30 AM Open Price (Green-to-Red on the day's candle)!
        if o_b[0] >= 1.75 * pc and h_b[0] >= o_b[0] * 1.10:
            for b in range(1, len(d1) - 1):
                if cum_high[b] >= 2.0 * pc and c_b[b] < o_b[0] and c_b[b] >= 1.30 * pc:
                    epx = c_b[b] * (1.0 - slip)
                    spx = min(epx * 1.25, max(o_b[0] * 1.05, h_b[b] * 1.01))
                    ir, sw = sim_trade(t, j, epx, spx, b, h_b, c_b)
                    archetypes["I3a_Gap_MorningPush_Then_Break_Below_930_Open [Intraday -> 4pm]"].append(ir)
                    archetypes["I3b_Gap_MorningPush_Then_Break_Below_930_Open [Hold 3d]"].append(sw)
                    break

        # I4: Midday Base Breakdown: compare Tight Stop (12% above base) vs Wide Structural HOD Stop (capped at 25%)
        for b in range(1, len(d1) - 1):
            pushed = (cum_high[b - 1] >= 2.0 * pc) and (cum_high[b - 1] >= o_b[0] * 1.05)
            lower_high_base = h_b[b] < cum_high[b - 1] * 0.995
            base_break = (c_b[b] < l_b[b - 1]) or (c_b[b] < cum_vwap[b] and c_b[b] < o_b[b])
            base_top = max(h_b[b], l_b[b - 1] + 0.75 * (h_b[b - 1] - l_b[b - 1])) * 1.01
            stop_dist = base_top / c_b[b] - 1.0
            if pushed and lower_high_base and base_break and (0.04 <= stop_dist <= 0.15) and (c_b[b] >= 1.35 * pc):
                already_faded_at_trig.append(1.0 - c_b[b] / cum_high[b])
                epx = c_b[b] * (1.0 - slip)
                ir_tight, _ = sim_trade(t, j, epx, base_top, b, h_b, c_b)
                spx_wide = min(epx * 1.25, cum_high[b] * 1.01)
                ir_wide, sw_wide = sim_trade(t, j, epx, spx_wide, b, h_b, c_b)
                archetypes["I4a_Midday_Base_Breakdown_TightStop_12pct [Intraday -> 4pm]"].append(ir_tight)
                archetypes["I4b_Midday_Base_Breakdown_WideHODStop_25pct [Intraday -> 4pm]"].append(ir_wide)
                archetypes["I4c_Midday_Base_Breakdown_WideHODStop_25pct [Hold 3d]"].append(sw_wide)
                break

        # I5: Afternoon Base Below VWAP (2:30 PM bar = index -2: morning push >= +100% already happened before 1:30 PM,
        #     now basing below VWAP and in bottom 50% of day's range so far at 2:30 PM)
        if len(d1) >= 6:
            b_aft = len(d1) - 2  # 2:30 PM ET bar close (1.5 hours before 4:00 PM close)
            cir_so_far = (c_b[b_aft] - np.min(l_b[:b_aft + 1])) / max(cum_high[b_aft] - np.min(l_b[:b_aft + 1]), 1e-6)
            if cum_high[b_aft - 1] >= 2.0 * pc and h_b[b_aft] < cum_high[b_aft - 1] and c_b[b_aft] < cum_vwap[b_aft] and cir_so_far <= 0.50 and c_b[b_aft] >= 1.30 * pc and is_bh:
                epx = c_b[b_aft] * (1.0 - slip)
                spx = min(epx * 1.25, max(h_b[b_aft - 1], h_b[b_aft]) * 1.02)
                ir, sw = sim_trade(t, j, epx, spx, b_aft, h_b, c_b)
                archetypes["I5a_Afternoon_230PM_Base_Below_VWAP [Intraday 2:30->4pm]"].append(ir)
                archetypes["I5b_Afternoon_230PM_Base_Below_VWAP [Hold 3d]"].append(sw)

        # I6a: 4:00 PM Close S3a Benchmark (Open Gap >= +100% & Close < Open)
        if o_b[0] >= 2.0 * pc and c_b[-1] < o_b[0]:
            epx = c_b[-1] * (1.0 - slip)
            spx = min(epx * 1.25, np.max(h_b) * 1.01)
            _, sw = sim_trade(t, j, epx, spx, len(d1) - 1, h_b, c_b)
            archetypes["I6a_400PM_Close_RedGap_S3a [Hold 3d Benchmark]"].append(sw)

        # I6b: 4:00 PM Close S5b Benchmark (High >= +100% & CIR <= 0.50 & Bagholder)
        cir_d1 = (c_b[-1] - np.min(l_b)) / max(np.max(h_b) - np.min(l_b), 1e-6)
        if np.max(h_b) >= 2.0 * pc and cir_d1 <= 0.50 and c_b[-1] >= 1.30 * pc and is_bh:
            epx = c_b[-1] * (1.0 - slip)
            spx = min(epx * 1.25, np.max(h_b) * 1.01)
            _, sw = sim_trade(t, j, epx, spx, len(d1) - 1, h_b, c_b)
            archetypes["I6b_400PM_Close_Exhaustion_S5b [Hold 3d Benchmark]"].append(sw)

    print(f"\n==================== HOUR-BY-HOUR HOD DISTRIBUTION ({valid_events} >=+100% EVENTS) ====================")
    hours = ["Hr 1 (09:30-10:30)", "Hr 2 (10:30-11:30)", "Hr 3 (11:30-12:30)",
             "Hr 4 (12:30-13:30)", "Hr 5 (13:30-14:30)", "Hr 6 (14:30-15:30)", "Hr 7 (15:30-16:00)"]
    for hname, cnt in zip(hours, hod_hour_counts):
        print(f"  {hname}: {cnt:4d} events ({100.0 * cnt / max(valid_events, 1):5.1f}% set High-of-Day in this hour)")
    print(f"  Median drop from HOD ALREADY occurred before midday base-breakdown trigger: -{100.0 * np.median(already_faded_at_trig):.1f}% (Mean: -{100.0 * np.mean(already_faded_at_trig):.1f}%)")

    rows = [mod07.summarize_intraday_trades(recs, k) for k, recs in archetypes.items()]
    df_arch = pd.DataFrame(rows).set_index("Setup")
    print("\n==================== 8 INTRADAY SHORT ARCHETYPES COMPARISON (NOV 2024 - OCT 2026) ====================")
    print(df_arch.round(4).to_string())
    df_arch.to_csv(OUT_DIR / "stage8_intraday_archetypes.csv")


if __name__ == "__main__":
    main()
