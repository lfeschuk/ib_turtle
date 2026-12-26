"""Generate publication-quality charts for the 100%+ Small-Cap Gap & Parabolic Surge Short Strategy Report."""
from pathlib import Path
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT_DIR = (Path(__file__).resolve().parent / 'out')
BRAIN_DIR = (Path(__file__).resolve().parent / 'out')
BRAIN_DIR.mkdir(parents=True, exist_ok=True)

plt.rcParams.update({
    "font.size": 10,
    "axes.titlesize": 11,
    "axes.titleweight": "bold",
    "axes.grid": True,
    "grid.alpha": 0.28,
    "figure.facecolor": "white",
})


def make_fig1():
    tr = pd.read_csv(OUT_DIR / "stage3_setups_train_01_18.csv")
    te = pd.read_csv(OUT_DIR / "stage3_setups_test_19_26.csv")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 6.2))

    # Left panel: Train vs OOS Test Net Mean Short Return per Trade across canonical setups
    pick_keys = [
        ("S2b. Unconditional Close Short: High Surge >=+100% (Strong Close CIR>0.7), 5d", "S2b: Strong Close\n(CIR > 0.70) [FAILS]"),
        ("S5d. NON-Bagholder (Uptrend >SMA200 & Near 52w High) +100% Surge (Placebo / Contrast), 5d", "S5d: Uptrend >SMA200\nNon-Bagholder [FAILS]"),
        ("S4b. Day-2 Breakdown Stop: High Surge >=+100% & Close >=+50% -> Sell-Stop 0.97*C0, 5d", "S4b: Day-2 Stop\nBreakdown [CHURNS]"),
        ("S1a. Blind Open Short: Open Gap >=+100%, Hold 1d (Intraday), Stop +25%", "S1a: Blind 9:30 Open\nShort (42% Stopped)"),
        ("S5a. Bagholder Pump Exhaustion: High >=+100%, CIR <=0.50, Close >=+30% & Bagholder, 5d", "S5a: Bagholder Surge\nExhaustion (5d Hold)"),
        ("S5b. Bagholder Pump Exhaustion (10d Hold, +40% Target, +25% Stop)", "S5b: Bagholder Surge\nExhaustion (10d/+40%)"),
        ("S3a. Day-1 Exhaustion: Open Gap >=+100% & Close < Open (Red Gap & Crap), 5d", "S3a: Open Gap >=100%\n& Red Close (5d Hold)"),
    ]

    labels = [lbl for _, lbl in pick_keys]
    tr_vals = [float(tr.loc[tr["Setup"] == k, "Net_Mean"].iloc[0]) * 100 for k, _ in pick_keys]
    te_vals = [float(te.loc[te["Setup"] == k, "Net_Mean"].iloc[0]) * 100 for k, _ in pick_keys]

    y = np.arange(len(labels))
    h = 0.36
    ax1.barh(y + h / 2, tr_vals, height=h, color="#3b82f6", label="Train Split (2001-2018)")
    ax1.barh(y - h / 2, te_vals, height=h, color="#10b981", label="Out-of-Sample Test (2019-2026)")
    ax1.axvline(0, color="black", linewidth=1.1)
    ax1.set_yticks(y)
    ax1.set_yticklabels(labels, fontsize=9.5)
    ax1.set_xlabel("Net Mean Short Profit per Trade (%) [After Slippage, Locate, 50% HTB & Stops]")
    ax1.set_title("A. Train (2001-2018) vs. Out-of-Sample (2019-2026) Net Return by Setup")
    ax1.legend(loc="lower right")
    for i, (v1, v2) in enumerate(zip(tr_vals, te_vals)):
        ax1.text(v1 + (0.2 if v1 >= 0 else -1.3), i + h / 2, f"{v1:+.1f}%", va="center", fontsize=8.5, color="#1d4ed8", fontweight="bold")
        ax1.text(v2 + (0.2 if v2 >= 0 else -1.3), i - h / 2, f"{v2:+.1f}%", va="center", fontsize=8.5, color="#047857", fontweight="bold")
    ax1.set_xlim(-6.5, 9.5)

    # Right panel: 1-Hour Intraday Microstructure Audit (Nov 2024 - Oct 2026, 666 tickers)
    df1h = pd.read_csv(OUT_DIR / "stage5_intraday_1h_audit.csv")
    i_labels = [
        "1. Blind 9:30 AM Open Short\n(Cover 4pm, 44.3% Stopped)",
        "2. Intraday 1h VWAP Break\n(Cover 4pm Day-Trade)",
        "4. First Red 1h Candle\n(Cover 4pm Day-Trade)",
        "3. Intraday 1h VWAP Break\n(Hold Multi-Day 5d/+35%)",
        "5. 4:00 PM Exhaustion Close\n(CIR <= 0.50, Hold 5d/+35%)",
    ]
    i_keys = [
        "1_Blind_930_Open_to_Close",
        "2_VWAP_Break_Intraday_to_Close",
        "4_First_Red_Hour_After_100pct_to_Close",
        "3_VWAP_Break_Hold_5d",
        "5_EOD_Exhaustion_CIR50_Hold_5d",
    ]
    i_mean = [float(df1h.loc[df1h["Setup"] == k, "Net_Mean"].iloc[0]) * 100 for k in i_keys]
    i_med = [float(df1h.loc[df1h["Setup"] == k, "Net_Med"].iloc[0]) * 100 for k in i_keys]
    i_win = [float(df1h.loc[df1h["Setup"] == k, "Win%"].iloc[0]) * 100 for k in i_keys]

    y2 = np.arange(len(i_labels))
    ax2.barh(y2 + h / 2, i_mean, height=h, color="#0f766e", label="Net Mean Short Return (%)")
    ax2.barh(y2 - h / 2, i_med, height=h, color="#f59e0b", label="Net Median Short Return (%)")
    ax2.axvline(0, color="black", linewidth=1.1)
    ax2.set_yticks(y2)
    ax2.set_yticklabels(i_labels, fontsize=9.5)
    ax2.set_xlabel("Net Short Profit per Trade (%) [60m Chronological Bars, Nov 2024 - Oct 2026]")
    ax2.set_title("B. 1-Hour Intraday Microstructure Audit: Day-Trade vs. Multi-Day Hold")
    ax2.legend(loc="lower right")
    for i, (m1, m2, w) in enumerate(zip(i_mean, i_med, i_win)):
        ax2.text(max(m1, 0) + 0.3, i + h / 2, f"Mean {m1:+.2f}% (Win {w:.1f}%)", va="center", fontsize=8.5, fontweight="bold", color="#0f766e")
        ax2.text(max(m2, 0) + 0.3, i - h / 2, f"Med {m2:+.2f}%", va="center", fontsize=8.5, fontweight="bold", color="#b45309")
    ax2.set_xlim(-1.0, 21.0)

    plt.tight_layout()
    plt.savefig(BRAIN_DIR / "fig1_event_anatomy_and_setups.png", dpi=160)
    plt.close()


def make_fig2():
    hz_tr = pd.read_csv(OUT_DIR / "stage6_horizons_train.csv")
    hz_te = pd.read_csv(OUT_DIR / "stage6_horizons_test.csv")
    st = pd.read_csv(OUT_DIR / "stage6_friction_stress_matrix.csv")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 5.8))

    days = [1, 2, 3, 5, 10, 15, 21]
    ax1.plot(days, hz_te["Raw_Med"] * 100, "o--", color="#64748b", label="OOS Raw Unstopped Median Collapse (%)")
    ax1.plot(days, hz_te["Net_Med"] * 100, "s-", color="#10b981", linewidth=2.2, label="OOS Net Stopped Median Profit (%)")
    ax1.plot(days, hz_te["Net_Mean"] * 100, "^-", color="#0284c7", linewidth=2.2, label="OOS Net Stopped Mean Profit (%)")
    ax1.plot(days, hz_tr["Net_Mean"] * 100, "d:", color="#6366f1", linewidth=1.8, label="Train (2001-2018) Net Stopped Mean (%)")
    ax1.axvspan(5, 10, color="#10b981", alpha=0.12, label="Optimal Holding Window (5d-10d)")
    ax1.set_xlabel("Max Holding Horizon (Trading Days after Day-1 Exhaustion Close)")
    ax1.set_ylabel("Short Profit per Trade (%)")
    ax1.set_title("A. Multi-Horizon Collapse Curve of 100%+ Small-Cap Exhaustion Pumps")
    ax1.set_xticks(days)
    ax1.legend(loc="upper left", fontsize=8.8)

    # Right panel: Friction & HTB Borrow Stress Matrix
    s_labels = [
        "1. Low Friction\n25% HTB\n0.25% loc",
        "2. Baseline HTB\n50% HTB\n0.75% loc",
        "3. Heavy HTB\n100% HTB\n1.0% loc",
        "4. Severe Halt\n75% HTB\n+4% stop slip",
        "5. Extreme HTB\n150% HTB\n1.5% loc",
        "6. Ultra-Hostile\n150% HTB\n+5% stop slip",
    ]
    s_idx = [0, 1, 2, 4, 3, 5]
    cagr_st = [float(st.iloc[i]["OOS_Standalone_AfterTax_CAGR"]) * 100 for i in s_idx]
    cagr_stk = [float(st.iloc[i]["OOS_Stacked_SPY_AfterTax_CAGR"]) * 100 for i in s_idx]

    x = np.arange(len(s_labels))
    w = 0.36
    ax2.bar(x - w / 2, cagr_st, width=w, color="#0ea5e9", label="Standalone Short Book (After 25% Tax)")
    ax2.bar(x + w / 2, cagr_stk, width=w, color="#10b981", label="Stacked: 100% SPY + Short Overlay (After 25% Tax)")
    ax2.axhline(14.04, color="#ef4444", linestyle="--", linewidth=1.5, label="Baseline 100% SPY After-Tax CAGR (14.04%)")
    ax2.axhline(0, color="black", linewidth=1.0)
    ax2.set_xticks(x)
    ax2.set_xticklabels(s_labels, fontsize=8.2, rotation=0)
    ax2.set_ylabel("OOS (2019-2026) After-25%-Tax Geometric CAGR (%)")
    ax2.set_title("B. Friction, Locate-Fee & Hard-to-Borrow (HTB) Stress Test (OOS 2019-2026)")
    ax2.legend(loc="upper right", fontsize=8.5)
    for i, (v1, v2) in enumerate(zip(cagr_st, cagr_stk)):
        ax2.text(i - w / 2, v1 + (1.0 if v1 >= 0 else -3.0), f"{v1:.1f}%", ha="center", fontsize=8, fontweight="bold", color="#0369a1")
        ax2.text(i + w / 2, v2 + 1.0, f"{v2:.1f}%", ha="center", fontsize=8, fontweight="bold", color="#047857")
    ax2.set_ylim(-8, 64)

    plt.tight_layout()
    plt.savefig(BRAIN_DIR / "fig2_decay_and_frictions.png", dpi=160)
    plt.close()


def make_fig3():
    yy = pd.read_csv(OUT_DIR / "stage6_year_by_year.csv")
    dice = pd.read_csv(OUT_DIR / "stage4_dice_8_distributions.csv")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 5.8))

    # Left panel: Annual Short Alpha Added & Standalone Short Return by Calendar Year (2015-2026)
    sub_y = yy[yy["Year"] >= 2015].copy()
    yrs = sub_y["Year"].astype(str).to_numpy()
    st_ret = sub_y["Standalone_Short_Ret"].to_numpy() * 100
    spy_ret = sub_y["SPY_Ret"].to_numpy() * 100
    stk_ret = sub_y["Stacked_SPY+Short_Ret"].to_numpy() * 100

    x = np.arange(len(yrs))
    w = 0.28
    ax1.bar(x - w, spy_ret, width=w, color="#94a3b8", label="100% SPY Buy & Hold")
    ax1.bar(x, st_ret, width=w, color="#3b82f6", label="Standalone 100%+ Exhaustion Short Book")
    ax1.bar(x + w, stk_ret, width=w, color="#10b981", label="Stacked: 100% SPY + Exhaustion Short Overlay")
    ax1.axhline(0, color="black", linewidth=1.0)
    ax1.set_xticks(x)
    ax1.set_xticklabels(yrs, fontsize=9)
    ax1.set_ylabel("Calendar-Year Return (%, Pre-Tax)")
    ax1.set_title("A. Year-by-Year Returns: Standalone Short Book vs. SPY vs. Stacked (2015-2026)")
    ax1.legend(loc="upper left", fontsize=8.8)

    # Right panel: 15-Year 20,000-Path Multi-Distribution Dice Monte Carlo (After 25% Tax)
    d_spy = dice[dice["Strategy"] == "100% SPY + Master 100%+ Gap Short Overlay"].copy()
    d_labels = [s.split(". ", 1)[1] for s in d_spy["Distribution"]]
    med_stk = d_spy["Med_AfterTax_CAGR"].to_numpy() * 100
    p05_stk = d_spy["P05_AfterTax_CAGR"].to_numpy() * 100
    med_b = d_spy["SPY_Med_Tax_CAGR"].to_numpy() * 100
    p05_b = d_spy["SPY_P05_Tax_CAGR"].to_numpy() * 100

    y = np.arange(len(d_labels))
    h = 0.35
    ax2.barh(y + h / 2, med_stk, height=h, color="#10b981", label="Stacked SPY + Short Overlay (15y Median After-Tax)")
    ax2.barh(y - h / 2, med_b, height=h, color="#94a3b8", label="100% SPY Benchmark (15y Median After-Tax)")
    ax2.axvline(0, color="black", linewidth=1.0)
    ax2.set_yticks(y)
    ax2.set_yticklabels(d_labels, fontsize=9)
    ax2.set_xlabel("15-Year Geometric CAGR After 25% Tax (%) [20,000 Monte Carlo Paths]")
    ax2.set_title("B. 15-Year Dice Monte Carlo Across 7 Stress Distributions (After 25% Tax)")
    ax2.legend(loc="lower right", fontsize=8.5)
    for i, (m1, p1, win) in enumerate(zip(med_stk, p05_stk, d_spy["Win%_vs_SPY"] * 100)):
        ax2.text(m1 + 0.3, i + h / 2, f"{m1:.1f}% (P05: {p1:+.1f}%, Win {win:.1f}%)", va="center", fontsize=8.2, fontweight="bold", color="#047857")
    ax2.set_xlim(-2, 24)

    plt.tight_layout()
    plt.savefig(BRAIN_DIR / "fig3_equity_and_dice.png", dpi=160)
    plt.close()


if __name__ == "__main__":
    make_fig1()
    make_fig2()
    make_fig3()
    print("Generated all 3 figures in", BRAIN_DIR)
