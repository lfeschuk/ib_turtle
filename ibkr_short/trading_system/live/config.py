"""Settings for the live service, read from a TOML file, plus secrets from a private JSON file."""
from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass, field, fields
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.9/3.10 fallback
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None

log = logging.getLogger("gapshort")

MODES = ("demo", "shadow", "paper", "live")
SIZING_MODES = ("static", "perbet", "perbet_house", "perbet_dd")
# Settings of the removed 0DTE BWB strategy (its [bwb] table and the shared-capital flag). Config files written by
# older installers may still contain them; they are ignored with a warning instead of failing the upgrade.
RETIRED_SETTINGS = ("bwb", "isolated_capital")


@dataclass
class SizingSettings:
    mode: str = "static"            # "static", "perbet" (share of per-bet Kelly), "perbet_house" (bigger share for this
                                    # year's profit) or "perbet_dd" (per-bet Kelly with a drawdown limit)
    static_pct: float = 0.035       # fraction of net liquidation per short in static mode
    kelly_mult: float = 1 / 6       # share of the per-bet Kelly size; in "perbet_house", for the money the year started with
    profit_kelly_mult: float = 1 / 3  # share of the per-bet Kelly size for this year's profit in "perbet_house" mode
    dd_limit: float = 0.20          # drawdown limit for per-bet Kelly with drawdown control
    model_path: str = ""            # per-bet Kelly model exported from the research code
    max_position_pct: float = 0.10  # hard cap per short, any mode
    liquidity_cap_pct: float = 0.01 # max notional as a share of today's dollar volume
    max_gross_pct: float = 0.0      # black-swan cap on total short exposure (market value of the bot's open shorts plus
                                    # today's new ones) as a share of equity; a new short is trimmed or skipped so the
                                    # book stays at or below it. Existing shorts are never touched. 0 = off.
    tax_rate: float = 0.25          # used only to keep the yearly tax bill out of the drawdown measure


@dataclass
class DuxSettings:
    """Steven Dux intraday setups (see trading_system/live/dux_rules.py). Same $100k ledger as the gap-short bot."""
    enabled: bool = True
    trade: bool = False              # real orders in paper/live mode only when the config says true (the installer
                                     # writes trade = true); false = virtual trades only (shadow book still runs)
    gap_size_pct: float = 0.10       # Gap-up short: share of the ledger per trade
    frd_size_pct: float = 0.10       # First Red Day: share of the ledger per trade (raise toward 0.20-0.30 once confirmed)
    max_gross_pct: float = 1.0       # all open Dux shorts of the day together, as a share of the ledger
    liquidity_cap_pct: float = 0.01  # max notional as a share of the dollar volume known at entry
    gap_min: float = 1.00            # open >= +100% above the prior close
    min_price: float = 3.00          # open >= $3
    max_prev_close: float = 60.0
    max_dv50: float = 150e6          # 50-day average dollar volume below this (not a liquid large name)
    trace_gap_min: float = 0.50      # gappers from +50% get a trace row at the open (near misses for later study)
    max_scan: int = 40               # symbols checked per scan
    max_borrow_checks: int = 15      # pre-market borrow snapshots (biggest gaps first)
    premarket_time: str = "09:20"
    entry_time: str = "10:00"
    exit_minutes_before_close: int = 16   # 15:44 on a normal day: cancel Dux stops, cover at market
    client_id_offset: int = 1        # TWS clientId = client_id + this
    preborrow: bool = True           # lock shortable locate at 09:20/09:31 ET via a resting high-limit order until 10:00 ET


@dataclass
class ComboSettings:
    """Golden+3P (+ optional Coffee-Can 6/18) combo bot (see trading_system/live/combo_rules.py). Its own $100k ledger."""
    enabled: bool = False            # off until the config turns it on (existing installs are unaffected)
    trade: bool = False              # real ETF/stock orders in paper/live only when true; false = virtual fills
    initial_capital: float = 100_000.0
    client_id_offset: int = 2        # TWS clientId = client_id + this (17 + 2 = 19)
    golden_weight: float = 0.60      # Golden sleeve target, share of combo NAV (0.50 in 50/50 Golden+CC stack)
    threep_weight: float = 0.60      # 3-Pillar sleeve size, share of combo NAV (legacy normalized mode when threep_dose == 0)
    threep_dose: float = 0.0         # >0 (e.g. 0.35): un-normalized Kelly dose (TMF/TMV 33.6%, UGL 43.7%, SVIX 31.9%)
    p3_enabled: bool = True          # set false to disable Pillar 3 (SVIX) cleanly; do NOT use svix_max_pct = 0 (0 = uncapped)
    svix_max_pct: float = 0.0        # optional hard NLV cap on SVIX (e.g. 0.125 = 12.5% of NLV; 0 = uncapped, NOT off)
    cc_enabled: bool = False         # Coffee-Can 6/18 quarterly momentum/EDGAR stock sleeve
    cc_weight: float = 0.50          # Coffee-Can 6/18 target share of combo NAV when cc_enabled = true
    cc_top_n: int = 6                # number of Coffee-Can holdings
    cc_keep_n: int = 18              # keep a held name while its composite rank <= cc_keep_n and Close > cc_keep_sma_mult * SMA200
    cc_keep_sma_mult: float = 0.95   # SMA200 buffer for keeping a held Coffee-Can winner
    cc_max_name_pct: float = 0.25    # trim a kept winner only if it exceeds this share of the Coffee-Can sleeve
    cc_panel_path: str = ""          # optional path to sc_panel.npz (defaults to repo out/sc_panel.npz)
    cc_fund_path: str = ""           # optional path to fund_q.pkl (defaults to repo data/fund_q.pkl)
    tq_weight: float = 0.20          # TQQQ share of the Golden sleeve after a trim / reload
    tq_cap: float = 0.28             # trim TQQQ back to tq_weight above this share
    reload_mode: str = "R1"          # R1: January reload only above QQQ SMA200 (else wait for 1.03x); R0: always
    p3_weight: float = 0.33          # SVIX weight inside the 3-Pillar sleeve (when threep_dose == 0)
    regt_max_util: float = 0.95      # Reg-T initial requirement of the target book / combo NAV (0.75 in 50/50+35% 3P stack)
    sgov_as_cash: bool = False       # true = keep Golden's B (SGOV) safe reserve in settled cash (0% Reg-T margin) instead of buying SGOV ETF
    account_buffer_pct: float = 0.05 # BUYs never use the last 5% of account NLV (shared with the shorts bot)
    cash_rate_annual: float = 0.04   # interest on positive ledger cash
    margin_rate_annual: float = 0.06 # interest on negative ledger cash
    decision_minutes_before_close: int = 14   # 15:46 ET, one minute after the shorts bot
    reconcile_minutes_after_close: int = 20
    min_trade_usd: float = 300.0
    drift_band_pct: float = 0.02
    limit_slip_bps: float = 15.0     # marketable limit = ask (bid) +/- this
    max_spread_bps: float = 50.0     # skip a symbol (and alert) when its spread is wider
    slip_bps: float = 2.0            # virtual fills: BUY at ask, SELL at bid, plus this
    order_timeout_s: int = 90        # wait this long for each phase's fills, then cancel the rest
    pcs_enabled: bool = True         # VIX >= 30 XSP put credit spread overlay (virtual unless pcs_trade)
    pcs_trade: bool = False          # true = real BAG orders; verify in paper before enabling
    pcs_risk_pct: float = 0.10       # max risk per spread, share of the Golden sleeve value (0.15 in 50/50 stack)
    pcs_vix_threshold: float = 30.0
    pcs_rate: float = 0.04           # r in the PCS Black-Scholes model

    def validate(self, dux_offset: int = 1) -> None:
        checks = [
            (self.initial_capital > 0, "combo.initial_capital must be > 0"),
            (1 <= self.client_id_offset <= 50 and self.client_id_offset != dux_offset,
             "combo.client_id_offset must be 1..50 and differ from dux.client_id_offset"),
            (0.0 < self.golden_weight <= 1.0, "combo.golden_weight must be in (0, 1.0]"),
            (0.0 <= self.threep_weight <= 1.0, "combo.threep_weight must be in [0, 1.0]"),
            (0.0 <= self.threep_dose <= 1.0, "combo.threep_dose must be in [0, 1.0]"),
            (isinstance(self.p3_enabled, bool), "combo.p3_enabled must be a boolean"),
            (0.0 <= self.svix_max_pct <= 1.0, "combo.svix_max_pct must be in [0, 1.0]"),
            (0.0 <= self.cc_weight <= 1.0, "combo.cc_weight must be in [0, 1.0]"),
            (not self.cc_enabled or (0.0 < self.cc_weight <= 1.0 and self.golden_weight + self.cc_weight <= 1.0 + 1e-9),
             "when combo.cc_enabled is true, combo.cc_weight must be > 0 and golden_weight + cc_weight <= 1.0"),
            (1 <= int(self.cc_top_n) <= int(self.cc_keep_n) <= 100,
             "combo.cc_top_n and combo.cc_keep_n must satisfy 1 <= cc_top_n <= cc_keep_n <= 100"),
            (0.50 <= self.cc_keep_sma_mult <= 1.05, "combo.cc_keep_sma_mult must be in [0.50, 1.05]"),
            (0.05 <= self.cc_max_name_pct <= 1.0, "combo.cc_max_name_pct must be in [0.05, 1.0]"),
            (0.0 < self.tq_weight < self.tq_cap <= 0.60, "combo.tq_weight must be > 0 and < combo.tq_cap <= 0.60"),
            (self.reload_mode in ("R0", "R1"), "combo.reload_mode must be 'R0' or 'R1'"),
            (0.0 <= self.p3_weight <= 1.0, "combo.p3_weight must be in [0, 1.0]"),
            (0.5 <= self.regt_max_util <= 1.0, "combo.regt_max_util must be in [0.5, 1.0]"),
            (0.0 <= self.account_buffer_pct <= 0.5, "combo.account_buffer_pct must be in [0, 0.5]"),
            (0.0 <= self.cash_rate_annual <= 0.20 and 0.0 <= self.margin_rate_annual <= 0.30,
             "combo.cash_rate_annual must be in [0, 0.20] and combo.margin_rate_annual in [0, 0.30]"),
            (5 <= self.decision_minutes_before_close <= 30,
             "combo.decision_minutes_before_close must be 5..30 (minutes before the close)"),
            (5 <= self.reconcile_minutes_after_close <= 180, "combo.reconcile_minutes_after_close must be 5..180"),
            (0.0 <= self.min_trade_usd <= 10_000, "combo.min_trade_usd must be in [0, 10000]"),
            (0.0 <= self.drift_band_pct <= 0.20, "combo.drift_band_pct must be in [0, 0.20]"),
            (0.0 <= self.limit_slip_bps <= 200, "combo.limit_slip_bps must be in [0, 200]"),
            (1.0 <= self.max_spread_bps <= 500, "combo.max_spread_bps must be in [1, 500]"),
            (0.0 <= self.slip_bps <= 100, "combo.slip_bps <= 100"),
            (10 <= self.order_timeout_s <= 300, "combo.order_timeout_s must be 10..300"),
            (0.0 < self.pcs_risk_pct <= 0.25, "combo.pcs_risk_pct must be in (0, 0.25]"),
            (10.0 <= self.pcs_vix_threshold <= 80.0, "combo.pcs_vix_threshold must be in [10, 80]"),
            (0.0 <= self.pcs_rate <= 0.20, "combo.pcs_rate must be in [0, 0.20]"),
        ]
        for ok, msg in checks:
            if not ok:
                raise ValueError(msg)


@dataclass
class ZabSettings:
    """ZAB intraday QQQ noise-area breakout module (Zarattini, Aziz & Barbon 2024). Shares the unified $100k ledger."""
    enabled: bool = True
    trade: bool = False                  # real TQQQ/SQQQ orders in paper/live when true; false = virtual fills
    client_id_offset: int = 3            # TWS clientId = client_id + this (17 + 3 = 20)
    signal_symbol: str = "QQQ"
    long_symbol: str = "TQQQ"
    short_symbol: str = "SQQQ"           # buy SQQQ for short signals (no borrow)
    lookback_days: int = 14
    band_mult: float = 1.0
    checkpoints: tuple[str, ...] = (
        "10:00", "10:30", "11:00", "11:30",
        "12:00", "12:30", "13:00", "13:30",
        "14:00", "14:30", "15:00", "15:30",
    )
    no_entry_at: tuple[str, ...] = ("15:30",)
    limit_offset_pct: float = 0.10       # marketable limit offset: ask + 0.10% for buys, bid - 0.10% for sells
    target_pct_nlv: float = 0.60         # hard ceiling of 60% of NLV (plus 90% init / 80% maint caps)
    entry_init_cap: float = 0.90         # initial margin after entry <= 90% NLV
    entry_maint_cap: float = 0.80        # maintenance margin before entry <= 80% NLV
    default_margin_rate: float = 0.75    # fallback when whatIfOrder margin rate is unavailable
    min_trade_pct_nlv: float = 0.002
    guard_poll_seconds: int = 15
    trim_above_maint: float = 0.88
    trim_to_maint: float = 0.86
    eject_above_maint: float = 0.95
    eject_excess_liq_pct: float = 0.03
    lookahead_block_maint: float = 0.88
    kill_on_disconnect_seconds: int = 60
    trim_before_close_minutes: int = 13  # 15:47 ET pre-short margin trim (before 15:49 MOC exit)
    moc_exit_minutes_before_close: int = 11  # 15:49 ET (12:49 ET on 13:00 half-days; Nasdaq MOC cutoff is 15:50)
    reconcile_minutes_after_close: int = 18
    ib_accept_cap_init: float = 0.98
    disaster_stop_pct: float = 0.10      # between checkpoints: sell at market when the held 3x fund is this far below
                                         # the trade's entry price, then no new ZAB trade that day. 0 = off
    disaster_stop_check_minutes: int = 5 # the loss is checked on these clock marks (not at the half-hour checkpoints)
    broker_stop_pct: float = 0.10        # real orders only: a SELL stop order RESTING AT IBKR for the ZAB shares, this
                                         # far below the trade's entry price. It works when the bot, the PC or the
                                         # connection is down. It fires on any trade through the level (the bot's own
                                         # check above looks every 5 minutes). 0 = off
    record_margin_stats: bool = True     # write the account's real margin figures next to the bot's own estimate to
                                         # <data_dir>/zab-margin-<mode>.jsonl (read-only statistics, no decisions)
    margin_blind_eject_seconds: int = 60 # real orders only: the account's margin figures have been unreadable for
                                         # this long while ZAB holds shares -> sell them at market, no new ZAB
                                         # trade today. New entries are blocked from the first unreadable read.
                                         # 0 = never sell for this reason (entries are still blocked)

    def validate(self, used_offsets: tuple[int, ...] = ()) -> None:
        self.checkpoints = tuple(str(x) for x in (self.checkpoints or ()))
        self.no_entry_at = tuple(str(x) for x in (self.no_entry_at or ()))
        checks = [
            (1 <= int(self.client_id_offset) <= 50 and int(self.client_id_offset) not in used_offsets,
             "zab.client_id_offset must be 1..50 and differ from dux and combo client_id_offset"),
            (5 <= int(self.lookback_days) <= 60, "zab.lookback_days must be in [5, 60]"),
            (0.25 <= float(self.band_mult) <= 3.0, "zab.band_mult must be in [0.25, 3.0]"),
            (len(self.checkpoints) >= 2, "zab.checkpoints must have at least 2 entries"),
            (0.01 <= float(self.limit_offset_pct) <= 1.0, "zab.limit_offset_pct must be in [0.01, 1.0]"),
            (0.05 <= float(self.target_pct_nlv) <= 1.50, "zab.target_pct_nlv must be in [0.05, 1.50]"),
            (0.50 <= float(self.entry_init_cap) <= 1.00, "zab.entry_init_cap must be in [0.50, 1.00]"),
            (0.40 <= float(self.entry_maint_cap) <= 0.95, "zab.entry_maint_cap must be in [0.40, 0.95]"),
            (0.25 <= float(self.default_margin_rate) <= 1.00, "zab.default_margin_rate must be in [0.25, 1.00]"),
            (0.0 <= float(self.min_trade_pct_nlv) <= 0.10, "zab.min_trade_pct_nlv must be in [0.0, 0.10]"),
            (5 <= int(self.guard_poll_seconds) <= 120, "zab.guard_poll_seconds must be in [5, 120]"),
            (0.70 <= float(self.trim_to_maint) < float(self.trim_above_maint) < float(self.eject_above_maint) <= 0.99,
             "zab guard thresholds must satisfy 0.70 <= trim_to_maint < trim_above_maint < eject_above_maint <= 0.99"),
            (0.0 <= float(self.eject_excess_liq_pct) <= 0.25, "zab.eject_excess_liq_pct must be in [0.0, 0.25]"),
            (10 <= int(self.kill_on_disconnect_seconds) <= 600, "zab.kill_on_disconnect_seconds must be in [10, 600]"),
            (11 <= int(self.moc_exit_minutes_before_close) <= 20,
             "zab.moc_exit_minutes_before_close must be 11..20 (before Nasdaq 15:50 MOC cutoff)"),
            (float(self.disaster_stop_pct) == 0.0 or 0.02 <= float(self.disaster_stop_pct) <= 0.50,
             "zab.disaster_stop_pct must be 0 (off) or in [0.02, 0.50]"),
            (1 <= int(self.disaster_stop_check_minutes) <= 15, "zab.disaster_stop_check_minutes must be 1..15"),
            (float(self.broker_stop_pct) == 0.0 or 0.02 <= float(self.broker_stop_pct) <= 0.50,
             "zab.broker_stop_pct must be 0 (off) or in [0.02, 0.50]"),
            (int(self.margin_blind_eject_seconds) == 0 or 15 <= int(self.margin_blind_eject_seconds) <= 900,
             "zab.margin_blind_eject_seconds must be 0 (off) or 15..900"),
        ]
        for ok, msg in checks:
            if not ok:
                raise ValueError(msg)


@dataclass
class PutSettings:
    """Put Ladder crash insurance (trading_system/live/put_rules.py): ~2x NLV of S&P puts 30% below the market.
    NLV is the unified $100k stack ledger, never the IBKR account's net liquidation."""
    enabled: bool = False                 # off until the config turns it on
    trade: bool = False                   # false = shadow mode: picks, sizes and triggers are logged, no orders
    client_id_offset: int = 4             # TWS clientId = client_id + this (17 + 4 = 21)
    symbol: str = "XSP"                   # Mini-SPX index options: European, cash-settled, multiplier 100
    fallback_symbol: str = "SPY"          # only when XSP has no quote for the needed strike / expiry
    strike_pct_of_spot: float = 0.70
    target_days: int = 61
    min_days: int = 45
    max_days: int = 75
    golive_target_days: int = 30          # go-live day only: a second, shorter batch (one-time 25-44 day exception)
    golive_min_days: int = 25
    golive_max_days: int = 44
    coverage_per_batch_nlv: float = 1.0   # 2 live batches ~ 2x NLV
    max_extra_contracts: int = 1          # never more than ceil(target) + this in one batch
    max_premium_pct_nlv: float = 0.01     # premium cap per batch; above it the batch is cut, or skipped at 0
    max_strike_steps_up: int = 2          # strikes closer to the money to try when the picked one has no quote
    buy_window: tuple[str, ...] = ("10:00", "15:30")   # no option orders before the first time
    buy_retry_days: int = 3
    trigger_minutes_before_close: int = 40        # 15:20 ET (12:20 on a 13:00 close)
    sell_until_minutes_after_close: int = 10      # 16:10 ET; XSP options trade until 16:15
    mark_minutes_before_close: int = 10           # 15:50 ET: log batch values and coverage
    near_strike_mult: float = 1.05        # near: spot <= 1.05 x strike
    rich_multiple: float = 10.0           # rich: mid >= 10 x cost ...
    rich_bid_multiple: float = 5.0        # ... and bid >= 5 x cost
    step_minutes: int = 5                 # working orders: start at mid, move every step_minutes
    step_frac_of_spread: float = 0.25
    max_work_minutes: int = 30            # buys stop after this long
    emergency_min_value_pct_nlv: float = 0.01     # guard sells puts only if their bid value is at least this
    emergency_step_seconds: int = 45
    alert_cost_pct_nlv: float = 0.005
    alert_min_coverage_nlv: float = 1.3
    alert_init_margin_pct: float = 0.90
    spy_ratio_default: float = 1.003      # XSP / SPY when the index history is unavailable

    def validate(self, used_offsets: tuple[int, ...] = ()) -> None:
        self.buy_window = tuple(str(x) for x in (self.buy_window or ()))

        def _hm_ok(s: str) -> bool:
            hh, _, mm = s.partition(":")
            return hh.isdigit() and mm.isdigit() and 0 <= int(hh) < 24 and 0 <= int(mm) < 60

        checks = [
            (isinstance(self.enabled, bool) and isinstance(self.trade, bool), "puts.enabled and puts.trade must be true or false"),
            (1 <= int(self.client_id_offset) <= 50 and int(self.client_id_offset) not in used_offsets,
             "puts.client_id_offset must be 1..50 and differ from the dux, combo and zab offsets"),
            (self.symbol in ("XSP",) and self.fallback_symbol in ("SPY", ""),
             "puts.symbol must be 'XSP' and puts.fallback_symbol 'SPY' (or empty)"),
            (0.50 <= float(self.strike_pct_of_spot) <= 0.95, "puts.strike_pct_of_spot must be in [0.50, 0.95]"),
            (7 <= int(self.min_days) <= int(self.target_days) <= int(self.max_days) <= 180,
             "puts days must satisfy 7 <= min_days <= target_days <= max_days <= 180"),
            (7 <= int(self.golive_min_days) <= int(self.golive_target_days) <= int(self.golive_max_days) < int(self.min_days),
             "puts go-live days must satisfy 7 <= golive_min <= golive_target <= golive_max < min_days"),
            (0.1 <= float(self.coverage_per_batch_nlv) <= 3.0, "puts.coverage_per_batch_nlv must be in [0.1, 3.0]"),
            (0 <= int(self.max_extra_contracts) <= 5, "puts.max_extra_contracts must be 0..5"),
            (0.0 < float(self.max_premium_pct_nlv) <= 0.05, "puts.max_premium_pct_nlv must be in (0, 0.05]"),
            (0 <= int(self.max_strike_steps_up) <= 5, "puts.max_strike_steps_up must be 0..5"),
            (len(self.buy_window) == 2 and all(_hm_ok(x) for x in self.buy_window)
             and "09:45" <= self.buy_window[0] < self.buy_window[1] <= "15:45",
             "puts.buy_window must be two HH:MM times between 09:45 and 15:45, e.g. [\"10:00\", \"15:30\"]"),
            (0 <= int(self.buy_retry_days) <= 10, "puts.buy_retry_days must be 0..10"),
            (15 <= int(self.trigger_minutes_before_close) <= 240, "puts.trigger_minutes_before_close must be 15..240"),
            (0 <= int(self.sell_until_minutes_after_close) <= 14,
             "puts.sell_until_minutes_after_close must be 0..14 (index options stop 15 minutes after the close)"),
            (1 <= int(self.mark_minutes_before_close) <= 60, "puts.mark_minutes_before_close must be 1..60"),
            (1.0 <= float(self.near_strike_mult) <= 1.25, "puts.near_strike_mult must be in [1.0, 1.25]"),
            (2.0 <= float(self.rich_multiple) <= 100.0 and 0.0 <= float(self.rich_bid_multiple) <= float(self.rich_multiple),
             "puts.rich_multiple must be in [2, 100] and puts.rich_bid_multiple in [0, rich_multiple]"),
            (1 <= int(self.step_minutes) <= 30 and 0.05 <= float(self.step_frac_of_spread) <= 0.5
             and 5 <= int(self.max_work_minutes) <= 120,
             "puts.step_minutes must be 1..30, step_frac_of_spread in [0.05, 0.5], max_work_minutes 5..120"),
            (0.0 <= float(self.emergency_min_value_pct_nlv) <= 0.20 and 10 <= int(self.emergency_step_seconds) <= 300,
             "puts.emergency_min_value_pct_nlv must be in [0, 0.20] and emergency_step_seconds 10..300"),
            (0.0 < float(self.alert_cost_pct_nlv) <= 0.05 and 0.0 <= float(self.alert_min_coverage_nlv) <= 3.0
             and 0.5 <= float(self.alert_init_margin_pct) <= 1.0, "puts alert thresholds out of range"),
            (0.97 <= float(self.spy_ratio_default) <= 1.04, "puts.spy_ratio_default must be in [0.97, 1.04]"),
        ]
        for ok, msg in checks:
            if not ok:
                raise ValueError(msg)


@dataclass
class ChecksSettings:
    """Deterministic daily self-check (trading_system/live/daily_check.py), run after every service's reconcile."""
    enabled: bool = True
    check_minutes_after_close: int = 35      # after the combo reconcile at close + 20
    combo_exp_mean_daily: float = 0.00125    # research, combo 60/60: mean daily return ~0.125%
    combo_exp_sd_daily: float = 0.0135       # research, combo 60/60: daily sd ~1.35%
    push_daily: bool = True                  # one push line every day (failures are always pushed)

    def validate(self) -> None:
        checks = [
            (isinstance(self.enabled, bool) and isinstance(self.push_daily, bool),
             "checks.enabled and checks.push_daily must be true or false"),
            (isinstance(self.check_minutes_after_close, int) and 5 <= self.check_minutes_after_close <= 240,
             "checks.check_minutes_after_close must be an integer 5..240"),
            (-0.01 <= float(self.combo_exp_mean_daily) <= 0.01, "checks.combo_exp_mean_daily must be in [-0.01, 0.01]"),
            (0.0 < float(self.combo_exp_sd_daily) <= 0.10, "checks.combo_exp_sd_daily must be in (0, 0.10]"),
        ]
        for ok, msg in checks:
            if not ok:
                raise ValueError(msg)


@dataclass
class DiagnosticsSettings:
    """Separate runtime telemetry & invariant store (`diagnostics-<mode>.db`). Never alters trading decisions."""
    enabled: bool = True
    alert_on_bad: bool = True
    nlv_drift_warn_pct: float = 0.06
    nlv_drift_bad_pct: float = 0.15
    probe_margins: bool = True      # read-only whatIf probes at 09:28, 15:44, and 15:51 ET (SPY, TQQQ, SVIX, MOC/LMT)
    poll_open_borrows: bool = True  # record TWS tick 236 + FTP fee/rebate/avail on open shorts at checkpoints

    def validate(self) -> None:
        checks = [
            (isinstance(self.enabled, bool) and isinstance(self.alert_on_bad, bool),
             "diagnostics.enabled and diagnostics.alert_on_bad must be true or false"),
            (isinstance(self.probe_margins, bool) and isinstance(self.poll_open_borrows, bool),
             "diagnostics.probe_margins and diagnostics.poll_open_borrows must be true or false"),
            (0.0 < float(self.nlv_drift_warn_pct) < float(self.nlv_drift_bad_pct) <= 1.0,
             "diagnostics nlv_drift_warn_pct and nlv_drift_bad_pct must satisfy 0 < warn < bad <= 1.0"),
        ]
        for ok, msg in checks:
            if not ok:
                raise ValueError(msg)


@dataclass
class LiveConfig:
    mode: str = "shadow"
    initial_capital: float = 100_000.0   # starting capital of the unified $100k stack ledger
    tws_host: str = "127.0.0.1"
    tws_port: int = 7497            # TWS paper 7497, TWS live 7496 (IB Gateway: 4002 / 4001)
    client_id: int = 17
    allow_live: bool = False
    account_id: str = ""             # explicit IBKR account (required in live mode with multiple linked accounts)
    http_host: str = "127.0.0.1"    # keep on localhost; publish to the phone with `tailscale serve`
    http_port: int = 8787
    data_dir: str = "~/.local/share/gapshort"
    secrets_path: str = "~/.config/gapshort/secrets.json"
    decision_minutes_before_close: int = 15
    reconcile_minutes_after_close: int = 15
    preborrow_enabled: bool = True  # lock shortable locates intraday via high-limit orders before the 15:45 ET scan
    preborrow_minutes_before_close: tuple[int, ...] = (150, 75)  # 13:30 ET and 14:45 ET on a normal 16:00 close day
    whatif_enabled: bool = True     # pre-trade IBKR whatIfOrder margin guard on every new order
    whatif_fail_closed: bool = True # the margin check errors or returns nothing: block the entry (false = send it
                                    # unchecked, the behaviour before 2026-11-19)
    whatif_max_init_pct: float = 0.85        # skip or shrink if post-trade initial margin > 85% of equity
    whatif_max_maint_pct: float = 0.80       # skip or shrink if post-trade maintenance margin > 80% of equity
    whatif_max_short_maint_pct: float = 0.40 # skip or shrink if short maintenance margin > 40% of equity
    enable_d2: bool = True          # include Tier-2 D2 (+50%..+99% bagholder dilution short) to fill idle slots
    max_positions: int = 6
    hold_days: int = 3
    cooldown_days: int = 10
    slip_per_side: float = 0.005
    borrow_annual: float = 1.50
    max_borrow_annual: float = 3.00
    borrow_refresh_seconds: int = 900         # refresh IBKR FTP usa.txt every 15 min so afternoon fee spikes are caught
    borrow_accrual_mode: str = "backtest"     # "backtest" (px*sh*entry_rate/252) or "ibkr" (ceil(1.02*px)*sh*live_rate/360*cal_days)
    borrow_spike_exit_annual: float = 5.00    # cover open short at MOC if live afternoon borrow spikes > this (0 = off)
    demo_start: str = "2026-01-01"
    demo_seconds_per_day: float = 6.0
    ntfy_url: str = ""              # e.g. https://ntfy.sh/<your-private-topic>
    telegram_chat_id: str = ""
    sizing: SizingSettings = field(default_factory=SizingSettings)
    dux: DuxSettings = field(default_factory=DuxSettings)
    combo: ComboSettings = field(default_factory=ComboSettings)
    zab: ZabSettings = field(default_factory=ZabSettings)
    puts: PutSettings = field(default_factory=PutSettings)
    checks: ChecksSettings = field(default_factory=ChecksSettings)
    diagnostics: DiagnosticsSettings = field(default_factory=DiagnosticsSettings)

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def secrets_file(self) -> Path:
        return Path(self.secrets_path).expanduser()

    def validate(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.account_id = str(self.account_id or "").strip()
        if self.mode == "live" and not self.allow_live:
            raise ValueError("live mode needs allow_live = true in the config")
        if self.http_host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("http_host must be localhost; reach it from the phone through `tailscale serve`")
        if self.sizing.mode not in SIZING_MODES:
            raise ValueError(f"sizing.mode must be one of {SIZING_MODES}")
        if self.sizing.mode != "static" and not self.sizing.model_path:
            raise ValueError(f"sizing.mode = '{self.sizing.mode}' needs sizing.model_path")
        if not 0 < self.sizing.static_pct <= self.sizing.max_position_pct:
            raise ValueError("sizing.static_pct must be > 0 and <= sizing.max_position_pct")
        if not 0 < self.sizing.kelly_mult <= 1:
            raise ValueError("sizing.kelly_mult must be > 0 and <= 1")
        if not self.sizing.kelly_mult <= self.sizing.profit_kelly_mult <= 1:
            raise ValueError("sizing.profit_kelly_mult must be >= sizing.kelly_mult and <= 1")
        if not 0.0 <= self.sizing.max_gross_pct <= 3.0:
            raise ValueError("sizing.max_gross_pct must be between 0 (off) and 3.0")
        if not 1 <= self.max_positions <= 50:
            raise ValueError("max_positions must be between 1 and 50")
        if self.initial_capital <= 0:
            raise ValueError("initial_capital must be > 0")
        if not (0.20 <= self.whatif_max_init_pct <= 1.0 and 0.20 <= self.whatif_max_maint_pct <= 1.0
                and 0.10 <= self.whatif_max_short_maint_pct <= 1.0):
            raise ValueError("whatif_max_init_pct, whatif_max_maint_pct, and whatif_max_short_maint_pct must be in [0.10, 1.0]")
        self.preborrow_minutes_before_close = tuple(int(x) for x in (self.preborrow_minutes_before_close or ()))
        if any(x <= self.decision_minutes_before_close + 5 or x > 360 for x in self.preborrow_minutes_before_close):
            raise ValueError("preborrow_minutes_before_close entries must be > decision_minutes_before_close + 5 and <= 360")
        if self.borrow_accrual_mode not in ("backtest", "ibkr"):
            raise ValueError("borrow_accrual_mode must be 'backtest' or 'ibkr'")
        if not (60 <= int(self.borrow_refresh_seconds) <= 86_400):
            raise ValueError("borrow_refresh_seconds must be in [60, 86400]")
        if not (0.0 <= float(self.borrow_spike_exit_annual) <= 50.0):
            raise ValueError("borrow_spike_exit_annual must be in [0.0, 50.0] (0 = disabled)")
        d = self.dux
        if not 0.0 < d.gap_size_pct <= 0.33 or not 0.0 < d.frd_size_pct <= 0.50:
            raise ValueError("dux.gap_size_pct must be in (0, 0.33] and dux.frd_size_pct in (0, 0.50]")
        if not 0.0 < d.max_gross_pct <= 2.0:
            raise ValueError("dux.max_gross_pct must be in (0, 2.0]")
        if not 0.0 < d.liquidity_cap_pct <= 0.05:
            raise ValueError("dux.liquidity_cap_pct must be in (0, 0.05]")
        if not 11 <= d.exit_minutes_before_close <= 30:
            raise ValueError("dux.exit_minutes_before_close must be 11..30 (minutes before the close)")
        windows = {"premarket_time": (4 * 60, 9 * 60 + 29), "entry_time": (9 * 60 + 35, 10 * 60 + 30)}
        for name, (lo, hi) in windows.items():
            hh, _, mm = str(getattr(d, name)).partition(":")
            if not (hh.isdigit() and mm.isdigit() and 0 <= int(mm) < 60 and lo <= int(hh) * 60 + int(mm) <= hi):
                raise ValueError(f"dux.{name} must be HH:MM between {lo // 60:02d}:{lo % 60:02d} and "
                                 f"{hi // 60:02d}:{hi % 60:02d} ET")
        if not 1 <= d.client_id_offset <= 50:
            raise ValueError("dux.client_id_offset must be 1..50")
        self.combo.validate(dux_offset=d.client_id_offset)
        self.zab.validate(used_offsets=(d.client_id_offset, self.combo.client_id_offset))
        self.puts.validate(used_offsets=(d.client_id_offset, self.combo.client_id_offset, self.zab.client_id_offset))
        self.checks.validate()
        self.diagnostics.validate()


def _apply(obj, values: dict) -> None:
    known = {f.name for f in fields(obj)}
    for key, value in values.items():
        if key not in known:
            raise ValueError(f"unknown setting: {key}")
        if key == "sizing":
            _apply(obj.sizing, value)
        elif key == "dux":
            _apply(obj.dux, value)
        elif key == "combo":
            _apply(obj.combo, value)
        elif key == "zab":
            _apply(obj.zab, value)
        elif key == "puts":
            _apply(obj.puts, value)
        elif key == "checks":
            _apply(obj.checks, value)
        elif key == "diagnostics":
            _apply(obj.diagnostics, value)
        else:
            setattr(obj, key, value)


def _drop_retired(values: dict) -> dict:
    """Remove top-level settings of removed strategies so older config files still load."""
    out = dict(values)
    for name in RETIRED_SETTINGS:
        if name in out:
            del out[name]
            log.warning("config: ignoring '%s'; the 0DTE BWB strategy was removed from the bot. "
                        "You can delete it from the config file.", name)
    return out


def load_config(path: str | os.PathLike | None) -> LiveConfig:
    cfg = LiveConfig()
    if path:
        with open(Path(path).expanduser(), "rb") as fh:
            _apply(cfg, _drop_retired(tomllib.load(fh)))
    cfg.validate()
    return cfg


def load_secrets(cfg: LiveConfig) -> dict:
    """Secrets live in a JSON file readable only by the owner. Environment variables override it."""
    data: dict = {}
    path = cfg.secrets_file
    if path.exists():
        mode = path.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(f"{path} must be readable only by you: chmod 600 {path}")
        data = json.loads(path.read_text())
    for key, env in (("telegram_token", "GAPSHORT_TELEGRAM_TOKEN"), ("ntfy_token", "GAPSHORT_NTFY_TOKEN"),
                     ("healthchecks_url", "GAPSHORT_HEALTHCHECKS_URL"),
                     ("vapid_private_pem", "GAPSHORT_VAPID_PRIVATE_PEM"),
                     ("vapid_subject", "GAPSHORT_VAPID_SUBJECT")):
        if os.environ.get(env):
            data[key] = os.environ[env]
    # TODO(security): secrets sit in a chmod-600 file on the laptop; a hardware-backed keyring would be stronger.
    return data


def save_secrets(cfg: LiveConfig, data: dict) -> None:
    path = cfg.secrets_file
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
