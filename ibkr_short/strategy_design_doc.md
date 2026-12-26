# Strategy Design Document: Combined Deduplicated 100%+ Small-Cap Gap & Parabolic Surge Short System

## 1. High-Level System Architecture & End-to-End Flow

The strategy harvests the rapid 3-day mean-reversion of distressed, cash-burning small-cap and micro-cap stocks (`PIT Market Cap $5M–$500M`) that experience an extreme $\ge +100\%$ single-day gap or parabolic intraday surge where **Day-1 share volume exceeds the 30% Whale Self-Impact Wall** (`Day_Volume / PIT_Shares_Out >= 30%` to `>= 100%+`, with `Day Dollar Volume >= $5M–$10M+`).

We do not guess from the tape whether order flow is "retail." Instead, we use the **30% Whale Self-Impact Constraint**: no institutional whale or directional buyer can accumulate and hold $>30\%$ of a company's shares/float without **playing against themselves** (cornering an illiquid book where any exit crashes their own mark, while crossing SEC `5%` Schedule 13D disclosure and `10%` Section 16(b) short-swing profit disgorgement walls). When a stock surges $\ge +100\%$ on `< 30%` share turnover, a real institutional buyer *can* be accumulating a buy-and-hold position (and shorting has negative expectancy: `-0.91%` Train / `-0.46%` OOS). Once Day-1 share turnover exceeds **`>= 30%` to `>= 100%+` of total shares outstanding** (the median qualifying event trades **`6.4x` the entire company's shares in a single day**) and fails to hold its highs (`Close < Open` or `CIR <= 0.50`), it is mathematically impossible for that volume to be buy-and-hold whale accumulation—every large participant had to churn and dump inventory before 4:00 PM to avoid holding $>30\%$ overnight and playing against themselves.

Rather than shorting blindly into the 9:30 AM opening print or shorting upper-shelf intraday bull flags near High-of-Day (`HOD`), the system waits for **confirmed Day-1 price failure** across three complementary triggers (`I3b` intraday Open-price breakdown, `S3a` 3:55 PM Red Gap-and-Crap close, and `S5b` 3:55 PM upper-wick exhaustion close), merges them through a **strict 3-layer deduplication gate** (at most one active position per ticker, fixed `3.5%` or `5.0%` notional allocation, max `6` concurrent shorts), and exits via a **Fast 3-Day Bracket** (`+35%` profit target, hard stop above Day-1 High capped at `+25%`, or time exit at the close of Day $t+3$).

```mermaid
flowchart TD
    A["1. Daily Pre-Filter & 30% Whale Turnover Gate (MCap $5M-$500M, Share Turnover >= 30%)"] --> B["2. Intraday Watchlist (10:30 AM - 3:30 PM ET)"]
    A --> C["3. End-of-Day Exhaustion Scan (3:50 PM - 4:00 PM ET)"]

    B --> B1["Trigger I3b: Open Gap >= +75% AND Push >= +10% Above Open (Hitting >= +100% Total) AND Breaks Back Below 9:30 AM Open & VWAP"]
    B1 --> D["4. Strict 3-Layer Deduplication & Sizing Gate"]

    C --> C1["Trigger S3a (Priority 1): Open Gap >= +100% AND Close < Open (Red Day-1 Candle)"]
    C --> C2["Trigger S5b (Priority 2): Intraday High >= +100% AND Close_in_Range <= 0.50 AND Close >= +30% AND Bagholder + EDGAR Cash-Burner"]
    C1 --> D
    C2 --> D

    D --> D1["Layer 1: Same-Day Boolean Union (S3a OR S5b OR I3b -> Max 1 Signal per Ticker)"]
    D1 --> D2["Layer 2: Active-Position & 10-Trading-Day Post-Exit Cooldown Lockout"]
    D2 --> D3["Layer 3: Fixed Notional Allocation (3.5% or 5.0% of Account Equity per Short, Max 6 Concurrent Shorts)"]

    D3 --> E["5. Fast 3-Day Exit Bracket (Days t+1 to t+3)"]
    E --> E1["Hard Buy-Stop: min(1.25 * Entry, max(1.01 * Day1_High, 1.08 * Entry))"]
    E --> E2["Limit Buy-to-Cover Target: 0.65 * Entry (+35% Short Profit)"]
    E --> E3["Time Stop: Market Buy-to-Cover at Close of Day t+3 (3 Nights Max)"]
```

### Summary of System Parameters

| System Component | Canonical Specification | Design Purpose |
| :--- | :--- | :--- |
| **Eligible Universe** | Non-Top-500 US equities, pre-gap raw price `$0.50–$30.00`, pre-gap `DV50 < $50M/d`, PIT Market Cap **`$5M–$500M`** | Excludes institutional large-caps (`>$500M`) and tiny `<$5M` nano-caps where `$1.5M` corners `30%` of float |
| **30% Whale Turnover Gate** | Day-$t$ Share Turnover `Day_Volume / PIT_Shares_Out >= 30%` (`>= 1.0x` full float churn preferred) & `DV >= $5M` | Guarantees volume cannot be buy-and-hold whale accumulation (`>30%` float = playing against themselves) |
| **Structural Supply Gate** | Pre-pump `Close[t-1] < SMA200` OR `<= 0.50 * High252`, plus SEC EDGAR `EPS < 0` or `Shares YoY >= +5%` | Requires trapped overhead bagholder supply and dilutive cash-burning issuer |
| **Locate Fee Ceiling** | Upfront broker HTB locate fee `<= 1.50%` of notional | Prevents excessive upfront locate bleed on ultra-locked floats |
| **Signal Priority** | **1.** `S3a` (3:55 PM Red Open-Gap) $\rightarrow$ **2.** `I3b` (Intraday Open Break) $\rightarrow$ **3.** `S5b` (3:55 PM `CIR <= 0.50`) | Ranks highest-Sharpe exhaustion failures first when $>6$ signals fire |
| **Position Sizing** | Fixed **`3.5%`** (Conservative) or **`5.0%`** (Standard) of total account equity per short | Eliminates inverse-stop-distance blowups on overnight halt/gap-through events |
| **Concurrency Cap** | Maximum **`6`** concurrent distinct short positions (`21%` max gross short at `3.5%`, `30%` at `5.0%`) | Caps total short book exposure; average gross short exposure is only `5.3%–7.6%` |
| **Exit Bracket** | Hard stop `min(+25%, Day1_High * 1.01)`, profit target **`+35%`** (`0.65 * Entry`), time exit **`Day t+3 Close`** | Captures 80% of post-pump collapse while exiting before Night-5 secondary PR re-pumps |

---

## 2. Deep Dive: Universe & Structural Anti-Blowup Gate

Every candidate on trading day $t$ is screened against five mandatory structural conditions using point-in-time market and SEC EDGAR data ([`01_explore_events.py`](file://./01_explore_events.py), [`04_intraday_and_survivorship.py`](file://./04_intraday_and_survivorship.py), [`11_float_turnover_whale_study.py`](file://./11_float_turnover_whale_study.py)).

### 2.1 Exclusion of Institutional Large Caps, Cornerable Nano-Caps & Merger Lock-Ups
1. **Top-500 Liquid Universe Exclusion:** On day $t-1$, rank all stocks with $\text{RawClose}_{t-1} \ge \$10.00$ and 50-day average dollar volume $\text{DV50}_{t-1} \ge \$5\text{M}$ by $\text{DV50}_{t-1}$. Exclude the Top 500.
2. **Pre-Event Liquidity, Price & Market-Cap Band (`$5M <= PIT_MCap < $500M`):**
   $$\$0.50 \le \text{RawClose}_{t-1} \le \$30.00, \quad \text{DV50}_{t-1} < \$50\text{M/day}, \quad \$5\text{M} \le \text{MCap}_{t-1} < \$500\text{M}$$
   * *Why Exclude `< $5M` Nano-Caps:* On a `< $5M` market-cap stock, `30%` of the entire company costs less than `$1.5M`, allowing a single predatory manipulator to buy and hold `>30%` of the float to engineer a multi-day short squeeze (`-3.17%` net mean and `+385.2%` 95th-percentile MAE in Train). Above `$5M–$10M` pre-gap market cap (which becomes `$10M–$20M+` after a $+100\%$ gap), cornering `30%` of the company requires too much capital to exit without self-cannibalization.
3. **Corporate Action & Lock-Up Filter:**
   * Zero forward or reverse stock splits on day $t-1$, $t$, or $t+1$.
   * Intraday range expansion $\text{High}_t > 1.05 \times \text{Low}_t$ (eliminates flat all-cash acquisition buyouts).

### 2.2 The 30% Whale Self-Impact Wall & Point-in-Time Share Turnover (`Share_Turnover >= 30%` to `>= 100%+`)
Instead of assuming volume is "retail," we compute exact **Point-in-Time Share Turnover** from SEC EDGAR 10-Q/10-K share counts (`PIT_Shares_Out`):
$$\text{Share\_Turnover}_t = \frac{\text{RawVolume}_t}{\text{PIT\_Shares\_Out}_{t-1}} \ge 0.30 \quad (\text{and } \text{DV}_t \ge \$5\text{M})$$

* **Why 30% Share Turnover Is the Structural Dividing Line ([`11_float_turnover_whale_study.py`](file://./11_float_turnover_whale_study.py)):**
  1. **Legal & Self-Impact Walls on Whales:** Any whale acquiring `>= 5%` of shares triggers mandatory SEC Schedule 13D/13G reporting; acquiring `>= 10%` triggers **SEC Section 16(b) short-swing profit disgorgement** (forcing the whale to forfeit 100% of any trading profit made within 6 months back to the company); and holding `> 20%–30%` of an illiquid float means the whale **plays against themselves**—they cannot liquidate without crashing the bid against their own position.
  2. **Low Share Turnover (`< 30%` of Shares Traded on Day 1):** When a stock gaps $+100\%$ on `< 30%` share turnover, a real institutional fund *can* be accumulating a legitimate `< 5%–10%` position to hold. Empirically, shorting `< 30%` share-turnover events has **negative expectancy in both eras** (`-0.91%` in Train `2011–2018`, `-0.46%` in OOS `2019–2026`, $t = -0.20$).
  3. **Above the 30% Whale Wall (`>= 30%` to `>= 100%+` of Shares Traded on Day 1):** Across our qualifying events, **`91.5%` trade $\ge 30\%$ of total company shares on Day 1** and **`80.1%` trade $\ge 100\%$ of total company shares** (median = **`639.5%`**, or **`6.4x` the entire company's shares traded in 6.5 hours**). Because no whale can hold $>30\%$ of the stock overnight without playing against themselves, `>= 30%` to `>= 100%+` turnover closing weak (`Close < Open` or `CIR <= 0.50`) proves that whales/syndicates were churning the same shares back and forth and dumped their inventory before the close:

| Share-Turnover & Whale Self-Impact Regime (`3-Day Hold`, [`stage11_whale_float_turnover_full.csv`](file://./out/stage11_whale_float_turnover_full.csv)) | Train (`2011–2018`) Net Mean | Train Win % | Train PF | OOS (`2019–2026`) $N$ | OOS Net Mean | OOS Net Median | OOS Win % | OOS Stop % | OOS PF | Full (`2011–2026`) $t$-stat |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Low Turnover (`< 30%` Shares Traded: Whale Accumulation Possible)** | **`-0.91%`** | `52.6%` | `0.91` | `70` | **`-0.46%`** | `+12.67%` | `58.6%` | `31.4%` | `0.97` | **`-0.20`** |
| **2. Tiny Nano-Cap (`PIT MCap < $5M`: Whale Can Corner `30%` w/ `<$1.5M`)** | **`-3.17%`** | `46.2%` | `0.80` | `257` | `+3.01%` | `+10.90%` | `61.9%` | `30.7%` | `1.26` | `+1.56` |
| **3. Past 30% Whale Wall (`Turnover >= 30%` of Total Shares)** | **`+7.76%`** | **`69.0%`** | **`2.12`** | `857` | **`+3.56%`** | **`+11.00%`** | **`63.8%`** | `27.1%` | **`1.33`** | **`+3.02`** |
| **4. Full Float Churn (`Turnover >= 100%` of Total Shares in 1 Day)** | **`+8.20%`** | **`71.1%`** | **`2.04`** | `777` | **`+4.26%`** | **`+11.99%`** | **`65.3%`** | `26.6%` | **`1.40`** | **`+3.82`** |
| **5. Whale-Proof Sweet Spot (`Turnover >= 100%` & `PIT MCap $5M–$500M`)** | **`+12.05%`** | **`79.3%`** | **`3.25`** | `526` | **`+4.80%`** | **`+13.16%`** | **`66.7%`** | **`25.1%`** | **`1.47`** | **`+3.75`** |

### 2.3 Pre-Pump Bagholder Overhang (`Bagholder_Struct`)
* On day $t-1$ (prior to the gap), the stock must be below its 200-day simple moving average or down at least $50\%$ from its trailing 252-day high:
  $$\text{Bagholder\_Struct}_{t-1} \iff \big(\text{Close}_{t-1} < \text{SMA200}_{t-1}\big) \;\lor\; \big(\text{Close}_{t-1} \le 0.50 \times \text{High252}_{t-1}\big)$$
* **Empirical Rationale:** In [`stage3_setups_test.csv`](file://./out/stage3_setups_test.csv), shorting $\ge +100\%$ runners that were *already* in a Stage-2 uptrend above their 200-day SMA and within $50\%$ of their 52-week high (`S5d`) loses `-2.17%` per trade in Train and `-0.67%` in OOS (`50.0%` win rate), because healthy uptrend breakouts lack overhead bagholder supply.

### 2.4 Point-in-Time SEC EDGAR Cash-Burn & Dilution Filter (`E1 / E4`)
* Using strictly point-in-time SEC Form 10-Q/10-K filings (`filed >= 1 business day before day t`), prioritize issuers with:
  $$\text{MCap}_{t-1} < \$500\text{M} \quad \text{AND} \quad \Big(\text{EPS}_{t-1} < 0 \;\lor\; \text{Shares\_YoY}_{t-1} \ge +5.0\% \;\lor\; \text{Rev\_YoY}_{t-1} < 0\Big)$$
* **Empirical Rationale:** Cash-burning micro-caps with active shelf registrations (`S-3`) or At-The-Market (`ATM`) facilities use $\ge +100\%$ retail volume spikes as liquidity events to issue new shares or sell warrants within 24–72 hours (`70.2%–73.1%` win rate and `+10.71% to +11.86%` net mean in Train; `62.2%–63.1%` win rate and `+4.48% to +5.25%` net mean in OOS).

---

## 3. Deep Dive: The Three Entry Setups & What to Avoid

### 3.1 Setup #1 (`S3a` — Priority 1): 3:55 PM "Gap & Crap" Red Close
* **Timing:** Evaluated at **3:55–4:00 PM ET** on Day $t$.
* **Condition:**
  $$\frac{\text{Open}_t}{\text{Close}_{t-1}} - 1 \ge +100\% \quad \text{AND} \quad \text{Close}_t < \text{Open}_t$$
* **Microstructure Mechanism:** The stock gapped up $\ge +100\%$ at 9:30 AM, squeezed an average of $+40.1\%$ above the open intraday, and then failed completely—closing below its 9:30 AM opening price. Every trader who bought the opening auction or chased the intraday spike is underwater holding a loss overnight.

### 3.2 Setup #2 (`S5b` — Priority 2): 3:55 PM Intraday $+100\%$ Surge Upper-Wick Exhaustion
* **Timing:** Evaluated at **3:55–4:00 PM ET** on Day $t$.
* **Condition:**
  $$\frac{\text{High}_t}{\text{Close}_{t-1}} - 1 \ge +100\% \quad \text{AND} \quad \text{CIR}_t = \frac{\text{Close}_t - \text{Low}_t}{\text{High}_t - \text{Low}_t} \le 0.50 \quad \text{AND} \quad \frac{\text{Close}_t}{\text{Close}_{t-1}} - 1 \ge +30\% \quad \text{AND} \quad \text{Bagholder\_Struct}_{t-1}$$
* **Microstructure Mechanism:** Captures stocks that opened $+20\%\text{–}+90\%$, spiked past $+100\%$ intraday, and rejected hard—closing in the lower half of the day's range (`CIR <= 0.50`) while still up $\ge +30\%$ on the day so substantial downside room remains over Days $t+1 \dots t+3$.

### 3.3 Setup #3 (`I3b` — Intraday Entry): Morning Push $\rightarrow$ "Green-to-Red" Open Breakdown
* **Timing:** Evaluated on intraday `15m` / `60m` bar closes between **10:30 AM and 3:30 PM ET** on Day $t$ ([`08_intraday_anatomy_and_setups.py`](file://./08_intraday_anatomy_and_setups.py)).
* **Condition (at Intraday Bar $b$):**
  1. **Gap Up:** $\text{Open}_t / \text{Close}_{t-1} \ge 1.75$ ($\ge +75\%$ open gap) and Day-$t$ cumulative dollar volume $\ge \$10\text{M}$.
  2. **Morning Intraday Push:** Prior to or during bar $b$, cumulative intraday high pushed at least $+10\%$ above the 9:30 AM Open and reached $\ge +100\%$ above prior close:
     $$\text{CumHigh}_b \ge \max\big(2.00 \times \text{Close}_{t-1},\; 1.10 \times \text{Open}_t\big)$$
  3. **Intraday Breakdown Below 9:30 AM Open & VWAP:** Bar $b$ closes below both the 9:30 AM opening price and cumulative intraday VWAP while still $\ge +30\%$ above prior close:
     $$\text{Close}_b < \min\big(\text{Open}_t,\; \text{VWAP}_b\big) \quad \text{AND} \quad \text{Close}_b \ge 1.30 \times \text{Close}_{t-1}$$
* **Holding Requirement:** Hold for **3 days (`Day t+3 Close` or `+35%` target)**—do not cover at 4:00 PM on Day 1.

### 3.4 Explicitly Prohibited Entries (Verified Short Traps)
Our empirical audits in [`02_short_setups_study.py`](file://./02_short_setups_study.py), [`08_intraday_anatomy_and_setups.py`](file://./08_intraday_anatomy_and_setups.py), and [`09_upper_shelf_base_vs_chasing.py`](file://./09_upper_shelf_base_vs_chasing.py) proved that four common short approaches lose money after frictions and must never be traded:
1. **Never Short Upper-Shelf Intraday Bases Near High-of-Day (`Within 15%–20% of HOD`):** When a $+100\%$ runner pushes and forms a tight base near `HOD` (looking like a tight risk/reward stop just above `HOD`), it is a **bull-flag continuation shelf** that squeezes to new highs—stopping out `50.8%` of shorts that same afternoon (`71.9%` over 3 days) for **`-7.12%` net mean** (`PF = 0.25`, $t = -7.57$).
2. **Never Short Blindly at the 9:30 AM Open:** $\ge +100\%$ open gaps squeeze an average of $+40.1\%$ (`90th percentile = +92.1%`) above the open intraday before fading, stopping out `42%–45%` of morning shorts.
3. **Never Short Strong Day-1 Closes (`CIR > 0.50–0.70`, Setup `S2b`):** Runners that hold the top 30% of their range into 4:00 PM continue squeezing on Day 2 (`48.4%` stop-out rate, `P95 MAE = +217.9%`, `-4.16%` Train / `-1.64%` OOS).
4. **Never Day-Trade Midday Base Breakdowns for a 4:00 PM Cover:** `53.7%` of $\ge +100\%$ runners set `HOD` before 11:30 AM and have *already* dropped `-29.7%` median from `HOD` by the time a midday base breaks down; the remaining move from midday to 4:00 PM is flat (`-0.33%` raw mean, `-3.45%` net mean after tight stop-outs and locate fees).

---

## 4. Deep Dive: Strict 3-Layer Deduplication & Fixed-Notional Position Sizing

To combine `S3a`, `S5b`, and `I3b` without ever double-counting or double-entering the same stock ([`10_combined_dedup_cagr.py`](file://./10_combined_dedup_cagr.py)):

### 4.1 Three-Layer Deduplication Engine
1. **Layer 1 — Same-Day Boolean Union (`1 Stock = Max 1 Position`):**
   $$\text{CombinedSignal}_{t,j} = \text{S3a}_{t,j} \;\lor\; \text{S5b}_{t,j} \;\lor\; \text{I3b}_{t,j}$$
   * Across `2001–2026`, raw signal counts are `S3a = 674`, `S5b = 1,379`, and `I3b = 551` (`2,604` total). Taking the boolean union removes **`963` duplicate same-day triggers** (`920` in OOS `2019–2026`), leaving **`1,641` unique `(date, ticker)` events** (`1,510` in OOS `2019–2026`).
   * If ticker $j$ is entered intraday via `I3b`, it is already marked active in `pos` (`j in pos`), so the 3:55 PM scan for `S3a` and `S5b` skips it automatically.
2. **Layer 2 — Active-Position & 10-Trading-Day Post-Exit Lockout:**
   * A ticker $j$ cannot be entered if `j in pos` OR if $t - t_{\text{last\_exit},j} < 10$ trading days. This prevents re-shorting multi-day aftershock tremors on the same ticker.
3. **Layer 3 — Priority Ranking Across Concurrent Candidates:**
   * If more unique tickers trigger on day $t$ than available slots (`6 - len(pos)`), candidates are ranked descending by:
     $$\text{PriorityScore}_{t,j} = \frac{\text{SurgeHigh}_{t,j} - \text{RetClose}_{t,j}}{\max(\text{SurgeHigh}_{t,j}, 0.50)} + 2.0 \cdot \mathbb{I}(\text{S3a}_{t,j}) + 1.0 \cdot \mathbb{I}(\text{I3b}_{t,j})$$

### 4.2 Fixed-Notional Position Sizing (`3.5%` or `5.0%` Per Short)
* **Why Fixed Notional Beats Risk-Parity / Inverse-Stop-Distance Sizing on Small-Cap Shorts:**
  * On small-cap shorts, the true tail risk is an **overnight halt / gap-up above `StopPx`** (which fills at $\text{Open}_{t+k} \gg \text{StopPx}$).
  * Sizing by $\text{Risk} / \text{StopDist}$ allocates your *largest* notional size (`12%–16%` of equity) to stocks that closed *closest* to Day-1 High (`8%–10%` stop distance)—the exact stocks most likely to gap up overnight.
* **Exact Sizing Rule:**
  * **Conservative Profile (`3.5%` / Short):**
    $$\text{Notional}_j = 0.035 \times \text{Equity}_t, \quad \text{Max Positions} = 6 \quad (\le 21.0\% \text{ Max Gross Short},\; 5.3\% \text{ Avg Gross Short})$$
  * **Standard Profile (`5.0%` / Short):**
    $$\text{Notional}_j = 0.050 \times \text{Equity}_t, \quad \text{Max Positions} = 6 \quad (\le 30.0\% \text{ Max Gross Short},\; 7.6\% \text{ Avg Gross Short})$$
  * **Shares to Short:** $\text{Shares}_j = \lfloor \text{Notional}_j / \text{EntryPx}_j \rfloor$.

---

## 5. Deep Dive: Exit Bracket & Why the Fast 3-Day Hold Wins

Upon entering short at $\text{EntryPx}$ on day $t$, three exit orders govern the position through day $t+3$:

1. **Hard Buy-Stop ($\text{StopPx}$):**
   * For 3:55 PM entries (`S3a`, `S5b`):
     $$\text{StopPx} = \min\Big(1.25 \times \text{EntryPx},\; \max(1.01 \times \text{High}_t,\; 1.08 \times \text{EntryPx})\Big)$$
   * For intraday `I3b` entries:
     $$\text{StopPx} = \min\Big(1.25 \times \text{EntryPx},\; \max(1.05 \times \text{Open}_t,\; 1.01 \times \text{BounceHigh}_t)\Big)$$
   * Active both intraday and at the 9:30 AM opening auction (`if Open[t+k] >= StopPx`, exit immediately at the open).
2. **Limit Buy-to-Cover Profit Target ($\text{TargetPx}$):**
   $$\text{TargetPx} = 0.65 \times \text{EntryPx} \quad (\text{+35\% short profit target})$$
3. **Fast 3-Day Time Exit (`Close of Day t+3`):**
   * Any position still open at **3:55 PM ET on Day $t+3$** (after 3 overnight holds) is covered at market close.
   * **Forensic Justification ([`03_portfolio_and_dice.py`](file://./03_portfolio_and_dice.py), [`05_friction_and_year_by_year.py`](file://./05_friction_and_year_by_year.py)):**
     * Over `80%` of the post-pump collapse occurs in Days $t+1$ to $t+3$.
     * In our 25-year forensic audit of the top 10 worst single-trade losses, the two worst overnight gap-ups in history (`EDHL` `-308%` and `BENF` `-269%`) both occurred on **Night 5** (`t+5`), when a beaten-down micro-cap released a secondary promotional PR a week after the initial spike.
     * Exiting on **Day $t+3$** completely avoids Night-5+ re-pumps, cuts borrow fees by `40%–70%`, lowers OOS MaxDD from `-33.98%` to **`-27.20%`**, cuts the worst single-trade portfolio hit from `-15.40%` to **`-10.03%`** at `5%` sizing (**`-7.02%`** at `3.5%` sizing), and **increases after-tax CAGR from `37.04%/yr` to `39.84%/yr`**.

---

## 6. Deep Dive: Collateral Stacking & Empirical Verification

Because the deduplicated short book has an average gross short exposure of only **`5.3%` to `7.6%`** (`21%–30%` peak), holding `100%` of account equity in `T-Bills` (`Standalone`) or in `100% SPY` / `100% SPMO` (`Stacked` via Reg-T / Portfolio Margin collateral) allows the short alpha to compound orthogonally on top of your core capital ([`stage10_combined_dedup_oos.csv`](file://./out/stage10_combined_dedup_oos.csv), [`stage10_combined_dedup_full.csv`](file://./out/stage10_combined_dedup_full.csv)).

### 6.1 Out-of-Sample (`2019–2026`) & Full 25-Year (`2001–2026`) Verified Performance
*(All numbers include `0.75%` upfront locate fee, `50%/yr` HTB borrow fee, `0.50%/side` slippage, `+2.0%` stop-out halt penalty, overnight gap-through stop fills at `max(Open, StopPx)`, and `25%` annual realized capital gains tax.)*

| Portfolio Configuration (`3-Day Hold`, Max 6 Concurrent Shorts, Strictly Deduplicated) | OOS (`2019–2026`) Pre-Tax CAGR | OOS (`2019–2026`) **After-25%-Tax CAGR** | OOS After-Tax MaxDD | OOS Sharpe | OOS MAR | Full 25-Yr (`2001–2026`) **After-25%-Tax CAGR** | **99% (`P01`) Trade Hit to Portfolio** | **Worst Single-Trade Hit in 25 Yrs** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`100% SPY` Buy & Hold Benchmark** | `15.79%` | `13.97%` | `-33.72%` | `0.81` | `0.47` | `7.66%` | — | — |
| **1. Standalone (T-Bill + Shorts) @ `3.5%` / short** | `35.89%` | **`27.36%`** | **`-20.30%`** | `1.53` | `1.35` | **`8.90%`** | **`-3.33%`** | **`-7.02%`** |
| **2. Standalone (T-Bill + Shorts) @ `5.0%` / short** | `51.97%` | **`39.84%`** | **`-27.20%`** | **`1.55`** | **`1.46`** | **`12.25%`** | **`-4.75%`** | **`-10.03%`** |
| **3. Stacked: `100% SPY` + Shorts @ `3.5%` / short** | `46.71%` | **`38.01%`** | `-35.36%` | `1.61` | `1.07` | **`14.66%`** | **`-3.33%`** | **`-7.02%`** |
| **4. Stacked: `100% SPY` + Shorts @ `5.0%` / short** | `62.16%` | **`50.11%`** | `-37.42%` | **`1.65`** | **`1.34`** | **`17.82%`** | **`-4.75%`** | **`-10.03%`** |
| **5. Stacked: `100% SPMO` + Shorts @ `3.5%` / short** | `49.03%` | **`40.58%`** | **`-31.19%`** | `1.63` | `1.30` | **`15.87%`** | **`-3.33%`** | **`-7.02%`** |
| **6. Stacked: `100% SPMO` + Shorts @ `5.0%` / short** | `63.91%` | **`52.19%`** | **`-33.50%`** | **`1.68`** | **`1.56`** | **`18.88%`** | **`-4.75%`** | **`-10.03%`** |

### 6.2 20,000-Path 15-Year Multi-Distribution Dice Monte Carlo (After 25% Annual Tax)
From [`stage10_dice_3.5%_Per_Short_Max6.csv`](file://./out/stage10_dice_3.5%_Per_Short_Max6.csv) and [`stage10_dice_5.0%_Per_Short_Max6.csv`](file://./out/stage10_dice_5.0%_Per_Short_Max6.csv) across all 25 full calendar years (`2001–2025`, including the sparse `2001–2013` era):

| 15-Year Monte Carlo Distribution (`20,000` Paths Each, After 25% Tax) | `SPY` Median Tax CAGR | `SPY` Worst-5% (`P05`) | **Stacked `@ 3.5%/short` Median Tax CAGR** | **Stacked `@ 3.5%/short` `P05`** | **Stacked `@ 5.0%/short` Median Tax CAGR** | **Stacked `@ 5.0%/short` `P05`** | **Win % vs `100% SPY`** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. IID Calendar Years** | `7.66%` | `+0.24%` | **`14.20%`** | **`+4.01%`** | **`16.95%`** | **`+5.22%`** | **`99.91%`** |
| **2. 3-Year Contiguous Blocks** | `8.20%` | `+2.44%` | **`12.95%`** | **`+4.11%`** | **`14.81%`** | **`+4.51%`** | **`98.13%`** |
| **3. Bear-Heavy (`45%` Bear Years)** | `-0.90%` | `-10.03%` | **`+4.01%`** | `-7.31%` | **`+6.05%`** | `-6.41%` | **`99.12%`** |
| **4. Fat-Tail Student-$t_4$ (`1.2x` Vol)** | `7.00%` | `-2.49%` | **`12.97%`** | `-0.08%` | **`15.11%`** | **`+0.24%`** | **`94.98%`** |
| **5. Extra Short-Squeeze Shock Every Path** | `7.63%` | `+0.36%` | **`13.55%`** | **`+3.21%`** | **`16.02%`** | **`+4.00%`** | **`99.04%`** |
| **6. Bayesian Dirichlet Bootstrap** | `7.87%` | `-1.79%` | **`14.21%`** | **`+1.66%`** | **`16.80%`** | **`+2.64%`** | **`99.51%`** |
| **7. `50%` Alpha Decay + `2x` Friction Stress** | `7.68%` | `+0.35%` | **`11.16%`** | **`+2.26%`** | **`12.72%`** | **`+2.92%`** | **`99.36%`** |

---

## 7. Daily Operational Runbook

### 7.1 Automated Daily Scanner Execution
Run [`scan_gap_shorts.py`](file://./scan_gap_shorts.py) at **3:50 PM ET** (and monitor intraday for `I3b` triggers between `10:30 AM` and `3:30 PM ET`):

```bash
python \
  ./scan_gap_shorts.py \
  --account 100000 --days 20 --pos-pct 0.05
```

### 7.2 Step-by-Step Execution Checklist
1. **Intraday Check (`10:30 AM – 3:30 PM ET`):**
   * Filter live gap scanner for small-caps (`MCap < $500M`, `Pre-Px $0.50–$30`, `Day DV >= $10M`) with `Open Gap >= +75%` that pushed $\ge +10\%$ above the open to reach $\ge +100\%$ total (`CumHigh >= 2.0 * PrevClose`).
   * If a 15m/60m bar closes **below both the 9:30 AM Open price and intraday VWAP (`I3b`)** while still $\ge +30\%$ above prior close, verify HTB locate fee $\le 1.50\%$, enter short at fixed `3.5%` or `5.0%` notional, and mark the ticker active (`locked` against 4:00 PM re-entry).
2. **End-of-Day Scan (`3:50 PM – 4:00 PM ET`):**
   * Run [`scan_gap_shorts.py`](file://./scan_gap_shorts.py) to list all `S3a` (`Open Gap >= +100% & Close < Open`) and `S5b` (`High >= +100% & CIR <= 0.50 & Close >= +30% & Bagholder`) candidates.
   * Confirm the ticker is not already open in the portfolio and has not been traded in the past 10 trading days.
   * Enter short at `3:55–4:00 PM` at fixed `3.5%` (`Shrs@3.5%`) or `5.0%` (`Shrs@5.0%`) notional up to `6` total open short positions.
3. **Attach Exit Bracket Immediately:**
   * **Hard Buy-Stop:** `Hard_Stop` output by [`scan_gap_shorts.py`](file://./scan_gap_shorts.py) (`min(1.25 * Entry, max(1.01 * Day1_High, 1.08 * Entry))`), active in regular hours and at the 9:30 AM opening print.
   * **GTC Limit Buy-to-Cover Target:** `Target(-35%)` (`0.65 * Entry`).
   * **Time Exit:** Cover any remaining shares at **3:55 PM ET on Trading Day $t+3$**.

### 7.3 Interactive Brokers (IBKR) Hard-to-Borrow (HTB) Execution & Availability Stress

Because Interactive Brokers uses an automated **Stock Loan Borrow (`SLB`) / Stock Yield Enhancement Program (`SYEP`)** pool rather than charging per-share upfront locate fees, trading this strategy on IBKR has two distinct characteristics verified in [`12_ibkr_htb_availability_audit.py`](file://./12_ibkr_htb_availability_audit.py):

1. **IBKR's Fee Structure Advantage on a 3-Day Hold (`0%` Upfront Locate Fee):**
   * Standard IBKR accounts pay **`0.00%` upfront locate fee** and only pay the annualized daily borrow rate on shares held overnight past 4:00 PM (`T+1` settlement).
   * Over a maximum 3-day hold (`3/252` of a year), even a **`100%/yr` IBKR borrow rate costs only `1.19%` total** (`2.38%` at `200%/yr` borrow, `3.57%` at `300%/yr` borrow).
   * **Borrow Rate Rule on IBKR:** Accept any short where IBKR's displayed `Fee Rate` is **`<= 250%–300%/yr`**. Skip only extreme `> 300%/yr` cornered floats.
2. **IBKR Share Availability (`"No Shares Available to Short"`) & How the Strategy Absorbs 50%–70% Rejections:**
   * Ultra-low-float nano-caps (`< 3M` shares outstanding or stocks that did a reverse split in the last 60 days) frequently have `0` shares in IBKR's SYEP pool—and empirically those `< 3M`-share micro-floats have the *worst* short edge (`+2.46%` net mean, `31.2%` stop-out rate).
   * By contrast, our **Bagholder Filter (`Close[t-1] < SMA200` or `<= 50% of 52w High`)** on stocks with **`>= 5M to >= 10M+` shares outstanding** targets companies where millions of shares are already held by trapped retail clients inside IBKR's SYEP lending pool (`+3.92% to +3.98%` net mean, `63.3%–64.1%` win rate, lower `24.2%–24.7%` stop rate).
   * Even if IBKR rejects **`50%` to `70%` of all signals** due to `"No shares available to short"`, the portfolio remains strongly profitable ([`stage12_ibkr_portfolio_stress.csv`](file://./out/stage12_ibkr_portfolio_stress.csv)):

| IBKR HTB Availability & Borrow Rate Stress Scenario (`OOS 2019–2026`, `@ 5.0%/Short`, `3-Day Hold`) | Executed Trades / Yr | Win % | **Standalone After-25%-Tax CAGR** | Standalone MaxDD | Standalone Sharpe | **Stacked `100% SPY` After-25%-Tax CAGR** | Stacked Sharpe |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Baseline Model (`0.75%` Upfront Locate + `50%/yr` Borrow)** | `177.7` | `65.1%` | **`39.84%`** | `-27.20%` | `1.55` | **`50.11%`** | `1.65` |
| **2. IBKR Direct SLB (`0%` Upfront Locate + `100%/yr` Borrow)** | `177.7` | `65.2%` | **`43.23%`** | `-26.24%` | `1.65` | **`53.48%`** | `1.74` |
| **3. IBKR Extreme HTB (`0%` Upfront Locate + `200%/yr` Borrow)** | `177.7` | `63.7%` | **`34.60%`** | `-28.24%` | `1.40` | **`45.03%`** | `1.53` |
| **4. IBKR Ultra-HTB (`0%` Upfront Locate + `300%/yr` Borrow)** | `177.7` | `62.7%` | **`26.61%`** | `-30.33%` | `1.15` | **`37.24%`** | `1.32` |
| **5. IBKR `50%` "No Borrow" Rejection (`1 in 2` Signals Rejected, `100%/yr` Borrow)** | `92.7` | `68.0%` | **`30.28%`** | **`-17.09%`** | **`1.72`** | **`41.16%`** | **`1.72`** |
| **6. IBKR `70%` "No Borrow" Rejection (`7 in 10` Signals Rejected, `150%/yr` Borrow)** | `54.5` | `63.4%` | **`13.70%`** | **`-16.20%`** | `1.19` | **`25.22%`** (`SPY 13.97%`) | `1.26` |

3. **Four IBKR-Specific Execution Rules to Maximize Short Fills:**
   * **Exploit the `3:40–3:58 PM ET` IBKR Day-Trader Cover Wave:** Most morning day-traders on IBKR cover between `3:30 PM` and `3:58 PM` to avoid overnight borrow charges, returning shares directly into IBKR's `Shortable Shares` pool (TWS column `Shortable Shares` / API tick `46`) right at our `3:55 PM` entry window.
   * **Lock Locates Early With a Resting Limit Short Order:** On IBKR, transmitting a live Limit Short order (even at a limit price above current market price) immediately reserves the locate from IBKR's SLB pool while the order is working. If shares appear in `Shortable Shares` at `2:30–3:30 PM`, place a resting high limit short order and adjust the limit down to market at `3:55 PM` if `S3a`/`S5b` confirms (or cancel before `4:00 PM` if it does not).
   * **Enable IBKR SLB Pre-Borrow (`Portfolio Margin >= $110k`):** Enable `Short Stock (SLB) Pre-Borrow Program` in IBKR Account Settings to pre-borrow shares in TWS before `3:55 PM`.
   * **Avoid `T+2 / T+3` Forced Buy-Ins (`CS001`):** IBKR forced buy-ins occur at `3:30–3:55 PM` on `T+2` or `T+3` when an SYEP lender sells. Because our profit target (`+35%`) or time stop (`Day t+3 Close`) already exits within 1 to 3 days—and our Bagholder filter (`>= 5M–10M` shares below `SMA200`) selects stocks held by dormant long-term bagholders rather than short-term flippers—forced buy-in risk is minimized.

---

## 8. 2-Stage Production Trading System Architecture & Parity Verification

To guarantee zero look-ahead bias, eliminate single-vendor data glitches, and verify real-world Interactive Brokers (`IBKR`) execution parity before connecting a live trading account, the strategy is implemented as a unified, event-driven package in [`trading_system/`](file://./trading_system/).

### 8.1 High-Level System Architecture (Top-Down Flow)

```mermaid
flowchart TD
    subgraph Adapters["Data & Broker Feed Adapters (trading_system/adapters.py)"]
        A1["Stage 1: YahooReplayAdapter\n(Streams historical bars day-by-day,\nzero future index access)"]
        A2["Stage 2: IBKRShadowVerifier\n(TWS/Gateway readonly=True socket +\nlive IBKR usa.txt SLB + Exchange Reference)"]
    end

    subgraph Core["Single-Source-of-Truth Strategy & Risk Core"]
        B1["Data Hygiene & Split Gatekeeper\n(6-day split window, real t-1 volume > 100 shrs,\ndual-feed ratio diff <= 5%, split-fixed EDGAR shares)"]
        B2["evaluate_candidate() (strategy_core.py)\n(S3a | S5b | I3b + Whale Turnover + Live IBKR Borrow <= 300%)"]
        B3["Event-Driven TradingEngine (engine.py)\n(on_market_day: Tax -> Interest -> Borrow & Exits -> 15:55 Entries -> EOD Mark)"]
    end

    subgraph Verification["Verification Gates"]
        C1["Stage 1 Gate (run_stage1_verify.py):\n100.0000% Trade & Daily Equity Parity\n($0.000000 max divergence vs research)"]
        C2["Stage 2 Gate (run_stage2_ibkr_parity.py):\nIBKR Real-World vs. Yahoo Signal & Fill Audit\n(Blocks fake gaps like SMX & >300% HTB traps)"]
    end

    A1 --> B1
    A2 --> B1
    B1 --> B2
    B2 --> B3
    B3 --> C1
    B3 --> C2
```

### 8.2 Package Modules

| Module | File Path | Responsibility |
| :--- | :--- | :--- |
| **Domain Models** | [`trading_system/models.py`](file://./trading_system/models.py) | Immutable dataclasses: [`EngineConfig`](file://./trading_system/models.py#L15-L44), [`PreEventContext`](file://./trading_system/models.py#L47-L63), [`BarSnapshot`](file://./trading_system/models.py#L66-L79), [`BorrowQuote`](file://./trading_system/models.py#L82-L90), [`SignalCandidate`](file://./trading_system/models.py#L93-L125), [`OpenPosition`](file://./trading_system/models.py#L128-L144), [`ClosedTrade`](file://./trading_system/models.py#L147-L169), [`AccountSnapshot`](file://./trading_system/models.py#L172-L182). |
| **Strategy Core** | [`trading_system/strategy_core.py`](file://./trading_system/strategy_core.py) | Single-source-of-truth causal signal evaluator ([`evaluate_candidate`](file://./trading_system/strategy_core.py#L22-L129)), bracket order calculator ([`compute_entry_and_brackets`](file://./trading_system/strategy_core.py#L132-L143)), and conservative bar exit evaluator ([`evaluate_position_bar_exit`](file://./trading_system/strategy_core.py#L146-L173)). |
| **Event-Driven Engine** | [`trading_system/engine.py`](file://./trading_system/engine.py) | [`TradingEngine`](file://./trading_system/engine.py#L31-L260) processing market data strictly one day at a time via [`on_market_day()`](file://./trading_system/engine.py#L58-L216) with zero future bar visibility. |
| **Stage 1 & Stage 2 Adapters** | [`trading_system/adapters.py`](file://./trading_system/adapters.py) | [`YahooReplayAdapter`](file://./trading_system/adapters.py#L102-L300) (Stage 1 local replay) and [`IBKRShadowVerifier`](file://./trading_system/adapters.py#L303-L520) (Stage 2 IBKR Read-Only TWS/Gateway + live `usa.txt` SLB + Exchange parity verifier). |
| **Stage 1 Parity Runner** | [`trading_system/run_stage1_verify.py`](file://./trading_system/run_stage1_verify.py) | Streams `2019–2026` day-by-day into [`TradingEngine`](file://./trading_system/engine.py#L31-L260) and asserts `100.0000%` trade-by-trade and penny-for-penny daily equity parity against the research engine. |
| **Stage 2 IBKR Parity Runner** | [`trading_system/run_stage2_ibkr_parity.py`](file://./trading_system/run_stage2_ibkr_parity.py) | Audits Yahoo signals against Exchange/IBKR bars and live IBKR SLB inventory/borrow rates before connecting a real account. |
| **Mock IBKR Broker & Live Bot** | [`trading_system/mock_ibkr.py`](file://./trading_system/mock_ibkr.py) | [`MockIBKRBroker`](file://./trading_system/mock_ibkr.py#L140-L561) (stateful `ib_async.IB` mock with Virtual EOD Clock, Zero-Look-Ahead Firewall, and OCA Bracket Matching Engine) + [`LiveIBKRTradingBot`](file://./trading_system/mock_ibkr.py#L564-L780) (computes all indicators from raw `reqHistoricalData` bars and submits 3-leg OCA brackets via `placeOrder`). |
| **Sizing Research (not used live)** | [`trading_system/sizing.py`](file://./trading_system/sizing.py), [`trading_system/signal_universe.py`](file://./trading_system/signal_universe.py) | Per-bet Kelly (each bet's edge from its setup score, risk from every past signal's real outcome), drawdown-controlled sizing, FINRA short-margin and liquidity caps, and a `TradingEngine` subclass for comparing sizing policies on identical trades. Results: [`kelly_vs_static_sizing_report.md`](file://.). The live bot keeps static `pos_pct` sizing. |
| **Mock IBKR EOD Test Suite** | [`trading_system/run_mock_ibkr_eod_test.py`](file://./trading_system/run_mock_ibkr_eod_test.py), [`trading_system/run_mock_ibkr_full_history.py`](file://./trading_system/run_mock_ibkr_full_history.py) | End-to-end Virtual EOD Clock simulation runners verifying `100.0000%` parity across all `6,486` trading days (`2001–2026`), Train (`2001–2018`), OOS (`2019–2026`), Year-by-Year (`2019–2026`), and Non-Boom Years (`Ex-2023 & Ex-2025`), plus 6 behavioral state-machine & firewall unit tests (`UT-01` to `UT-06`). |

---

### 8.3 Stage 1 Verification: Local Event-Driven Replay Parity (`100.0000%` Match)

Running [`trading_system/run_stage1_verify.py`](file://./trading_system/run_stage1_verify.py) ([`stage1_replay_parity_verification.csv`](file://./out/stage1_replay_parity_verification.csv)) feeds `1,960` trading days (`2019-01-02` to `2026-10-16`) one day at a time into [`TradingEngine`](file://./trading_system/engine.py#L31-L260) and compares every trade and every daily equity value against the vectorized research engine:

| Stage 1 Replay Scenario (`2019–2026`, `1,960` Trading Days) | Engine Trades | Research Trades | Engine CAGR | Research CAGR |Engine MaxDD | **Max Daily Equity Diff ($)** | **Max Trade Return Diff** | **Parity Verdict** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Raw Yahoo Union (`3.5%`, Baseline Costs, After-Tax)** | `1,382` | `1,382` | `27.1866%` | `27.1866%` | `-20.2251%` | **`$0.00000000`** | **`0.0000000000`** | **`PASS (100.0000%)`** |
| **2. Raw Yahoo Union (`3.5%`, IBKR Limit Costs, Pre-Tax)** | `1,382` | `1,382` | `34.8366%` | `34.8366%` | `-19.4592%` | **`$0.00000000`** | **`0.0000000000`** | **`PASS (100.0000%)`** |
| **3. Surgical Clean Union (`3.5%`, IBKR Limit Costs, After-Tax)** | `1,308` | `1,308` | `23.2413%` | `23.2413%` | `-23.1312%` | **`$0.00000000`** | **`0.0000000000`** | **`PASS (100.0000%)`** |
| **4. Surgical Clean Union (`5.0%`, IBKR Harsh Mkt, After-Tax)** | `1,306` | `1,306` | `26.0145%` | `26.0145%` | `-32.6799%` | **`$0.00000000`** | **`0.0000000000`** | **`PASS (100.0000%)`** |
| **5. Clean Union + Split-Fixed Whale Gate (`3.5%`, IBKR Limit, After-Tax)** | `970` | `970` | `18.4398%` | `18.4398%` | `-17.6358%` | **`$0.00000000`** | **`0.0000000000`** | **`PASS (100.0000%)`** |

---

### 8.4 Stage 2 Verification: IBKR Real-World vs. Yahoo Parity Verifier (`2026 YTD`)

Running [`trading_system/run_stage2_ibkr_parity.py`](file://./trading_system/run_stage2_ibkr_parity.py) ([`stage2_ibkr_vs_yahoo_parity_2026.csv`](file://./out/stage2_ibkr_vs_yahoo_parity_2026.csv) and [`stage2_ibkr_engine_comparison_2026.csv`](file://./out/stage2_ibkr_engine_comparison_2026.csv)) audits all `335` raw Yahoo 2026 candidate signals against Exchange Reference Bars and IBKR's `19,207`-symbol `usa.txt` SLB database:

1. **Automated Pre-Trade Bad-Data & Excess-Borrow Filtering on `2026 YTD` Signals:**
   * **`255` Signals (`PASS_VERIFIED`):** Yahoo and Exchange bars match to the basis point (`median |ratio diff| = 0.0000`, `95th pct = 0.0023`), with median IBKR shortable inventory of **`95,000` shares** and median live IBKR borrow rate of **`79.38%/yr` (`0.945%` total drag for a 3-day hold; mean `94.77%/yr` = `1.128%` for 3 days)**.
   * **`1` Corrupted Yahoo Reverse-Split Bar Caught (`REJECT_CORRUPT_YAHOO_BAR`):** Automatically caught and blocked `SMX` on `2026-05-11` (`+1,972.1%` fake Yahoo gap vs `+3.6%` on Exchange).
   * **`4` Split-Window Events Caught (`REJECT_SPLIT_WINDOW`):** Blocked `FGL` (`2026-02-13`), `VCIG` (`2026-03-04`), `BOXL` (`2026-06-24`), and `VIVK` (`2026-07-21`).
   * **`10` Zero-Volume / Unseasoned `t-1` Prints Caught (`REJECT_FAKE_T1_CLOSE`):** Blocked `ATGL`, `VHUB`, `GLND`, `MWC`, `AMSS`, `USDE`, `PSNYW`, `REPL`, `BMGL`.
   * **`55` Ultra-Expensive Borrow Traps Caught (`REJECT_IBKR_BORROW>300%`) & `10` Zero-Locate Signals (`WARN_IBKR_NO_LOCATE_TODAY`):** Automatically skipped cornered floats where IBKR `FEERATE > 300%/yr` (e.g., `PCLA` at `840.4%/yr`, `GITS` at `546.4%/yr`, `AEHL` at `475.8%/yr`, `NCT` at `418.3%/yr`, `JEM` at `400.0%/yr` with only `100` shares available).

2. **Side-by-Side 2026 YTD `TradingEngine` Performance (`3.5%/short` Standalone):**

| 2026 YTD Configuration (`Jan 2 – Oct 16, 2026`, `3.5%/short` Standalone) | Executed Trades | Win Rate | Stop Rate | **Net Mean / Trade** | **Net Median / Trade** | **2026 YTD Pre-Tax** | **2026 YTD After-25%-Tax** | **2026 MaxDD** | **2026 Sharpe** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **A. Raw Yahoo Feed** *(unfiltered, modeled 150% borrow)* | `291` | `60.48%` | `33.68%` | `+2.41%` | `+10.19%` | `+29.07%` | `+21.80%` | `-19.46%` | `1.42` |
| **B. Exchange-Verified Clean Feed** *(Bugs 1–3 fixed, modeled 150% borrow)* | `275` | `59.27%` | `34.91%` | `+1.36%` | `+8.98%` | `+15.23%` | `+11.42%` | `-20.10%` | `0.85` |
| **C. Exchange-Verified + Split-Fixed Whale Gate** *(modeled 150% borrow)* | `200` | `59.50%` | `34.00%` | `+2.33%` | `+9.05%` | `+19.85%` | `+14.89%` | `-17.34%` | `1.21` |
| **D. IBKR Real-World Verified** *(Exchange Bars + Whale Gate + Live IBKR SLB `FeeRate <= 300%`)* | **`170`** | **`60.00%`** | **`31.76%`** | **`+3.17%`** | **`+10.24%`** | **`+22.68%`** | **`+17.01%`** | **`-13.43%`** | **`1.45`** |

3. **How to Connect Stage 2 Live to IBKR TWS / IB Gateway (Read-Only Mode):**
   * Open IBKR TWS or IB Gateway (Paper port `7497`/`4002` or Live port `7496`/`4001`) with `Enable ActiveX and Socket Clients` checked and `Read-Only API` checked.
   * Run:
     ```bash
     python \
       ./trading_system/run_stage2_ibkr_parity.py
     ```
   * [`IBKRShadowVerifier`](file://./trading_system/adapters.py#L303-L520) automatically detects the open TWS socket (`probe_tws_socket()`), connects with `readonly=True` (making order transmission impossible), pulls IBKR's live `TRADES` bars and SLB inventory, and verifies exact bar-and-signal parity before any real account is ever enabled.

---

### 8.5 Mock IBKR Broker, Virtual EOD Clock & `LiveIBKRTradingBot` Verification (`100.0000%` Parity)

Before connecting a real IBKR account, [`trading_system/mock_ibkr.py`](file://./trading_system/mock_ibkr.py) and [`trading_system/run_mock_ibkr_eod_test.py`](file://./trading_system/run_mock_ibkr_eod_test.py) test the production [`LiveIBKRTradingBot`](file://./trading_system/mock_ibkr.py#L564-L780) against a stateful [`MockIBKRBroker`](file://./trading_system/mock_ibkr.py#L140-L561) (`ib_async.IB` mock) driven by a **Virtual EOD Clock**:

1. **Daily Virtual Clock Lifecycle (`09:30 -> Intraday H/L -> 15:50 EOD Decision -> 16:00 Close`):**
   * **`09:30–15:49 ET` ([`step_market_open_and_intraday`](file://./trading_system/mock_ibkr.py#L397-L483)):** Settles annual tax on the first trading day of a new year, accrues overnight T-bill cash interest and core ETF return, debits overnight stock-borrow fees (`notional_0 * (mark / entry) * (borrow_rate / 252)`), and matches resting server-side **OCA (One-Cancels-All) Bracket Orders** (`BRACKET_STOP` `StopLimitOrder` and `BRACKET_TARGET` `LimitOrder`) against today's `(Open, High, Low)`. When either leg fills, the OCA engine automatically cancels the sibling leg (`OCA_CANCELLED_BY_STOP` or `OCA_CANCELLED_BY_TARGET`).
   * **`15:50–15:59 ET` ([`step_eod_decision_window`](file://./trading_system/mock_ibkr.py#L485-L497) $\rightarrow$ [`bot.on_eod_decision_window`](file://./trading_system/mock_ibkr.py#L644-L780)):**
     1. [`LiveIBKRTradingBot`](file://./trading_system/mock_ibkr.py#L564-L780) queries `ib.executions()` to update the 10-trading-day per-ticker cooldown map for any position stopped out or covered at profit target intraday.
     2. Queries `ib.positions()` for any short position reaching `hold_days == 3` and calls `ib.placeOrder(contract, LimitOrder("BUY", ..., orderRef="TIME_EXIT_T3"))`, which fills at EOD and automatically cancels both resting OCA bracket legs (`OCA_CANCELLED_BY_TIME_EXIT`).
     3. Calls `ib.reqScannerData("TOP_PERC_GAIN_EOD")`, fetches raw `260 D` daily bars via `ib.reqHistoricalData()` (guarded by a strict Zero-Look-Ahead Firewall `<= current_day_idx`), **computes all indicators (`SMA200(t-1)`, `52w_High(t-1)`, `DV50(t-1)`, `Gap%`, `Surge%`, `RetClose%`, `CIR`) on the fly directly from the returned raw bars** ([`compute_indicators_from_ibkr_bars`](file://./trading_system/mock_ibkr.py#L583-L642)), checks `ib.reqShortableQuote()`, ranks valid `S3a / S5b / I3b` candidates by `score`, and calls `ib.placeOrder()` to submit 3-leg OCA Bracket Orders (`ENTRY_SHORT` parent + `BRACKET_STOP` child + `BRACKET_TARGET` child).
   * **`16:00 ET` ([`step_eod_close`](file://./trading_system/mock_ibkr.py#L499-L527)):** Marks surviving positions to `Close[t]`, records the daily `AccountSnapshot`, and asserts order-book & ledger invariants (zero orphan active orders, every open position has exactly 2 active OCA child legs, `<= 6` open positions, `<= 3` nights held).

2. **End-to-End Multi-Era (`2001–2026` 26 Yrs, `2001–2018` Train 18 Yrs, `2019–2026` OOS 8 Yrs) Mock IBKR Bot Parity Results ([`mock_ibkr_multi_era_summary.csv`](file://./out/mock_ibkr_multi_era_summary.csv)):**

| Era & Configuration (`LiveIBKRTradingBot` + `MockIBKRBroker`) | EOD Days Simulated | Raw-Bar Signals (Bot / Ref) | Executed Trades (Bot / Ref) | Win Rate | Stop Rate | Net Mean / Trade | Net Median / Trade | **Pre-Tax CAGR** | **After-25%-Tax CAGR** | **MaxDD** | **Sharpe** | IBKR Orders Placed | Exits (Stop / Tgt / Time) | OCA Cancelled | **Max Equity Diff ($)** | **Parity** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Full `2001–2026` (26y): Raw Yahoo (`3.5%`, `150%` Bor)** | `6,486` | `1632 / 1632` | `1510 / 1510` | `64.64%` | `26.49%` | `+4.50%` | `+12.46%` | `+11.19%` | `+8.67%` | `-20.14%` | `0.93` | `5,262` | `400 / 381 / 729` | `2,239` | **`$0.00000000`** | **`PASS (100%)`** |
| **2. Full `2001–2026` (26y): Surgical Clean (`3.5%`, `150%` Bor)** | `6,486` | `1542 / 1542` | `1426 / 1426` | `64.10%` | `27.07%` | `+4.16%` | `+11.72%` | `+9.91%` | `+7.65%` | `-23.13%` | `0.85` | `4,970` | `386 / 351 / 689` | `2,115` | **`$0.00000000`** | **`PASS (100%)`** |
| **3. Full `2001–2026` (26y): Clean + Whale Gate (`3.5%`, `150%` Bor)** | `6,486` | `1137 / 1137` | `1070 / 1070` | `64.77%` | `26.26%` | `+4.46%` | `+11.62%` | `+8.32%` | `+6.35%` | `-17.64%` | `0.84` | `3,746` | `281 / 256 / 533` | `1,603` | **`$0.00000000`** | **`PASS (100%)`** |
| **4. Full `2001–2026` (26y): Clean + Whale + Live IBKR SLB (`3.5%`)** | `6,486` | `1077 / 1077` | `1019 / 1019` | **`65.95%`** | **`25.91%`** | **`+5.22%`** | **`+12.52%`** | **`+9.12%`** | **`+6.96%`** | **`-15.92%`** | **`0.92`** | `3,573` | `264 / 239 / 516` | `1,535` | **`$0.00000000`** | **`PASS (100%)`** |
| **5. Train `2001–2018` (18y): Surgical Clean (`3.5%`, `150%` Bor)** | `4,527` | `120 / 120` | `116 / 116` | `64.66%` | `25.86%` | `+3.30%` | `+9.70%` | `+2.13%` | `+1.61%` | `-6.90%` | `0.75` | `420` | `30 / 17 / 69` | `185` | **`$0.00000000`** | **`PASS (100%)`** |
| **6. Train `2001–2018` (18y): Clean + Whale Gate (`3.5%`, `150%` Bor)** | `4,527` | `101 / 101` | `98 / 98` | **`66.33%`** | **`24.49%`** | **`+3.76%`** | **`+10.54%`** | **`+2.10%`** | **`+1.59%`** | **`-6.95%`** | **`0.82`** | `359` | `24 / 12 / 62` | `160` | **`$0.00000000`** | **`PASS (100%)`** |
| **7. OOS `2019–2026` (8y): Raw Yahoo (`3.5%`, `150%` Bor)** | `1,959` | `1501 / 1501` | `1382 / 1382` | `64.62%` | `26.63%` | `+4.57%` | `+12.89%` | `+34.84%` | `+26.56%` | `-20.14%` | `1.50` | `4,800` | `368 / 363 / 651` | `2,033` | **`$0.00000000`** | **`PASS (100%)`** |
| **8. OOS `2019–2026` (8y): Surgical Clean (`3.5%`, `150%` Bor)** | `1,959` | `1421 / 1421` | `1308 / 1308` | `64.14%` | `27.14%` | `+4.26%` | `+12.21%` | `+30.55%` | `+23.24%` | `-23.13%` | `1.37` | `4,546` | `355 / 334 / 619` | `1,927` | **`$0.00000000`** | **`PASS (100%)`** |
| **9. OOS `2019–2026` (8y): Surgical Clean (`5.0%`, Harsh `1%` Slip)** | `1,959` | `1421 / 1421` | `1306 / 1306` | `62.63%` | `27.57%` | `+3.44%` | `+11.37%` | `+33.99%` | `+26.01%` | `-32.68%` | `1.13` | `4,541` | `360 / 326 / 620` | `1,926` | **`$0.00000000`** | **`PASS (100%)`** |
| **10. OOS `2019–2026` (8y): Clean + Whale Gate (`3.5%`, `150%` Bor)** | `1,959` | `1035 / 1035` | `970 / 970` | `64.74%` | `26.39%` | `+4.57%` | `+12.21%` | `+24.47%` | `+18.44%` | `-17.64%` | `1.33` | `3,383` | `256 / 244 / 470` | `1,440` | **`$0.00000000`** | **`PASS (100%)`** |
| **11. OOS `2019–2026` (8y): Clean + Whale + Live IBKR SLB (`3.5%`)** | `1,959` | `976 / 976` | `920 / 920` | **`65.65%`** | **`25.98%`** | **`+5.32%`** | **`+12.70%`** | **`+27.00%`** | **`+20.33%`** | **`-15.92%`** | **`1.45`** | `3,213` | `239 / 228 / 453` | `1,373` | **`$0.00000000`** | **`PASS (100%)`** |

3. **Year-by-Year (`2019–2026`) & Non-Boom (`Ex-2023 & Ex-2025`, 6 Years) Performance of `LiveIBKRTradingBot` + `MockIBKRBroker` ([`mock_ibkr_year_by_year_comparison.csv`](file://./out/mock_ibkr_year_by_year_comparison.csv)):**

| Year / Period (`3.5%/short` Standalone) | B. Surgical Clean (`150%` Bor) Pre-Tax / After-Tax | C. Clean + Whale Gate (`150%` Bor) Pre-Tax / After-Tax | **D. Clean + Whale + Live IBKR SLB (`Fee <= 300%`) Trades / Win / Stop** | **D. Net Mean / Median per Trade** | **D. Pre-Tax / After-Tax Return** | **D. In-Year MaxDD / Sharpe** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`2019`** | `+15.88%` / `+15.88%` (`47` tr) | `+14.55%` / `+14.55%` (`34` tr) | `34` / `79.4%` / `11.8%` | **`+10.91%` / `+14.67%`** | **`+16.17%` / `+16.17%`** | **`-1.55%` / `3.33`** |
| **`2020`** | `+24.09%` / `+20.08%` (`179` tr) | `+22.29%` / `+18.56%` (`154` tr) | `152` / `68.4%` / `21.7%` | **`+4.53%` / `+13.45%`** | **`+26.95%` / `+22.69%`** | **`-15.92%` / `1.81`** |
| **`2021` *(Meme-Squeeze Peak)*** | `+6.95%` / `+1.50%` (`88` tr) | `+8.83%` / `+3.67%` (`84` tr) | `84` / `70.2%` / `25.0%` | **`+4.21%` / `+16.77%`** | **`+11.94%` / `+5.81%`** | **`-6.62%` / `1.06`** |
| **`2022`** | `+11.80%` / `+10.04%` (`60` tr) | `+7.49%` / `+5.37%` (`50` tr) | `49` / `59.2%` / `32.7%` | **`+3.56%` / `+9.83%`** | **`+8.01%` / `+5.18%`** | **`-5.07%` / `1.01`** |
| **`2023`** | `+52.66%` / `+48.68%` (`136` tr) | `+35.97%` / `+33.60%` (`96` tr) | `95` / `69.5%` / `22.1%` | **`+9.18%` / `+16.50%`** | **`+40.25%` / `+37.65%`** | **`-3.11%` / `3.91`** |
| **`2024`** | `+43.03%` / `+31.66%` (`247` tr) | `+43.40%` / `+34.13%` (`165` tr) | `160` / `62.5%` / `28.7%` | **`+5.13%` / `+10.74%`** | **`+46.34%` / `+35.96%`** | **`-12.74%` / `2.69`** |
| **`2025`** | `+82.36%` / `+68.47%` (`277` tr) | `+42.09%` / `+31.24%` (`188` tr) | `177` / `66.1%` / `25.4%` | **`+5.90%` / `+9.82%`** | **`+41.84%` / `+30.51%`** | **`-5.64%` / `2.75`** |
| **`2026 YTD`** | `+16.42%` / `+2.93%` (`274` tr) | `+21.07%` / `+11.91%` (`199` tr) | `169` / `60.4%` / `31.4%` | **`+3.36%` / `+10.39%`** | **`+23.90%` / `+14.57%`** *(in-stream)* | **`-13.43%` / `1.52`** |
| **`Ex-2023 & Ex-2025` *(6 Non-Boom Yrs)*** | **`+19.94%/yr` / `+13.74%/yr`** (`895` tr) | **`+19.81%/yr` / `+14.84%/yr`** (`686` tr) | **`648` / `65.0%` / `26.7%`** | **`+4.59%` / `+12.57%`** | **`+22.48%/yr` / `+16.92%/yr`** | **`-15.92%` MaxDD** |

4. **Full OOS (`2019–2026`, `1,501` Raw Yahoo Signals) Pre-Trade Signal Gate Audit by Year ([`stage2_signal_gate_breakdown_by_year.csv`](file://./out/stage2_signal_gate_breakdown_by_year.csv)):**

| Year | `PASS_VERIFIED` | `REJECT_CORRUPT_YAHOO_BAR` | `REJECT_FAKE_T1_CLOSE` | `REJECT_SPLIT_WINDOW` | `REJECT_IBKR_BORROW>300%` | `WARN_IBKR_NO_LOCATE_TODAY` | Total Raw Signals |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`2019`** | `48` | `0` | `4` | `1` | `0` | `0` | `53` |
| **`2020`** | `180` | `0` | `15` | `3` | `2` | `5` | `205` |
| **`2021`** | `90` | `1` (`AUC`) | `8` | `0` | `0` | `0` | `99` |
| **`2022`** | `60` | `0` | `4` | `0` | `2` | `0` | `66` |
| **`2023`** | `139` | `0` | `6` | `3` | `1` | `3` | `152` |
| **`2024`** | `243` | `0` | `4` | `7` | `10` | `9` | `273` |
| **`2025`** | `281` | `2` (`DGNX`, `BQ`) | `4` | `3` | `22` | `6` | `318` |
| **`2026`** | `255` | `1` (`SMX`) | `10` | `4` | `55` | `10` | `335` |
| **Total (`2019–2026`)** | **`1,296`** | **`4`** | **`55`** | **`21`** | **`92`** | **`33`** | **`1,501`** |

5. **Mock IBKR State-Machine & Firewall Unit Tests ([`mock_ibkr_unit_tests.csv`](file://./out/mock_ibkr_unit_tests.csv)):**

| Test ID | Unit Test Name | Status | Verified Behavior |
| :---: | :--- | :---: | :--- |
| **`UT-01`** | **Zero-Look-Ahead Firewall (`reqHistoricalData <= current_day_idx`)** | **`PASS`** | Attempting to request any bar at `day_idx > current_day_idx` immediately raises `LookAheadViolationError`. |
| **`UT-02`** | **Stage-2 Read-Only Socket Hardware Lock (`readonly=True`)** | **`PASS`** | Calling `placeOrder()` when connected with `readonly=True` immediately raises `PermissionError`; `0` orders created. |
| **`UT-03`** | **OCA Bracket Mutual Exclusion (`1` Fill Cancels All Siblings)** | **`PASS`** | Verified `971` OCA bracket groups: `100%` mutually exclusive (`1` fill $\rightarrow$ all sibling OCA legs `Cancelled`). |
| **`UT-04`** | **10-Trading-Day Per-Ticker Cooldown Gate** | **`PASS`** | Minimum re-entry gap observed across all repeat tickers = `10` trading days (required $\ge 10$). |
| **`UT-05`** | **Slot Concurrency Cap ($\le 6$) & Holding Horizon Cap ($\le 3$ nights)** | **`PASS`** | Maximum concurrent open shorts = `6 / 6`; maximum holding duration = `3 / 3` nights. |
| **`UT-06`** | **Raw-Bar Indicator Calculation (`reqHistoricalData` `260 D` window)** | **`PASS`** | `100%` of signals and priority scores computed on the fly from raw `260 D` bars match pre-computed matrices to $< 10^{-6}$. |
