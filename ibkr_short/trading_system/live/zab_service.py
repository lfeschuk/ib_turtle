"""ZAB intraday noise-area breakout service (Zarattini, Aziz & Barbon 2024).

Signal on QQQ 1-minute RTH bars; executes with 3x ETFs:
  - Long above noise band  -> BUY TQQQ (orderRef zb-*)
  - Short below noise band -> BUY SQQQ (orderRef zb-*, no borrow)
  - Exits at half-hour checkpoints when price falls back inside max(UB, VWAP) / min(LB, VWAP)
  - Disaster stop between checkpoints: every 5 minutes, if the held 3x fund is 10% or more below the trade's entry
    price, sell at market and take no new ZAB trade that day (zab.disaster_stop_pct, 0 = off)
  - Hard stop at the broker: while ZAB holds shares a SELL stop order rests at IBKR 10% below the entry price
    (zab.broker_stop_pct), so the shares are protected when the bot, the PC or the connection is down. The bot cancels
    it before every sale of its own and books its fill when it fires
  - Exits remaining shares at the close via MOC submitted at 15:49 ET (12:49 ET on 13:00 early-close days)
  - Every real sale is booked at its real fill, for the shares that filled; after each exit and after the close the
    journal is compared with the account, and shares ZAB should not hold any more are sold at market
  - Shares the unified $100,000 stack NLV and margin pool with Combo (Golden 50% + CC 50% + 3P 35%), Gap+D2, and Dux.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date, datetime, timedelta

from ..sizing import short_initial_per_share, short_maintenance_per_share
from . import combo_rules as CR
from . import market_calendar as mc
from . import zab_rules as ZR
from .broker import DONE_STATES
from .zab_journal import ZabJournal

log = logging.getLogger(__name__)

HEARTBEAT_EVERY_S = 300
FORCE_CLOSE_EVERY_S = 60     # a forced market sale of the same trade is sent at most this often


def _f(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _iso(d) -> str:
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


class ZabService:
    strategy_id = "zab"
    strategy_name = "ZAB intraday QQQ noise-area breakout (3x TQQQ / SQQQ)"

    def __init__(self, cfg, broker, journal: ZabJournal, notifier,
                 gap_service=None, dux_service=None, combo_service=None):
        self.cfg = cfg
        self.z = cfg.zab
        self.broker = broker
        self.journal = journal
        self.notifier = notifier
        self.gap_service = gap_service
        self.dux_service = dux_service
        self.combo_service = combo_service
        self.put_service = None          # Put Ladder (set by main.py): spent cash in the ledger, last-resort sale
        self._last_puts_poll = float("-inf")   # never polled (some platforms start time.monotonic() near 0)
        self.lock = asyncio.Lock()
        self.state = "starting"
        self.problem = ""
        self._stop = asyncio.Event()
        self._last_heartbeat = 0.0
        self._last_guard_poll = 0.0
        self._disconnect_since: float | None = None
        self._last_force: dict[int, float] = {}     # trade id -> monotonic time of its last forced market sale
        self._last_stop_slot: tuple[str, int] | None = None   # (day, mark) of the last disaster-stop check
        self._margin_blind_since: float | None = None         # monotonic time the account's margin became unreadable
        self._last_margin_stat = float("-inf")                # monotonic time of the last margin statistics line
        self._last_stop_try: dict[int, float] = {}            # trade id -> monotonic time the broker stop was last sent

    # ------------------------------------------------------------------------------------------------ properties
    @property
    def trading_enabled(self) -> bool:
        return bool(self.z.trade) and self.cfg.mode in ("paper", "live")

    @property
    def kind(self) -> str:
        return "live" if self.trading_enabled else "virtual"

    @property
    def paused(self) -> bool:
        return self.journal.get("paused", "0") == "1"

    async def pause(self) -> None:
        self.journal.set("paused", "1")
        self._log("warn", "control", "ZAB paused by user")

    async def resume(self) -> None:
        self.journal.set("paused", "0")
        self._log("info", "control", "ZAB resumed by user")

    async def flatten(self) -> int:
        day = _iso(self.broker.today())
        active = self.journal.active_trade()
        if active is None:
            return 0
        sh = int(active.get("remaining_shares") or 0)
        await self._close_active_position(day, active, reason="manual_flatten", use_market=True)
        return sh

    def day_view(self, day: str) -> dict:
        return {
            "day": day,
            "enabled": bool(self.z.enabled),
            "trading": self.trading_enabled,
            "paused": self.paused,
            "guard_halted": self._guard_halted(day),
            "checkpoints": self.journal.checkpoints(day),
            "trades": self.journal.trades(day=day),
            "active_trade": self.journal.active_trade(day),
        }

    def stop(self) -> None:
        self._stop.set()

    def _log(self, level: str, kind: str, message: str) -> None:
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(message)
        self.journal.event(level, kind, message)

    def _done(self, stage: str, day: str) -> bool:
        return self.journal.get(f"done:{stage}", "") == day

    def _mark(self, stage: str, day: str) -> None:
        self.journal.set(f"done:{stage}", day)

    def _guard_halted(self, day: str) -> bool:
        return self.journal.get("guard_halted_day", "") == day

    def _set_guard_halted(self, day: str, reason: str) -> None:
        self.journal.set("guard_halted_day", day)
        self.journal.set("guard_halted_reason", reason)

    def _margin_rate(self, symbol: str) -> float:
        raw = self.journal.get(f"margin_rate:{symbol}")
        if raw is not None:
            try:
                v = float(raw)
                if 0.15 <= v <= 1.25:
                    return v
            except ValueError:
                pass
        return float(self.z.default_margin_rate)

    # ------------------------------------------------------------------------------------------------ unified $100k stack
    async def unified_stack_margin(self, include_zab: bool = True, quotes_override: dict | None = None) -> dict:
        """Compute the unified $100,000 stack's current (nlv, init_margin, maint_margin, excess_liq, lookahead_maint).

        Combines:
          1. Base $100,000 capital + Combo (Golden 50% + CC 50% + 3P 35% + PCS) P&L & Reg-T margin
          2. Overnight Gap+D2 shorts P&L & Reg-T margin
          3. Intraday Dux shorts P&L & Reg-T margin
          4. Intraday ZAB P&L & Reg-T margin (when include_zab=True)
        Also reads physical IBKR accountSummary tags when connected so real-account maintenance ratio is respected.
        """
        w0 = float(self.cfg.initial_capital)
        combo_pnl = 0.0
        combo_im = 0.0
        combo_mm = 0.0

        m_tqqq = self._margin_rate(self.z.long_symbol)
        if self.combo_service is not None:
            try:
                cj = self.combo_service.journal
                marks = dict(cj.get_json("marks", {}) or {})
                if quotes_override:
                    for s, qv in quotes_override.items():
                        px = qv.get("price") if isinstance(qv, dict) else qv
                        if _f(px) and px > 0:
                            marks[s] = float(px)
                led = self.combo_service._ledger_value(marks, include_peers=False)
                pcs_virt = cj.pcs_virtual_pnl() if not self.combo_service.pcs_real else 0.0
                if cj.cash_rows(1):
                    combo_pnl = (float(led["nav"]) + float(pcs_virt)) - float(self.cfg.combo.initial_capital)
                for sym, val in (led.get("values") or {}).items():
                    v = abs(float(val or 0.0))
                    if v <= 0:
                        continue
                    if sym in ("TQQQ", "SQQQ", "TMF", "TMV"):
                        # Reg-T initial from combo_rules.REGT_RATE (75% on 3x funds) or the live whatIf rate if higher; maint is >= 75%
                        r_init = max(float(CR.REGT_RATE.get(sym, 1.0)), m_tqqq)
                        r_maint = max(0.75, m_tqqq) if sym in ("TQQQ", "SQQQ") else 0.75
                        combo_im += r_init * v
                        combo_mm += r_maint * v
                    elif sym == "UGL":
                        combo_im += float(CR.REGT_RATE.get("UGL", 1.0)) * v
                        combo_mm += 0.50 * v
                    elif sym in ("SVIX", "SVXY"):
                        m_svix = self._margin_rate("SVIX")
                        combo_im += max(float(CR.REGT_RATE.get("SVIX", 1.0)), m_svix) * v
                        combo_mm += max(0.50, m_svix) * v
                    elif sym in ("IEF", "GLD", "SGOV"):
                        # SGOV is an equity ETF: Reg-T initial is 50%, IBKR maintenance is 25% (NOT 0%)
                        combo_im += 0.50 * v
                        combo_mm += 0.25 * v
                    else:
                        # Coffee-Can 6/18 individual stocks: 50% Reg-T initial, 30% maintenance
                        combo_im += 0.50 * v
                        combo_mm += 0.30 * v
                for p in cj.pcs_rows(status="open"):
                    risk_u = float(p.get("max_loss") or 0.0)
                    combo_im += risk_u
                    combo_mm += risk_u
            except Exception as exc:
                log.warning("zab unified combo margin read failed: %s", type(exc).__name__)

        # Gap+D2 shorts
        gap_pnl = 0.0
        gap_im = 0.0
        gap_mm = 0.0
        acct_pos_by_sym: dict[str, object] = {}
        try:
            for p in await self.broker.positions():
                acct_pos_by_sym[p.symbol] = p
        except Exception:
            pass

        if self.gap_service is not None:
            try:
                gj = self.gap_service.journal
                # after borrow fees: closed trades net, less the fees already booked on shorts still open
                gap_pnl += float(gj.realized_net_since("0000-01-01") or 0.0) - float(gj.open_borrow_fees() or 0.0)
                for tr in gj.open_trades():
                    sym = tr["symbol"]
                    sh = abs(float(tr.get("shares") or 0.0))
                    epx = float(tr.get("entry_price") or 0.0)
                    p = acct_pos_by_sym.get(sym)
                    px = (p.market_price if (p is not None and _f(p.market_price) and p.market_price > 0)
                          else (p.avg_cost if (p is not None and _f(p.avg_cost) and p.avg_cost > 0) else epx))
                    if sh > 0 and px > 0:
                        if epx > 0:
                            gap_pnl += sh * (epx - px)
                        gap_im += sh * short_initial_per_share(px)
                        gap_mm += sh * short_maintenance_per_share(px)
            except Exception as exc:
                log.warning("zab unified gap margin read failed: %s", type(exc).__name__)

        # Dux intraday shorts
        dux_pnl = 0.0
        dux_im = 0.0
        dux_mm = 0.0
        if self.dux_service is not None:
            try:
                dj = self.dux_service.journal
                dux_pnl += float(dj.realized_pnl_since("0000-01-01") or 0.0)
                for tr in dj.trades(statuses=("open", "pending"), kind="live" if self.dux_service.trading_enabled else "virtual"):
                    sh = abs(float(tr.get("filled_shares") or tr.get("shares") or 0.0))
                    epx = float(tr.get("entry_px") or tr.get("ref_px") or 0.0)
                    sym = tr["symbol"]
                    p = acct_pos_by_sym.get(sym)
                    px = (p.market_price if (p is not None and _f(p.market_price) and p.market_price > 0)
                          else (p.avg_cost if (p is not None and _f(p.avg_cost) and p.avg_cost > 0) else epx))
                    if sh > 0 and px > 0:
                        if epx > 0 and tr.get("status") == "open":
                            dux_pnl += sh * (epx - px)
                        dux_im += sh * short_initial_per_share(px)
                        dux_mm += sh * short_maintenance_per_share(px)
            except Exception as exc:
                log.warning("zab unified dux margin read failed: %s", type(exc).__name__)

        # ZAB P&L and margin
        zab_pnl = float(self.journal.realized_pnl_since("0000-01-01", include_virtual=(not self.trading_enabled)) or 0.0)
        zab_im = 0.0
        zab_mm = 0.0
        active = self.journal.active_trade()
        if active is not None:
            sym = active["symbol"]
            rem_sh = int(active.get("remaining_shares") or 0)
            epx = float(active.get("entry_px") or 0.0)
            px = epx
            if quotes_override and sym in quotes_override:
                qv = quotes_override[sym]
                qpx = qv.get("price") if isinstance(qv, dict) else qv
                if _f(qpx) and qpx > 0:
                    px = float(qpx)
            elif sym in acct_pos_by_sym:
                p = acct_pos_by_sym[sym]
                if _f(p.market_price) and p.market_price > 0:
                    px = float(p.market_price)
            if rem_sh > 0 and px > 0:
                zab_pnl += rem_sh * (px - epx)
                if include_zab:
                    m_sym = self._margin_rate(sym)
                    zab_im = rem_sh * px * m_sym
                    zab_mm = rem_sh * px * m_sym

        # Put Ladder: the premium is spent cash; the puts' market value is NOT equity here (IBKR's Reg-T margin
        # equity excludes long option value), so only their net cash flow enters the ledger.
        put_cash = 0.0
        if self.put_service is not None:
            try:
                put_cash = float(self.put_service.cash_pnl() or 0.0)
            except Exception:
                put_cash = 0.0

        nlv = max(1.0, w0 + combo_pnl + gap_pnl + dux_pnl + zab_pnl + put_cash)
        im_stack = combo_im + gap_im + dux_im + (zab_im if include_zab else 0.0)
        mm_stack = combo_mm + gap_mm + dux_mm + (zab_mm if include_zab else 0.0)
        excess_stack = max(0.0, nlv - mm_stack)
        lookahead_mm = mm_stack

        # Check physical IBKR account tags as a safety floor
        account_ok = False     # the account's own margin figures were read (the only source that shows a change
                               # of IBKR's margin rates during the day)
        try:
            tags = await self.broker.account_margin_tags()
            real_nlv = tags.get("NetLiquidation")
            real_mm = tags.get("MaintMarginReq")
            real_ex = tags.get("ExcessLiquidity")
            real_la = tags.get("LookAheadMaintMarginReq")
            if _f(real_nlv) and real_nlv > 0 and _f(real_mm):
                account_ok = True
                real_mm_ratio = float(real_mm) / float(real_nlv)
                if real_mm_ratio > mm_stack / nlv:
                    mm_stack = real_mm_ratio * nlv
            if _f(real_ex):
                excess_stack = min(excess_stack, max(0.0, float(real_ex)))
            if _f(real_nlv) and real_nlv > 0 and _f(real_la):
                real_la_ratio = float(real_la) / float(real_nlv)
                lookahead_mm = max(mm_stack, real_la_ratio * nlv)
        except Exception as exc:
            log.warning("zab unified stack: account margin unreadable (%s)", type(exc).__name__)

        return {
            "nlv": nlv,
            "account_ok": account_ok,
            "account": tags if account_ok else {},          # IBKR's own figures, for the statistics file
            "model_maint": combo_mm + gap_mm + dux_mm + (zab_mm if include_zab else 0.0),
            "init_margin": im_stack,
            "maint_margin": mm_stack,
            "excess_liquidity": excess_stack,
            "lookahead_maint": lookahead_mm,
            "combo_im": combo_im,
            "gap_im": gap_im,
            "dux_im": dux_im,
            "zab_im": zab_im,
        }

    # ------------------------------------------------------------------------------------------------ position isolation
    def _golden_tqqq_shares(self) -> float:
        """Shares of TQQQ owned by Golden in ComboService. ZAB must NEVER sell these shares."""
        if self.combo_service is None:
            return 0.0
        try:
            sh = self.combo_service.journal.shares().get("TQQQ", 0.0)
            return max(0.0, float(sh or 0.0))
        except Exception:
            return 0.0

    async def _account_zab_shares(self, symbol: str) -> int | None:
        """Shares of `symbol` in the account that are not Golden's (None when the account cannot be read)."""
        try:
            pos_list = await self.broker.positions()
        except Exception:
            return None
        acct_sh = sum(p.shares for p in pos_list if p.symbol == symbol and p.shares > 0)
        protected = self._golden_tqqq_shares() if symbol == "TQQQ" else 0.0
        return max(0, int(math.floor(acct_sh - protected + 1e-6)))

    async def _safe_sellable_zab_shares(self, symbol: str, requested_shares: int, trade: dict | None = None) -> int:
        """Cap any ZAB sell order so Golden's TQQQ shares are never touched, and so that shares a working exit
        order (the MOC, from 15:49 to the close) will sell are not sold twice."""
        active = trade if trade is not None else self.journal.active_trade()
        zab_sh = int(active["remaining_shares"]) if (active and active["symbol"] == symbol) else 0
        if zab_sh > 0:
            zab_sh = max(0, zab_sh - self.journal.working_sell_shares(int(active["id"])))
        qty = min(int(requested_shares), zab_sh)
        if qty <= 0 or not self.trading_enabled:
            return max(0, qty)
        avail_zab = await self._account_zab_shares(symbol)
        return qty if avail_zab is None else min(qty, avail_zab)

    # ------------------------------------------------------------------------------------------------ stages
    async def stage_morning(self, day: str) -> dict:
        """09:25 ET: Load/backfill last 14 sessions of QQQ checkpoint bars, compute sigma table, query whatIf margin rates."""
        prior = self.journal.prior_sessions(day, limit=self.z.lookback_days + 4)
        if len(prior) < self.z.lookback_days:
            try:
                backfilled = await self.broker.backfill_sessions(
                    self.z.signal_symbol,
                    duration_str="25 D",
                    checkpoints=self.z.checkpoints,
                )
                for d_iso, summ in backfilled.items():
                    if d_iso < day:
                        self.journal.put_session_bar(d_iso, summ["open_px"], summ["close_px"], summ["ck_closes"])
                prior = self.journal.prior_sessions(day, limit=self.z.lookback_days + 4)
                self._log("info", "morning", f"backfilled {len(backfilled)} QQQ sessions ({len(prior)} prior available)")
            except Exception as exc:
                self._log("warn", "morning", f"QQQ 14-session backfill failed ({type(exc).__name__}): {exc}")

        sigmas = ZR.compute_sigma_table(prior, lookback_days=self.z.lookback_days, checkpoints=self.z.checkpoints)
        prev_close = prior[-1]["close_px"] if prior else None
        if sigmas is not None and _f(prev_close):
            self.journal.set(f"sigmas:{day}", json.dumps(sigmas))
            self.journal.set(f"prev_close:{day}", repr(float(prev_close)))
        else:
            self._log("warn", "morning", f"missing {self.z.lookback_days} prior QQQ sessions (have {len(prior)}): ZAB skips today")

        # Query TQQQ, SQQQ, and SVIX margin rates via whatIfOrder
        rates = {}
        for sym in (self.z.long_symbol, self.z.short_symbol, "SVIX"):
            default_r = 0.50 if sym == "SVIX" else self.z.default_margin_rate
            rate = await self.broker.whatif_margin_rate(sym, default_rate=default_r)
            self.journal.set(f"margin_rate:{sym}", repr(float(rate)))
            rates[sym] = round(rate, 4)

        # No ZAB shares may be left from an earlier day: the journal's open trades, checked against the account.
        # A market sale sent now (09:25) waits for the open; its fill is booked when it arrives.
        if self.trading_enabled:
            await self._book_working_orders(day)
            await self._flat_check(day, "morning", settle=True)
        for tr in self.journal.open_trades():
            if tr["day"] >= day:
                continue
            if self.trading_enabled:
                await self._flag(day, "warn", f"leftover: ZAB still holds {int(tr['remaining_shares'])} {tr['symbol']} "
                                              f"from {tr['day']} (trade #{tr['id']}): market sale sent for the open")
            await self._close_active_position(day, tr, reason="leftover_morning_cleanup", use_market=True)

        stack = await self.unified_stack_margin(include_zab=True)
        msg = (f"morning ready: {len(prior)} prior QQQ sessions, prev_close={prev_close or 0:.2f}, "
               f"margin_rates={rates}, unified NLV=${stack['nlv']:,.0f}, IM={stack['init_margin']/stack['nlv']:.1%}, "
               f"MM={stack['maint_margin']/stack['nlv']:.1%}")
        self._log("info", "morning", msg)
        return {"prior_sessions": len(prior), "prev_close": prev_close, "rates": rates, "nlv": round(stack["nlv"], 2)}

    async def stage_checkpoint(self, day: str, checkpoint: str) -> dict:
        """Run one half-hour checkpoint k (10:00, 10:30, ..., 15:30 ET): exit check first, then entry check."""
        sigmas_raw = self.journal.get(f"sigmas:{day}")
        prev_c_raw = self.journal.get(f"prev_close:{day}")
        if not sigmas_raw or not prev_c_raw:
            await self.stage_morning(day)
            sigmas_raw = self.journal.get(f"sigmas:{day}")
            prev_c_raw = self.journal.get(f"prev_close:{day}")
        if not sigmas_raw or not prev_c_raw:
            self._log("warn", "checkpoint", f"{checkpoint}: skipped (missing 14-session sigma table)")
            return {"checkpoint": checkpoint, "action": "SKIP_MISSING_HISTORY"}

        sigmas = json.loads(sigmas_raw)
        sigma_k = sigmas.get(checkpoint)
        prev_close_d = float(prev_c_raw)
        if not (_f(sigma_k) and _f(prev_close_d) and prev_close_d > 0):
            return {"checkpoint": checkpoint, "action": "SKIP_BAD_SIGMA"}

        bars = await self.broker.minute_bars_today(self.z.signal_symbol)
        open_d, price_k, vwap_k = ZR.compute_vwap_through(bars, checkpoint)
        if not (_f(open_d) and _f(price_k) and _f(vwap_k)):
            self._log("warn", "checkpoint", f"{checkpoint}: missing QQQ 1-min bar data (open={open_d}, px={price_k})")
            return {"checkpoint": checkpoint, "action": "SKIP_MISSING_BARS"}

        # Cache today's checkpoint close in memory/kv for end-of-day session recording
        ck_today = json.loads(self.journal.get(f"ck_today:{day}", "{}") or "{}")
        ck_today[checkpoint] = float(price_k)
        self.journal.set(f"ck_today:{day}", json.dumps(ck_today))
        self.journal.set(f"open_today:{day}", repr(float(open_d)))

        close_dt = mc.close_time(date.fromisoformat(day))
        close_min = close_dt.hour * 60 + close_dt.minute
        _, no_entry_set = ZR.active_checkpoints_for_close(close_min, self.z.checkpoints, self.z.no_entry_at)

        active = self.journal.active_trade(day)
        pos_before = active["direction"] if active is not None else "FLAT"
        # Shares from an earlier day that are still here (their sale at the open failed): sell them now, and take
        # no new position before ZAB is flat again.
        leftover = [t for t in self.journal.open_trades() if t["day"] < day]
        if leftover and self.trading_enabled:
            for t in leftover:
                await self._force_close(day, t, f"leftover from {t['day']}")
            leftover = [t for t in self.journal.open_trades() if t["day"] < day]
        allow_entry = ((checkpoint not in no_entry_set) and (not self.paused) and (not self._guard_halted(day))
                       and not leftover)

        ev = ZR.evaluate_checkpoint(
            pos=pos_before,
            qqq_price=float(price_k),
            open_d=float(open_d),
            prev_close_d=float(prev_close_d),
            sigma_k=float(sigma_k),
            vwap_k=float(vwap_k),
            band_mult=float(self.z.band_mult),
            allow_entry=allow_entry,
        )

        quotes = await self.broker.quotes([self.z.long_symbol, self.z.short_symbol])
        if ev["exit"] and active is not None:
            await self._close_active_position(day, active, reason=f"ckpt_{checkpoint}:{ev['reason']}", quotes=quotes)
            active = self.journal.active_trade(day)   # None unless shares could not be sold (then no new entry)

        entered_sym = None
        entered_sh = 0
        entered_notional = 0.0
        stack = await self.unified_stack_margin(include_zab=True, quotes_override=quotes)

        if ev["enter"] in ("LONG", "SHORT") and active is None and self.trading_enabled and not stack["account_ok"]:
            # Real orders are sized on the account's margin. It cannot be read now: no entry (fail closed).
            ev["action"] = f"SKIP_{ev['enter']}"
            ev["pos_after"] = "FLAT"
            ev["reason"] = "account margin figures unreadable"
            self._log("warn", "checkpoint", f"{checkpoint} {ev['enter']} entry not opened: {ev['reason']}")
        elif ev["enter"] in ("LONG", "SHORT") and active is None:
            direction = ev["enter"]
            sym = self.z.long_symbol if direction == "LONG" else self.z.short_symbol
            qs = quotes.get(sym) or {}
            ask_px = qs.get("ask") or qs.get("price")
            m_rate = self._margin_rate(sym)
            sz = ZR.size_zab_entry(
                nlv=stack["nlv"],
                init_margin_req=stack["init_margin"],
                maint_margin_req=stack["maint_margin"],
                margin_rate=m_rate,
                ask_price=ask_px or 0.0,
                target_pct_nlv=self.z.target_pct_nlv,
                entry_init_cap=self.z.entry_init_cap,
                entry_maint_cap=self.z.entry_maint_cap,
                min_trade_pct_nlv=self.z.min_trade_pct_nlv,
                lookahead_maint_req=stack["lookahead_maint"],
                lookahead_block_maint=self.z.lookahead_block_maint,
                guard_halted=self._guard_halted(day),
            )
            if sz["shares"] > 0 and _f(ask_px) and ask_px > 0:
                fill_px = float(ask_px) * (1.0 + 0.0003)  # virtual model assumes +3 bps one-way (6 bps RT)
                filled_sh = int(sz["shares"])
                entry_err = ""
                if self.trading_enabled:
                    try:
                        res = await self.broker.place_marketable_limit(
                            symbol=sym,
                            action="BUY",
                            qty=filled_sh,
                            ref_price=float(ask_px),
                            limit_offset_pct=self.z.limit_offset_pct,
                            order_ref="zb-entry",
                        )
                        filled_sh = int(res["filled"])
                        fill_px = float(res["avg_price"]) if filled_sh > 0 else 0.0
                        if filled_sh <= 0 and res.get("status") == "SkippedMargin":
                            entry_err = res.get("reason") or "whatIf margin full (<= 98% ELV)"
                    except Exception as exc:
                        filled_sh = 0
                        entry_err = f"{type(exc).__name__}: {exc}"[:180]
                        self._log("error", "entry", f"{checkpoint} {direction} BUY {sym} rejected: {entry_err}")
                if filled_sh > 0:
                    entered_sym = sym
                    entered_sh = filled_sh
                    entered_notional = filled_sh * fill_px
                    trade_id = self.journal.open_position(
                        day=day,
                        direction=direction,
                        symbol=sym,
                        kind=self.kind,
                        shares=filled_sh,
                        entry_px=fill_px,
                        pct_nlv=entered_notional / stack["nlv"],
                        entry_checkpoint=checkpoint,
                        note=ev["reason"],
                    )
                    if self.trading_enabled:
                        self.journal.add_order(day, int(res["order_id"]), trade_id, sym, "BUY", "zb-entry", "entry",
                                               filled_sh, booked_shares=filled_sh,
                                               booked_value=entered_notional, status="done")
                        await self._place_resting_stop(day, self.journal.trade(trade_id))
                    self._log(
                        "info",
                        "entry",
                        f"{checkpoint} {direction}: BUY {filled_sh} {sym} @ ${fill_px:.2f} "
                        f"(${entered_notional:,.0f} = {entered_notional / stack['nlv']:.1%} of ${stack['nlv']:,.0f} NLV; "
                        f"{ev['reason']})",
                    )
                else:
                    ev["action"] = f"SKIP_{direction}"
                    ev["pos_after"] = "FLAT"
                    ev["reason"] = entry_err or "order did not fill"
                    self._log("info", "checkpoint", f"{checkpoint} {direction} entry not opened: {ev['reason']}")
            else:
                ev["action"] = f"SKIP_{direction}"
                ev["pos_after"] = "FLAT"
                ev["reason"] = sz.get("skipped_reason") or "size 0"
                self._log("info", "checkpoint", f"{checkpoint} {direction} signal skipped: {ev['reason']}")

        active_after = self.journal.active_trade(day)
        self._record_margin_stat(day, f"ckpt:{checkpoint}:{ev['action']}", stack, active_after, force=True)
        pos_after = active_after["direction"] if active_after is not None else "FLAT"
        sym_after = active_after["symbol"] if active_after is not None else entered_sym
        sh_after = int(active_after["remaining_shares"]) if active_after is not None else 0
        notional_after = float(active_after["remaining_shares"]) * float(active_after["entry_px"]) if active_after else 0.0

        self.journal.record_checkpoint(
            day=day,
            checkpoint=checkpoint,
            qqq_px=price_k,
            open_px=open_d,
            prev_close_px=prev_close_d,
            sigma=sigma_k,
            ub=ev["ub"],
            lb=ev["lb"],
            vwap=vwap_k,
            pos_before=pos_before,
            action=ev["action"],
            pos_after=pos_after,
            symbol=sym_after,
            shares=sh_after,
            notional=notional_after,
            nlv=stack["nlv"],
            im_pct=stack["init_margin"] / stack["nlv"],
            mm_pct=stack["maint_margin"] / stack["nlv"],
            reason=ev["reason"],
        )
        return {
            "checkpoint": checkpoint,
            "qqq_px": round(price_k, 2),
            "ub": round(ev["ub"], 2),
            "lb": round(ev["lb"], 2),
            "vwap": round(vwap_k, 2),
            "action": ev["action"],
            "pos_after": pos_after,
            "shares": sh_after,
        }

    async def _close_active_position(
        self,
        day: str,
        active: dict,
        reason: str,
        quotes: dict | None = None,
        use_market: bool = False,
        use_moc: bool = False,
    ) -> float:
        """Close all remaining shares of an active ZAB trade (capped so Golden's TQQQ is never touched).

        With real orders the journal books the shares the order actually filled, at its real fill price; shares that
        did not fill stay open in the journal. A limit or market exit that leaves shares behind is followed at once
        by a market sale of the rest (`_force_close`). A MOC is booked when its closing fill is known
        (`_book_working_orders`). Returns the P&L booked by this call."""
        sym = active["symbol"]
        rem = int(active.get("remaining_shares") or 0)
        sell_sh = await self._safe_sellable_zab_shares(sym, rem, trade=active)
        if sell_sh <= 0:
            if not self.trading_enabled:
                self.journal.update_trade(int(active["id"]), remaining_shares=0, status="closed", exit_reason=reason)
            elif self.journal.working_sell_shares(int(active["id"])) < rem:
                # The journal holds shares the account does not show. Nothing can be sold and nothing is booked:
                # the trade stays open and is settled against the account after the close (`_flat_check`).
                await self._flag(day, "error", f"{reason}: ZAB trade #{active['id']} holds {rem} {sym} in the journal "
                                               f"but the account has none to sell; trade left open")
            return 0.0

        if quotes is None:
            quotes = await self.broker.quotes([sym])
        qs = (quotes or {}).get(sym) or {}
        bid_px = qs.get("bid") or qs.get("price") or float(active.get("entry_px") or 0.0)
        fill_px = float(bid_px) * (1.0 - 0.0003)

        if not self.trading_enabled:
            pnl = self.journal.reduce_or_close_trade(int(active["id"]), sell_sh, fill_px, reason)
            self._log("info", "exit", f"closed {sell_sh} {sym} @ ${fill_px:.2f} ({reason}): P&L ${pnl:+,.0f}")
            return pnl

        if use_moc:
            r = await self._sell(day, active, sell_sh, "moc", reason, order_ref="zb-moc", closing=True)
            if r["order_id"] is not None:
                self.journal.set(f"moc_order_id:{day}", str(r["order_id"]))
                self._log("info", "moc", f"submitted SELL MOC {sell_sh} {sym} (orderId={r['order_id']})")
                return r["pnl"]          # the trade stays open until the closing fill is booked
            self._log("warn", "moc", f"MOC submission failed ({r['error']}); falling back to marketable limit/market")
            r = await self._sell(day, active, sell_sh, "market", reason, order_ref="zb-moc", closing=True)
        elif use_market:
            r = await self._sell(day, active, sell_sh, "market", reason, order_ref="zb-guard", closing=True)
        else:
            r = await self._sell(day, active, sell_sh, "limit", reason, ref_price=float(bid_px), order_ref="zb-exit",
                                 closing=True)
        pnl = r["pnl"]
        if r["filled"] > 0:
            self._log("info", "exit", f"closed {r['filled']} {sym} @ ${r['avg_price']:.2f} ({reason}): P&L ${pnl:+,.0f}")
        if not r["working"]:
            left = self.journal.trade(int(active["id"]))
            if left is not None and left["status"] == "open" and int(left["remaining_shares"] or 0) > 0:
                why = f"{reason}: {r['filled']} of {sell_sh} filled" + (f", {r['error']}" if r["error"] else "")
                pnl += await self._force_close(day, left, why)
        await self._flat_check(day, f"after exit ({reason})")
        return pnl

    # ------------------------------------------------------------------------------------------------ real fills
    async def _sell(self, day: str, trade: dict, qty: int, how: str, reason: str, ref_price: float | None = None,
                    order_ref: str = "zb-exit", closing: bool = False) -> dict:
        """Send one real ZAB sell order (`how`: "limit", "market" or "moc") and book on the trade what it has filled
        so far, at its real fill price. Shares it did not fill stay open in the journal.

        The order is written to the journal's order table. While it is still working (a MOC until the close, a
        market order sent before the open) `_book_working_orders` books its fills as they arrive. `closing` marks
        an order that is meant to leave ZAB flat."""
        sym = trade["symbol"]
        out = {"order_id": None, "filled": 0, "avg_price": None, "pnl": 0.0, "working": False, "error": ""}
        # The stop order resting at IBKR covers the same shares: it comes off first, and what it sold in the
        # meantime is booked, so that the shares are never sold twice.
        if not await self._settle_resting_stop(day, trade, cancel=True):
            out["error"] = "the stop order resting at IBKR could not be cancelled: no second sell order sent"
            return out
        cur = self.journal.trade(int(trade["id"]))
        qty = min(int(qty), int(cur["remaining_shares"] or 0) if (cur is not None and cur["status"] == "open") else 0)
        if qty <= 0:
            return out
        try:
            if how == "moc":
                res = await self.broker.place_moc_sell(sym, qty)
            elif how == "market":
                res = await self.broker.place_market_sell(sym, qty, order_ref=order_ref)
            else:
                res = await self.broker.place_marketable_limit(
                    symbol=sym,
                    action="SELL",
                    qty=qty,
                    ref_price=float(ref_price),
                    limit_offset_pct=self.z.limit_offset_pct,
                    order_ref=order_ref,
                )
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"[:200]
            return out
        oid = int(res["order_id"])
        self.journal.add_order(day, oid, int(trade["id"]), sym, "SELL", order_ref, reason, qty, closing=closing)
        sh, px, pnl, working = await self._book_order(self.journal.order(day, oid), res)
        out.update(order_id=oid, filled=sh, avg_price=px, pnl=pnl, working=working)
        return out

    async def _book_order(self, o: dict, res: dict | None = None) -> tuple[int, float | None, float, bool]:
        """Book on its trade what sell order `o` has filled beyond what is already booked.

        The price is the order's real fill price (shares-weighted over its executions). Returns (shares booked now,
        their price, P&L booked now, order still working)."""
        prog = None
        try:
            prog = await self.broker.order_progress(int(o["order_id"]))
        except Exception as exc:
            log.warning("zab order progress failed: %s", type(exc).__name__)
        if prog is None and res is None:
            return 0, None, 0.0, o["status"] == "working"
        cum = float((prog or {}).get("filled") or 0.0)
        avg = (prog or {}).get("avg_price")
        working = bool(prog["working"]) if prog is not None else (str(res.get("status") or "") not in DONE_STATES)
        if res is not None and float(res.get("filled") or 0.0) > cum + 1e-9 and _f(res.get("avg_price")):
            cum, avg = float(res["filled"]), float(res["avg_price"])      # the order result is ahead of the fill list
        booked_sh, booked_val = float(o["booked_shares"] or 0.0), float(o["booked_value"] or 0.0)
        new_sh = int(round(cum - booked_sh))
        leg_px, pnl = None, 0.0
        if new_sh > 0 and _f(avg) and avg > 0:
            leg_px = float(avg) if booked_sh <= 0 else (cum * float(avg) - booked_val) / new_sh
            pnl = self.journal.reduce_or_close_trade(int(o["trade_id"]), new_sh, leg_px, o["reason"])
            self.journal.update_trade(int(o["trade_id"]), exit_px=float(avg))   # the whole order's fill price
            booked_sh, booked_val = cum, cum * float(avg)
        else:
            new_sh = 0
        self.journal.order_booked(o["day"], int(o["order_id"]), booked_sh, booked_val, "working" if working else "done")
        return new_sh, leg_px, pnl, working

    async def _book_working_orders(self, day: str) -> None:
        """Book the fills of sell orders that were still working when last looked at (the MOC, right after the
        close). A closing order that ended without selling everything leaves ZAB not flat: `_force_close`."""
        for o in self.journal.orders(status="working"):
            sh, px, pnl, working = await self._book_order(o)
            if sh > 0:
                self._log("info", "exit", f"closed {sh} {o['symbol']} @ ${px:.2f} ({o['reason']}): P&L ${pnl:+,.0f}")
                if str(o["reason"]).startswith(("leftover_morning_cleanup", "forced_close")):
                    await self._flag(day, "warn", f"FORCED CLOSE: sold {sh} {o['symbol']} at market @ ${px:.2f} "
                                                  f"(trade #{o['trade_id']}; {o['reason']}): P&L ${pnl:+,.0f}")
            if working or not o["closing"]:
                continue
            tr = self.journal.trade(int(o["trade_id"]))
            if tr is not None and tr["status"] == "open" and int(tr["remaining_shares"] or 0) > 0:
                done = self.journal.order(o["day"], int(o["order_id"])) or o
                unfilled = int(o["qty"]) - int(round(float(done["booked_shares"] or 0.0)))
                await self._force_close(day, tr, f"{o['ref']} order {o['order_id']} ended with {unfilled} of "
                                                 f"{o['qty']} shares unfilled")

    async def _sync_fills(self, day: str) -> None:
        """Bring the journal up to the account's ZAB executions of today: book what each sell order filled beyond
        what is booked, store every execution with its trade and order, set each trade's commission from its fills."""
        await self._book_working_orders(day)
        for o in self.journal.orders(day=day, status="done"):
            if o["side"] != "SELL":
                continue
            sh, px, pnl, _ = await self._book_order(o)
            if sh > 0:
                self._log("warn", "exit", f"late fill: closed {sh} {o['symbol']} @ ${px:.2f} ({o['reason']}): "
                                          f"P&L ${pnl:+,.0f}")
        for f, oid in await self.broker.zab_fills_with_orders():
            if self.journal.fill_seen(f.exec_id):
                if f.commission:
                    self.journal.set_fill_commission(f.exec_id, f.commission)
                continue
            o = self.journal.order(f.day or day, oid)
            trade_id = int(o["trade_id"]) if o else None
            if o is None and f.side in ("SLD", "SELL"):
                # A ZAB sale the journal has no order for (the bot stopped between sending it and writing it down):
                # book it, at its real price, on the open trade in that symbol.
                tr = next((t for t in self.journal.open_trades() if t["symbol"] == f.symbol), None)
                if tr is not None:
                    trade_id = int(tr["id"])
                    pnl = self.journal.reduce_or_close_trade(trade_id, int(round(f.shares)), f.price,
                                                             "unrecorded_order_fill")
                    await self._flag(day, "warn", f"ZAB sale of {f.shares:g} {f.symbol} @ ${f.price:.2f} (order {oid}) "
                                                  f"was not in the journal: booked on trade #{trade_id}, P&L ${pnl:+,.0f}")
                else:
                    await self._flag(day, "error", f"ZAB sale of {f.shares:g} {f.symbol} @ ${f.price:.2f} (order {oid}) "
                                                   f"matches no open ZAB trade")
            self.journal.record_fill(f.exec_id, f.symbol, f.side, f.shares, f.price, f.day or day, f.role,
                                     f.commission or 0.0, trade_id, oid)
        for trade_id in self.journal.trades_with_fills(day):
            tr = self.journal.trade(trade_id)
            comm = self.journal.fills_commission(trade_id)
            if tr is not None and abs(comm - float(tr["commission"] or 0.0)) > 1e-9:
                self.journal.update_trade(trade_id, commission=comm)

    # ------------------------------------------------------------------------------------------------ flat check
    def _market_open(self) -> bool:
        """Regular session right now (a market order fills at once)."""
        now = self.broker.now()
        d = now.date()
        if not mc.is_trading_day(d):
            return False
        return now.replace(hour=9, minute=30, second=0, microsecond=0) <= now < mc.close_time(d)

    async def _flag(self, day: str, level: str, text: str, once: str = "") -> None:
        """A forced close, or ZAB's books and the account disagreeing: journal event, high-priority notification,
        and a line in the day's summary (`stage_reconcile`). The same text (or, with `once`, any text starting
        with it) is reported once a day."""
        key = f"flat_issues:{day}"
        issues = json.loads(self.journal.get(key, "[]") or "[]")
        if text in issues or (once and any(i.startswith(once) for i in issues)):
            return
        issues.append(text)
        self.journal.set(key, json.dumps(issues))
        self._log(level, "flat_check", text)
        try:
            await self.notifier.send("ZAB position check", text, "high")
        except Exception as exc:
            log.warning("zab position-check notification failed: %s", type(exc).__name__)

    async def _flat_check(self, day: str, when: str, settle: bool = False) -> None:
        """Compare the shares ZAB's journal holds with the shares the account holds beyond Golden's, per ZAB symbol.

        More in the account than the two ledgers explain: reported, never sold (ZAB sells only shares its own
        journal holds; anything else may belong to another sleeve). Fewer: reported. With `settle` (the morning
        stage, the second look after the close) and fewer shares in the whole account than the journal holds, the
        journal is cut to the true quantity; the P&L of the missing shares is unknown and not booked."""
        if not self.trading_enabled:
            return
        try:
            pos_list = await self.broker.positions()
        except Exception as exc:
            log.warning("zab flat check: positions unavailable (%s)", type(exc).__name__)
            return
        held = self.journal.open_shares_by_symbol()
        for sym in dict.fromkeys((self.z.long_symbol, self.z.short_symbol)):
            total = sum(p.shares for p in pos_list if p.symbol == sym and p.shares > 0)
            protected = self._golden_tqqq_shares() if sym == "TQQQ" else 0.0
            acct = max(0, int(math.floor(total - protected + 1e-6)))
            mine = int(held.get(sym, 0))
            if acct == mine:
                continue
            if acct > mine:
                await self._flag(day, "error", f"{when}: the account holds {acct - mine} {sym} more than ZAB's journal "
                                               f"({mine}) and Golden's ledger ({protected:g}) explain. Not sold: "
                                               f"check whose shares they are.")
                continue
            msg = (f"{when}: ZAB's journal holds {mine} {sym} but the account has only {acct} beyond Golden's "
                   f"{protected:g}")
            if settle and total < mine - 1e-6:
                excess = mine - acct
                for tr in self.journal.open_trades():
                    if tr["symbol"] != sym or excess <= 0:
                        continue
                    cut = min(excess, int(tr["remaining_shares"]))
                    new_rem = int(tr["remaining_shares"]) - cut
                    note = f"{cut} sh not in the account, P&L not booked"
                    self.journal.update_trade(int(tr["id"]), remaining_shares=new_rem,
                                              status="closed" if new_rem == 0 else "open",
                                              exit_reason=f"{tr.get('exit_reason')} | {note}" if tr.get("exit_reason") else note)
                    excess -= cut
                msg += (f". The whole account holds {total:g}: journal cut to {acct}; the P&L of the missing "
                        f"{mine - acct} shares is NOT booked")
            await self._flag(day, "error", msg)

    async def _force_close(self, day: str, trade: dict, why: str) -> float:
        """ZAB still holds shares after an exit that should have left it flat, or from an earlier day.

        Regular session: sell them at market at once and book the real fill. Outside it no market order can fill:
        the trade stays open in the journal with its true quantity, a high-priority notification names symbol and
        shares, and `stage_morning` sends the sale for the next open. Only ZAB's own shares are sold
        (`_safe_sellable_zab_shares`). Returns the P&L booked."""
        tr = self.journal.trade(int(trade["id"]))
        if tr is None or tr["status"] != "open":
            return 0.0
        tid, sym, rem = int(tr["id"]), tr["symbol"], int(tr["remaining_shares"] or 0)
        if rem <= 0 or self.journal.working_sell_shares(tid) >= rem:
            return 0.0
        if not self._market_open():
            head = f"NOT FLAT: ZAB still holds {rem} {sym} (trade #{tid} of {tr['day']}; "
            await self._flag(day, "error", f"{head}{why}). The market is closed: a market sale goes out for the "
                                           f"next open.", once=head)
            return 0.0
        if time.monotonic() - self._last_force.get(tid, float("-inf")) < FORCE_CLOSE_EVERY_S:
            return 0.0
        self._last_force[tid] = time.monotonic()
        sell_sh = await self._safe_sellable_zab_shares(sym, rem, trade=tr)
        if sell_sh <= 0:
            await self._flag(day, "error", f"NOT FLAT: ZAB trade #{tid} holds {rem} {sym} in the journal but the "
                                           f"account has none to sell ({why})")
            return 0.0
        r = await self._sell(day, tr, sell_sh, "market", f"forced_close ({why})", order_ref="zb-guard", closing=True)
        after = self.journal.trade(tid)
        left = int(after["remaining_shares"] or 0) if after is not None and after["status"] == "open" else 0
        px = f" @ ${r['avg_price']:.2f}" if r["filled"] > 0 else ""
        tail = "" if left == 0 else (f"; {left} still open" + (", order working" if r["working"] else "")
                                     + (f" ({r['error']})" if r["error"] else ""))
        await self._flag(day, "warn" if left == 0 else "error",
                         f"FORCED CLOSE: sold {r['filled']} of {rem} {sym} at market{px} (trade #{tid}; {why}){tail}")
        return r["pnl"]

    # ------------------------------------------------------------------------------------------------ margin trims
    async def trim_for_margin(self, day: str, needed_margin_dollars: float, reason: str = "dux_priority") -> int:
        """Section 5.3: Trim ZAB shares by `needed_margin_dollars / m` so Dux or overnight shorts get margin room."""
        active = self.journal.active_trade(day)
        if active is None or needed_margin_dollars <= 0:
            return 0
        sym = active["symbol"]
        rem = int(active.get("remaining_shares") or 0)
        if rem <= 0:
            return 0
        q = await self.broker.quote(sym)
        bid_px = q.get("bid") or q.get("price") or float(active.get("entry_px") or 0.0)
        if not (_f(bid_px) and bid_px > 0):
            return 0
        m_rate = self._margin_rate(sym)
        trim_dollars = float(needed_margin_dollars) / m_rate
        raw_sh = int(math.ceil(trim_dollars / float(bid_px)))
        sell_sh = await self._safe_sellable_zab_shares(sym, min(rem, raw_sh), trade=active)
        if sell_sh <= 0:
            return 0
        fill_px = float(bid_px) * (1.0 - 0.0003)
        if self.trading_enabled:
            # a real early exit of part of the position: booked for the shares that filled, at the real fill
            r = await self._sell(day, active, sell_sh, "limit", reason, ref_price=float(bid_px), order_ref="zb-trim")
            if r["filled"] <= 0:
                self._log("warn", "trim", f"trim of {sell_sh} {sym} for {reason} did not fill"
                                          + (f": {r['error']}" if r["error"] else ""))
                return 0
            sell_sh, fill_px, pnl = int(r["filled"]), float(r["avg_price"]), r["pnl"]
        else:
            pnl = self.journal.reduce_or_close_trade(int(active["id"]), sell_sh, fill_px, reason)
        self._log("info", "trim", f"trimmed {sell_sh}/{rem} {sym} @ ${fill_px:.2f} for {reason} (P&L ${pnl:+,.0f})")
        return sell_sh

    async def margin_in_use(self, day: str) -> float:
        """Margin ($) of the ZAB shares that can still be sold on request today: 0 when flat, in virtual mode, or once
        the closing order is working. ZAB is flat at the close, so the gap-short service sizes its closing shorts
        on the account's excess liquidity without this amount."""
        active = self.journal.active_trade(day)
        if active is None or not self.trading_enabled:
            return 0.0
        sym = active["symbol"]
        sh = await self._safe_sellable_zab_shares(sym, int(active.get("remaining_shares") or 0), trade=active)
        if sh <= 0:
            return 0.0
        q = await self.broker.quote(sym)
        px = q.get("bid") or q.get("price") or float(active.get("entry_px") or 0.0)
        return sh * float(px) * self._margin_rate(sym) if (_f(px) and px > 0) else 0.0

    def _effective_release_equity(self, physical_eq: float) -> float:
        """Use virtual stack equity in paper mode (matching broker._effective_whatif_equity) and physical equity live."""
        if getattr(self.cfg, "mode", "") != "paper":
            return physical_eq
        eq_fn = getattr(self.broker, "whatif_equity_fn", None)
        if callable(eq_fn):
            try:
                cand = float(eq_fn())
                if _f(cand) and 0.0 < cand < physical_eq:
                    return cand
            except Exception:
                pass
        return physical_eq

    async def release_for_short(self, day: str, symbol: str, shares: float, price: float) -> int:
        """Called by the gap-short service right before it sends a closing short through its pre-trade whatIf margin
        guard (15:45 ET): sell just enough ZAB shares that the short passes the guard's limits on the real account.

        need = account margin now + this short + the shorts already sent today (closing orders, not in the account's
        margin yet) - the guard's limit, for initial and for maintenance margin; the larger of the two is freed.
        Returns the ZAB shares sold (0 when ZAB is flat or nothing is needed)."""
        async with self.lock:
            if not self.trading_enabled or not getattr(self.cfg, "whatif_enabled", True):
                return 0
            if self.journal.active_trade(day) is None or not (_f(shares) and shares > 0 and _f(price) and price > 0):
                return 0
            tags = await self.broker.account_margin_tags()
            nlv, init, maint = tags.get("NetLiquidation"), tags.get("InitMarginReq"), tags.get("MaintMarginReq")
            if not (_f(nlv) and nlv > 0 and _f(init) and _f(maint)):
                return 0
            eq = self._effective_release_equity(float(nlv))
            la_init = tags.get("LookAheadInitMarginReq")
            eff_init = max(float(init), float(la_init)) if _f(la_init) else float(init)
            add_init = float(shares) * short_initial_per_share(float(price))
            add_maint = float(shares) * short_maintenance_per_share(float(price))
            if self.gap_service is not None:
                try:
                    for r in self.gap_service.journal.twin_rows(kinds=("pending",), day=day):
                        sh = abs(float(r.get("shares") or 0.0))
                        ppx = float(r.get("plan_price") or 0.0)
                        if r.get("symbol") != symbol and sh > 0 and ppx > 0:
                            add_init += sh * short_initial_per_share(ppx)
                            add_maint += sh * short_maintenance_per_share(ppx)
                except Exception as exc:
                    log.warning("zab release_for_short: gap plan unavailable (%s)", type(exc).__name__)
            need = max(eff_init + add_init - float(getattr(self.cfg, "whatif_max_init_pct", 0.85)) * eq,
                       float(maint) + add_maint - float(getattr(self.cfg, "whatif_max_maint_pct", 0.80)) * eq)
            if need <= 0:
                return 0
            return await self.trim_for_margin(day, need * 1.01, reason=f"gap_priority:{symbol}")

    async def release_for_combo(self, day: str, add_init: float, add_maint: float, symbols: str = "") -> int:
        """Called by ComboService right before its 15:46 ET BUY whatIf check and execution: sell just enough ZAB
        shares (which would otherwise exit MOC at 15:49) so Combo overnight BUYs pass the 85% init / 80% maint guard."""
        async with self.lock:
            if not self.trading_enabled or not getattr(self.cfg, "whatif_enabled", True):
                return 0
            if self.journal.active_trade(day) is None:
                return 0
            ai = max(0.0, float(add_init)) if _f(add_init) else 0.0
            am = max(0.0, float(add_maint)) if _f(add_maint) else 0.0
            if ai <= 0.0 and am <= 0.0:
                return 0
            tags = await self.broker.account_margin_tags()
            nlv, init, maint = tags.get("NetLiquidation"), tags.get("InitMarginReq"), tags.get("MaintMarginReq")
            if not (_f(nlv) and nlv > 0 and _f(init) and _f(maint)):
                return 0
            eq = self._effective_release_equity(float(nlv))
            la_init = tags.get("LookAheadInitMarginReq")
            regt_m = tags.get("RegTMargin")
            eff_init = max(float(x) for x in (init, la_init, regt_m) if _f(x))
            if self.gap_service is not None:
                try:
                    for r in self.gap_service.journal.twin_rows(kinds=("pending",), day=day):
                        sh = abs(float(r.get("shares") or 0.0))
                        ppx = float(r.get("plan_price") or 0.0)
                        if sh > 0 and ppx > 0:
                            ai += sh * short_initial_per_share(ppx)
                            am += sh * short_maintenance_per_share(ppx)
                except Exception as exc:
                    log.warning("zab release_for_combo: gap plan unavailable (%s)", type(exc).__name__)
            need_i = eff_init + ai - float(getattr(self.cfg, "whatif_max_init_pct", 0.85)) * eq
            need_m = float(maint) + am - float(getattr(self.cfg, "whatif_max_maint_pct", 0.80)) * eq
            # trim_for_margin converts dollars using the initial margin rate (~1.05x maintenance on 3x ETFs),
            # so scale maintenance shortfall by 1.05 to ensure enough shares are sold to clear the 80% maint cap.
            need = max(need_i, need_m * 1.05)
            if need <= 0:
                return 0
            tag = (symbols or "buys")[:40]
            return await self.trim_for_margin(day, need * 1.02, reason=f"combo_priority:{tag}")

    async def stage_preclose_trim(self, day: str) -> dict:
        """15:44 / 15:47 ET: Free just enough ZAB margin for tonight's Gap+D2 short entries and Combo overnight buys."""
        active = self.journal.active_trade(day)
        if active is None:
            return {"trimmed_shares": 0, "reason": "flat"}
        sym = active["symbol"]
        rem = int(active.get("remaining_shares") or 0)
        q = await self.broker.quote(sym)
        px = q.get("bid") or q.get("price") or float(active.get("entry_px") or 0.0)
        stack = await self.unified_stack_margin(include_zab=True, quotes_override={sym: q})

        # Estimate planned overnight short initial margin from Gap+D2 waiting/planned rows for today
        planned_sh_im = 0.0
        if self.gap_service is not None:
            try:
                for r in self.gap_service.journal.twin_rows(day=day, statuses=("waiting", "open")):
                    sh = abs(float(r.get("shares") or 0.0))
                    ppx = float(r.get("plan_price") or 0.0)
                    if sh > 0 and ppx > 0:
                        planned_sh_im += sh * short_initial_per_share(ppx)
            except Exception:
                pass

        plan = ZR.plan_short_room_trim(
            nlv=stack["nlv"],
            im_now_incl_zab=stack["init_margin"],
            planned_overnight_init_margin=planned_sh_im,
            margin_rate=self._margin_rate(sym),
            zab_shares=rem,
            zab_price=px,
            ib_accept_cap_init=self.z.ib_accept_cap_init,
        )
        if plan["trim_shares"] > 0:
            trimmed = await self.trim_for_margin(
                day,
                needed_margin_dollars=plan["trim_dollars"] * self._margin_rate(sym),
                reason=f"preclose_short_room ({plan['reason']})",
            )
            return {"trimmed_shares": trimmed, "reason": plan["reason"]}
        return {"trimmed_shares": 0, "reason": "sufficient margin room"}

    async def stage_moc_exit(self, day: str) -> dict:
        """15:49 ET (or 12:49 ET on 13:00 early close): Send MOC exit for all remaining ZAB shares."""
        active = self.journal.active_trade(day)
        if active is None:
            return {"status": "already_flat", "shares": 0}
        sym = active["symbol"]
        rem = int(active.get("remaining_shares") or 0)
        await self._close_active_position(day, active, reason="moc_close", use_moc=True)
        return {"status": "moc_sent", "symbol": sym, "shares": rem}

    async def stage_reconcile(self, day: str) -> dict:
        """16:18 ET: Book the real closing fills, check against the account that ZAB is flat, record today's QQQ
        checkpoint closes for tomorrow."""
        if self.trading_enabled:
            try:
                await self._sync_fills(day)
            except Exception as exc:
                log.warning("zab reconcile fills failed: %s", type(exc).__name__)
            # ZAB is intraday: after the close it must hold nothing, in its journal and in the account
            for tr in self.journal.open_trades():
                await self._force_close(day, tr, "still open after the close")
            await self._flat_check(day, "after the close")

        # Record today's completed QQQ 1-minute session into session_bars for tomorrow's 14-day lookback
        try:
            bars = await self.broker.minute_bars_today(self.z.signal_symbol)
            summ = ZR.extract_session_summary(bars, checkpoints=self.z.checkpoints)
            if summ is not None:
                self.journal.put_session_bar(day, summ["open_px"], summ["close_px"], summ["ck_closes"])
                # In virtual/shadow mode, update today's MOC exit trade to the exact 16:00 close price
                if not self.trading_enabled:
                    for tr in self.journal.trades(day=day):
                        if tr.get("exit_reason") == "moc_close":
                            pass
        except Exception as exc:
            self._log("warn", "reconcile", f"recording today's QQQ session bars failed: {type(exc).__name__}")

        day_trades = self.journal.trades(day=day)
        day_pnl = sum(float(t.get("realized_pnl") or 0.0) - float(t.get("commission") or 0.0) for t in day_trades)
        stack = await self.unified_stack_margin(include_zab=False)
        msg = f"ZAB day {day}: {len(day_trades)} trade(s), P&L ${day_pnl:+,.0f}, unified stack NLV ${stack['nlv']:,.0f}"
        issues = json.loads(self.journal.get(f"flat_issues:{day}", "[]") or "[]")
        if issues:
            msg += f"; POSITION CHECK, {len(issues)} forced close(s) / mismatch(es): " + " | ".join(issues)
        self._log("warn" if issues else "info", "summary", msg)
        return {"trades": len(day_trades), "day_pnl": round(day_pnl, 2), "nlv": round(stack["nlv"], 2),
                "position_issues": len(issues)}

    # ------------------------------------------------------------------------------------------------ 15s guard loop
    async def poll_margin_guard(self, day: str) -> dict:
        """Section 6 real-time margin and disconnect guard (polled every 15s during RTH)."""
        active = self.journal.active_trade(day)
        if (active is not None and self.trading_enabled
                and self.journal.working_sell_shares(int(active["id"])) >= int(active.get("remaining_shares") or 0)):
            active = None    # an exit order for every share is working (the MOC, 15:49 to the close): nothing to guard
        now_m = time.monotonic()

        # Kill switch on API / market-data disconnect > 60s
        lost_since = getattr(self.broker, "link_lost_since", None)
        if not self.broker.is_connected():
            if self._disconnect_since is None:
                self._disconnect_since = now_m
            lost_since = self._disconnect_since
        else:
            self._disconnect_since = None

        if lost_since is not None and (now_m - lost_since) > float(self.z.kill_on_disconnect_seconds):
            reason = f"API/data disconnected > {self.z.kill_on_disconnect_seconds}s"
            self._set_guard_halted(day, reason)
            if active is not None and self.broker.is_connected():
                await self._close_active_position(day, active, reason=f"guard_kill:{reason}", use_market=True)
            self._log("error", "guard", f"ZAB kill switch triggered: {reason}")
            return {"action": "KILL_DISCONNECT", "reason": reason}

        if active is None:
            self._margin_blind_since = None
            await self._puts_last_resort()
            return {"action": "FLAT"}

        sym = active["symbol"]
        rem = int(active.get("remaining_shares") or 0)
        q = await self.broker.quote(sym)
        px = q.get("bid") or q.get("price") or float(active.get("entry_px") or 0.0)
        stack = await self.unified_stack_margin(include_zab=True, quotes_override={sym: q})

        # The account's own margin figures cannot be read: the guard below would run on the bot's model alone and
        # would not see a change of IBKR's margin rates. After `margin_blind_eject_seconds` without a reading the
        # ZAB shares are sold (fail closed). Real orders only; a virtual book has no account to read.
        self._record_margin_stat(day, "guard", stack, active)
        if self.trading_enabled and not stack["account_ok"]:
            if self._margin_blind_since is None:
                self._margin_blind_since = now_m
                self._log("warn", "guard", f"account margin figures unreadable while ZAB holds {rem} {sym}")
            limit_s = int(self.z.margin_blind_eject_seconds)
            if limit_s > 0 and (now_m - self._margin_blind_since) >= limit_s:
                reason = f"account margin unreadable for {limit_s}s"
                self._set_guard_halted(day, reason)
                self._log("error", "guard", f"ZAB margin guard: {reason}: selling {rem} {sym} at market")
                await self._close_active_position(day, active, reason=f"guard_blind:{reason}", quotes={sym: q},
                                                  use_market=True)
                try:
                    await self.notifier.send("ZAB Margin Guard BLIND", f"{reason}: sold {rem} {sym} at market, "
                                                                       f"no new ZAB trade today", "high")
                except Exception as exc:
                    log.warning("zab blind-guard notification failed: %s", type(exc).__name__)
                self._margin_blind_since = None
                return {"action": "EJECT_BLIND", "reason": reason}
        else:
            self._margin_blind_since = None

        g = ZR.evaluate_margin_guard(
            nlv=stack["nlv"],
            maint_margin_req=stack["maint_margin"],
            excess_liquidity=stack["excess_liquidity"],
            lookahead_maint_req=stack["lookahead_maint"],
            margin_rate=self._margin_rate(sym),
            zab_shares=rem,
            zab_price=px,
            trim_above_maint=self.z.trim_above_maint,
            trim_to_maint=self.z.trim_to_maint,
            eject_above_maint=self.z.eject_above_maint,
            eject_excess_liq_pct=self.z.eject_excess_liq_pct,
            lookahead_block_maint=self.z.lookahead_block_maint,
        )
        if g["action"] == "EJECT_ALL":
            self._set_guard_halted(day, g["reason"])
            if self.trading_enabled:
                try:
                    await self.broker.cancel_zab_orders()
                except Exception:
                    pass
                await self._book_working_orders(day)     # cancelled orders no longer hold shares back
            await self._close_active_position(day, active, reason=f"guard_eject:{g['reason']}", quotes={sym: q},
                                              use_market=True)
            await self.notifier.send("ZAB Margin Guard EJECT", g["reason"], "high")
        elif g["action"] == "TRIM" and g["sell_shares"] > 0:
            sell_sh = await self._safe_sellable_zab_shares(sym, g["sell_shares"], trade=active)
            if sell_sh > 0:
                if self.trading_enabled:
                    await self._sell(day, active, sell_sh, "market", f"guard_trim:{g['reason']}", order_ref="zb-trim")
                else:
                    fill_px = float(px) * (1.0 - 0.0003)
                    self.journal.reduce_or_close_trade(int(active["id"]), sell_sh, fill_px,
                                                       f"guard_trim:{g['reason']}")
                self._log("warn", "guard", g["reason"])
        return g

    # ------------------------------------------------------------------------------------------------ broker stop
    def _resting_stop(self, trade_id: int) -> dict | None:
        """The stop order resting at IBKR for this trade, as written down when it was placed (None = none)."""
        raw = self.journal.get(f"broker_stop:{int(trade_id)}", "")
        if not raw:
            return None
        try:
            d = json.loads(raw)
        except ValueError:
            return None
        return d if d.get("order_id") else None

    async def _place_resting_stop(self, day: str, trade: dict | None) -> None:
        """Put a SELL stop for the trade's shares at IBKR, `zab.broker_stop_pct` below its entry price. It is what
        protects the shares when the bot is not running or not connected. One per trade; never while another sell
        order of the trade is working (the MOC); a refused order is retried at most once a minute."""
        pct = float(self.z.broker_stop_pct)
        if pct <= 0 or not self.trading_enabled or not hasattr(self.broker, "place_stop_sell"):
            return
        if trade is None or trade.get("status") != "open" or trade.get("day") != day:
            return
        tid, sym, rem = int(trade["id"]), trade["symbol"], int(trade.get("remaining_shares") or 0)
        entry_px = float(trade.get("entry_px") or 0.0)
        if (rem <= 0 or entry_px <= 0 or self._resting_stop(tid) is not None
                or self.journal.working_sell_shares(tid) > 0 or not self._market_open()):
            return
        if time.monotonic() - self._last_stop_try.get(tid, float("-inf")) < 60.0:
            return
        self._last_stop_try[tid] = time.monotonic()
        qty = await self._safe_sellable_zab_shares(sym, rem, trade=trade)
        if qty <= 0:
            return
        stop = math.floor(entry_px * (1.0 - pct) * 100.0 + 1e-9) / 100.0
        try:
            res = await self.broker.place_stop_sell(sym, qty, stop, order_ref="zb-stop")
        except Exception as exc:
            head = f"broker stop for ZAB trade #{tid} could not be placed"
            await self._flag(day, "warn", f"{head} ({type(exc).__name__}: {exc}); the bot's own 5-minute stop still "
                                          f"runs, but nothing protects the shares if the bot goes down"[:300], once=head)
            return
        self.journal.set(f"broker_stop:{tid}", json.dumps({"order_id": int(res["order_id"]), "qty": int(qty),
                                                           "stop": float(res.get("stop_price") or stop), "day": day}))
        self._log("info", "stop", f"broker stop placed: SELL {qty} {sym} STP ${stop:.2f} "
                                  f"({pct:.0%} below entry ${entry_px:.2f}, orderId={res['order_id']})")

    async def _settle_resting_stop(self, day: str, trade: dict, cancel: bool) -> bool:
        """Book what the trade's resting stop has filled; with `cancel`, take it off the book at IBKR first.

        Returns False only when a cancel was asked for and the order may still be working: the caller must then
        not send another sell order for the same shares (two sells would sell them twice)."""
        rs = self._resting_stop(int(trade["id"]))
        if rs is None:
            return True
        oid, key = int(rs["order_id"]), f"broker_stop:{int(trade['id'])}"
        gone = True
        if cancel:
            try:
                gone = bool(await self.broker.cancel_order(oid))
            except Exception as exc:
                gone = False
                log.warning("zab broker stop cancel failed: %s", type(exc).__name__)
        try:
            prog = await self.broker.order_progress(oid)
        except Exception as exc:
            log.warning("zab broker stop progress failed: %s", type(exc).__name__)
            return gone if cancel else True
        oday = rs.get("day") or day
        if float(prog.get("filled") or 0.0) > 0:
            if self.journal.order(oday, oid) is None:
                self.journal.add_order(oday, oid, int(trade["id"]), trade["symbol"], "SELL", "zb-stop",
                                       f"broker_stop:${float(rs.get('stop') or 0.0):.2f}", int(rs["qty"]), closing=True)
            sh, px, pnl, _ = await self._book_order(self.journal.order(oday, oid))
            if sh > 0:
                self._set_guard_halted(day, "the stop order at IBKR fired")       # no new ZAB trade today
                await self._flag(day, "error", f"BROKER STOP: IBKR sold {sh} {trade['symbol']} @ ${px:.2f} (stop "
                                               f"${float(rs.get('stop') or 0.0):.2f}, trade #{trade['id']}): "
                                               f"P&L ${pnl:+,.0f}; no new ZAB trade today")
        working = bool(prog.get("working"))
        if not working:
            self.journal.set(key, "")
        return (gone and not working) if cancel else True

    async def _watch_resting_stop(self, day: str) -> None:
        """Every loop: book a stop that fired at IBKR, and make sure today's open trade has its stop resting."""
        if not self.trading_enabled or float(self.z.broker_stop_pct) <= 0:
            return
        for tr in self.journal.open_trades():
            if self._resting_stop(int(tr["id"])) is not None:
                await self._settle_resting_stop(day, tr, cancel=False)
        active = self.journal.active_trade(day)
        if active is not None:
            await self._place_resting_stop(day, active)

    # ------------------------------------------------------------------------------------------------ margin statistics
    def _record_margin_stat(self, day: str, context: str, stack: dict, active: dict | None = None,
                            force: bool = False) -> None:
        """One line of statistics: IBKR's own margin figures next to the bot's estimate, to check on real trading
        that the bot sees the account's margin as IBKR does. Real orders only; at most one line a minute unless
        `force`. Read-only: no decision uses this file. Never raises."""
        try:
            if not (self.trading_enabled and bool(getattr(self.z, "record_margin_stats", True))):
                return
            if not force and (time.monotonic() - self._last_margin_stat) < 60.0:
                return
            self._last_margin_stat = time.monotonic()
            acct = stack.get("account") or {}
            nlv = float(stack["nlv"])
            a_nlv, a_mm, a_im = acct.get("NetLiquidation"), acct.get("MaintMarginReq"), acct.get("InitMarginReq")
            row = {
                "ts": self.broker.now().isoformat(), "day": day, "context": context,
                "account_ok": bool(stack.get("account_ok")),
                "bot_nlv": round(nlv, 2), "bot_maint_model": round(float(stack.get("model_maint") or 0.0), 2),
                "bot_maint_used": round(float(stack["maint_margin"]), 2), "bot_init": round(float(stack["init_margin"]), 2),
                "bot_maint_model_pct": round(float(stack.get("model_maint") or 0.0) / nlv, 5),
                "bot_maint_used_pct": round(float(stack["maint_margin"]) / nlv, 5),
                "acct_nlv": a_nlv, "acct_maint": a_mm, "acct_init": a_im, "acct_excess": acct.get("ExcessLiquidity"),
                "acct_lookahead_maint": acct.get("LookAheadMaintMarginReq"),
                "acct_lookahead_init": acct.get("LookAheadInitMarginReq"),
                "acct_maint_pct": round(float(a_mm) / float(a_nlv), 5) if (_f(a_nlv) and a_nlv > 0 and _f(a_mm)) else None,
                "acct_init_pct": round(float(a_im) / float(a_nlv), 5) if (_f(a_nlv) and a_nlv > 0 and _f(a_im)) else None,
                "zab_symbol": active["symbol"] if active else None,
                "zab_shares": int(active.get("remaining_shares") or 0) if active else 0,
                "zab_entry_px": float(active.get("entry_px") or 0.0) if active else None,
                "zab_margin_rate": self._margin_rate(active["symbol"]) if active else None,
                "zab_init_model": round(float(stack.get("zab_im") or 0.0), 2),
            }
            path = self.cfg.data_path / f"zab-margin-{self.cfg.mode}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as fh:
                fh.write(json.dumps(row) + "\n")
        except Exception as exc:
            log.warning("zab margin statistics not written: %s", type(exc).__name__)

    # ------------------------------------------------------------------------------------------------ disaster stop
    async def poll_disaster_stop(self, day: str) -> dict:
        """Between the half-hour checkpoints (every `zab.disaster_stop_check_minutes`): if the 3x fund ZAB holds is
        `zab.disaster_stop_pct` or more below the trade's entry price, sell all of it at market and take no new ZAB
        trade today. The same rule as rebacktest/zab_stop.py (10% stop, 5-minute check, no re-entry).

        The price is the mid of bid and ask, else the last trade; yesterday's close is never used. With no price the
        stop cannot judge: nothing is sold and a warning is logged."""
        stop_pct = float(self.z.disaster_stop_pct)
        if stop_pct <= 0:
            return {"action": "OFF"}
        active = self.journal.active_trade(day)
        if active is None:
            return {"action": "FLAT"}
        rem = int(active.get("remaining_shares") or 0)
        if rem <= 0:
            return {"action": "FLAT"}
        if self.trading_enabled and self.journal.working_sell_shares(int(active["id"])) >= rem:
            return {"action": "EXIT_WORKING"}     # an exit order for every share is already at the exchange
        sym = active["symbol"]
        entry_px = float(active.get("entry_px") or 0.0)
        q: dict = {}
        try:
            q = await self.broker.quote(sym) or {}
        except Exception as exc:
            log.warning("zab disaster stop: quote %s failed (%s)", sym, type(exc).__name__)
        bid, ask, last = q.get("bid"), q.get("ask"), q.get("last")
        if _f(bid) and _f(ask) and bid > 0 and ask >= bid:
            px = (float(bid) + float(ask)) / 2.0
        elif _f(last) and last > 0:
            px = float(last)
        else:
            px = None
        if px is None or entry_px <= 0:
            self._log("warn", "stop", f"disaster stop could not be checked: no price for {sym} "
                                      f"(holding {rem} sh, entry ${entry_px:.2f})")
            return {"action": "NO_PRICE"}
        ev = ZR.evaluate_disaster_stop(entry_px, px, stop_pct)
        if not ev["hit"]:
            return {"action": "HOLD", "loss": ev["loss"]}
        reason = f"disaster stop: {sym} {ev['reason']}"
        self._set_guard_halted(day, reason)       # no new ZAB entry for the rest of the day
        self._log("error", "stop", f"{reason}: selling {rem} {sym} at market, no new ZAB trade today")
        pnl = await self._close_active_position(day, active, reason=f"disaster_stop:{ev['reason']}",
                                                quotes={sym: q}, use_market=True)
        try:
            await self.notifier.send("ZAB disaster stop", f"{reason}. Sold {rem} {sym} at market, P&L ${pnl:+,.0f}. "
                                                          f"No new ZAB trade today.", "high")
        except Exception as exc:
            log.warning("zab disaster-stop notification failed: %s", type(exc).__name__)
        return {"action": "STOP", "loss": ev["loss"], "shares": rem, "pnl": pnl}

    async def _puts_last_resort(self) -> None:
        """ZAB is flat (never open, or already trimmed / ejected). If maintenance is still over the trim line, ask
        the Put Ladder for a last-resort sale. It sells only when the puts' bid value is material; on a normal day
        they are worth ~0.2% of NLV and stay untouched. Checked at most once a minute; never raises."""
        ps = self.put_service
        if ps is None or (time.monotonic() - self._last_puts_poll) < 60.0:
            return
        self._last_puts_poll = time.monotonic()
        try:
            if not ps.has_open_batches():
                return
            stack = await self.unified_stack_margin(include_zab=False)
            nlv, mm = float(stack["nlv"]), float(stack["maint_margin"])
            ex = stack.get("excess_liquidity")
            ex_floor = float(self.z.eject_excess_liq_pct) * nlv
            if not (mm > float(self.z.trim_above_maint) * nlv or (_f(ex) and ex < ex_floor)):
                return
            # selling $X of puts adds $X of cash: maint / (NLV + X) <= trim_to_maint, and excess back above its floor
            needed = max(mm / float(self.z.trim_to_maint) - nlv, (ex_floor - float(ex)) if _f(ex) else 0.0)
            res = await ps.emergency_sale(needed, nlv, reason=f"maintenance {mm / nlv:.1%} of NLV with ZAB flat")
            if res.get("action") not in ("NONE", "WORKING"):
                self._log("warn", "guard", f"put ladder last resort: {res.get('action')} ({res.get('reason', '')})")
        except Exception as exc:
            log.warning("zab put-ladder last-resort check failed: %s", type(exc).__name__)

    # ------------------------------------------------------------------------------------------------ schedule & loop
    def _schedule(self, d: date) -> list[tuple[str, datetime, datetime]]:
        close = mc.close_time(d)
        close_min = close.hour * 60 + close.minute
        active_cks, _ = ZR.active_checkpoints_for_close(close_min, self.z.checkpoints, self.z.no_entry_at)

        day_start = close.replace(hour=9, minute=25, second=0, microsecond=0)
        stages: list[tuple[str, datetime, datetime]] = [
            ("morning", day_start, close),
        ]
        for ck in active_cks:
            h, m = (int(x) for x in ck.split(":"))
            # Run 12 seconds after the half-hour so the prior 1-min bar is finalized and Dux 10:00 has gone first
            st = close.replace(hour=h, minute=m, second=12, microsecond=0)
            stages.append((f"ckpt:{ck}", st, st + timedelta(minutes=4)))

        trim_t = close - timedelta(minutes=int(self.z.trim_before_close_minutes))
        moc_t = close - timedelta(minutes=int(self.z.moc_exit_minutes_before_close))
        rec_t = close + timedelta(minutes=int(self.z.reconcile_minutes_after_close))
        stages.append(("preclose_trim", trim_t, moc_t - timedelta(seconds=15)))
        stages.append(("moc_exit", moc_t, close - timedelta(seconds=30)))
        stages.append(("reconcile", rec_t, close + timedelta(hours=4)))
        return stages

    def status(self) -> dict:
        today = _iso(self.broker.today())
        active = self.journal.active_trade(today)
        if active is not None:
            active = dict(active)
            rs = self._resting_stop(int(active["id"]))
            if rs and _f(rs.get("stop")):
                active["stop_px"] = float(rs["stop"])
            try:
                ib = getattr(self.broker, "ib", None)
                if ib is not None and ib.isConnected():
                    acct = getattr(self.broker, "account_id", "") or ""
                    for it in (ib.portfolio(acct) if acct else ib.portfolio()):
                        if getattr(it.contract, "secType", "") == "STK" and it.contract.symbol == active["symbol"]:
                            mk = float(it.marketPrice or 0.0)
                            epx = float(active.get("entry_px") or 0.0)
                            rem = float(active.get("remaining_shares") or 0.0)
                            if _f(mk) and mk > 0 and epx > 0 and rem > 0:
                                active["mark_px"] = mk
                                active["open_pnl"] = rem * (mk - epx)
                                active["open_pnl_pct"] = (mk - epx) / epx * 100.0
                            break
            except Exception:
                pass
        return {
            "enabled": bool(self.z.enabled),
            "trading": self.trading_enabled,
            "state": self.state,
            "paused": self.paused,
            "problem": self.problem,
            "guard_halted": self._guard_halted(today),
            "active_trade": active,
            "checkpoints_today": self.journal.checkpoints(today),
            "trades_today": self.journal.trades(day=today),
        }

    async def tick(self) -> list[str]:
        now = self.broker.now()
        d = now.date()
        if not mc.is_trading_day(d):
            return []
        day = _iso(d)
        ran: list[str] = []

        # Book the fills of ZAB sell orders still working at the exchange as soon as they are known (the MOC:
        # right after the close), so the ledger every sleeve sizes on holds the real fill
        if self.trading_enabled and self.journal.orders(status="working"):
            async with self.lock:
                await self._book_working_orders(day)

        # The stop order resting at IBKR: book it when it fired, keep one in place while ZAB holds shares
        if self.trading_enabled and float(self.z.broker_stop_pct) > 0:
            async with self.lock:
                await self._watch_resting_stop(day)

        # Poll 15s margin guard during RTH (09:30..16:00 ET)
        open_t = now.replace(hour=9, minute=30, second=0, microsecond=0)
        close_t = mc.close_time(d)
        if open_t <= now <= close_t and (time.monotonic() - self._last_guard_poll) >= float(self.z.guard_poll_seconds):
            self._last_guard_poll = time.monotonic()
            async with self.lock:
                await self.poll_margin_guard(day)

        # Disaster stop: once on every 5-minute mark between the half-hour checkpoints
        if float(self.z.disaster_stop_pct) > 0 and open_t <= now < close_t:
            slot = ZR.disaster_stop_slot(now.hour * 60 + now.minute, int(self.z.disaster_stop_check_minutes),
                                         close_t.hour * 60 + close_t.minute, self.z.checkpoints)
            if slot is not None and (day, slot) != self._last_stop_slot:
                self._last_stop_slot = (day, slot)
                async with self.lock:
                    await self.poll_disaster_stop(day)

        for stage, start, end in self._schedule(d):
            if start <= now <= end and not self._done(stage, day):
                async with self.lock:
                    if self._done(stage, day):
                        continue
                    self.state = stage
                    if stage == "morning":
                        await self.stage_morning(day)
                    elif stage.startswith("ckpt:"):
                        await self.stage_checkpoint(day, stage.split(":", 1)[1])
                    elif stage == "preclose_trim":
                        await self.stage_preclose_trim(day)
                    elif stage == "moc_exit":
                        await self.stage_moc_exit(day)
                    elif stage == "reconcile":
                        await self.stage_reconcile(day)
                    self._mark(stage, day)
                    ran.append(stage)
                    self.state = "idle"
        return ran

    async def run(self) -> None:
        self._log("info", "start", f"ZAB service starting (mode={self.cfg.mode}, orders={'on' if self.trading_enabled else 'virtual'})")
        while not self._stop.is_set():
            try:
                if not self.broker.is_connected():
                    await self.broker.connect()
                await self.tick()
                self.problem = ""
            except Exception as exc:
                self.problem = f"{type(exc).__name__}: {exc}"[:200]
                log.warning("zab loop error: %s", self.problem)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
