"""Dux intraday setups as a service next to the gap-short bot: GAP (gap-up short at 10:00) and FRD (First Red Day).

Daily timeline (ET, trading days only; each stage runs once and is remembered in the Dux journal):
  09:20  premarket  (premarket_time) scanner + watch list -> pre-market gap / volume / borrow
  09:31  open       leftover Dux shorts from earlier days are covered; FRD: yesterday's climax plans are checked
                    against today's open and shorted right away; 9:30 open from 1-minute bars -> GAP universe rules
  10:00  entry      (entry_time) GAP shorts at market with a stop = min(high-of-day x1.02, entry x1.25)
  15:44  exit       cancel Dux stops and cover what is left at market (so no Dux order sits in the closing auction
                    next to the gap-short bot's closing orders)
  16:12  reconcile  book fills, replay the day's 1-minute bars through every research variant (shadow book),
                    find tomorrow's FRD candidates (climax day + dollar block); anything still short gets an OPG cover

Orders are real only when `dux.trade = true` and the bot runs in paper/live mode; otherwise each trade is
recorded as a virtual trade with model fills. Every decision is written to the trace table rule by rule, with
snapshots of the data it used, so any decision can be replayed. Shares one $100k ledger with the gap-short
service (sizing uses its equity; the gap-short equity includes Dux realized P&L).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import asdict
from datetime import datetime, timedelta

from . import market_calendar as mc
from ..sizing import short_initial_per_share
from .broker import Bar
from .dux_broker import DUX_ENTRY_REFS, DUX_REFS
from .dux_journal import DuxJournal
from .dux_rules import (EXPECTED_NET, LIVE_GAP_VARIANT, SETUP_FRD, SETUP_GAP, FrdRules, GapRules, MinuteBar,
                        Trace, eval_frd_climax, eval_gap_open, frd_entry_plan, gap_entry_plan, simulate_variants)

log = logging.getLogger(__name__)

LIVE_FRD_VARIANT = "F1_0931"     # FRD shorts at market right after the 9:30 open is known
STAGES = ("premarket", "open", "entry", "exit", "reconcile")
WATCH_DAYS = 10                  # keep symbols on the FRD watch list this many trading days after a big move
HEARTBEAT_EVERY_S = 300


def _f(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def _bars_payload(bars: list) -> list:
    return [[b.minute, b.open, b.high, b.low, b.close, b.volume] for b in bars]


class DuxService:
    strategy_id = "dux"
    strategy_name = "Dux intraday: Gap-up short + First Red Day"
    EXIT_SETTLE_S = 2.0      # wait after cancelling a stop before sizing the cover

    def __init__(self, cfg, broker, journal: DuxJournal, notifier, peer=None, zab_peer=None):
        self.cfg = cfg
        self.d = cfg.dux
        self.broker = broker
        self.journal = journal
        self.notifier = notifier
        self.peer = peer                        # the gap-short BotService (ledger, pause flag, overnight shorts)
        self.zab_peer = zab_peer                # optional ZabService: Dux gets priority over ZAB margin intraday
        self.gap_rules = GapRules(min_gap=self.d.gap_min, min_open=self.d.min_price,
                                  max_prev_close=self.d.max_prev_close, max_dv50=self.d.max_dv50)
        self.frd_rules = FrdRules()
        self.lock = asyncio.Lock()
        self.state = "starting"
        self.problem = ""
        self._stop = asyncio.Event()
        self._last_heartbeat = 0.0

    # ------------------------------------------------------------------------------------------------ helpers
    @property
    def trading_enabled(self) -> bool:
        return bool(self.d.trade) and self.cfg.mode in ("paper", "live")

    @property
    def paused(self) -> bool:
        return self.journal.get("paused", "0") == "1" or bool(self.peer is not None and self.peer.paused)

    def stop(self) -> None:
        self._stop.set()

    def _log(self, level: str, kind: str, message: str) -> None:
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(message)
        self.journal.event(level, kind, message)

    def _done(self, stage: str, day: str) -> bool:
        return self.journal.get(f"done:{stage}", "") == day

    def _mark(self, stage: str, day: str) -> None:
        self.journal.set(f"done:{stage}", day)

    def _watchlist(self) -> dict:
        try:
            return json.loads(self.journal.get("watchlist", "{}") or "{}")
        except ValueError:
            return {}

    def _watch_add(self, symbols, day: str) -> None:
        w = self._watchlist()
        for s in symbols:
            w[s] = day
        keep = {}
        for s, d in w.items():
            try:
                if self.broker.trading_days_between(d, day) <= WATCH_DAYS:
                    keep[s] = d
            except Exception:
                continue
        self.journal.set("watchlist", json.dumps(keep))

    async def _daily(self, symbol: str, today: str, days: int = 60) -> tuple[list, Bar | None]:
        """(completed daily bars before today, today's bar if the history already has one)."""
        bars = await self.broker.daily_bars(symbol, days=days)
        prior = [b for b in bars if b.day[:10] < today]
        cur = next((b for b in bars if b.day[:10] == today), None)
        return prior, cur

    async def _borrow(self, day: str, setup: str, symbol: str, stage: str, prior: list) -> dict:
        """Shortable shares + fee snapshot (kept in the trace and snapshots)."""
        placeholder = Bar(day, math.nan, math.nan, math.nan, math.nan, 0.0)
        try:
            if stage == "entry" and hasattr(self.broker, "refresh_borrow"):
                self.broker.refresh_borrow(force=False)
            setattr(self.broker, "_borrow_stage", f"dux_{stage}")
            q = await self.broker.borrow_check(symbol, prior + [placeholder])
        except Exception as exc:
            q = {"shortable": False, "available": 0.0, "fee": None, "split_flag": False,
                 "error": f"{type(exc).__name__}: {exc}"[:160]}
        self.journal.snap(day, setup, symbol, f"borrow@{stage}", q)
        self.journal.trace(day, setup, symbol, stage, [
            {"rule": "shortable_shares", "value": q.get("available"), "threshold": None, "passed": None,
             "note": q.get("error") or q.get("data_mode", "")},
            {"rule": "borrow_fee_annual", "value": q.get("fee"), "threshold": None, "passed": None, "note": ""}])
        return q

    async def _ledger(self) -> tuple[float, float]:
        """(equity of the shared $100k ledger, excess liquidity available to it)."""
        raw = await self.broker.account()
        shorts = [p for p in await self.broker.positions() if p.shares < 0]
        if self.peer is not None:
            acct, _ = self.peer._strategy_account_and_shorts(raw, shorts)
            return acct.net_liquidation, acct.excess_liquidity
        return raw.net_liquidation, raw.excess_liquidity

    def _peer_overnight(self) -> set:
        if self.peer is None:
            return set()
        try:
            return {t["symbol"] for t in self.peer.journal.open_trades()}
        except Exception:
            return set()

    def _eff_gross_cap(self) -> float:
        sz = getattr(self.cfg, "sizing", None)
        g = float(getattr(sz, "max_gross_pct", 0.0) or 0.0) if sz is not None else 0.0
        return min(float(self.d.max_gross_pct), g) if g > 0 else float(self.d.max_gross_pct)

    def _peer_overnight_notional(self, positions: list | None = None) -> float:
        """Open overnight short notional ($) held by the peer gap-short service."""
        if self.peer is None:
            return 0.0
        try:
            open_tr = self.peer.journal.open_trades()
        except Exception:
            return 0.0
        if not open_tr:
            return 0.0
        by_sym = {p.symbol: p for p in (positions or []) if getattr(p, "shares", 0) < 0}
        tot = 0.0
        for tr in open_tr:
            sym = tr.get("symbol")
            p = by_sym.get(sym)
            if p is not None:
                px = p.market_price if _f(p.market_price) and p.market_price > 0 else p.avg_cost
                if _f(px) and px > 0:
                    tot += abs(p.shares) * px
                    continue
            n = tr.get("notional")
            if _f(n) and n > 0:
                tot += abs(float(n))
            elif _f(tr.get("shares")) and _f(tr.get("entry_price")):
                tot += abs(float(tr["shares"]) * float(tr["entry_price"]))
        return tot

    def _gross_today(self, day: str) -> float:
        """Notional of every live Dux short taken today (stopped-out ones too, as in the research portfolio)."""
        return sum(abs(t["notional"] or 0.0) for t in self.journal.trades(
            day=day, statuses=("pending", "open", "closed"), kind="live"))

    async def _size(self, day: str, setup: str, symbol: str, frac: float, price: float, liq_dollars: float,
                    borrow: dict, stage: str) -> tuple[float, float, str, Trace]:
        """Shares to short and why. Caps: size %, liquidity, shortable shares, margin, total short exposure."""
        t = Trace()
        nlv, excess = await self._ledger()
        t.info("ledger_equity", nlv)
        want = frac * nlv if _f(nlv) else 0.0
        notional, capped = want, "none"
        t.info("target_notional", want, f"{frac:.0%} of the ledger")
        liq = self.d.liquidity_cap_pct * liq_dollars if _f(liq_dollars) else 0.0
        if notional > liq:
            notional, capped = liq, "liquidity"
        t.info("liquidity_cap", liq, f"{self.d.liquidity_cap_pct:.1%} of the dollar volume known at entry")
        avail = float(borrow.get("available") or 0.0)
        if _f(price) and price > 0 and notional > avail * price:
            notional, capped = avail * price, "shortable shares"
        if _f(excess) and _f(price) and price > 0:
            per_dollar = short_initial_per_share(price) / price      # Reg T initial requirement per $ shorted
            margin_room = max(0.0, 0.8 * excess) / per_dollar
            if notional > margin_room and self.zab_peer is not None:
                needed_margin = (notional - margin_room) * per_dollar
                try:
                    trimmed = await self.zab_peer.trim_for_margin(day, needed_margin, reason=f"dux_priority:{symbol}")
                    if trimmed > 0:
                        nlv, excess = await self._ledger()
                        margin_room = max(0.0, 0.8 * excess) / per_dollar
                except Exception as exc:
                    log.warning("dux priority ZAB trim failed: %s", type(exc).__name__)
            if notional > margin_room:
                notional, capped = margin_room, "margin"
            t.info("margin_room", margin_room)
        eff_cap = self._eff_gross_cap()
        peer_open = self._peer_overnight_notional(await self.broker.positions())
        room = max(0.0, eff_cap * nlv - self._gross_today(day) - peer_open) if _f(nlv) else 0.0
        if notional > room:
            notional, capped = room, "Dux total exposure"
        t.info("dux_exposure_room", room,
               f"{eff_cap:.0%} of the ledger minus today's Dux shorts and overnight Gap/D2 shorts (${peer_open:,.0f})")
        shares = float(int(notional / price)) if _f(price) and price > 0 else 0.0
        t.check("size", shares * price if _f(price) else 0.0, ">= $100", shares * (price or 0) >= 100.0,
                f"capped by {capped}")
        self.journal.trace(day, setup, symbol, stage, t.rows)
        return shares, shares * price if _f(price) else 0.0, capped, t

    async def _open_trade(self, day: str, setup: str, variant: str, symbol: str, price: float, stop: float,
                          frac: float, liq_dollars: float, borrow: dict, stage: str, force_virtual: str = "") -> None:
        if any(t["symbol"] == symbol for t in self.journal.trades(day=day)):
            self.journal.trace(day, setup, symbol, stage, [{"rule": "one_dux_trade_per_symbol", "value": True,
                                                            "threshold": "no other Dux trade in this symbol today",
                                                            "passed": False, "note": ""}])
            self.journal.candidate(day, setup, symbol, "skipped", "already a Dux trade in this symbol today")
            return
        if symbol in self._peer_overnight():
            self.journal.trace(day, setup, symbol, stage, [{"rule": "no_overnight_bot_short", "value": True,
                                                            "threshold": "symbol not held by the gap-short bot",
                                                            "passed": False, "note": "avoid mixing positions"}])
            self.journal.candidate(day, setup, symbol, "skipped", "gap-short bot holds this symbol overnight")
            return
        if not borrow.get("shortable") and self.trading_enabled and not force_virtual:
            nlv, _ = await self._ledger()
            v_shares = float(int(frac * nlv / price)) if _f(nlv) and _f(price) and price > 0 else 0.0
            self.journal.candidate(day, setup, symbol, "skipped", "no shares to borrow")
            self.journal.add_trade(day, setup, symbol, variant, "virtual", v_shares, v_shares * price, frac, "no borrow",
                                   stop, price, note="no shares to borrow (tracked virtually)")
            self._log("info", "skip", f"[{setup}] {symbol}: no shares to borrow")
            return
        shares, notional, capped, _ = await self._size(day, setup, symbol, frac, price, liq_dollars, borrow, stage)
        live = self.trading_enabled and not self.paused and not force_virtual and shares > 0 and notional >= 100.0
        if not live:
            why = (force_virtual or ("paused" if self.paused else "trading off" if not self.trading_enabled
                                     else f"size too small ({capped})"))
            base = float(self.cfg.initial_capital) if _f(getattr(self.cfg, "initial_capital", None)) else 100_000.0
            v_shares = shares if shares > 0 else (float(int(frac * base / price)) if price > 0 else 0.0)
            self.journal.add_trade(day, setup, symbol, variant, "virtual", v_shares, v_shares * price, frac, capped,
                                   stop, price, note=why)
            self.journal.candidate(day, setup, symbol, "virtual", why)
            self._log("info", "shadow", f"[{setup}] Would short {v_shares:,.0f} {symbol} near {price:.4g}, "
                                        f"stop {stop:.4g} ({why})")
            return
        tid = self.journal.add_trade(day, setup, symbol, variant, "live", shares, notional, frac, capped, stop, price)
        try:
            await self.broker.place_short_with_stop(symbol, shares, stop)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"[:200]
            self.journal.update_trade(tid, status="missed", note=f"order rejected: {err}")
            self.journal.candidate(day, setup, symbol, "rejected", err)
            self._log("error", "order", f"[{setup}] Short {symbol} failed: {err}")
            await self.notifier.send(f"Dux short failed: {symbol}", err, "high")
            return
        self.journal.candidate(day, setup, symbol, "ordered", f"{shares:,.0f} sh, stop {stop:.4g}, capped by {capped}")
        self._log("info", "order", f"[{setup}] Short {shares:,.0f} {symbol} at market (~{price:.4g}), stop {stop:.4g}, "
                                   f"{notional:,.0f}$ ({capped})")
        await self.notifier.send(f"Dux short {symbol} ({setup})", f"{shares:,.0f} sh ~{price:.4g}, stop {stop:.4g}")

    # ------------------------------------------------------------------------------------------------ stages
    async def _cancel_all_preborrow(self) -> float:
        """Cancel any working dx-preborrow orders; never raises."""
        if not self.trading_enabled or not hasattr(self.broker, "cancel_preborrow_orders"):
            return 0.0
        try:
            return float(await self.broker.cancel_preborrow_orders(None, ref="dx-preborrow") or 0.0)
        except Exception as exc:
            log.warning("dux cancel_preborrow_orders failed: %s", type(exc).__name__)
            return 0.0

    async def _try_preborrow_gap(self, day: str, sym: str, ref_px: float, high_px: float, liq_dollars: float,
                                 borrow: dict, stage: str) -> float:
        """Lock shortable shares for a qualifying GAP candidate via a high-limit DAY order (`dx-preborrow`) until 10:00 ET."""
        if (not self.trading_enabled or self.paused or not getattr(self.d, "preborrow", True)
                or not hasattr(self.broker, "place_preborrow_lock") or not hasattr(self.broker, "preborrow_orders")):
            return 0.0
        if sym in self._peer_overnight() or any(t["symbol"] == sym for t in self.journal.trades(day=day)):
            return 0.0
        if borrow.get("split_flag") or not borrow.get("shortable") or (borrow.get("available") or 0) <= 0:
            return 0.0
        fee = borrow.get("fee")
        max_fee = getattr(self.cfg, "max_borrow_annual", 3.0)
        if fee is not None and fee > max_fee:
            return 0.0
        existing = await self.broker.preborrow_orders("dx-preborrow")
        if sym in existing:
            cur_lmt = existing[sym].limit_price
            if cur_lmt is not None and max(high_px, ref_px) >= cur_lmt * 0.70:
                old_qty = existing[sym].quantity
                await self.broker.cancel_preborrow_orders(sym, ref="dx-preborrow")
                info = await self.broker.place_preborrow_lock(sym, old_qty, max(high_px * 3.0, ref_px * 3.5, 1.0),
                                                              ref="dx-preborrow")
                if info.quantity > 0:
                    self._log("info", "preborrow", f"[GAP] Raised preborrow limit on {sym} ({info.quantity:,.0f} sh) to {info.limit_price:.2f}")
                return float(info.quantity)
            return float(existing[sym].quantity)
        nlv, excess = await self._ledger()
        if not (_f(nlv) and nlv > 0 and _f(ref_px) and ref_px > 0):
            return 0.0
        want = self.d.gap_size_pct * nlv
        est_liq = self.d.liquidity_cap_pct * max(liq_dollars if _f(liq_dollars) else 0.0, 20_000_000.0)
        avail = float(borrow.get("available") or 0.0)
        eff_cap = self._eff_gross_cap()
        peer_open = self._peer_overnight_notional(await self.broker.positions())
        notional = min(want, est_liq, avail * ref_px,
                       max(0.0, eff_cap * nlv - self._gross_today(day) - peer_open))
        if _f(excess):
            per_dollar = short_initial_per_share(ref_px) / ref_px
            notional = min(notional, max(0.0, 0.8 * excess) / per_dollar)
        shares = float(int(notional / ref_px))
        if shares <= 0 or shares * ref_px < 100.0:
            return 0.0
        high_lmt = max(high_px * 3.0, ref_px * 3.5, 1.0)
        try:
            info = await self.broker.place_preborrow_lock(sym, shares, high_lmt, ref="dx-preborrow")
            if info.quantity <= 0:
                return 0.0
            self._log("info", "preborrow",
                      f"[GAP] Locked {info.quantity:,.0f} sh of {sym} at {stage} (avail {avail:,.0f}) via DAY LMT @ {info.limit_price:.2f}")
            return float(info.quantity)
        except Exception as exc:
            self._log("warn", "preborrow", f"[GAP] Preborrow lock {sym} at {stage} failed: {type(exc).__name__}: {str(exc)[:120]}")
            return 0.0

    async def stage_premarket(self, day: str) -> dict:
        movers = await self.broker.movers()
        watch = list(self._watchlist())
        syms = list(dict.fromkeys(movers + watch))[: self.d.max_scan]
        found = []
        for sym in syms:
            try:
                prior, _ = await self._daily(sym, day)
                if not prior:
                    continue
                pm = await self.broker.premarket(sym, prior[-1].close)
            except Exception as exc:
                log.warning("premarket %s: %s", sym, type(exc).__name__)
                continue
            gap = pm.get("pm_gap")
            if not _f(gap) or gap < self.gap_rules.premarket_watch_gap:
                continue
            found.append((gap, sym, prior, pm))
        found.sort(key=lambda x: -x[0])
        for gap, sym, prior, pm in found:
            self.journal.snap(day, SETUP_GAP, sym, "premarket", pm)
            self.journal.trace(day, SETUP_GAP, sym, "premarket", [
                {"rule": "premarket_gap", "value": gap, "threshold": f">= {self.gap_rules.premarket_watch_gap:.0%}",
                 "passed": True, "note": "watch list for the open"},
                {"rule": "premarket_volume", "value": pm.get("pm_volume"), "threshold": "Dux: <= 50M shares",
                 "passed": None, "note": "recorded, not a filter"}])
            self.journal.candidate(day, SETUP_GAP, sym, "watch", f"pre-market gap {gap:.0%}")
        for gap, sym, prior, pm in found[: self.d.max_borrow_checks]:
            q = await self._borrow(day, SETUP_GAP, sym, "premarket", prior)
            pm_last = pm.get("pm_last")
            prev_c = prior[-1].close
            if (gap >= self.d.gap_min and _f(pm_last) and pm_last >= self.d.min_price
                    and _f(prev_c) and prev_c <= self.d.max_prev_close):
                await self._try_preborrow_gap(day, sym, pm_last, max(pm.get("pm_high") or pm_last, pm_last),
                                              pm.get("pm_dollar_vol") or 0.0, q, "premarket")
        return {"scanned": len(syms), "watch": len(found)}

    async def stage_open(self, day: str) -> dict:
        leftovers = await self._cover_leftovers(day, "MKT")
        frd_taken = await self._frd_entries(day)      # first: FRD shorts right after the open (shadow F1 = 9:31)
        movers = await self.broker.movers()
        watched = [c["symbol"] for c in self.journal.candidates(day, SETUP_GAP)]
        syms = list(dict.fromkeys(watched + movers))[: self.d.max_scan]
        ready = 0
        for sym in syms:
            try:
                prior, _ = await self._daily(sym, day)
                bars = await self.broker.minute_bars(sym)
            except Exception as exc:
                log.warning("open %s: %s", sym, type(exc).__name__)
                continue
            if not prior or not bars or bars[0].minute > 575:
                continue
            open_px = bars[0].open
            prev = prior[-1].close
            if not (_f(open_px) and prev > 0 and open_px / prev - 1.0 >= self.d.trace_gap_min):
                continue   # only gappers worth a trace row
            pm = (self.journal.snaps(day, sym, "premarket") or [{}])[-1].get("payload")
            borrow = await self._borrow(day, SETUP_GAP, sym, "open", prior)
            t = eval_gap_open(sym, prior, open_px, self.gap_rules, bool(borrow.get("split_flag")), pm)
            self.journal.trace(day, SETUP_GAP, sym, "open", t.rows)
            self.journal.snap(day, SETUP_GAP, sym, "open", {"open": open_px, "prev_close": prev,
                                                             "bars": _bars_payload(bars)})
            if t.ok:
                ready += 1
                self.journal.candidate(day, SETUP_GAP, sym, "ready", "passed open rules",
                                       {"open": open_px, "prev_close": prev})
                await self._try_preborrow_gap(day, sym, open_px, max(b.high for b in bars),
                                              sum(b.close * b.volume for b in bars), borrow, "open")
            else:
                self.journal.candidate(day, SETUP_GAP, sym, "rejected", ", ".join(t.failed()))
                if self.trading_enabled and hasattr(self.broker, "cancel_preborrow_orders"):
                    try:
                        await self.broker.cancel_preborrow_orders(sym, ref="dx-preborrow")
                    except Exception:
                        pass
        if self.trading_enabled and hasattr(self.broker, "preborrow_orders") and hasattr(self.broker, "cancel_preborrow_orders"):
            ready_syms = {c["symbol"] for c in self.journal.candidates(day, SETUP_GAP, status="ready")}
            for locked_sym in list((await self.broker.preborrow_orders("dx-preborrow")).keys()):
                if locked_sym not in ready_syms:
                    try:
                        await self.broker.cancel_preborrow_orders(locked_sym, ref="dx-preborrow")
                    except Exception:
                        pass
        self._watch_add([c["symbol"] for c in self.journal.candidates(day, SETUP_GAP)], day)
        return {"gap_ready": ready, "frd": frd_taken, "leftover_covers": leftovers}

    async def _frd_entries(self, day: str) -> int:
        n = 0
        for c in self.journal.candidates(day, SETUP_FRD, status="planned"):
            sym, plan = c["symbol"], c["plan"] or {}
            try:
                prior, _ = await self._daily(sym, day)
                bars = await self.broker.minute_bars(sym)
            except Exception as exc:
                self.journal.candidate(day, SETUP_FRD, sym, "error", f"data: {type(exc).__name__}")
                continue
            if not bars or bars[0].minute > 575:
                self.journal.candidate(day, SETUP_FRD, sym, "skipped", "no 9:30 bar")
                continue
            entry_plan, t = frd_entry_plan(plan, bars[0].open, self.frd_rules)
            self.journal.trace(day, SETUP_FRD, sym, "open", t.rows)
            if not t.ok:
                self.journal.candidate(day, SETUP_FRD, sym, "rejected", ", ".join(t.failed()))
                continue
            price = bars[-1].close
            hc = plan["climax_high"]
            stop = max(price * 1.15, min(hc * 1.02, price * 1.25))   # research F1: stop from the entry price
            borrow = await self._borrow(day, SETUP_FRD, sym, "open", prior)
            unknown_mcap = plan.get("init_mcap") is None
            if unknown_mcap:
                self.journal.trace(day, SETUP_FRD, sym, "entry", [{
                    "rule": "market_cap_known", "value": False, "threshold": "needed for the dollar block",
                    "passed": None, "note": "research drops these; tracked as a virtual trade only"}])
            await self._open_trade(day, SETUP_FRD, LIVE_FRD_VARIANT, sym, price, stop, self.d.frd_size_pct,
                                   plan.get("dollar_vol", 0.0), borrow, "entry",
                                   force_virtual="market cap unknown" if unknown_mcap else "")
            n += 1
        return n

    async def stage_entry(self, day: str) -> dict:
        n = 0
        h0, m0 = _hm(self.d.entry_time)
        entry_min = h0 * 60 + m0
        prelocked = (await self.broker.preborrow_orders("dx-preborrow")
                     if self.trading_enabled and hasattr(self.broker, "preborrow_orders") else {})
        try:
            for c in self.journal.candidates(day, SETUP_GAP, status="ready"):
                sym = c["symbol"]
                try:
                    prior, _ = await self._daily(sym, day)
                    bars = [b for b in await self.broker.minute_bars(sym) if b.minute < entry_min]
                    ref = await self.broker.last_price(sym)
                except Exception as exc:
                    self.journal.candidate(day, SETUP_GAP, sym, "error", f"data: {type(exc).__name__}")
                    continue
                if not _f(ref) and bars:
                    ref = bars[-1].close
                plan, t = gap_entry_plan(bars, ref)
                self.journal.trace(day, SETUP_GAP, sym, "entry", t.rows)
                self.journal.snap(day, SETUP_GAP, sym, "entry", {"ref": ref, "bars": _bars_payload(bars), **plan})
                if not t.ok:
                    self.journal.candidate(day, SETUP_GAP, sym, "rejected", ", ".join(t.failed()))
                    if sym in prelocked:
                        prelocked.pop(sym, None)
                        await self.broker.cancel_preborrow_orders(sym, ref="dx-preborrow")
                    continue
                borrow = await self._borrow(day, SETUP_GAP, sym, "entry", prior)
                if sym in prelocked:
                    locked_info = prelocked.pop(sym)
                    released = await self.broker.cancel_preborrow_orders(sym, ref="dx-preborrow")
                    locked_qty = max(float(released or 0.0), float(locked_info.quantity or 0.0))
                    if locked_qty > 0:
                        borrow = dict(borrow)
                        borrow["available"] = max(float(borrow.get("available") or 0.0), locked_qty)
                        borrow["shortable"] = borrow["available"] > 0
                        borrow["error"] = ""
                        self._log("info", "preborrow",
                                  f"[GAP] Released {locked_qty:,.0f} pre-locked sh of {sym} for 10:00 entry")
                await self._open_trade(day, SETUP_GAP, LIVE_GAP_VARIANT, sym, ref, plan["stop"], self.d.gap_size_pct,
                                       plan["dv_before"], borrow, "entry")
                n += 1
        finally:
            await self._cancel_all_preborrow()
        return {"entries": n}

    async def _adopt_or_miss_pending(self, tr: dict, pos: dict[str, float]) -> dict | None:
        """If an earlier-day trade is still pending (e.g. outage before reconcile), verify against broker positions."""
        short_now = -min(0.0, pos.get(tr["symbol"], 0.0))
        if short_now <= 0 or tr["symbol"] in self._peer_overnight():
            self.journal.update_trade(tr["id"], status="missed", note="entry not filled")
            return None
        filled = min(float(tr["shares"] or short_now), short_now)
        entry_px = tr["entry_px"] or tr["ref_px"]
        note = (f"{tr['note']}; " if tr["note"] else "") + "entry recovered from broker position"
        self.journal.update_trade(tr["id"], status="open", filled_shares=filled, entry_px=entry_px, note=note)
        self._log("warn", "check", f"[{tr['setup']}] {tr['symbol']}: recovered {filled:,.0f} sh from {tr['day']} "
                                   f"(unreconciled entry)")
        return next((x for x in self.journal.trades(day=tr["day"]) if x["id"] == tr["id"]), tr)

    async def stage_exit(self, day: str) -> dict:
        await self._cancel_all_preborrow()
        await self._sync_fills(day)
        live = [t for t in self.journal.trades(statuses=("pending", "open"), kind="live", limit=200)
                if t["day"] <= day]
        if not live:
            return {"covers": 0}
        pos = None
        n = 0
        for tr in live:
            if tr["day"] < day and not (tr["filled_shares"] or 0.0):
                if pos is None:
                    pos = {p.symbol: p.shares for p in await self.broker.positions()}
                tr = await self._adopt_or_miss_pending(tr, pos)
                if tr is None:
                    continue
            why = "15:44 exit" if tr["day"] == day else f"15:44 exit (leftover from {tr['day']})"
            n += await self._close_trade(day, tr, "MKT", why)
        return {"covers": n}

    async def _close_trade(self, day: str, tr: dict, how: str, why: str) -> int:
        """Cancel the trade's entry/stop orders and cover what is still short (never more than IBKR shows short,
        minus covers already working). Returns 1 if a cover was sent."""
        sym = tr["symbol"]
        try:
            await self.broker.cancel_dux_orders(sym, DUX_ENTRY_REFS)
        except Exception as exc:
            self._log("error", "order", f"[{tr['setup']}] cancel orders {sym} failed: {type(exc).__name__}")
        # A stop can fill right before the cancel: wait for the report, re-sync, re-read the position.
        await asyncio.sleep(self.EXIT_SETTLE_S)
        await self._sync_fills(day)
        tr = next((x for x in self.journal.trades(day=tr["day"]) if x["id"] == tr["id"]), tr)
        left = (tr["filled_shares"] or 0.0) - (tr["covered_shares"] or 0.0)
        pos = {p.symbol: p.shares for p in await self.broker.positions()}
        short_now = -min(0.0, pos.get(sym, 0.0))
        working = await self.broker.working_exit_qty(sym)
        qty = max(0.0, min(left, short_now) - working)
        if qty <= 0:
            return 0
        try:
            await self.broker.cover_dux(sym, qty, how)
        except Exception as exc:
            self._log("error", "order", f"[{tr['setup']}] {how} cover {sym} failed: {type(exc).__name__}: {exc}")
            await self.notifier.send(f"Dux cover failed: {sym}", f"{qty:,.0f} sh still short. Check IBKR now.", "high")
            return 0
        self._log("info", "order", f"[{tr['setup']}] Cover {qty:,.0f} {sym} ({how}, {why})")
        return 1

    async def _cover_leftovers(self, day: str, how: str) -> int:
        """Live Dux shorts from earlier days that are still open (failed cover, disconnect): cover them now."""
        old = [t for t in self.journal.trades(statuses=("pending", "open"), kind="live", limit=200) if t["day"] < day]
        if not old:
            return 0
        pos = None
        n = 0
        for tr in old:
            if not (tr["filled_shares"] or 0.0):
                if pos is None:
                    pos = {p.symbol: p.shares for p in await self.broker.positions()}
                tr = await self._adopt_or_miss_pending(tr, pos)
                if tr is None:
                    continue
            self._log("warn", "check", f"[{tr['setup']}] {tr['symbol']}: Dux short from {tr['day']} still open")
            n += await self._close_trade(day, tr, how, "leftover from " + tr["day"])
        if n:
            await self.notifier.send("Dux leftover shorts", f"{n} cover order(s) sent ({how})", "high")
        return n

    async def flatten(self) -> int:
        """Close every open live Dux short now (app 'Close all'): market order in regular hours, else at the open."""
        now = self.broker.now()
        d = now.date()
        rth = mc.is_trading_day(d) and now.replace(hour=9, minute=30, second=0, microsecond=0) <= now < \
            mc.close_time(d) - timedelta(minutes=1)
        n = 0
        async with self.lock:
            for tr in self.journal.trades(statuses=("pending", "open"), kind="live", limit=200):
                n += await self._close_trade(tr["day"], tr, "MKT" if rth else "OPG", "close all from the app")
            self.journal.set("paused", "1")
        self._log("info", "control", f"Dux flatten: {n} covers sent, Dux paused")
        return n

    async def _sync_fills(self, day: str) -> None:
        for f in await self.broker.dux_fills_today():
            if f.role == "dux-preborrow":
                continue
            if self.journal.fill_seen(f.exec_id):
                if f.commission:
                    self.journal.set_fill_commission(f.exec_id, f.commission)
                continue
            tr = self.journal.open_trade(day, f.symbol, "live") or next(
                (t for t in self.journal.trades(day=day, kind="live") if t["symbol"] == f.symbol), None) or next(
                (t for t in self.journal.trades(statuses=("open",), kind="live", limit=200)
                 if t["symbol"] == f.symbol), None) or next(
                (t for t in self.journal.trades(statuses=("pending",), kind="live", limit=200)
                 if t["symbol"] == f.symbol), None)
            tid = tr["id"] if tr else None
            self.journal.record_fill(f.exec_id, f.symbol, f.side, f.shares, f.price, f.day, f.role, f.commission, tid)
            if tr is None:
                self._log("warn", "fill", f"Dux fill {f.side} {f.shares:,.0f} {f.symbol} matches no Dux trade")
                continue
            if f.role == "dux-entry" and f.side in ("SLD", "SELL"):
                filled = (tr["filled_shares"] or 0.0) + f.shares
                px = ((tr["entry_px"] or 0.0) * (tr["filled_shares"] or 0.0) + f.price * f.shares) / filled
                self.journal.update_trade(tid, status="open", filled_shares=filled, entry_px=px,
                                          entry_ts=tr["entry_ts"] or datetime.now().isoformat(timespec="seconds"))
                self._log("info", "fill", f"[{tr['setup']}] Shorted {f.shares:,.0f} {f.symbol} at {f.price:.4g}")
            elif f.side in ("BOT", "BUY"):
                cov = (tr["covered_shares"] or 0.0) + f.shares
                px = ((tr["exit_px"] or 0.0) * (tr["covered_shares"] or 0.0) + f.price * f.shares) / cov
                reason = "stop" if f.role == "dux-stop" else "close"
                upd = {"covered_shares": cov, "exit_px": px, "exit_reason": tr["exit_reason"] or reason,
                       "exit_ts": datetime.now().isoformat(timespec="seconds")}
                if cov >= (tr["filled_shares"] or 0.0) - 1e-6:
                    upd["status"] = "closed"
                    upd["pnl"] = ((tr["entry_px"] or 0.0) - px) * cov
                self.journal.update_trade(tid, **upd)
                self._log("info", "fill", f"[{tr['setup']}] Covered {f.shares:,.0f} {f.symbol} at {f.price:.4g} ({reason})")
                if reason == "stop":
                    await self.notifier.send(f"Dux stop {f.symbol}", f"covered at {f.price:.4g}", "high")

    async def stage_reconcile(self, day: str) -> dict:
        await self._cancel_all_preborrow()
        await self._sync_fills(day)
        problems = []
        # commissions (including earlier-day leftovers closed today) + unfilled entries + open leftovers
        pos = None
        for tr in self.journal.trades(kind="live", limit=200):
            if tr["day"] > day:
                continue
            comm = sum(f["commission"] or 0.0 for f in self.journal.fills_for(tr["id"]))
            if comm and abs(comm - (tr["commission"] or 0.0)) > 1e-9:
                self.journal.update_trade(tr["id"], commission=comm)
            if tr["status"] == "pending" and not (tr["filled_shares"] or 0.0):
                if tr["day"] < day:
                    if pos is None:
                        pos = {p.symbol: p.shares for p in await self.broker.positions()}
                    tr = await self._adopt_or_miss_pending(tr, pos)
                    if tr is None:
                        continue
                else:
                    self.journal.update_trade(tr["id"], status="missed", note="entry not filled")
                    continue
            if tr["status"] == "open":
                problems.append(f"{tr['symbol']}: Dux short still open after the close "
                                f"({tr['filled_shares'] - (tr['covered_shares'] or 0):,.0f} sh), cover sent for the open")
                await self._close_trade(day, tr, "OPG", "still open after the close")
        # shadow book: every GAP candidate that passed the open rules + every FRD candidate checked today
        n_shadow = 0
        targets = [(SETUP_GAP, c) for c in self.journal.candidates(day, SETUP_GAP)
                   if c["status"] in ("ready", "ordered", "virtual", "skipped", "rejected") and c["plan"]]
        targets += [(SETUP_FRD, c) for c in self.journal.candidates(day, SETUP_FRD) if c["plan"]]
        model_by_sym: dict = {}
        for setup, c in targets:
            sym = c["symbol"]
            try:
                bars = await self.broker.minute_bars(sym)
            except Exception as exc:
                log.warning("shadow %s: %s", sym, type(exc).__name__)
                continue
            if setup == SETUP_GAP and c["status"] == "rejected" and "gap_open" in (c["reason"] or ""):
                continue        # failed the universe itself: no shadow trade
            res = simulate_variants(bars, setup, c["plan"] if setup == SETUP_FRD else None)
            if not res:
                continue
            self.journal.shadow_put(day, setup, sym, res)
            self.journal.snap(day, setup, sym, "close", {"bars": _bars_payload(bars)})
            model_by_sym[(setup, sym)] = res
            n_shadow += 1
        # model twin for every trade (live: slippage vs model; virtual: model fills are the result)
        for tr in self.journal.trades(day=day):
            res = model_by_sym.get((tr["setup"], tr["symbol"]), {}).get(tr["variant"])
            if not res or res.get("entry_px") is None:
                continue
            exit_model = res["entry_px"] * (1.0 - res["gross"]) if res.get("gross") is not None else None
            upd = {"model_entry_px": res["entry_px"], "model_exit_px": exit_model, "model_reason": res["reason"],
                   "model_net": res["net"]}
            if tr["kind"] == "virtual" and tr["status"] == "pending":
                upd.update(status="closed", entry_px=res["entry_px"], exit_px=exit_model, exit_reason=res["reason"],
                           filled_shares=tr["shares"], covered_shares=tr["shares"],
                           pnl=(res["entry_px"] - exit_model) * tr["shares"] if exit_model is not None else None)
            self.journal.update_trade(tr["id"], **upd)
        frd = await self._frd_scan(day)
        for msg in problems:
            self._log("warn", "check", msg)
        if problems:
            await self.notifier.send("Dux: check positions", "\n".join(problems), "high")
        live = [t for t in self.journal.trades(day=day, kind="live") if t["status"] == "closed"]
        pnl = sum((t["pnl"] or 0.0) - (t["commission"] or 0.0) for t in live)
        text = (f"{len(live)} live Dux trades, P&L ${pnl:+,.0f}; shadow book {n_shadow} symbols; "
                f"{frd} First Red Day candidates for tomorrow")
        self._log("info", "summary", text)
        await self.notifier.send("Dux daily summary", text)
        self.problem = "; ".join(problems)
        return {"shadow": n_shadow, "frd_planned": frd, "live_closed": len(live), "pnl": pnl}

    async def _frd_scan(self, day: str) -> int:
        """After the close: which recent runners made a climax day today? Plans are stored for the next session."""
        nxt = mc.next_trading_day(datetime.fromisoformat(day).date()).isoformat()
        try:
            movers = await self.broker.movers()
        except Exception:
            movers = []
        self._watch_add(movers, day)
        syms = list(dict.fromkeys(movers + list(self._watchlist())))[: self.d.max_scan]
        planned = 0
        for sym in syms:
            try:
                bars = await self.broker.daily_bars(sym, days=60)   # 50-day $ volume before the climax
            except Exception:
                continue
            bars = [b for b in bars if b.day[:10] <= day]
            if not bars or bars[-1].day[:10] != day:
                continue
            # cheap pre-filter before asking for the market cap: today must be a green close
            if len(bars) < 2 or bars[-1].close <= bars[-2].close:
                continue
            mcap = None
            try:
                mcap = await self.broker.market_cap(sym)
            except Exception:
                mcap = None
            plan, t = eval_frd_climax(sym, bars, mcap, self.frd_rules)
            if not plan:
                continue
            if t.ok and len(bars) > 6:
                # research keeps only the first qualifying day of a run: skip if yesterday already qualified
                prev_mcap = mcap * bars[-2].close / bars[-1].close if _f(mcap) and bars[-1].close else mcap
                _, t_prev = eval_frd_climax(sym, bars[:-1], prev_mcap, self.frd_rules)
                if t_prev.ok:
                    t.check("first_day_of_run", False, "yesterday was not already a climax day", False,
                            "already planned yesterday")
            if t.ok:
                self.journal.trace(nxt, SETUP_FRD, sym, "climax", t.rows)
                self.journal.candidate(nxt, SETUP_FRD, sym, "planned", f"climax {day}", plan)
                self.journal.snap(nxt, SETUP_FRD, sym, "climax", {"plan": plan, "mcap_now": mcap,
                                                                  "bars": [asdict(b) for b in bars[-8:]]})
                planned += 1
                self._log("info", "plan", f"[FRD] {sym}: climax day {day}, ${plan['dollar_vol'] / 1e9:.2f}B traded, "
                                          f"run {plan['range']:.0%} -> short tomorrow's open if it holds")
            elif t.rows and any(r["rule"] == "run" and r["passed"] for r in t.rows):
                self.journal.trace(nxt, SETUP_FRD, sym, "climax", t.rows)   # near miss (run OK, no dollar block)
        return planned

    # ------------------------------------------------------------------------------------------------ loop
    def _schedule(self, now: datetime) -> list[tuple[str, datetime, datetime]]:
        d = now.date()
        close = mc.close_time(d)
        at = lambda s: now.replace(hour=_hm(s)[0], minute=_hm(s)[1], second=0, microsecond=0)  # noqa: E731
        entry = at(self.d.entry_time)
        return [("premarket", at(self.d.premarket_time), at("09:29")), ("open", at("09:31"), at("09:59")),
                ("entry", entry, entry + timedelta(minutes=30)),
                ("exit", close - timedelta(minutes=self.d.exit_minutes_before_close), close - timedelta(minutes=2)),
                ("reconcile", close + timedelta(minutes=12), close + timedelta(hours=4))]

    async def tick(self) -> list[str]:
        """Run every stage that is due now (used by the loop and by tests with a simulated clock)."""
        ran = []
        now = self.broker.now()
        d = now.date()
        if not mc.is_trading_day(d):
            return ran
        day = d.isoformat()
        for stage, start, end in self._schedule(now):
            if start <= now <= end and not self._done(stage, day):
                async with self.lock:
                    t0 = time.monotonic()
                    try:
                        res = await getattr(self, f"stage_{stage}")(day)
                    except Exception as exc:
                        # Stages that send entries are not retried (no double orders); the exit stage is retried
                        # on the next tick while its window is open, so open shorts still get covered.
                        if stage != "exit":
                            self._mark(stage, day)
                        self._log("error", "stage", f"{stage} failed: {type(exc).__name__}: {exc}"[:240])
                        await self.notifier.send(f"Dux {stage} failed", f"{type(exc).__name__}", "high")
                        continue
                    self._mark(stage, day)
                    self._log("info", "stage", f"{stage}: {res} ({time.monotonic() - t0:.0f}s)")
                    self.journal.set(f"last:{stage}", json.dumps({"day": day, "result": res}, default=str))
                ran.append(stage)
        return ran

    async def run(self) -> None:
        if not self.d.enabled or self.cfg.mode == "demo":
            self.state = "off"
            await self._stop.wait()      # never finish early: main.py stops everything when one task ends
            return
        backoff = 5
        while not self._stop.is_set():
            try:
                if not self.broker.is_connected():
                    self.state = "connecting"
                    await self.broker.connect()
                    self._log("info", "connection", f"Dux connected to TWS (client {self.broker.client_id})")
                    backoff = 5
                self.state = "running"
                await self.tick()
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            except asyncio.TimeoutError:
                continue
            except (ConnectionError, OSError) as exc:
                self.state = "disconnected"
                self.problem = "cannot reach TWS"
                log.warning("dux connection: %s", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
            except Exception as exc:
                self.state = "error"
                self.problem = type(exc).__name__
                log.exception("dux loop error")
                self.journal.event("error", "service", f"Unexpected error: {type(exc).__name__}")
                await self.notifier.send("Dux error", f"{type(exc).__name__}; retrying in a minute", "high")
                await asyncio.sleep(60)

    # ------------------------------------------------------------------------------------------------ views
    def status(self) -> dict:
        today = self.broker.today().isoformat()
        live = self.journal.trades(kind="live", statuses=("closed",), limit=2000)
        nets, vs_model = [], []
        for t in live:
            if not (_f(t["entry_px"]) and _f(t["exit_px"]) and t["entry_px"] and t["notional"]):
                continue
            net = (t["entry_px"] - t["exit_px"]) / t["entry_px"] - (t["commission"] or 0.0) / t["notional"]
            nets.append(net)
            if _f(t["model_net"]):
                vs_model.append(net - t["model_net"])      # actual vs the research model of the same trade
        return {
            "strategy": self.strategy_id, "strategy_name": self.strategy_name, "state": self.state,
            "problem": self.problem, "enabled": bool(self.d.enabled), "trading": self.trading_enabled,
            "paused": self.paused, "mode": self.cfg.mode, "today": today,
            "stages": {s: self._done(s, today) for s in STAGES},
            "sizes": {"gap": self.d.gap_size_pct, "frd": self.d.frd_size_pct, "max_gross": self.d.max_gross_pct},
            "live": {"trades": len(live), "mean_net": sum(nets) / len(nets) if nets else None,
                     "win_rate": sum(n > 0 for n in nets) / len(nets) if nets else None,
                     "mean_vs_model": sum(vs_model) / len(vs_model) if vs_model else None},
            "shadow": self.journal.shadow_summary(),
            "expected_net": EXPECTED_NET,
            "open_live": [{"day": t["day"], "setup": t["setup"], "symbol": t["symbol"], "shares": t["filled_shares"],
                           "entry_px": t["entry_px"], "stop": t["stop"]}
                          for t in self.journal.trades(statuses=("open",), kind="live", limit=50)],
        }

    def day_view(self, day: str) -> dict:
        return {"day": day, "candidates": self.journal.candidates(day), "trades": self.journal.trades(day=day),
                "trace": self.journal.traces(day),
                "shadow": [r for r in self.journal.shadow_rows(day) if r["day"] == day]}

    async def pause(self) -> None:
        self.journal.set("paused", "1")
        await self._cancel_all_preborrow()
        self._log("info", "control", "Dux paused: no new Dux shorts")

    async def resume(self) -> None:
        self.journal.set("paused", "0")
        self._log("info", "control", "Dux resumed")

    async def _heartbeat(self, ok: bool) -> None:
        if time.monotonic() - self._last_heartbeat >= HEARTBEAT_EVERY_S:
            self._last_heartbeat = time.monotonic()
