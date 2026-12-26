# Gap-Short IBKR Trading Bot — Complete Ubuntu PC Setup Guide
**(`Small-Cap 100%+ Gap + D2 Short (1/4 Kelly)`)**

This repository contains the complete, self-contained trading service that runs the automated small-cap gap-short strategy against **IB Gateway** (or **TWS**) on your Ubuntu PC, controlled from an installable phone web app (PWA) over Tailscale HTTPS:

1. **Small-Cap Gap + D2 Short (`clientId = 17`, Combined Book at `1/4 Kelly`):**
   - Scans at **15:45 ET** (15 min before the 16:00 ET close; 12:45 ET on half-days) across two mutually exclusive exhaustion tiers: **Tier 1 (`100%+` gap/surge: `S3a`, `S5b`, `I3b`)** gets slot priority, and **Tier 2 (`D2`: `+50%..+99%` `< SMA200` bagholder dilution fade)** fills any remaining open slots up to `max_positions = 12`, with total short exposure capped at `35%` of equity (`max_gross_pct = 0.35`: a new short is trimmed or skipped if it would push the book past the cap; open shorts are never touched).
   - Sizes each position at **`1/4` of its per-bet joint Kelly fraction** (`mode = "perbet"`, `kelly_mult = 0.25`, capped at `10%` per short, `1%` of event dollar volume, and FINRA 4210 short margin), and checks live IBKR short availability (`shortableShares`) and borrow fee rate (`<= 300%/yr`).
   - Submits 3-leg OCA short brackets (`MOC` entry + `STP` loss cap + `LMT` `+35%` profit target) for `100%+` setups and 2-leg stop-only OCA brackets (`MOC` entry + `min(+20%, High*1.01)` `STP` loss cap, held to Day-3 `MOC` cover) for `D2` setups, reconciling at **16:15 ET**.

---

## One-Command Automated PC Installer (`install_pc.sh`) — Recommended

You do **not** need to run the installation steps manually. We included an all-in-one installer script (`install_pc.sh`) that does everything automatically, checks for any issues, and prints the exact next steps at the end:

1. **If you copied the `ibkr_short` folder to your Ubuntu PC:**
   ```bash
   cd /path/to/ibkr_short
   bash install_pc.sh
   ```
2. **Or if you copied `install_pc.sh` and `dist/gapshort-live-20261105.tar.gz` to `~/Downloads` on your PC:**
   ```bash
   cd ~/Downloads
   bash install_pc.sh
   ```

### What `bash install_pc.sh` Does Automatically:
- **Step 1**: Checks Python 3, installs `python3-venv` / `pip` / `curl` if missing, enables NTP clock sync, and prevents Ubuntu from sleeping/suspending during market hours.
- **Step 2**: Creates `~/gapshort` and unpacks/copies the bot into `~/gapshort`.
- **Step 3**: Creates `~/gapshort/.venv`, installs all Python dependencies (`numpy`, `pandas`, `ib_async`, `fastapi`, `uvicorn`), and runs a strategy math self-test.
- **Step 4**: Auto-detects whether **IB Gateway (`port 4002`)** or **TWS (`port 7497`)** is listening and writes `~/.config/gapshort/config.toml`.
- **Step 5**: Prompts you to set your web/phone dashboard password (`~/.config/gapshort/secrets.json`).
- **Step 6**: Installs, enables, and starts the background `systemd` service (`gapshort.service`) and verifies `http://localhost:8787` is live.
- **Step 7**: Runs a live API diagnostic (`check`) against IB Gateway if open, checks Tailscale, and prints a color-coded **`[OK]` / `[WARN]` / `[FAIL]`** summary with the exact next steps required.

*(Non-interactive flags are also supported: `bash install_pc.sh --yes --port 4002`.)*

---

## FAQ: What is `~/gapshort`? Do I Need to Install Anything First?

- **No — you do NOT need to install any external `gapshort` package first.**
- **`~/gapshort` is simply the folder name on your Ubuntu PC where you unpack this bot.**
  - All the bot code is packaged inside `dist/gapshort-live-20261105.tar.gz` (located at `~/work_files/ibkr_short/dist/gapshort-live-20261105.tar.gz` on your work machine).
  - When you run `mkdir -p ~/gapshort` and `tar -xzf gapshort-live-20261105.tar.gz -C ~/gapshort` on your Ubuntu PC (shown in Step 3 below), that creates the `~/gapshort` folder and puts the entire bot inside it.
  - **What if you copied the whole `ibkr_short` folder directly to your PC?** If you copied `~/work_files/ibkr_short` to your PC (e.g. to `~/ibkr_short`), it is already the exact same code — just rename or symlink it to `~/gapshort` (`mv ~/ibkr_short ~/gapshort` or `ln -s ~/ibkr_short ~/gapshort`) so the `systemd` service file (`deploy/gapshort.service`) finds `~/gapshort` automatically.

---

## Required IBKR Market Data Subscriptions (Account Management / Client Portal)

In **IBKR Client Portal** (*Settings → User Settings → Market Data Subscriptions*), verify these subscriptions are active on your main account and that **Share real-time market data with Paper Trading account** is turned **ON**:

1. **US Securities Snapshot and Futures Value Bundle** (`$10/mo`, waived at `$30/mo` commissions) — required for US equities.

---

## Step 1. Prepare the Ubuntu PC (Run Once on the PC)

Open a terminal on your Ubuntu PC and install the standard Python virtualenv tools, keep the clock synced with NTP, and prevent the PC from sleeping when the screen locks or lid closes:

```bash
# 1. Install Python venv, pip, and curl
sudo apt update && sudo apt install -y python3-venv python3-pip curl

# 2. Keep the system clock synced with NTP (LOC / MOC cutoffs are exact to the second)
sudo timedatectl set-ntp true
timedatectl              # Verify it prints: "System clock synchronized: yes"

# 3. Prevent the PC from suspending when idle or when the laptop lid is closed
sudo mkdir -p /etc/systemd/logind.conf.d
printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\nHandleLidSwitchDocked=ignore\n' \
  | sudo tee /etc/systemd/logind.conf.d/gapshort.conf
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

Also in Ubuntu Desktop Settings:
- **Settings → Users:** Turn on **Automatic Login** so the desktop (and IB Gateway) comes back automatically after a power cut.
- **Settings → Power:** Turn off **Automatic Suspend**.

---

## Step 2. Configure IB Gateway (Recommended) or TWS on the PC (Once)

**IB Gateway is preferred over full TWS** for unattended bots: it speaks the exact same IBKR API socket protocol, uses ~80% less RAM/CPU, and has no chart/order-ticket GUI popups.

### Option 2A: Using IB Gateway (Recommended)
1. Launch **IB Gateway** on your PC, select **IB API**, toggle **Paper Trading**, and log in.
2. In the top menu bar of IB Gateway, open **Configure → Settings**:

   | Menu Path in IB Gateway | Setting | Required Value |
   | :--- | :--- | :--- |
   | **API → Settings** | Socket port | **`4002`** (Paper default) / **`4001`** (Live default) |
   | **API → Settings** | Read-Only API | **OFF** (unchecked) for `paper` and `live` |
   | **API → Settings** | Allow connections from localhost only | **ON** (checked) |
   | **API → Precautions** | Bypass Order Precautions for API Orders (+ Bond / Negative Yield / Price Cap) | **ON** *(check all 4 bypass boxes so IB Gateway never holds an API order waiting for a click)* |
   | **Lock and Exit** | Auto restart | **ON**, set outside `10:00–16:30 ET` (e.g., **`11:45 PM`**) |

3. Click **Apply** and **OK**.
4. **Port Note:** Because IB Gateway uses port **`4002`** (Paper) / **`4001`** (Live), make sure `tws_port = 4002` in `~/.config/gapshort/config.toml` (Step 4 below).

### Option 2B: Using Full Trader Workstation (TWS)
If you use full TWS instead of IB Gateway, open **File → Global Configuration**:

| Menu Path in TWS | Setting | Required Value |
| :--- | :--- | :--- |
| **API → Settings** | Enable ActiveX and Socket Clients | **ON** |
| **API → Settings** | Socket port | **`7497`** (Paper) / **`7496`** (Live) |
| **API → Settings** | Allow connections from localhost only | **ON** |
| **API → Settings** | Read-Only API | **OFF** for `paper` and `live` |
| **API → Settings** | Send market data in lots for US stocks for dual-mode API clients | **OFF** *(critical: if ON, stock volumes are 100× too small)* |
| **API → Precautions** | Bypass Order Precautions for API Orders | **ON** |
| **Lock and Exit** | Auto restart | **ON**, set to **`23:45`** (`11:45 PM`) |

---

## Step 3. Unpack and Install the Bot into `~/gapshort` on the PC (Once)

Copy `dist/gapshort-live-20261105.tar.gz` and `dist/gapshort-live-20261105.tar.gz.sha256` from your work machine (`~/work_files/ibkr_short/dist/`) into `~/Downloads` on your Ubuntu PC.

Then run these commands on your Ubuntu PC to create `~/gapshort`, set up its isolated Python `.venv`, create `~/.config/gapshort/config.toml`, and set your phone web-app password:

```bash
# 1. Verify the archive checksum
cd ~/Downloads
sha256sum -c gapshort-live-20261105.tar.gz.sha256    # Must print: OK

# 2. Create ~/gapshort and unpack the bot into it
mkdir -p ~/gapshort
tar -xzf gapshort-live-20261105.tar.gz -C ~/gapshort

# 3. Create the Python virtual environment inside ~/gapshort/.venv and install dependencies
cd ~/gapshort
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r deploy/requirements-live.txt

# 4. Copy the example config to ~/.config/gapshort/config.toml
mkdir -p ~/.config/gapshort
cp deploy/config.example.toml ~/.config/gapshort/config.toml

# 5. Set the password (12+ characters) for the phone/browser web dashboard
.venv/bin/python -m trading_system.live.main set-password --config ~/.config/gapshort/config.toml
```

*(Note: If instead of copying the `.tar.gz` to `~/Downloads`, you copied the entire `ibkr_short` folder directly to your PC, just run `cp -r /path/to/ibkr_short ~/gapshort` and start from step `# 3` above (`cd ~/gapshort`).)*

---

## Step 4. Configure `config.toml` (Port)

Open `~/.config/gapshort/config.toml` in a text editor (`nano ~/.config/gapshort/config.toml`) and check the settings below.

> **Important for IB Gateway users:** Make sure `tws_port = 4002` (for IB Gateway Paper) or `tws_port = 4001` (for IB Gateway Live). If using full TWS, use `7497` (Paper) / `7496` (Live).

```toml
mode = "paper"                   # or "live" (with allow_live = true and tws_port = 4001)
tws_host = "127.0.0.1"
tws_port = 4002                  # 4002 for IB Gateway Paper (7497 for TWS Paper)
client_id = 17
allow_live = false

initial_capital = 100000.0       # starting capital of the Gap Short ledger
enable_d2 = true                 # Combined book: 100%+ priority + D2 (+50..+99%) idle-slot fill

http_host = "127.0.0.1"
http_port = 8787
data_dir = "~/.local/share/gapshort"
secrets_path = "~/.config/gapshort/secrets.json"

[sizing]
mode = "perbet"                  # 1/4 of each short's own joint-haircut Kelly size ("static" or "perbet_house" also supported)
kelly_mult = 0.25
profit_kelly_mult = 0.3333
max_position_pct = 0.10
max_gross_pct = 0.35
model_path = "~/gapshort/trading_system/live/model_perbet.json"

[dux]                            # Steven Dux intraday setups, same ledger (see "Dux intraday setups" below)
enabled = true
trade = true                     # real orders in paper/live mode; false (code default) = virtual only
gap_size_pct = 0.10
frd_size_pct = 0.10
max_gross_pct = 1.0
```

> Config files from older versions may still contain a `[bwb]` section or an `isolated_capital` line. They are ignored (a warning is logged), and you can delete them.

---

## Step 5. Test the IB Gateway Connection & Start the Background Service

1. **With IB Gateway open and logged into Paper Trading (port `4002`), test the connection:**

   ```bash
   ~/gapshort/.venv/bin/python -m trading_system.live.main check --config ~/.config/gapshort/config.toml
   ```

   This verifies that `Gap Short` connects on `clientId = 17`, reads account NetLiquidation, and fetches US stock bars.

2. **Test a manual foreground run in your browser:**

   ```bash
   ~/gapshort/.venv/bin/python -m trading_system.live.main run --config ~/.config/gapshort/config.toml
   ```

   Open `http://localhost:8787` in your PC browser, log in with the password you set in Step 3, and verify the Gap Short dashboard loads. Press `Ctrl+C` in the terminal to stop the manual run.

3. **Enable the `systemd` background service so it runs 24/7 automatically:**

   ```bash
   mkdir -p ~/.config/systemd/user
   cp ~/gapshort/deploy/gapshort.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now gapshort
   sudo loginctl enable-linger "$USER"     # Keeps service running even when logged out
   systemctl --user status gapshort        # Should show: active (running)
   ```

   To watch live logs at any time:
   ```bash
   journalctl --user -u gapshort -f        # Press Ctrl+C to stop watching logs
   ```

   Whenever you edit `~/.config/gapshort/config.toml`, restart the service:
   ```bash
   systemctl --user restart gapshort
   ```

---

## Step 6. Publish the Web App Privately to Your Phone via Tailscale HTTPS (Once)

On the Ubuntu PC:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                        # Authenticate in browser
```

In the Tailscale Admin Console (`login.tailscale.com/admin`):
1. Under **DNS**, enable **MagicDNS** and **HTTPS Certificates**.
2. Under **Machines**, open your PC's `⋯` menu and select **Disable key expiry**.

Expose port `8787` privately to your own Tailscale tailnet:

```bash
sudo tailscale serve --bg 8787
tailscale serve status                   # Prints your https://<pc-name>.<tailnet>.ts.net URL
```

*(Never use `tailscale funnel` — `serve` restricts access strictly to your own authenticated Tailscale devices.)*

On your phone:
1. Install **Tailscale**, sign into the same account, and toggle it ON.
2. Open `https://<pc-name>.<tailnet>.ts.net` in **Chrome** (or Safari on iOS) and sign in.
3. Tap Chrome menu `⋮` → **Install app** (or **Add to Home screen → Install**).

---

## Step 7. Daily Automatic Schedule & CLI Commands

| Time (New York ET) | Action |
| :--- | :--- |
| **15:45 PM ET** | Scans US stocks (`clientId 17`), filters `100%+` (`S3a/S5b/I3b`) priority + `D2` (`+50..+99%`) idle-fill candidates, sizes at `1/4` per-bet Kelly, checks IBKR short availability & fee rate (`<= 300%/yr`), submits 3-leg (`100%+`) / 2-leg (`D2`) OCA short brackets, and sends Day-3 `MOC` exits. |
| **16:15 PM ET** | Reconciles fills, updates the SQLite ledger (`gapshort-{mode}.db`), updates the **Report** tab (`Actual vs Backtest Twin vs Expected Edge`), and sends your daily summary notification. |
| **09:20 AM ET** | **Dux:** Pre-market scan (`clientId 18`): scanner + watch list, pre-market gap / volume and shortable shares for every gapper of +50% or more. |
| **09:31 AM ET** | **Dux:** Reads the 9:30 open from 1-minute bars, checks the gap-short universe (open `>= +100%`, open `>= $3`, prior close `<= $60`, 50-day $ volume `< $150M`). First Red Day plans from the previous evening are checked against the open (not more than 50% of the run given back) and shorted at market with a stop. |
| **10:00 AM ET** | **Dux:** Gap shorts at market, stop = `min(high of day x 1.02, entry x 1.25)`, `10%` of the ledger each (caps: 1% of the dollar volume traded so far, shortable shares, margin, all Dux shorts `<= 100%` of the ledger). |
| **15:44 PM ET** | **Dux:** Cancels Dux stops and covers what is left with market orders (the Dux book is flat every night; no Dux order sits in the closing auction). |
| **16:12 PM ET** | **Dux:** Books fills, replays the day's 1-minute bars through every research entry variant (shadow book = live edge estimate), and finds tomorrow's First Red Day candidates (climax day + dollar block). |

### Handy Manual CLI Commands
```bash
# Test the connection, the scanner, short availability and the Dux data feeds (1-minute bars, market cap)
~/gapshort/.venv/bin/python -m trading_system.live.main check --config ~/.config/gapshort/config.toml

# One day of Dux decisions: every rule checked (value vs threshold), trades, and the live edge per entry variant
~/gapshort/.venv/bin/python -m trading_system.live.main dux-report --config ~/.config/gapshort/config.toml --day 2026-11-06

# Reset the Jan-1 House-Money anchor to current equity (e.g., after a capital deposit/withdrawal)
~/gapshort/.venv/bin/python -m trading_system.live.main reset-year-start --config ~/.config/gapshort/config.toml

# Which tier got filled: 100%+ gap short (GAP) vs D2 - orders, fills, no-fills, win rate, P&L, avg bet size
~/gapshort/.venv/bin/python -m trading_system.live.main tier-report --config ~/.config/gapshort/config.toml --since 2026-11-01
# ...and export every filled short with its tier to a CSV
~/gapshort/.venv/bin/python -m trading_system.live.main tier-report --config ~/.config/gapshort/config.toml --csv ~/tiers.csv

# Grep the log for tier-tagged events ([GAP] / [D2] orders, fills, covers, no-fills, daily 'Fills today' line)
journalctl --user -u gapshort --since today --no-pager | grep -E '\[(GAP|D2)\]|Fills today'
```

### Dux intraday setups (same $100k ledger)

Two setups from Steven Dux, re-tested with bug-fixed code before going in (research: `ib_turtle/dux_v2`):

* **Gap-up short** — stocks that open `>= +100%` above the prior close. Shorting the 9:30 open showed only `+2.9%`/trade
  (2024-26, 1-minute data); waiting until 10:00 gave `+5.3%` to `+5.5%` (t `~3.4`, positive every year), so the bot
  shorts at 10:00 with the stop capped at `+25%`. Dux's sector / market-cap / float filters did not hold up
  out-of-sample and are recorded but not applied.
* **First Red Day** — after a run of `>= 3` green days with rising dollar volume (`>= 150%` range), when the last day
  traded the **dollar block** for the stock's starting market cap (`<= $50M -> $1B`, `<= $150M -> $3B`,
  `<= $300M -> $5B`): short the next open. 2019-26: 20 trades, 80% winners, `+13%`/trade (too few to be sure).

Both are intraday (covered at the close every day). With `trade = true` they send real orders in paper/live mode; with
`trade = false`, in shadow mode, or while paused they are tracked as virtual trades. Every decision is stored rule by
rule in `dux-{mode}.db` (trace, data snapshots, borrow at 9:20 / 9:31 / 10:00, trades with their research twin,
shadow book) and shown in the app's **Dux** tab. Settings live in the `[dux]` table (see `deploy/config.example.toml`);
a config without `[dux]` runs the Dux book virtually (code default `trade = false`); `install_pc.sh` writes or
appends a `[dux]` table with `trade = true` (real paper orders, 10% / 10%) and prints a warning when it does.

Needs at least $25k in a margin account (pattern-day-trader rule).

Dux tests on the PC (no TWS needed; the API test needs `httpx` and otherwise skips):

```bash
cd ~/gapshort && .venv/bin/python tests/test_dux.py
```

### Golden+3P combo bot (own $100k virtual ledger)

A second, independent end-of-day book that runs next to the shorts bot (code: `trading_system/live/combo_*.py`):

* **Golden sleeve (60% of combo NAV):** S11 safe reserve (IEF / GLD / SGOV by their 200-day SMA, set monthly) plus 20%
  TQQQ, trimmed back to 20% above 28%, January reload with the R1 rule (only above the QQQ 200-day SMA, else wait for
  QQQ > 1.03 x SMA200).
* **3-Pillar sleeve (60% of combo NAV):** P1 bond month-end cycle (TMF in the last days, TMV in the first 7 trading
  days), P2 UGL in the first 4 trading days, P3 SVIX (33%) on Mon/Wed/Fri when the VIX term structure is calm. A pillar
  whose data is missing or stale goes flat. A Reg-T guard scales only the 3-Pillar targets so the requirement stays
  `<= 95%` of combo NAV.
* **PCS overlay:** when the prior VIX close is `>= 30`, a 30-delta / 10-delta XSP put credit spread (about 30 DTE) sized
  at 10% of the Golden sleeve. **The XSP multiplier is $100** (the original playbook used 10, which over-sizes 10x).
  Virtual by default; its P&L sits in a separate table and the app shows NAV "ETF ledger" and "incl. virtual PCS".

Schedule: decides at close - 14 min (15:46 ET; 12:46 on half-days) from live IBKR quotes, SELLs first, then BUYs
(marketable limits, spread guard, never more than AvailableFunds minus a 5% buffer), reconciles at close + 20 min.
Orders use `cb-` refs on clientId 19, so the gap-short and Dux books ignore them. Data comes from IBKR only.

Enable (in `~/.config/gapshort/config.toml`, then restart the service):

1. **Shadow:** `[combo]` with `enabled = true`, `trade = false` - virtual fills at the live quotes, journal
   `combo-{mode}.db`, the app's **Golden+3P** and **Compare** tabs (shorts ledger vs combo, monthly / yearly returns,
   max drawdown, Sharpe, correlation).
2. **Paper:** `trade = true` with `mode = "paper"`; check fills, the Reg-T line and the account buffer for a few weeks.
3. **Live** only after that. Keep `pcs_trade = false` until real `BAG` orders were checked in paper
   (**verify in paper before enabling**).

IBKR permissions: US ETFs (TQQQ, IEF, GLD, SGOV, TMF, TMV, UGL, SVIX, plus SPY/TLT/VIXY/QQQ quotes) and CBOE index data
(VIX, VIX9D, VIX3M); XSP options trading permission only for `pcs_trade = true`. SVIX / TMF / TMV / UGL may carry
higher house margin than Reg-T; check it in paper.

```bash
~/gapshort/.venv/bin/python -m trading_system.live.main compare-report --config ~/.config/gapshort/config.toml [--csv ~/compare.csv]
cd ~/gapshort && .venv/bin/python tests/test_combo.py
```

### Scoreboard (app home screen) and daily self-check

The app opens on the **Scoreboard**: one card per strategy (Gap+D2, Dux, Golden+3P) plus the shorts ledger and the
total, with P&L today / period / all-time, return, trades, W/L, win rate, payoff, profit factor, max drawdown and Sharpe
(shown after 20 trading days), a cumulative P&L chart and a status dot. Period switch: All / YTD / MTD / 30d. W/L is
per closed trade for Gap+D2 and Dux, and per closed round-trip (a lot opened from 0 and closed back to 0) for
Golden+3P. All earlier tabs are under **Details**; **Controls** has pause / resume / kill. Data: `GET /api/scoreboard`
(read only, from the journals).

Every trading day at close + 35 min the service runs a deterministic self-check (schedule ran, Gap+D2 vs backtest twin,
Dux rule traces, combo decision recomputed from its journaled inputs, ledger vs IBKR positions, Reg-T, PCS state, live
return z-score vs the research expectation, data sanity). It writes `~/.local/share/gapshort/daily_checks/YYYY-MM-DD.json`
(last 400 kept), pushes one line ("Daily check ✓ all ok | Gap +$x, Dux +$y, Golden+3P +$z") and a high-priority push
when a check is `bad`. Settings: `[checks]` in `deploy/config.example.toml`.

```bash
~/gapshort/.venv/bin/python -m trading_system.live.main daily-check --config ~/.config/gapshort/config.toml [--day 2026-11-05] [--no-push]
# Push a note (e.g. an external reviewer's summary over ssh); body from stdin, max 3,500 characters
echo "all good" | ~/gapshort/.venv/bin/python -m trading_system.live.main send-note --config ~/.config/gapshort/config.toml --title "Review"
cd ~/gapshort && .venv/bin/python tests/test_scoreboard.py
```

---

## Step 8. Updating the PC to a New Package Version

**Easiest:** copy `install_pc.sh` and the new `gapshort-live-YYYYMMDD.tar.gz` (+ `.sha256`) to `~/Downloads` and run
`bash install_pc.sh` again. It keeps your config, password and journals, removes retired modules (the 0DTE
`bwb_*.py` files) and adds a `[dux]` table to an older config.

Manual update (then delete `~/gapshort/trading_system/live/bwb_*.py` and add `[dux]` to the config yourself):

```bash
cd ~/Downloads
sha256sum -c gapshort-live-*.tar.gz.sha256
systemctl --user stop gapshort
tar -xzf gapshort-live-*.tar.gz -C ~/gapshort
~/gapshort/.venv/bin/pip install -r ~/gapshort/deploy/requirements-live.txt
systemctl --user start gapshort
systemctl --user status gapshort
```

Your `~/.config/gapshort/config.toml`, `~/.config/gapshort/secrets.json`, and SQLite trade journals (`~/.local/share/gapshort/*.db`) live outside `~/gapshort`, so updates never overwrite your settings or trade history.

---

## Step 9. Remote IB Gateway Login from Your Phone (Weekly Sunday Relogin)

IB Gateway requires a weekly 2FA login (usually Sunday). Because IBKR allows only one session per username, logging into IBKR Mobile with the same username will disconnect IB Gateway on your PC. Instead, use **RustDesk over Tailscale**:

1. **Force Xorg on Ubuntu** (Wayland blocks unattended remote desktop input):
   ```bash
   sudo sed -i 's/^#\?WaylandEnable=.*/WaylandEnable=false/' /etc/gdm3/custom.conf
   sudo reboot
   ```
2. **Install RustDesk** on the PC (`.deb` from `github.com/rustdesk/rustdesk/releases`), set a **permanent password**, and enable **Direct IP access**.
3. **Connect from your phone:** Open the RustDesk app on your phone while connected to Tailscale and connect to your PC's Tailscale IP (`tailscale ip -4`).

---

## Step 9b. IBC: Automatic IB Gateway Login and Restarts

IB Gateway runs under [IBC](https://github.com/IbcAlpha/IBC) 3.24.2 (`~/ibc`, systemd user unit `ibgateway.service`).
IBC logs in with the stored paper login, accepts the paper-trading warning (which blocks API connections until clicked),
restarts IB Gateway daily at 23:45 Israel time (16:45 ET) and does a full re-login on Sundays at 13:00. If IB Gateway
exits for any other reason, systemd starts it again after 60 s. Files: `deploy/ibc/` in this repo.

```bash
python3 ~/ibc/set_credentials.py                # store / change the IBKR paper login (hidden prompt, file mode 600)
systemctl --user status ibgateway                # is IB Gateway running under IBC?
journalctl --user -u ibgateway -n 50 --no-pager  # IBC / IB Gateway start log (more in ~/ibc/logs)
python3 ~/ibc/open_gateway.py --list             # the Gateway's windows on the PC screen (changes nothing)
```

**Desktop icon.** IBC renames IB's own start script (`~/Jts/ibgateway/<version>/ibgateway` -> `ibgateway1`) so that
nothing can start a second Gateway outside IBC. IB's stock desktop icon and app-menu entry point at the old name, so
they do nothing. The `IB Gateway` icon on the desktop and in Activities runs `~/ibc/open_gateway.py` instead: it starts
`ibgateway.service` if it is not running, otherwise brings the Gateway window to the front, and closes the
`Login Messages` window (after a full login it only shows IBKR's web login page and covers the Gateway). It closes no
other window. Closing the Gateway's main window shuts the Gateway down; systemd starts it again after 60 s, or at once
from the icon. Install (IB's installer adds its own, dead, `IB Gateway <version>` icon again after a Gateway upgrade;
delete that one):

```bash
cp deploy/ibc/open_gateway.py ~/ibc/ && chmod 755 ~/ibc/open_gateway.py
cp ~/Jts/ibgateway/*/.install4j/ibgateway.png ~/ibc/ibgateway.png
sed "s|@HOME@|$HOME|g" deploy/ibc/ib-gateway.desktop > ~/.local/share/applications/ib-gateway.desktop
sed "s|@HOME@|$HOME|g" deploy/ibc/ib-gateway.desktop > ~/Desktop/"IB Gateway.desktop"
chmod 755 ~/Desktop/"IB Gateway.desktop" && gio set ~/Desktop/"IB Gateway.desktop" metadata::trusted true
```

Undo IBC: `systemctl --user disable --now ibgateway`, rename `ibgateway1` back to `ibgateway` in
`~/Jts/ibgateway/<version>/`, then start IB Gateway from IB's own icon (parked in `~/ibc/backup-20261123/`).

Phone alerts go to the private ntfy topic in `ntfy_url` (install the ntfy app and subscribe to it). On trading days the
bot sends a high-priority alert if IB Gateway is still unreachable at 08:30 ET (then hourly), and "back online" after.

---

## Step 10. Troubleshooting

| Symptom | Fix |
| :--- | :--- |
| `check` says it cannot reach IB Gateway / TWS | Ensure IB Gateway is open and logged in, and that `tws_port = 4002` in `~/.config/gapshort/config.toml` matches *Configure → Settings → API → Settings → Socket port* in IB Gateway (or `7497` if using full TWS). |
| Stock volumes in `check` look 100× too small (TWS only) | Untick *Send market data in lots for US stocks for dual-mode API clients* in TWS *API → Settings*. |
| Paper orders pause in IB Gateway waiting for confirmation | Enable all 4 bypass checkboxes under *Configure → Settings → API → Precautions* in IB Gateway. |
| View service logs / errors | Run `journalctl --user -u gapshort -n 100 --no-pager` on the PC. |
| The IB Gateway desktop icon does nothing, or IB Gateway is missing from Activities | IBC renamed IB's start script, which kills IB's stock icon. Install the `IB Gateway` launcher from Step 9b. |
| The PC shows an IBKR web login page (window `Login Messages`) instead of the Gateway | The Gateway is logged in behind it. Double-click the `IB Gateway` desktop icon, or close that window with its X. Do not close the Gateway's main window: that shuts the Gateway down. |
