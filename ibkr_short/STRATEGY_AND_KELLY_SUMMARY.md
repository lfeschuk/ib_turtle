# Combined Small-Cap Gap + D2 Short (`1/6` Per-Bet Kelly) — Strategy, Edge & Execution Summary

> **Update 2026-11-03:** live sizing raised to **`1/4` per-bet Kelly** (`kelly_mult = 0.25`) after independent re-verification. Bet sizes become about 3.8% / 6.0% / 8.1% of equity for weak / typical / strong 100%+ setups and 4.5% for D2 (10% hard cap unchanged). The performance tables below are still the original `1/6` results.

> **Update 2026-11-04:** `max_positions` raised from 6 to **12**, plus a new black-swan cap **`max_gross_pct = 0.35`**: total short exposure (market value of open shorts + today's new ones) never exceeds 35% of equity; a new short is trimmed or skipped if it would cross it, open shorts are never touched. Each bet is still its full `1/4` Kelly size otherwise. Independent backtest 2019–2026 at 1/4 Kelly: 43.8% CAGR / −28.6% max DD / peak exposure 36%, vs 42.2% / −30.5% / 47% with 6 slots and no cap.

> **Update 2026-11-05:** 0DTE BWB removed from the bot. Two Steven Dux intraday setups added on the same ledger: Gap-up short at 10:00 ET (10% per trade, stop `min(HOD x1.02, entry x1.25)`, MOC cover) and First Red Day (dollar-block version, short the open, 10% per trade). Every decision is traced in `dux-{mode}.db`; a shadow book records all research entry variants daily to measure the live edge. See README "Dux intraday setups".

> **Update 2026-11-14 (`50/50 Golden + Coffee-Can + 35% 3P + Shorts` & Short-Edge Coupling):**
> - **Base Stack (`50% Golden 80/20 + 50% Coffee-Can 6/18`):** `50%` of NLV in Golden 80/20 (`S11` safe reserve + `20% TQQQ` w/ `28%` trim & `R1` Jan reload + `15%` `VIX >= 30` 30-DTE `XSP` PCS) + `50%` of NLV in **Coffee-Can 6/18** (quarterly top-6 momentum/EDGAR compounders from the top-500 dollar-volume US stocks, kept while `rank <= 18` and `Close > 0.95 * SMA200`, with held stocks above `0.95 * SMA200` included in the quarterly ranking pool).
> - **3-Pillar Overlay (`35%` Dose, $\kappa = 0.084$):** Un-normalized independent targets (`33.6%` `TMF/TMV`, `43.7%` `UGL`, `31.9%` `SVIX` or `63.8%` `SVXY`), scaled down by one common factor so `Golden + Coffee-Can + 3P` Reg-T initial margin stays **`<= 75%` of NLV** before shorts.
> - **Shorts & Pre-Trade `whatIf` Margin Guard:** `mode = "perbet"`, `kelly_mult = 0.22–0.25` on packaged `model_perbet.json` (`~5%` mean size, `~8%` P95), `max_positions = 6`, unified **`max_gross_pct = 0.35` across both `Gap+D2` and `Dux`**, plus IBKR `whatIfOrder` margin guard (`init <= 85%`, `maint <= 80%`, `short maint <= 40%`).
> - **Short-Edge Coupling (Why to Be Mindful of the Live Short Edge at `50/50`):**
>   - When the short edge is healthy (`Mid`: `150%` borrow, `80%` locates, clean `MOC` fills), **`50% Golden / 50% Coffee-Can` achieves the global peak MAR (`1.58`, `+61.0%` after-tax CAGR, `-38.6%` MaxDD in `2011–26`)** while keeping MaxDD under `-40%`.
>   - However, because Coffee-Can 6/18 is a 6-stock concentrated sleeve (`-47%` to `-73%` standalone DD), its drawdowns in the `50/50` stack are cushioned by uncorrelated short-sleeve profits. Under **Pessimistic Shorts (`300%` borrow, `50%` locates)** or **No Shorts**, the MAR peak shifts from `50/50` (`1.16` / `1.09`) to **`70% Golden / 30% CC` (`1.22` / `1.11`)** and **`60% Golden / 40% CC` (`1.20` / `1.10`)**, which also give a higher 10-year Monte Carlo `P05` floor (`+20.9%` / `+15.7%`) and `< 50%` `P95` drawdown.
>   - **Operational Rule:** Run at **`50% Golden / 50% Coffee-Can`**, and continuously monitor live short execution (`locate fill rate >= 50%`, `MOC fill vs signal close <= 0.5%` slip, and `gap.edge` / `dux.vs_model` CUSUM verdicts). If live short locate rates stay `< 40%`, `MOC` fills drift toward next-day-open, or the short edge verdict turns `watch`/`bad`, **dial the base allocation from `50/50` toward `60% Golden / 40% CC` or `70% Golden / 30% CC`**.

## 1. Strategy Overview (`Combined Max 6` Idle-Slot Fill)

The bot runs two mutually exclusive (`0.00%` same-day overlap) small-cap exhaustion short tiers in a single **`Max 6` concurrent position** book at **15:45 ET** (`clientId = 17`), with a 10-trading-day per-ticker cooldown after exit:

1. **Tier 1 — `100%+` Gap / Parabolic Exhaustion (`S3a | S5b | I3b`, Slot Priority #1):**
   - **`S3a` (Red Open-Gap Exhaustion):** Opens `>= +100%` above prior close and closes red (`Close < Open`).
   - **`S5b` (Bagholder Intraday Surge Exhaustion):** Surges `>= +100%` intraday (`High >= 2.0 * PrevClose`), closes in the bottom half of the day's range (`CIR <= 0.50`, `Close >= +30%`), and was in a pre-pump downtrend (`PrevClose < SMA200` or `<= 50%` of 52-week high).
   - **`I3b` (Gap-Push-Reject Below Open):** Opens `>= +75%`, pushes `>= +10%` above the open intraday, and breaks back red (`Close < Open`).
   - **Brackets & Exit:** 3-leg OCA bracket — `LOC` short entry (`3%` limit buffer below 15:45 ET price) + `GTC` `STP` buy-stop at `min(+25%, max(Day1_High * 1.01, +8%))` + `GTC` `LMT` profit target at `+35%` (`Entry * 0.65`), plus Day-3 `MOC` time cover.

2. **Tier 2 — `D2` Sub-100% Bagholder Dilution Exhaustion (`+50%..+99%`, Fills Idle Slots Only):**
   - **Universe & Pre-Pump Filter:** Non-Top-500 US common stock (`$1.00–$30.00` prior close, 50-day average dollar volume `< $50M/d`, `>= 20` prior trading bars, prior volume `>= 1,000` shares, non-warrant, prior day's surge `< +50%`), trading **below its 200-day SMA** (`PrevClose < SMA200`).
   - **Exhaustion Trigger:** Event-day dollar volume `>= $10M`, intraday high surges **`+50%` to `< +100%`** (`Open` gap `< +100%`), and by 15:45–16:00 ET the pump has failed — closing **red (`Close < Open`)** in the **bottom 30% of the day's range (`CIR <= 0.30`)**.
   - **Why the Edge Exists:** Beaten-down `< SMA200` micro/small-caps have a thick ceiling of trapped bagholders plus active shelf/ATM dilution registrations. When a press release sparks a `+50%..+99%` intraday spike on `$10M–$100M+` churn and the stock dumps back into the bottom `30%` of its range before 4:00 PM, institutional supply and dilution have overwhelmed momentum buyers, leaving trapped late buyers to liquidate over the next 3 sessions.
   - **Brackets & Exit:** **2-leg stop-only OCA bracket** — `LOC` short entry + `GTC` `STP` buy-stop at `min(+20%, Day1_High * 1.01)` (`transmit = True`, no early limit profit target), held to the **Day-3 `MOC` cover**.
   - **Live Scanner Recall:** `IBKRBroker.movers()` queries `TOP_PERC_GAIN`, `HOT_BY_VOLUME`, and `HOT_BY_PRICE_RANGE` (`$0.50–$75`, `>= 100k` shares, `>= $5M` USD volume), capturing **`99.8%` (`454/455`)** of historical OOS `D2` signals (including full intraday reversals that close red on the day).

---

## 2. Position Sizing: `1/6` Per-Bet Joint Kelly & Tail Protection

Sizing is configured in `config.toml` under `[sizing]` with `mode = "perbet"`, `kelly_mult = 0.1667` (`1/6`), and `max_position_pct = 0.10`, driven by `trading_system/live/model_perbet.json`:

- **100%+ Setups (`1,546` causal signals, overlap haircut `0.713`):**
  - Expected net edge `= +1.22% + 1.75% * score`.
  - **`1/6 Kelly` bet sizes:** **`2.5%`** of equity (weak setup) · **`4.0%`** (typical) · **`5.4%`** (strong multi-confirm setup).
- **`D2` Setups (`622` causal signals, overlap haircut `0.845`):**
  - Expected net edge `= +3.28%` (`b = 0.0` zero-slope fit to avoid single-outlier slope distortion).
  - Includes all `622` causal signals (traded or not), capturing an un-traded real overnight squeeze (`JEM 2026-06-29` `+357%` overnight gap = **`-371.8%` short loss**). Keeping that real tail inside `d2_residuals` bounds `D2` Full Kelly to `18.0%`, giving a **`1/6 Kelly` bet size of `3.00%` of equity per `D2` short** (containing even a repeat `-372%` overnight gap to `-11.2%` of account equity).
- **Hard Safety Caps Applied on Every Order (`size_bet`):**
  1. **`10.0%` max equity per short** (`max_position_pct = 0.10`).
  2. **`1.0%` max share of today's dollar volume** (`liquidity_cap_pct = 0.01`) to avoid moving the closing auction.
  3. **FINRA Rule 4210 / Reg T short margin cap** (`80%` of excess liquidity using `$2.50/sh` or `100%` under `$5`, and `max($5/sh, 30%)` at `$5+`).

---

## 3. Borrow Fees, Slippage & Live Execution Accounting

### A. Baked Into the Backtest & `model_perbet.json`
Every historical trade return and Kelly size already deducts:
- **Borrow fee:** **`150%/yr` annualized** (`~1.79%` for a 3-day hold; `0%` upfront locate fee matching IBKR SLB). Note: IBKR's real median live borrow fee on `D2` in `usa.txt` is **`26.5%/yr`** (`0.32%` over 3 days), so `150%/yr` is conservative.
- **Normal entry & exit slippage:** **`0.50%` per side (`1.00%` round-trip)** on entries, targets, and Day-3 `MOC` covers.
- **Stop-out / halt penalty + overnight gap-throughs:** Stop-outs fill at `max(Open, Stop_Price)` (full overnight gap-through if price opens past your stop) **plus `2.50%` exit slippage** (`0.50%` base + `2.00%` extra halt/squeeze slippage).

### B. Enforced in Live IBKR Execution & Audited Daily
- **Pre-Trade Live Borrow & Shortability Gate (`IBKRBroker.borrow_check` + `BorrowTable`):** Queries TWS real-time `shortableShares` (tick `236`) and IBKR's `ftp2.interactivebrokers.com/usa.txt` fee file before placing any order — skipping if `shortableShares <= 0`, capping share count at `available`, and **hard-blocking any stock with live borrow `> 300%/yr`** (`max_borrow_annual = 3.00`).
- **Closing-Auction Slippage Guard:** Entries use **`LOC` (Limit-on-Close)** orders with a `3%` floor below the 15:45 ET price; Day-3 exits use **`MOC`**.
- **Daily 16:15 ET Execution & Edge Audit (`edge_report.py`):** Compares actual IBKR fills, commissions, and each stock's live `usa.txt` borrow fee against its exact backtest twin (`0.50%/side` slip + `150%/yr` borrow), decomposing gaps into `entry`, `exit`, `borrow`, and `fees`, and running Page's CUSUM rank test to flag edge decay or execution slippage (`watch` `< -0.5%/trade`, `bad` `< -1.5%/trade`).

---

## 4. Production `1/6 Kelly` Out-of-Sample Performance (`$100k` Start, After 25% Annual Tax)

Evaluated with the exact production `PerBetModel` + `size_bet` (`1%` DV cap, `10%` max position cap, FINRA 4210 margin cap, `150%/yr` borrow, `0.5%/side` slippage, `25%` annual realized tax):

| Era | Strategy (`Max 6` @ `1/6 Kelly`) | Trades (`100%+` + `D2`) | After-Tax CAGR | Net Total Return | Max Drawdown | Sharpe | Worst 1-Trade Hit |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **OOS `2019–2026`** | `100%+` Only | `1,308` (`1,308 + 0`) | `30.63%/yr` | `+700.9%` | `-23.00%` | `1.51` | `-11.16%` |
| **OOS `2019–2026`** | **Combined (`100%+` + `D2`)** | **`1,708` (`1,278 + 430`)** | **`36.52%/yr`** | **`+1,028.8%`** | **`-22.91%`** | **`1.66`** | **`-11.16%`** |
| **OOS `2021–2026`** | `100%+` Only | `1,083` (`1,083 + 0`) | `36.04%/yr` | `+492.3%` | `-23.00%` | `1.61` | `-11.16%` |
| **OOS `2021–2026`** | **Combined (`100%+` + `D2`)** | **`1,419` (`1,058 + 361`)** | **`44.81%/yr`** | **`+749.9%`** | **`-22.91%`** | **`1.83`** | **`-11.16%`** |
| **`2026 YTD`** | `100%+` Only | `277` (`277 + 0`) | `19.01%/yr` | `+14.7%` | `-20.47%` | `0.95` | `-5.92%` |
| **`2026 YTD`** | **Combined (`100%+` + `D2`)** | **`364` (`268 + 96`)** | **`23.04%/yr`** | **`+17.7%`** | **`-19.69%`** | **`1.08`** | `-5.92%` |

---

## 5. Installing or Upgrading on Your Ubuntu Trading PC

Copy `ibkr_short/` (or `install_pc.sh` + `dist/gapshort-live-20261103.tar.gz`) to your Ubuntu PC and run:

```bash
bash install_pc.sh
```

- When upgrading an existing installation, answer **`Y`** when asked `"Config ~/.config/gapshort/config.toml already exists. Update it with these settings? (backup saved) [Y/n]"` so `enable_d2 = true` and `[sizing] mode = "perbet"` (`kelly_mult = 0.1667`, `max_position_pct = 0.10`) are written automatically (your previous config is backed up to `~/.config/gapshort/config.toml.bak`).
- See `README.md` for full IB Gateway, market-data subscription, systemd, and Tailscale phone dashboard instructions.
