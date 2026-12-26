"""The trading service: daily decision at the close, reconciliation, phone actions, and the views the app shows."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date, timedelta
from pathlib import Path

from ..models import BorrowQuote, EngineConfig
from ..sizing import short_maintenance_per_share
from ..strategy_core import compute_entry_and_brackets, evaluate_candidate
from . import edge_report
from . import market_calendar as mc
from .broker import (DONE_STATES, WORKING_STATES, AccountInfo, ReadOnlyError, SimBroker, ibkr_block_reason,
                     round_price)
from .config import LiveConfig
from .journal import TIER_D2, TIER_GAP, TIERS, Journal, tier_of
from .live_strategy import PerBetModel, build_inputs, size_bet
from .notify import Notifier

log = logging.getLogger(__name__)

LOC_LIMIT_BELOW_LAST = 0.03   # demo simulator only; live IBKR entries are plain MOC (always fill at the close)
HEARTBEAT_EVERY_S = 300
OFFLINE_ALERT_FROM = (8, 30)        # ET: alert if TWS is still unreachable on a trading day from this time to the close
OFFLINE_ALERT_EVERY_S = 3600
OFFLINE_GRACE_S = 180          # alert only if a connection problem lasts this long (nightly gateway restart ~1 min)
FETCH_CONCURRENCY = 6         # parallel history requests, so the scan ends well before the close-order cutoffs
PACKAGED_MODEL = Path(__file__).with_name("model_perbet.json")
# IBKR security types the Gap+D2 research traded. Its universe is the Nasdaq Trader listings without ETFs, ETNs,
# funds, notes, preferreds, rights, units, warrants and SPACs (sepa/universe.py): operating companies. IBKR's stock
# scanner also returns ETFs, and a leveraged single-stock ETF passes the price rules of D2 on a big day of its
# stock, but neither the backtest nor the per-bet Kelly model was measured on it. Any other type is not shorted.
TESTED_STOCK_TYPES = frozenset({"COMMON", "ADR", "REIT"})


def mask_account(account_id: str) -> str:
    if len(account_id) <= 5:
        return "****"
    return f"{account_id[:2]}****{account_id[-3:]}"


def _packaged_model() -> PerBetModel | None:
    try:
        return PerBetModel(PACKAGED_MODEL)
    except (OSError, ValueError, KeyError) as exc:
        log.warning("edge model not loaded: %s", type(exc).__name__)
        return None


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


# ----------------------------------------------------------------- stop protection (paper / live)
PROTECT_FAIL_PASSES = 3       # tries in regular hours to place a missing stop before the short is covered at market
ORPHAN_GRACE_S = 45.0         # a protective order without a short is cancelled once it has been seen this long
MOC_LAST_MINUTES = 6          # no new market-on-close order this close to the bell (the end of the decision window)
EXIT_RETRY_S = 60.0           # pause before a closing order that IBKR refused is tried again (doubles, 15 min at most)
NIGHT_STOP_TRIES = 4          # outside regular hours: tries on consecutive passes, then one try a minute
MISMATCH_SETTLE_S = 20.0      # a share count that differs from the journal without a split must last this long
#                               before it is acted on (the position list can be a moment behind the fills)
SPLIT_COST_TOL = 0.02         # broker average cost / journal entry price may be this far off a split ratio (commission)
OVERDUE_EXIT_AT_OPEN = True   # a short past its exit day is covered at market on the first pass of the next session;
#                               False: it waits, with its stop, for that day's market-on-close at the decision time


def split_ratio(journal_shares: float, broker_shares: float, entry_price: float | None, avg_cost: float | None,
                tol: float = SPLIT_COST_TOL) -> dict:
    """Has an open short been through a split? Called when the broker's share count differs from the journal's.

    Two independent estimates of the price ratio (new price / old price; 15 = 1-for-15 reverse split):
      by cost   = broker average cost / journal entry price (a little low in a live account: commission)
      by shares = journal open shares / broker shares (a little high: the fractional share is paid in cash)
    A split is accepted only when exactly one plain ratio fits both: N or N.5 for a reverse split, 1/N or 2/(2N+1)
    for a forward split, within `tol` of the cost estimate and leaving less than one share between the journal
    count divided by it and the broker's count. A whole N wins over N.5.

    Returns {"status", "ratio", "by_shares", "by_cost", "candidates"} with status
      "none"     same share count: nothing happened
      "split"    `ratio` is the split
      "size"     the average cost did not move: the position has another size, it was not split
      "unclear"  the two estimates do not agree on one ratio; `candidates` are the possible ratios
    """
    nj, nb = float(journal_shares or 0.0), abs(float(broker_shares or 0.0))
    out = {"status": "none", "ratio": None, "by_shares": None, "by_cost": None, "candidates": []}
    if nj <= 0 or nb <= 0 or abs(nj - nb) <= 1e-6:
        return out
    by_shares = nj / nb
    by_cost = (avg_cost / entry_price
               if _finite(avg_cost) and _finite(entry_price) and avg_cost > 0 and entry_price > 0 else None)
    out.update(by_shares=by_shares, by_cost=by_cost)
    if by_cost is None:
        out.update(status="unclear", candidates=[by_shares])
        return out
    if abs(by_cost - 1.0) <= tol:
        out["status"] = "size"
        return out
    x = by_cost if by_cost > 1.0 else 1.0 / by_cost
    whole, half = [], []
    for k in range(max(3, math.ceil(2 * x * (1 - tol) - 1e-9)), math.floor(2 * x * (1 + tol) + 1e-9) + 1):
        r = k / 2.0 if by_cost > 1.0 else 2.0 / k
        if abs(by_cost / r - 1.0) <= tol and abs(nj / r - nb) < 1.0 + 1e-6:
            (whole if k % 2 == 0 else half).append(r)
    pick = whole or half
    if len(pick) == 1:
        out.update(status="split", ratio=pick[0], candidates=pick)
    else:
        out.update(status="unclear", candidates=(whole + half) or [by_shares, by_cost])
    return out


def protection_status(shares: float, orders: list, stop: float | None, target: float | None) -> dict:
    """Is a short of `shares` shares protected by `orders` (the open orders of its symbol, `OrderInfo`)?

    Protected by a stop: exactly one working buy-stop, for exactly the position's size, at the trade's `stop` price
    (to half a tick); and, when the trade has a target (`target` > 0), exactly one working target of the same size
    at the target price; a trade without a target must have no target order.
    Protected by a closing order: working buy orders sent to close the position (the day-3 exit, a manual cover)
    cover its full size. A stop or target still open next to them is returned in "leftovers" (it could fill too).
    "Working" = `WORKING_STATES`; an order that is rejected, cancelled, inactive or not yet acknowledged does not
    count. `stop` None (the journal has no stop price) skips the price test and sets "no_reference".

    Returns {"protected", "by" ("stop" / "closing" / ""), "issues" (plain words), "oversize" (working stops for
    more shares than the position: they would flip the account long), "stop_order", "target_order" (the single
    working order of each kind, else None), "leftovers", "no_reference"}.
    """
    size = abs(float(shares))

    def left(o) -> float:
        rem = getattr(o, "remaining", None)
        return float(o.quantity if rem is None else rem)

    def price_ok(have, want) -> bool:
        if have is None:
            return False
        want = round_price(want)
        return abs(have - want) <= (0.005 if want >= 1.0 else 0.00005) + 1e-9

    def px(v) -> str:
        return f"{v:.4g}" if _finite(v) else "?"

    buys = [o for o in orders if o.action == "BUY"]
    closing = [o for o in buys if o.role in ("exit", "manual") and o.status in WORKING_STATES]
    stops = [o for o in buys if o.role == "stop" and o.status not in DONE_STATES]
    targets = [o for o in buys if o.role == "target" and o.status not in DONE_STATES]
    w_stops = [o for o in stops if o.status in WORKING_STATES]
    w_targets = [o for o in targets if o.status in WORKING_STATES]
    out = {"protected": False, "by": "", "issues": [], "leftovers": [], "no_reference": False,
           "oversize": sum(left(o) for o in w_stops) > size + 1e-6,
           "stop_order": w_stops[0] if len(w_stops) == 1 else None,
           "target_order": w_targets[0] if len(w_targets) == 1 else None}
    if closing and sum(left(o) for o in closing) >= size - 1e-6:
        out.update(protected=True, by="closing", leftovers=stops + targets)
        return out
    issues = out["issues"]
    if not w_stops:
        dead = ", ".join(sorted({o.status for o in stops}))
        issues.append("no working stop order" + (f" (the stop order is {dead})" if dead else ""))
    elif len(w_stops) > 1:
        issues.append(f"{len(w_stops)} working stop orders")
    else:
        if abs(left(w_stops[0]) - size) > 1e-6:
            issues.append(f"the stop is for {left(w_stops[0]):,.0f} sh, the position is {size:,.0f} sh")
        if not (_finite(stop) and stop > 0):
            out["no_reference"] = True
        elif not price_ok(w_stops[0].stop_price, stop):
            issues.append(f"the stop is at {px(w_stops[0].stop_price)}, the trade's stop is {px(round_price(stop))}")
    if _finite(target) and target > 0:
        if not w_targets:
            issues.append("no working target order")
        elif len(w_targets) > 1:
            issues.append(f"{len(w_targets)} working target orders")
        else:
            if abs(left(w_targets[0]) - size) > 1e-6:
                issues.append(f"the target is for {left(w_targets[0]):,.0f} sh, the position is {size:,.0f} sh")
            if not price_ok(w_targets[0].limit_price, target):
                issues.append(f"the target is at {px(w_targets[0].limit_price)}, "
                              f"the trade's target is {px(round_price(target))}")
    elif w_targets:
        issues.append("a target order on a trade without a target")
    out["protected"] = not issues
    out["by"] = "stop" if not issues else ""
    return out


class BotService:
    strategy_id = "gapshort"
    strategy_name = "Small-Cap Gap + D2 Short"

    def __init__(self, cfg: LiveConfig, broker, journal: Journal, notifier: Notifier,
                 model: PerBetModel | None = None):
        self.cfg = cfg
        self.broker = broker
        self.journal = journal
        self.notifier = notifier
        self.model = model
        self.edge = model if model is not None else _packaged_model()  # expected edge for the end-of-day report
        self.engine_cfg = EngineConfig(
            initial_capital=cfg.initial_capital,
            pos_pct=cfg.sizing.static_pct, locate_fee_pct=0.0, borrow_annual=cfg.borrow_annual,
            max_borrow_annual=cfg.max_borrow_annual, use_live_borrow_rate=False, slip_per_side=cfg.slip_per_side,
            tax_rate=0.25, enforce_clean_data=True, enforce_whale_gate=False, max_positions=cfg.max_positions,
            hold_days=cfg.hold_days, cooldown_days=cfg.cooldown_days, enable_d2=cfg.enable_d2)
        self._default_quote = BorrowQuote(ticker="DEFAULT", fee_rate_annual=cfg.borrow_annual)
        self.lock = asyncio.Lock()
        self.state = "starting"
        self.problem = ""
        self.last_decision: dict = {}
        self._last_heartbeat = 0.0
        self._stop = asyncio.Event()
        # Realized/total P&L ($) and maintenance margin ($) of other modules sharing the unified $100k ledger
        # (Dux, Combo Golden+CC+3P, and ZAB); set by main.py.
        self.peer_realized = None
        self.peer_maint = None
        self.zab_peer = None      # optional ZabService (set by main.py): frees its intraday margin for the closing shorts
        # Stop protection (protection_check). In memory only: after a restart the counts start again.
        self._protect_fails: dict[str, int] = {}     # symbol -> tries in regular hours that could not place a stop
        self._orphan_seen: dict[int, float] = {}     # order id -> when a protective order without a short was first seen
        self._missing_seen: dict[str, float] = {}    # symbol -> when a journal trade without a position was first seen
        self._mismatch_seen: dict[str, tuple[float, float]] = {}   # symbol -> (broker shares, first seen) while they differ
        self._alerted: dict[str, str] = {}           # alert key -> day it was last sent (once a day per condition)
        self._exit_retry_at: dict[str, float] = {}   # symbol -> earliest time for the next closing-order attempt
        self._exit_tries: dict[str, int] = {}        # symbol -> closing-order attempts IBKR refused in a row
        self._night_stop: dict[str, tuple[int, float]] = {}   # symbol -> (failed tries outside hours, next try at)
        self._close_queue: list[str] | None = None   # covers asked for outside regular hours (kept in the journal)

    # ----------------------------------------------------------------- settings
    @property
    def read_only(self) -> bool:
        return self.cfg.mode == "shadow"

    @property
    def paused(self) -> bool:
        return self.journal.get("paused", "0") == "1"

    def stop(self) -> None:
        self._stop.set()

    def _log(self, level: str, kind: str, message: str) -> None:
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(message)
        self.journal.event(level, kind, message)

    # ----------------------------------------------------------------- fills -> journal
    async def _sync_fills(self) -> None:
        for f in await self.broker.fills_today():
            if f.role.startswith("dux-"):
                continue  # Dux intraday orders (dx-* refs) are booked by the Dux service in its own journal
            if f.role.startswith("combo-"):
                continue  # Golden+3P combo orders (cb-* refs) are booked by the combo service in its own journal
            if f.role == "preborrow":
                continue  # Resting high-limit locate-lock orders never fill; ignore if seen
            if self.journal.fill_seen(f.exec_id):
                if f.commission:
                    self.journal.set_fill_commission(f.exec_id, f.commission)
                continue
            trade_id = None
            if f.role == "entry" and f.side in ("SLD", "SELL"):
                plan = json.loads(self.journal.get(f"plan:{f.symbol}", "{}") or "{}")
                tier = plan.get("tier") if plan.get("tier") in TIERS else tier_of(plan.get("setups"))
                trade_id, total, new = self.journal.record_entry_fill(f.symbol, f.day, f.price, f.shares, plan)
                self.journal.twin_link_fill(f.day, f.symbol, trade_id, total)
                self.journal.record_fill(f.exec_id, f.symbol, f.side, f.shares, f.price, f.day, f.role, f.commission,
                                         trade_id)
                self._log("info", "fill", f"[{tier}] Shorted {f.shares:,.0f} {f.symbol} at {f.price:.4g}")
                if new:
                    await self.notifier.send(f"Shorted {f.symbol} ({tier})", f"{f.shares:,.0f} shares at {f.price:.4g}")
            elif f.side in ("BOT", "BUY"):
                reason = {"stop": "stop", "target": "target", "exit": "time exit", "manual": "manual"}.get(
                    f.role, f.role)
                self._accrue_borrow(f.day, symbol=f.symbol)  # the backtest charges the exit day's borrow too
                res = self.journal.record_exit_fill(f.symbol, f.day, f.price, f.shares, reason)
                trade_id = res["id"] if res else None
                self.journal.record_fill(f.exec_id, f.symbol, f.side, f.shares, f.price, f.day, f.role, f.commission,
                                         trade_id)
                if res and res["closed"]:
                    pnl = res["pnl"] if res["pnl"] is not None else math.nan
                    self._log("info", "fill", f"[{res['tier']}] Covered {f.symbol} at {f.price:.4g} ({reason}), "
                                              f"P&L ${pnl:,.0f}")
                    priority = "high" if reason == "stop" else "default"
                    await self.notifier.send(f"Covered {f.symbol} ({res['tier']}, {reason})",
                                             f"{res['shares']:,.0f} shares, last at {f.price:.4g}, P&L ${pnl:,.0f}",
                                             priority)
                elif res:
                    self._log("info", "fill", f"[{res['tier']}] Bought back {res['covered']:,.0f} of "
                                              f"{res['shares']:,.0f} {f.symbol} so far, last at {f.price:.4g} ({reason})")
                else:
                    self._log("warn", "fill", f"Buy of {f.shares:,.0f} {f.symbol} matches no open short")
            else:
                self.journal.record_fill(f.exec_id, f.symbol, f.side, f.shares, f.price, f.day, f.role, f.commission)

    # ----------------------------------------------------------------- exits
    async def _cover(self, symbol: str, shares: float, how: str, why: str, restore: bool = True,
                     ref: str | None = None) -> None:
        if self.read_only:
            self._log("info", "shadow", f"Would cover {abs(shares):,.0f} {symbol} ({why})")
            return
        await self.broker.cancel_brackets(symbol)
        try:
            await self.broker.cover(symbol, shares, how, **({"ref": ref} if ref else {}))
        except Exception:
            # The brackets are cancelled and no closing order is working: the stop goes back before anything else.
            if restore and self.guards_on:
                try:
                    await self._restore_stop(symbol, f"{why}: the {how} order was not accepted",
                                             key=f"exit-restore:{symbol}")
                except Exception as exc:
                    log.warning("stop not restored for %s: %s", symbol, type(exc).__name__)
            raise
        self._log("info", "order", f"Cover {abs(shares):,.0f} {symbol} sent as {how} ({why})")

    async def _exit_position(self, p, why: str, ways: tuple[str, ...]) -> tuple[str, str]:
        """Send the closing order of a short: the first of `ways` (market-on-close, then market) that IBKR accepts.
        Returns (which one, what IBKR refused before it). If none is accepted the stop is back in place (paper /
        live), the next try waits (EXIT_RETRY_S, doubling), and the last error is raised.
        """
        sym = p.symbol
        if self.guards_on:
            await self.broker.cancel_orders(sym, ("gs-exit", "gs-manual"))   # an earlier one IBKR never acknowledged
        errors: list[str] = []
        for i, how in enumerate(ways):
            try:
                # a due exit that goes out as a market order is still the time exit in the books
                await self._cover(sym, p.shares, how, why, restore=(i == len(ways) - 1),
                                  ref="gs-exit" if self.guards_on and how == "MKT" else None)
            except ReadOnlyError:
                raise
            except Exception as exc:
                errors.append(f"{how}: {type(exc).__name__}: {' '.join(str(exc).split())[:120]}")
                if i == len(ways) - 1:
                    tries = self._exit_tries[sym] = self._exit_tries.get(sym, 0) + 1
                    self._exit_retry_at[sym] = time.monotonic() + min(EXIT_RETRY_S * 2 ** (tries - 1), 900.0)
                    raise
                continue
            self._exit_retry_at.pop(sym, None)
            self._exit_tries.pop(sym, None)
            return how, "; ".join(errors)
        raise ValueError("no order type given")

    def _manual_cover_type(self) -> str:
        if self.cfg.mode == "demo":
            return "MKT"
        now = self.broker.now()
        d = now.date()
        if mc.is_trading_day(d):
            open_ = now.replace(hour=9, minute=30, second=0, microsecond=0)
            if open_ <= now < mc.close_time(d) - timedelta(minutes=1):
                return "MKT"
        return "OPG"

    # ----------------------------------------------------------------- stop protection
    @property
    def guards_on(self) -> bool:
        """The stop protection acts on real orders only: paper / live on IBKR, not shadow, not the demo simulator."""
        return (self.cfg.mode in ("paper", "live") and not isinstance(self.broker, SimBroker)
                and hasattr(self.broker, "place_protective"))

    def _in_session(self, now=None) -> bool:
        now = now or self.broker.now()
        d = now.date()
        return (mc.is_trading_day(d)
                and now.replace(hour=9, minute=30, second=0, microsecond=0) <= now < mc.close_time(d))

    def _open_by_symbol(self) -> dict[str, dict]:
        """Open journal trades by symbol (the oldest of a symbol: the one `record_exit_fill` books covers on)."""
        out: dict[str, dict] = {}
        for t in self.journal.open_trades():
            out.setdefault(t["symbol"], t)
        return out

    @staticmethod
    def _open_shares(t: dict) -> float:
        return (t.get("shares") or 0.0) - (t.get("exit_shares") or 0.0)

    async def _protect_event(self, level: str, title: str, text: str, key: str | None = None,
                             always_journal: bool = False) -> None:
        """A protection event: journal, high-priority push, and a line for the daily summary. With `key` at most
        once a day (a condition that lasts is reported again the next day); `always_journal` still writes the
        journal event on the repeats."""
        day = self.broker.today().isoformat()
        if key is not None:
            if self._alerted.get(key) == day:
                if always_journal:
                    self._log(level, "protect", f"{title}: {text}")
                return
            self._alerted[key] = day
        self._log(level, "protect", f"{title}: {text}")
        try:
            lines = list(json.loads(self.journal.get(f"protect:{day}", "[]") or "[]"))
        except ValueError:
            lines = []
        lines.append(f"{self.broker.now():%H:%M} {title}: {text}")
        self.journal.set(f"protect:{day}", json.dumps(lines[-50:]))
        await self.notifier.send(title, text, "high")

    async def protection_check(self) -> None:
        """Every pass of the service loop, on every day and at every hour (paper / live): each short of this bot has
        a working buy-stop for exactly its size at the trade's stop price (plus the target when the trade has one),
        or a working closing order for its full size. Anything else is repaired in the same pass.

        A quiet pass reads the position and order lists the IBKR connection keeps up to date (no request is sent)
        and the open trades from the journal; it writes nothing and sends nothing.
        """
        if not self.guards_on:
            return
        async with self.lock:
            try:
                await self._protection_pass()
            except (ConnectionError, OSError):
                raise
            except Exception as exc:
                err_txt = f"{type(exc).__name__}: {' '.join(str(exc).split())[:150]}"
                log.exception("stop protection check failed")
                await self._protect_event("error", "Stop check failed", f"{err_txt}; it runs again on the next pass",
                                          key=f"check:{type(exc).__name__}")

    async def _protection_pass(self) -> None:
        b = self.broker
        now = b.now()
        in_session = self._in_session(now)
        positions = await b.positions()
        orders = await b.open_orders()
        shorts = {p.symbol: p for p in positions if p.shares < 0}
        trades = self._open_by_symbol()
        # A short that is not in the journal yet (the first pass after its entry filled) or whose size differs from
        # the journal (a cover that is not booked yet, or a split): book this bot's new fills before judging it.
        unsure = {s for s, p in shorts.items()
                  if s not in trades or abs(self._open_shares(trades[s]) - abs(p.shares)) > 1e-6}
        if unsure and any(f.symbol in unsure and f.role in ("entry", "stop", "target", "exit", "manual")
                          and not self.journal.fill_seen(f.exec_id) for f in await b.fills_today()):
            await self._sync_fills()
            trades = self._open_by_symbol()

        todo = []
        for sym in sorted(set(shorts) & set(trades)):
            p = shorts[sym]
            t, stop, target, settled = await self._expected_protection(p, trades[sym])
            if not settled:
                continue                      # a size that differs from the journal: judged once it has lasted
            st = protection_status(abs(p.shares), [o for o in orders if o.symbol == sym], stop, target)
            todo.append((not st["oversize"], sym, p, t, stop, target, st))
        for sym in [s for s in self._mismatch_seen if s not in shorts or s not in trades]:
            del self._mismatch_seen[sym]
        for _, _, p, t, stop, target, st in sorted(todo, key=lambda x: x[:2]):   # a stop larger than the short first
            if await self._protect_one(p, t, stop, target, st, now, in_session):
                return                        # fills were booked: positions, orders and journal are read again next pass
        await self._sweep_orphans(shorts, orders)
        await self._report_missing(shorts, trades)
        await self._run_close_queue(shorts, trades, in_session)

    async def _expected_protection(self, p, t: dict) -> tuple[dict, float | None, float | None, bool]:
        """The journal trade, the stop and target the short `p` must have, and whether to act on them now. A share
        count that differs from the journal is a split (the journal trade is rewritten to post-split terms),
        another size (journal kept, the stop follows the broker's size) or unclear (no guess: the lowest of the
        possible stop prices, no target). The last two are acted on (and reported) only once they have lasted
        MISMATCH_SETTLE_S: the position list can be a moment behind a fill that the journal already has."""
        held, booked = abs(p.shares), self._open_shares(t)
        stop, target, sym = t.get("stop"), t.get("target"), t["symbol"]
        if abs(booked - held) <= 1e-6:
            self._mismatch_seen.pop(sym, None)
            return t, stop, target, True
        sr = split_ratio(booked, held, t.get("entry_price"), p.avg_cost)
        if sr["status"] == "split":
            self._mismatch_seen.pop(sym, None)
            t = await self._apply_split(p, t, sr["ratio"])
            return t, t.get("stop"), t.get("target"), True
        first = self._mismatch_seen.get(sym)
        if first is None or first[0] != held:
            first = self._mismatch_seen[sym] = (held, time.monotonic())
        cands = [c for c in sr["candidates"] if _finite(c) and c > 0]
        low = stop * min(cands) if cands and _finite(stop) and stop > 0 else None
        if time.monotonic() - first[1] < MISMATCH_SETTLE_S:
            return (t, stop, target, False) if sr["status"] == "size" else (t, low, None, False)
        seen = (f"IBKR is short {held:,.0f} sh at an average cost of {p.avg_cost:.4g}; the journal has "
                f"{booked:,.0f} sh sold at {t.get('entry_price') or 0.0:.4g}")
        if sr["status"] == "size":
            await self._protect_event(
                "error", f"Position size differs: {sym}",
                f"{seen}. The average cost did not move, so this is not a split. The stop follows IBKR's size at the "
                f"trade's stop price; the journal is not changed. Check the position.", key=f"size:{sym}")
            return t, stop, target, True
        await self._protect_event(
            "error", f"Split unclear: {sym}",
            f"{seen}. Ratio by cost {sr['by_cost'] or 0.0:.4g}, by shares {sr['by_shares'] or 0.0:.4g}: they do not "
            f"agree on one split ratio, so the journal is NOT changed. The stop is kept at the lowest candidate "
            f"price ({low if low is not None else float('nan'):.4g}) for IBKR's size, without a target. "
            f"Fix the trade by hand.", key=f"unclear:{sym}")
        return t, low, None, True

    async def _apply_split(self, p, t: dict, ratio: float) -> dict:
        """Rewrite the open journal trade to post-split terms and book the fractional share paid in cash."""
        sym, held, booked = t["symbol"], abs(p.shares), self._open_shares(t)
        frac = booked / ratio - held          # shares the broker settled in cash; there is no execution for them
        frac = 0.0 if abs(frac) < 1e-9 else frac
        mark = p.market_price if _finite(p.market_price) and p.market_price > 0 else p.avg_cost
        entry_new = (t.get("entry_price") or 0.0) * ratio
        # Booked as if that fraction was bought back at the broker's current mark (the last close in post-split
        # terms). IBKR's cash-in-lieu price is not known to the bot: the difference is at most one share's move.
        cash_pnl = frac * (entry_new - mark) if frac and entry_new > 0 and _finite(mark) else 0.0
        res = self.journal.apply_split(t["id"], ratio, held, cash_pnl)
        if res is None:
            return t
        old, new = res["old"], res["new"]
        cols = ("shares", "exit_shares", "entry_price", "stop", "target", "exit_price", "pnl", "borrow_base")
        self.journal.event("warn", "split", json.dumps({
            "trade_id": t["id"], "symbol": sym, "ratio": ratio, "broker_shares": held, "broker_avg_cost": p.avg_cost,
            "cash_shares": frac, "cash_price": mark, "cash_pnl": cash_pnl,
            "old": {c: old.get(c) for c in cols}, "new": {c: new.get(c) for c in cols}}))
        tgt = (f", target {old['target']:.4g} -> {new['target']:.4g}"
               if _finite(old.get("target")) and old["target"] > 0 else "")
        await self._protect_event(
            "warn", f"Split adjusted: {sym}",
            f"{ratio:g}-to-1 price ratio seen at IBKR ({booked:,.0f} -> {held:,.0f} sh short). Journal trade rewritten: "
            f"entry {old['entry_price'] or 0.0:.4g} -> {new['entry_price'] or 0.0:.4g}, stop {old['stop'] or 0.0:.4g} -> "
            f"{new['stop'] or 0.0:.4g}{tgt}. {frac:.3f} sh settled in cash, booked at {mark:.4g}: "
            f"P&L ${cash_pnl:+,.2f}.")
        return new

    def _exit_is_due(self, t: dict, now) -> bool:
        """Is it this check's job to (re)send the closing order of the short behind trade `t`? Yes once the short
        has reached its exit day and the decision cycle will not do it: it has already run today, or its window is
        over, or the exit is left over from an earlier day."""
        today = now.date()
        days = self.broker.trading_days_between(t["entry_date"], today.isoformat())
        if days < self.cfg.hold_days:
            return False
        close = mc.close_time(today)
        if (self.journal.get("last_decision_day") == today.isoformat()
                or now >= close - timedelta(minutes=MOC_LAST_MINUTES)):
            return True
        decide = close - timedelta(minutes=self.cfg.decision_minutes_before_close)
        return OVERDUE_EXIT_AT_OPEN and days > self.cfg.hold_days and now < decide

    async def _resend_exit(self, p, now) -> bool:
        """Send the closing order of a short that is due and has none working. True if a try was made (the short
        then has a closing order, or its stop back); False while waiting between tries."""
        sym = p.symbol
        if time.monotonic() < self._exit_retry_at.get(sym, 0.0):
            return False
        close = mc.close_time(now.date())
        decide = close - timedelta(minutes=self.cfg.decision_minutes_before_close)
        moc_ok = decide <= now < close - timedelta(minutes=MOC_LAST_MINUTES)
        try:
            how, refused = await self._exit_position(p, "exit due, no closing order working",
                                                     ("MOC", "MKT") if moc_ok else ("MKT",))
        except ReadOnlyError:
            raise
        except Exception as exc:
            err_txt = f"{type(exc).__name__}: {' '.join(str(exc).split())[:140]}"
            wait = max(0.0, self._exit_retry_at.get(sym, 0.0) - time.monotonic())
            await self._protect_event(
                "error", f"Exit failed: {sym}",
                f"{abs(p.shares):,.0f} sh are due to be bought back and IBKR accepted no closing order ({err_txt}). "
                f"The stop is back in place; next try in {wait / 60:.0f} min, then at longer intervals.",
                key=f"exitfail:{sym}", always_journal=True)
            return True
        await self._protect_event(
            "warn", f"Exit re-sent: {sym}",
            f"{abs(p.shares):,.0f} sh as {how}: the short was due and had no working closing order"
            + (f" (refused before it: {refused})" if refused else ""))
        if how == "MKT":
            await self._sync_fills()
        return True

    async def _cover_fill_waiting(self, symbol: str) -> bool:
        """Has a buy of this bot in `symbol` filled today without being booked in the journal yet?"""
        return any(f.symbol == symbol and f.side in ("BOT", "BUY") and f.role in ("stop", "target", "exit", "manual")
                   and not self.journal.fill_seen(f.exec_id) for f in await self.broker.fills_today())

    async def _protect_one(self, p, t: dict, stop, target, st: dict, now, in_session: bool) -> bool:
        """Check one short and repair it. True = fills were booked on the way, so the rest of this pass must not
        run on what was read before."""
        sym = p.symbol
        due = in_session and st["by"] != "closing" and self._exit_is_due(t, now)
        if (due or not st["protected"] or st["leftovers"]) and await self._cover_fill_waiting(sym):
            # A cover of this short has filled and is not booked yet, so the position list may be a moment behind
            # the fills (IBKR reports them separately): a stop that has just filled must not be "replaced". Book the
            # fills and look at everything again on the next pass before sending anything.
            await self._sync_fills()
            return True
        if due and await self._resend_exit(p, now):
            return True
        if st["protected"]:
            self._protect_fails.pop(sym, None)
            if st["leftovers"]:
                n, _ = await self.broker.cancel_orders(sym)
                await self._protect_event(
                    "warn", f"Stop cancelled: {sym}",
                    f"{n} protective order(s) were still open next to the working closing order for "
                    f"{abs(p.shares):,.0f} sh; cancelled so that only the closing order can fill")
            if st["no_reference"]:
                await self._protect_event(
                    "warn", f"No stop price in the journal: {sym}",
                    f"{abs(p.shares):,.0f} sh short; the stop order at IBKR "
                    f"({st['stop_order'].stop_price if st['stop_order'] else float('nan'):.4g}) is kept as it is",
                    key=f"noref:{sym}")
            return False
        if not in_session and time.monotonic() < self._night_stop.get(sym, (0, 0.0))[1]:
            return False
        await self._place_stop(p, stop, target, "; ".join(st["issues"]))
        return False

    async def _place_stop(self, p, stop, target, why: str, key: str | None = None) -> bool:
        """Cancel what is left of the symbol's protective orders and place a new GTC stop (and target) for the size
        of the short as it is now. True if the stop is working. `key`: push at most once a day (journal always)."""
        b, sym, held = self.broker, p.symbol, abs(p.shares)
        has_target = _finite(target) and target > 0
        if self._open_by_symbol().get(sym) is None:
            return False                      # its trade was closed by a fill booked a moment ago: nothing to protect
        try:
            if not (_finite(stop) and stop > 0):
                raise ValueError("the journal has no stop price for this trade")
            _, confirmed = await b.cancel_orders(sym)
            if not confirmed:
                raise RuntimeError("IBKR did not confirm the cancel of the old protective orders")
            info = await b.place_protective(sym, held, stop, target if has_target else 0.0)
        except (ConnectionError, OSError):
            raise
        except Exception as exc:
            await self._stop_failed(p, why, f"{type(exc).__name__}: {' '.join(str(exc).split())[:140]}")
            return False
        self._protect_fails.pop(sym, None)
        self._night_stop.pop(sym, None)
        if self.problem.startswith(f"NO STOP on {sym}"):
            self.problem = ""
        await self._protect_event(
            "warn", f"Stop restored: {sym}",
            f"{held:,.0f} sh short: {why}. New GTC stop for {info.quantity:,.0f} sh at {info.stop_price:.4g}"
            + (f", target {round_price(target):.4g}" if has_target else "") + f" ({info.status})",
            key=key, always_journal=True)
        return True

    async def _stop_failed(self, p, why: str, err_txt: str) -> None:
        """A stop could not be placed: alert, count the try, and after PROTECT_FAIL_PASSES tries in regular hours buy
        the short back at market. Outside regular hours nothing can be bought back: it keeps trying (on the first
        NIGHT_STOP_TRIES passes, then once a minute) and the count starts at the open."""
        sym, held = p.symbol, abs(p.shares)
        in_session = self._in_session()
        fails = self._protect_fails.get(sym, 0) + (1 if in_session else 0)
        self._protect_fails[sym] = fails
        if not in_session:
            n = self._night_stop.get(sym, (0, 0.0))[0] + 1
            self._night_stop[sym] = (n, time.monotonic() + 60.0 if n >= NIGHT_STOP_TRIES else 0.0)
        self.problem = f"NO STOP on {sym}: {err_txt}"
        await self._protect_event(
            "error", f"NO STOP: {sym}",
            f"{held:,.0f} sh short ({why}) and a new stop could not be placed: {err_txt}. "
            + (f"Trying again on every pass; after {PROTECT_FAIL_PASSES} failed tries the short is bought back at "
               f"market." if in_session else
               f"Trying again (every minute after the first tries); from the open, {PROTECT_FAIL_PASSES} failed "
               f"tries and the short is bought back at market."),
            key=f"nostop:{sym}")
        if in_session and fails >= PROTECT_FAIL_PASSES:
            await self._forced_cover(p, err_txt)

    async def _forced_cover(self, p, err_txt: str) -> None:
        """No stop could be placed in PROTECT_FAIL_PASSES tries in regular hours: buy the short back at market."""
        b, sym, held = self.broker, p.symbol, abs(p.shares)
        try:
            await b.cancel_orders(sym)
            await b.cancel_orders(sym, ("gs-exit", "gs-manual"))
            info = await b.cover(sym, p.shares, "MKT")
        except (ConnectionError, OSError):
            raise
        except Exception as exc:
            await self._protect_event(
                "error", f"FORCED COVER FAILED: {sym}",
                f"{held:,.0f} sh short with NO STOP, and the market order to buy them back was refused "
                f"({type(exc).__name__}: {' '.join(str(exc).split())[:120]}). Both are tried again on every pass. "
                f"Close the position by hand in IBKR.", key=f"coverfail:{sym}")
            return
        self._protect_fails.pop(sym, None)
        await self._protect_event(
            "error", f"Forced cover: {sym}",
            f"{held:,.0f} sh bought back at market ({info.status}): no stop could be placed in "
            f"{PROTECT_FAIL_PASSES} tries in regular hours ({err_txt})")
        await self._sync_fills()

    async def _restore_stop(self, symbol: str, why: str, key: str | None = None) -> bool:
        """After a closing order failed: put the stop (and target) back for the position as it is now."""
        p = next((x for x in await self.broker.positions() if x.symbol == symbol and x.shares < 0), None)
        t = self._open_by_symbol().get(symbol)
        if p is None or t is None:
            return False
        t, stop, target, _ = await self._expected_protection(p, t)
        return await self._place_stop(p, stop, target, why, key=key)

    async def _sweep_orphans(self, shorts: dict, orders: list) -> None:
        """Protective orders (stop / target) of this bot in a symbol where the account is not short, so that a stale
        stop can never buy shares and leave the account long. Bracket legs of an entry that has not filled yet are
        left alone, and an order must have been seen for ORPHAN_GRACE_S first (a fill can reach the order list a
        moment before the position list)."""
        waiting = {o.order_id for o in orders if o.role == "entry" and o.status not in DONE_STATES}
        seen: dict[int, float] = {}
        due: dict[str, list] = {}
        for o in orders:
            if o.role not in ("stop", "target") or o.status in DONE_STATES or o.symbol in shorts:
                continue
            if o.parent_id and o.parent_id in waiting:
                continue
            seen[o.order_id] = self._orphan_seen.get(o.order_id, time.monotonic())
            if time.monotonic() - seen[o.order_id] >= ORPHAN_GRACE_S:
                due.setdefault(o.symbol, []).append(o)
        self._orphan_seen = seen
        for sym, lst in sorted(due.items()):
            n, confirmed = await self.broker.cancel_orders(sym)
            what = ", ".join(f"{o.role} {o.quantity:,.0f} sh at {(o.stop_price or o.limit_price or 0.0):.4g}"
                             for o in lst)
            await self._protect_event(
                "warn", f"Orphan orders cancelled: {sym}",
                f"{n} order(s) without a short position ({what})" + ("" if confirmed else "; cancel not confirmed yet"))

    async def _report_missing(self, shorts: dict, trades: dict) -> None:
        """An open journal trade whose symbol is not short at the broker, with no cover fill of today waiting to be
        booked: reported (once a day), never traded on."""
        missing = [s for s in trades if s not in shorts]
        if not missing:
            self._missing_seen.clear()
            return
        booked_later = {f.symbol for f in await self.broker.fills_today()
                        if f.side in ("BOT", "BUY") and f.role in ("stop", "target", "exit", "manual")
                        and not self.journal.fill_seen(f.exec_id)}
        for sym in missing:
            if sym in booked_later:
                self._missing_seen.pop(sym, None)
                continue
            first = self._missing_seen.setdefault(sym, time.monotonic())
            if time.monotonic() - first >= ORPHAN_GRACE_S:
                t = trades[sym]
                await self._protect_event(
                    "error", f"No position: {sym}",
                    f"The journal has an open short of {self._open_shares(t):,.0f} sh (entered {t['entry_date']}) but "
                    f"IBKR shows no short in {sym} and no cover fill today. Nothing is traded on it; check it and "
                    f"close the trade by hand.", key=f"missing:{sym}")
        for sym in [s for s in self._missing_seen if s not in missing]:
            del self._missing_seen[sym]

    def _queue(self) -> list[str]:
        if self._close_queue is None:
            try:
                self._close_queue = [str(x) for x in json.loads(self.journal.get("close_queue", "[]") or "[]")]
            except ValueError:
                self._close_queue = []
        return self._close_queue

    def _queue_close(self, symbol: str) -> None:
        q = self._queue()
        if symbol not in q:
            q.append(symbol)
            self.journal.set("close_queue", json.dumps(q))

    async def _run_close_queue(self, shorts: dict, trades: dict, in_session: bool) -> None:
        """Covers asked for from the app outside regular hours: sent as market orders on the first pass of the
        session. Until then the stop stays; it is cancelled only seconds before the cover can fill."""
        q = self._queue()
        if not q or not in_session:
            return
        sent = False
        for sym in list(q):
            p = shorts.get(sym)
            if p is None or sym not in trades:
                q.remove(sym)
                continue
            if time.monotonic() < self._exit_retry_at.get(sym, 0.0):
                continue
            if await self._cover_fill_waiting(sym) or self._open_by_symbol().get(sym) is None:
                await self._sync_fills()      # its stop or target filled at the open: the position list is behind
                sent = False
                break
            try:
                await self._cover(sym, p.shares, "MKT", "closed from the app, sent at the open")
            except ReadOnlyError:
                raise
            except Exception as exc:
                self._exit_retry_at[sym] = time.monotonic() + EXIT_RETRY_S
                await self._protect_event(
                    "error", f"Queued close failed: {sym}",
                    f"{abs(p.shares):,.0f} sh: the market order was refused ({type(exc).__name__}: "
                    f"{' '.join(str(exc).split())[:120]}). The stop is back in place; next try in "
                    f"{EXIT_RETRY_S:.0f} s.", key=f"queuefail:{sym}")
                continue
            q.remove(sym)
            sent = True
            await self._protect_event(
                "warn", f"Queued close sent: {sym}",
                f"{abs(p.shares):,.0f} sh bought back at market at the open (asked for from the app outside regular "
                f"hours; the stop stayed in place until now)")
        self.journal.set("close_queue", json.dumps(q))
        if sent:
            await self._sync_fills()

    # ----------------------------------------------------------------- daily decision
    def _peer_realized(self, since: str) -> float:
        if self.peer_realized is None:
            return 0.0
        try:
            v = float(self.peer_realized(since))
        except Exception:
            log.exception("peer realized P&L unavailable")
            return 0.0
        return v if math.isfinite(v) else 0.0

    def _peer_maint(self) -> float:
        if self.peer_maint is None:
            return 0.0
        try:
            v = float(self.peer_maint())
        except Exception:
            log.exception("peer maintenance margin unavailable")
            return 0.0
        return max(0.0, v) if math.isfinite(v) else 0.0

    def _peak_and_ytd(self, today: str) -> tuple[float | None, float]:
        year_start = f"{today[:4]}-01-01"
        return (self.journal.peak_adj_since(year_start),
                self.journal.realized_net_since(year_start) - self.journal.open_borrow_fees()
                + self._peer_realized(year_start))

    def _book_exposure(self, today: str, bot_shorts: list, open_syms: set[str]) -> float:
        """Market value ($) of the shorts in `open_syms`: real positions, or the virtual book in shadow mode."""
        total = 0.0
        if self.read_only:
            for r in self.journal.twin_rows(kinds=("shadow",), statuses=("waiting", "open")):
                if r["symbol"] in open_syms:
                    px = r["m_mark"] if _finite(r["m_mark"]) else r["plan_price"]
                    total += abs(r["shares"] or 0.0) * (px if _finite(px) else 0.0)
            return total
        for p in bot_shorts:
            if p.symbol not in open_syms:
                continue
            px = p.market_price if _finite(p.market_price) and p.market_price > 0 else p.avg_cost
            if not (_finite(px) and px > 0):
                return math.inf  # unknown price: fail safe, the cap then blocks new shorts
            total += abs(p.shares) * px
        return total

    def _year_start_adj(self, today: str) -> float | None:
        """Equity (net of the tax owed) this year started from, for the house-money sizing.

        A manual reset (`reset-year-start`, e.g. after a deposit or withdrawal) wins within its own year; otherwise
        it is the first equity the bot recorded this year.
        """
        manual_day = self.journal.get("year_start_day")
        if manual_day and manual_day[:4] == today[:4]:
            return float(self.journal.get("year_start_adj"))
        first = self.journal.first_equity_since(f"{today[:4]}-01-01")
        return float(first["adj"]) if first else None

    def _strategy_account_and_shorts(self, real_acct: AccountInfo, all_shorts: list) -> tuple[AccountInfo, list]:
        """Isolate this strategy's $100k ledger and open shorts from other money/positions in the IBKR account.

        The ledger is the equity the backtest engine sizes on: starting capital + closed P&L + open P&L, less the
        borrow fees booked on closed and open shorts (`_accrue_borrow`). Cash interest is not added here (the combo
        ledger accrues its own). Margin in use is the maintenance requirement of the open shorts, from the same
        function the backtest uses.
        """
        if self.cfg.mode == "demo" or isinstance(self.broker, SimBroker):
            return real_acct, all_shorts
        journal_syms = {t["symbol"] for t in self.journal.open_trades()}
        bot_shorts = [p for p in all_shorts if p.symbol in journal_syms]
        w0 = float(self.cfg.initial_capital)
        realized_all = self.journal.realized_net_since("0000-01-01") + self._peer_realized("0000-01-01")
        unrealized = sum(p.unrealized_pnl for p in bot_shorts if _finite(p.unrealized_pnl))
        nlv = max(1.0, w0 + realized_all + unrealized - self.journal.open_borrow_fees())
        bot_maint = self._peer_maint()
        for p in bot_shorts:
            px = p.market_price if _finite(p.market_price) and p.market_price > 0 else p.avg_cost
            # unknown price: the requirement is infinite, so the margin cap then blocks new shorts (fail safe)
            bot_maint += abs(p.shares) * short_maintenance_per_share(px if _finite(px) else 0.0)
        bot_excess = max(0.0, nlv - bot_maint)
        if _finite(real_acct.excess_liquidity):
            bot_excess = min(bot_excess, max(0.0, real_acct.excess_liquidity))
        return AccountInfo(real_acct.account_id, nlv, nlv, bot_maint, bot_excess), bot_shorts

    def _last_exit(self, symbol: str) -> str | None:
        """Last exit for the cooldown: real trades, plus the virtual book in shadow mode."""
        days = [self.journal.last_exit_date(symbol)]
        if self.read_only:
            days.append(self.journal.twin_last_exit(symbol))
        days = [d for d in days if d]
        return max(days) if days else None

    async def _untested_type(self, symbol: str) -> str:
        """"" when the symbol is a security type the research traded, else the reason it is not shorted. A failed
        lookup also blocks the short (fail closed). Brokers without a type lookup (demo and test brokers, whose
        symbols come from the research data) are not filtered."""
        b = self.broker
        if not hasattr(b, "stock_type"):
            return ""
        try:
            kind = await b.stock_type(symbol)
        except (ConnectionError, OSError):
            raise
        except Exception as exc:
            return f"security type lookup failed ({type(exc).__name__}): not shorted"
        if kind in TESTED_STOCK_TYPES:
            return ""
        return f"{kind or 'unknown security type'}: not common stock, outside the tested universe"

    def _actual_fee(self, quoted: float | None) -> float:
        """Borrow rate for estimating what the account pays: the demo broker charges the backtest's rate."""
        if self.cfg.mode == "demo" or quoted is None or not _finite(quoted):
            return self.cfg.borrow_annual
        return float(quoted)

    def _accrue_borrow(self, day: str, held: set[str] | None = None, symbol: str | None = None) -> None:
        """Book the borrow fee of the open shorts up to `day`.

        - `borrow_accrual_mode == "backtest"` (default): backtest engine formula (`TradingEngine.on_market_day`, step 3)
          — trading days * market value at previous close * entry rate / 252.
        - `borrow_accrual_mode == "ibkr"`: IBKR settled SLB formula — calendar days * `ceil(1.02 * prev_close)` *
          shares * live annual rate / 360 (charging 3 calendar days across weekends).
        """
        ibkr_mode = getattr(self.cfg, "borrow_accrual_mode", "backtest") == "ibkr"
        for t in self.journal.open_trades():
            if symbol is not None and t["symbol"] != symbol:
                continue
            last = t.get("borrow_day") or t["entry_date"]
            if ibkr_mode:
                cal_days = (date.fromisoformat(day) - date.fromisoformat(last)).days if day > last else 0
                if cal_days <= 0:
                    continue
                fee = 0.0
                if held is None or t["symbol"] in held:
                    base = t.get("borrow_base")
                    if not (_finite(base) and base > 0):
                        rem_sh = max(0.0, float(t["shares"] or 0.0) - float(t["exit_shares"] or 0.0))
                        ep = float(t["entry_price"] or 0.0)
                        col_px = max(1.0, float(math.ceil(round(1.02 * ep, 8)))) if ep > 0 else 0.0
                        base = rem_sh * col_px
                    eod_r_s = self.journal.get(f"borrow_rate_eod:{t['id']}")
                    eod_r = float(eod_r_s) if eod_r_s is not None else None
                    live_r = (self.broker.current_borrow_fee(t["symbol"])
                              if hasattr(self.broker, "current_borrow_fee") else None)
                    rate = (eod_r if _finite(eod_r)
                            else float(live_r) if _finite(live_r)
                            else (t["borrow_rate"] if _finite(t.get("borrow_rate")) else self.cfg.borrow_annual))
                    fee = max(0.0, cal_days * base * rate / 360.0)
                self.journal.add_borrow_fee(t["id"], fee, day)
                continue
            nights = self.broker.trading_days_between(last, day) if day > last else 0
            if nights <= 0:
                continue
            fee = 0.0
            if held is None or t["symbol"] in held:
                base = t.get("borrow_base")
                if not (_finite(base) and base > 0):  # no close recorded since the entry: the value sold
                    base = (t["shares"] - (t["exit_shares"] or 0.0)) * (t["entry_price"] or 0.0)
                rate = t["borrow_rate"] if _finite(t.get("borrow_rate")) else self.cfg.borrow_annual
                fee = max(0.0, nights * base * rate / 252.0)
            self.journal.add_borrow_fee(t["id"], fee, day)

    def _mark_borrow_base(self, shorts: list) -> None:
        """After the close: store each open short's collateral/market value for the next night's borrow."""
        ibkr_mode = getattr(self.cfg, "borrow_accrual_mode", "backtest") == "ibkr"
        by_sym = {p.symbol: p for p in shorts}
        for t in self.journal.open_trades():
            p = by_sym.get(t["symbol"])
            if p is None:
                continue
            px = p.market_price if _finite(p.market_price) and p.market_price > 0 else p.avg_cost
            if _finite(px) and px > 0:
                unit = max(1.0, float(math.ceil(round(1.02 * px, 8)))) if ibkr_mode else px
                self.journal.set_borrow_base(t["id"], abs(p.shares) * unit)
                if ibkr_mode and hasattr(self.broker, "current_borrow_fee"):
                    lr = self.broker.current_borrow_fee(t["symbol"])
                    if _finite(lr):
                        self.journal.set(f"borrow_rate_eod:{t['id']}", f"{float(lr):.8f}")

    def _twin_set_kind(self, day: str, symbol: str, kind: str, note: str) -> None:
        for r in self.journal.twin_rows(day=day):
            if r["symbol"] == symbol:
                self.journal.twin_update(r["id"], kind=kind, note=note)

    async def _fetch_bars(self, requests: dict[str, int]) -> dict[str, list]:
        """Daily bars for several symbols at once ({symbol: days of history})."""
        sem = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def one(sym: str, days: int):
            async with sem:
                try:
                    return sym, await self.broker.daily_bars(sym, days=days)
                except Exception as exc:
                    log.warning("no bars for %s: %s", sym, type(exc).__name__)
                    return sym, None

        return dict(await asyncio.gather(*(one(s, d) for s, d in requests.items())))

    async def _virtual_book(self, today: str) -> list[dict]:
        """Shadow mode's open virtual shorts, and which of them leave the book today (as the backtest would)."""
        rows = self.journal.twin_rows(kinds=("shadow",), statuses=("waiting", "open"))
        bars_by = await self._fetch_bars({r["symbol"]: 5 for r in rows})
        out = []
        for r in rows:
            bars = bars_by.get(r["symbol"]) or []
            bar = bars[-1] if bars and bars[-1].day[:10] == today and _finite(bars[-1].close) else None
            why = ""
            if bar is not None and r["status"] == "open":
                if bar.high >= r["m_stop"]:
                    why = "stop"
                elif r["m_target"] > 0 and bar.low <= r["m_target"]:
                    why = "target"
                elif self.broker.trading_days_between(r["day"], today) >= self.cfg.hold_days:
                    why = "day 3"
            out.append({"symbol": r["symbol"], "exits_today": bool(why), "why": why})
        return out

    async def _cancel_all_preborrow(self) -> float:
        """Cancel any working gs-preborrow orders; never raises."""
        if self.read_only or not hasattr(self.broker, "cancel_preborrow_orders"):
            return 0.0
        try:
            return float(await self.broker.cancel_preborrow_orders(None, ref="gs-preborrow") or 0.0)
        except Exception as exc:
            log.warning("cancel_preborrow_orders failed: %s", type(exc).__name__)
            return 0.0

    async def preborrow_cycle(self) -> dict:
        """Intraday locate-locking scan (e.g. 13:30 ET and 14:45 ET): find today's +50%..+100%+ runners that pass
        the t-1 eligibility gates and place a resting high-limit DAY short order (`gs-preborrow`, 3x above market)
        to reserve IBKR SLB shares before the afternoon pool drains. Released/converted at 15:45 ET."""
        from dataclasses import replace

        async with self.lock:
            b = self.broker
            today = b.today().isoformat()
            if self.read_only or self.cfg.mode == "demo" or not getattr(self.cfg, "preborrow_enabled", True):
                return {"day": today, "locked": 0, "checked": 0, "note": "disabled or read-only"}
            if self.paused:
                await self._cancel_all_preborrow()
                return {"day": today, "locked": 0, "checked": 0, "note": "paused"}
            if not hasattr(b, "place_preborrow_lock") or not hasattr(b, "preborrow_orders"):
                return {"day": today, "locked": 0, "checked": 0, "note": "broker does not support preborrow"}
            if hasattr(b, "refresh_borrow"):
                b.refresh_borrow(force=True)

            entry_day = {t["symbol"]: t["entry_date"] for t in self.journal.open_trades()}
            all_shorts = [p for p in await b.positions() if p.shares < 0]
            shorts = [p for p in all_shorts if p.symbol in entry_day]
            held = {p.symbol for p in shorts}
            exiting = {
                p.symbol for p in shorts
                if entry_day.get(p.symbol) and b.trading_days_between(entry_day[p.symbol], today) >= self.cfg.hold_days
            }
            open_syms = held - exiting
            raw_acct = await b.account()
            acct, bot_shorts = self._strategy_account_and_shorts(raw_acct, all_shorts)
            nlv = acct.net_liquidation
            slots = self.cfg.max_positions - len(open_syms)
            existing = await b.preborrow_orders("gs-preborrow")
            if slots <= 0 or not _finite(nlv) or nlv <= 0:
                return {"day": today, "locked": len(existing), "checked": 0, "note": "all slots in use"}

            movers = await b.movers()
            sem = asyncio.Semaphore(FETCH_CONCURRENCY)

            async def fetch(sym: str):
                async with sem:
                    try:
                        return await b.daily_bars(sym)
                    except Exception:
                        return None

            histories = await asyncio.gather(*(fetch(s) for s in movers))
            gross_short = self._book_exposure(today, bot_shorts, open_syms)
            peak_adj, realized_ytd = self._peak_and_ytd(today)
            year_start = self._year_start_adj(today)

            candidates = []
            for sym, bars in zip(movers, histories):
                try:
                    if not bars or len(bars) < 2 or bars[-1].day[:10] != today:
                        continue
                    cur = bars[-1]
                    # Safety guard: if an already-locked symbol rallied within 30% of its high-limit price, raise it now
                    if sym in existing and existing[sym].limit_price is not None:
                        if max(cur.high, cur.close) >= existing[sym].limit_price * 0.70:
                            old_qty = existing[sym].quantity
                            await b.cancel_preborrow_orders(sym, ref="gs-preborrow")
                            existing.pop(sym, None)
                            new_lmt = max(cur.high * 3.0, cur.close * 3.5, 1.0)
                            info = await b.place_preborrow_lock(sym, old_qty, new_lmt, ref="gs-preborrow")
                            if info.quantity > 0:
                                existing[sym] = info
                                self._log("info", "preborrow", f"Raised preborrow limit on {sym} ({info.quantity:,.0f} sh) to {info.limit_price:.2f}")
                    built = build_inputs(sym, bars, await b.gate_info(sym, bars))
                    if built is None:
                        continue
                    pre, bar = built
                    sig = evaluate_candidate(pre, bar, self._default_quote, self.engine_cfg)
                    confirmed = sig is not None
                    if sig is None and pre.prev_close > 0 and bar.dollar_vol >= 4_000_000.0:
                        surge = bar.high / pre.prev_close - 1.0
                        min_surge = 0.48 if self.cfg.enable_d2 else 0.95
                        if surge >= min_surge:
                            fade_c = min(bar.close, bar.open * 0.97, max(bar.low, pre.prev_close * (1.35 if surge >= 1.0 else 1.15)))
                            faded_bar = replace(bar, close=fade_c, low=min(bar.low, fade_c), dollar_vol=max(bar.dollar_vol, 10_000_000.0))
                            sig = evaluate_candidate(pre, faded_bar, self._default_quote, self.engine_cfg)
                    if sig is not None and await self._untested_type(sym):
                        continue                     # an ETF / ETN / fund: no locate is reserved for it
                    if sig is not None:
                        prio = (0 if confirmed else 1) if not sig.d2 else (2 if confirmed else 3)
                        candidates.append((prio, -sig.score if math.isfinite(sig.score) else 1e9, sig.ticker_idx, sig, bars, bar))
                except Exception as exc:
                    log.warning("preborrow skip %s: %s", sym, type(exc).__name__)

            candidates.sort(key=lambda x: (x[0], x[1], x[2]))
            new_locks = 0
            checked = 0
            for _, _, _, sig, bars, bar in candidates:
                if len(existing) >= slots:
                    break
                sym = sig.ticker
                if sym in open_syms or sym in exiting or sym in existing:
                    continue
                last_exit = self._last_exit(sym)
                if last_exit and b.trading_days_between(last_exit, today) < self.cfg.cooldown_days:
                    continue
                checked += 1
                setattr(b, "_borrow_stage", "preborrow")
                borrow = await b.borrow_check(sym, bars)
                if borrow.get("split_flag") or not borrow.get("shortable") or (borrow.get("available") or 0) <= 0:
                    continue
                fee = borrow.get("fee")
                if fee is not None and fee > self.cfg.max_borrow_annual:
                    continue
                ref_px = bar.close if _finite(bar.close) and bar.close > 0 else sig.ref_close
                entry = compute_entry_and_brackets(ref_px, bar.high, self.engine_cfg, is_d2=sig.d2)[0]
                size = size_bet(self.cfg, sig, entry, acct, peak_adj, realized_ytd, self.model, year_start,
                                gross_short=gross_short)
                shares = float(int(min(size.notional / entry, borrow["available"]))) if entry > 0 else 0.0
                if shares <= 0 or size.notional < 100:
                    continue
                high_lmt = max(bar.high * 3.0, ref_px * 3.5, 1.0)
                try:
                    info = await b.place_preborrow_lock(sym, shares, high_lmt, ref="gs-preborrow")
                    if info.quantity <= 0:
                        continue
                    existing[sym] = info
                    new_locks += 1
                    gross_short += info.quantity * ref_px
                    fee_str = f"{fee:.0%}/yr" if fee is not None else "n/a"
                    self._log("info", "preborrow",
                              f"Locked {info.quantity:,.0f} sh of {sym} ({sig.setups_str}, avail {borrow['available']:,.0f}, "
                              f"fee {fee_str}) via DAY LMT @ {info.limit_price:.2f}")
                except Exception as exc:
                    err_s = str(exc)
                    if ibkr_block_reason(err_s):
                        # IBKR will not open this name today (risk desk / compliance): the 15:45 decision skips it
                        self.journal.set(f"ibkr_block:{today}:{sym}", " ".join(err_s.split())[-160:])
                    self._log("warn", "preborrow", f"Preborrow lock {sym} failed: {type(exc).__name__}: {err_s[:120]}")

            return {"day": today, "locked": len(existing), "new_locks": new_locks, "checked": checked}

    async def decision_cycle(self, allow_entries: bool = True) -> dict:
        async with self.lock:
            b = self.broker
            today = b.today().isoformat()
            await self._sync_fills()

            # 1. Positions and today's exits. Shadow mode has no real positions, so it keeps a virtual book.
            if hasattr(b, "refresh_borrow"):
                b.refresh_borrow(force=True)
            exiting: set[str] = set()
            if self.read_only:
                book = await self._virtual_book(today)
                self.journal.set("last_decision_day", today)
                held = {v["symbol"] for v in book}
                exiting = {v["symbol"] for v in book if v["exits_today"]}
            else:
                entry_day = {t["symbol"]: t["entry_date"] for t in self.journal.open_trades()}
                all_shorts = [p for p in await b.positions() if p.shares < 0]
                self.journal.set("last_decision_day", today)
                # borrow for the night that ended today, before the ledger is read for sizing (as the backtest)
                self._accrue_borrow(today, held={p.symbol for p in all_shorts})
                shorts = all_shorts if self.cfg.mode == "demo" else [p for p in all_shorts if p.symbol in entry_day]
                held = {p.symbol for p in shorts}
                spike_cap = float(getattr(self.cfg, "borrow_spike_exit_annual", 0.0) or 0.0)
                for p in shorts:
                    d0 = entry_day.get(p.symbol)
                    days_held = b.trading_days_between(d0, today) if d0 else 0
                    exit_why = ""
                    if d0 and days_held >= self.cfg.hold_days:
                        exit_why = "day-3 exit"
                    elif d0 and days_held >= 1 and spike_cap > 0 and hasattr(b, "current_borrow_fee"):
                        live_fee = b.current_borrow_fee(p.symbol)
                        if _finite(live_fee) and float(live_fee) > spike_cap:
                            exit_why = f"borrow spike ({float(live_fee):.0%}/yr)"
                    if exit_why:
                        try:
                            if self.guards_on and protection_status(
                                    abs(p.shares), [o for o in await b.open_orders() if o.symbol == p.symbol],
                                    None, None)["by"] == "closing":
                                exiting.add(p.symbol)   # its closing order is working already (sent by the stop check)
                                continue
                            # Paper / live: if IBKR refuses the market-on-close the short is bought back at market
                            # now; if that is refused too, the stop is back in place and the stop check keeps trying.
                            how, refused = await self._exit_position(
                                p, exit_why, ("MOC", "MKT") if self.guards_on else ("MOC",))
                            exiting.add(p.symbol)
                            if exit_why.startswith("borrow spike"):
                                self._log("warn", "borrow", f"Early {how} cover on {p.symbol} ({abs(p.shares):,.0f} sh): {exit_why}")
                            if refused:
                                await self._protect_event(
                                    "warn", f"Exit sent at market: {p.symbol}",
                                    f"{abs(p.shares):,.0f} sh bought back with a {how} order instead of the "
                                    f"market-on-close (refused: {refused})")
                        except Exception as exc:
                            err_txt = f"{type(exc).__name__}: {' '.join(str(exc).split())[:140]}"
                            self.problem = f"Exit failed ({p.symbol}): {err_txt}"
                            self._log("error", "order", f"{exit_why} for {p.symbol} failed: {err_txt}")
                            await self.notifier.send(
                                f"Exit failed: {p.symbol}",
                                f"{err_txt}. The stop is back in place; the exit is tried again from the next minute on"
                                if self.guards_on else f"{err_txt} — check position in IBKR", "high")
                await self._sync_fills()

            summary = {"day": today, "candidates": 0, "placed": 0, "exits": len(exiting), "note": ""}
            if not allow_entries:
                summary["note"] = "entries off for the last days of the demo data"
                self.last_decision = summary
                return summary
            # While paused, signals are still checked and tracked (not traded), so the edge check keeps learning
            # and can tell when results recover.
            record_only = self.paused
            if record_only:
                summary["note"] = "paused: no new shorts"

            # 2. New shorts
            raw_acct = await b.account()
            raw_shorts = [p for p in await b.positions() if p.shares < 0]
            acct, bot_shorts = self._strategy_account_and_shorts(raw_acct, raw_shorts)
            if self.zab_peer is not None and not self.read_only and _finite(raw_acct.excess_liquidity):
                # ZAB (intraday) is flat when these closing shorts fill, and sells what the pre-trade margin check
                # needs before each order below: size on the excess liquidity without ZAB's margin, as the backtest.
                try:
                    zab_margin = float(await self.zab_peer.margin_in_use(today))
                except Exception as exc:
                    log.warning("ZAB margin in use unavailable: %s", type(exc).__name__)
                    zab_margin = 0.0
                if _finite(zab_margin) and zab_margin > 0:
                    acct = AccountInfo(acct.account_id, acct.net_liquidation, acct.cash, acct.maint_margin,
                                       min(max(0.0, acct.net_liquidation - acct.maint_margin),
                                           max(0.0, raw_acct.excess_liquidity) + zab_margin))
            nlv = acct.net_liquidation
            open_syms = held - exiting
            slots = self.cfg.max_positions - len(open_syms)
            # Short exposure that stays on the book through today's close (day-3 MOC exits leave at the same time
            # the new close orders fill, as in the backtest), plus every new short sent below.
            gross_short = self._book_exposure(today, bot_shorts, open_syms)
            if not record_only and (slots <= 0 or not math.isfinite(nlv) or nlv <= 0):
                summary["note"] = "all slots in use" if slots <= 0 else "no equity"
                self.last_decision = summary
                return summary

            candidates = []
            cycle_problems: list[str] = []
            fetch_errors: list[str] = []
            valid_today_bars = 0
            t0 = time.monotonic()
            movers = await b.movers()
            sem = asyncio.Semaphore(FETCH_CONCURRENCY)

            async def fetch(sym: str):
                async with sem:
                    try:
                        return await b.daily_bars(sym)
                    except Exception as exc:
                        detail = str(exc).strip()[:160] or type(exc).__name__
                        fetch_errors.append(f"{sym}: {detail}")
                        log.warning("skipping %s: %s", sym, detail)
                        return None

            histories = await asyncio.gather(*(fetch(s) for s in movers))
            for sym, bars in zip(movers, histories):
                try:
                    if not bars or len(bars) < 2 or bars[-1].day[:10] != today:
                        continue
                    valid_today_bars += 1
                    built = build_inputs(sym, bars, await b.gate_info(sym, bars))
                    if built is None:
                        continue
                    sig = evaluate_candidate(built[0], built[1], self._default_quote, self.engine_cfg)
                    if sig is not None:
                        why_not = await self._untested_type(sym)
                        if why_not:   # journaled, but no twin row: it is not part of the edge or locate statistics
                            self.journal.record_signal(today, sym, float(sig.score), sig.setups_str, "skipped",
                                                       why_not, 0.0)
                            continue
                        candidates.append((sig, bars))
                except Exception as exc:
                    log.warning("skipping %s: %s", sym, type(exc).__name__)
            # 100%+ setups get slot priority; D2 fills remaining idle slots, ranked by score
            candidates.sort(
                key=lambda c: (
                    1 if c[0].d2 else 0,
                    -c[0].score if math.isfinite(c[0].score) else 1e9,
                    c[0].ticker_idx,
                )
            )
            summary["candidates"] = len(candidates)
            summary["scan_s"] = round(time.monotonic() - t0, 1)
            if self.cfg.mode != "demo":
                if movers and valid_today_bars == 0:
                    err_hint = f" ({fetch_errors[0]})" if fetch_errors else ""
                    scan_err = f"Scan failed: 0/{len(movers)} movers returned {today} bar{err_hint}"
                    cycle_problems.append(scan_err)
                    summary["note"] = scan_err[:120]
                    self._log("error", "scan", scan_err)
                    await self.notifier.send("Gap Short scan failed", scan_err, "high")
                elif movers and len(fetch_errors) >= max(5, len(movers) // 3):
                    scan_warn = f"Scan degraded: {len(fetch_errors)}/{len(movers)} bar fetches failed ({fetch_errors[0]})"
                    cycle_problems.append(scan_warn)
                    self._log("warn", "scan", scan_warn)
                self._log("info", "scan", f"Checked {len(movers)} movers ({valid_today_bars} current) in {summary['scan_s']:.0f} s: "
                                          f"{len(candidates)} signals")

            peak_adj, realized_ytd = self._peak_and_ytd(today)
            year_start = self._year_start_adj(today)
            prelocked = (await b.preborrow_orders("gs-preborrow")
                         if not self.read_only and hasattr(b, "preborrow_orders") else {})
            if prelocked and hasattr(b, "cancel_preborrow_orders"):
                cand_syms = {sig.ticker for sig, _ in candidates} if (not record_only and slots > 0) else set()
                for lsym in [s for s in list(prelocked) if s not in cand_syms or s in open_syms or s in exiting]:
                    prelocked.pop(lsym, None)
                    await b.cancel_preborrow_orders(lsym, ref="gs-preborrow")
            try:
                for sig, bars in candidates:
                    sym = sig.ticker
                    tier = TIER_D2 if sig.d2 else TIER_GAP

                    def note(action: str, detail: str, notional: float = 0.0) -> None:
                        self.journal.record_signal(today, sym, float(sig.score), sig.setups_str, action, detail, notional)

                    if record_only:
                        if sym in open_syms or sym in exiting:
                            note("skipped", "already short")
                            continue
                        last_exit = self._last_exit(sym)
                        if last_exit and b.trading_days_between(last_exit, today) < self.cfg.cooldown_days:
                            note("skipped", "10-day cooldown")
                            continue
                        entry = compute_entry_and_brackets(sig.ref_close, sig.ref_high, self.engine_cfg, is_d2=sig.d2)[0]
                        size = size_bet(self.cfg, sig, entry, acct, peak_adj, realized_ytd, self.model, year_start,
                                        gross_short=gross_short)
                        mu = self.edge.expected(sig.score, is_d2=sig.d2) if self.edge is not None else None
                        note("skipped", "paused (tracked for the edge check)")
                        self.journal.twin_add(day=today, symbol=sym, setups=sig.setups_str, score=float(sig.score),
                                              kind="missed", note="paused", exp_ret=mu,
                                              shares=size.notional / entry if entry > 0 else 0.0,
                                              plan_price=sig.ref_close, fee_rate=None)
                        continue
                    if slots <= 0:
                        if sym in prelocked and hasattr(b, "cancel_preborrow_orders"):
                            prelocked.pop(sym, None)
                            await b.cancel_preborrow_orders(sym, ref="gs-preborrow")
                        note("skipped", "all slots in use")
                        continue
                    if sym in open_syms:
                        note("skipped", "already short")
                        continue
                    if sym in exiting:
                        note("skipped", "exits today")  # the backtest starts the cooldown on the exit day
                        continue
                    last_exit = self._last_exit(sym)
                    if last_exit and b.trading_days_between(last_exit, today) < self.cfg.cooldown_days:
                        note("skipped", "10-day cooldown")
                        continue
                    blk = self.journal.get(f"ibkr_block:{today}:{sym}")
                    if blk:
                        # IBKR refused the locate lock earlier today (closing-only / compliance): an order now is
                        # refused too. Still a missed signal for the locate and edge statistics.
                        if sym in prelocked and hasattr(b, "cancel_preborrow_orders"):
                            prelocked.pop(sym, None)
                            await b.cancel_preborrow_orders(sym, ref="gs-preborrow")
                        entry_b = compute_entry_and_brackets(sig.ref_close, sig.ref_high, self.engine_cfg,
                                                             is_d2=sig.d2)[0]
                        size_b = size_bet(self.cfg, sig, entry_b, acct, peak_adj, realized_ytd, self.model, year_start,
                                          gross_short=gross_short)
                        note("skipped", f"IBKR blocked new shorts today: {blk[:120]}")
                        self.journal.twin_add(day=today, symbol=sym, setups=sig.setups_str, score=float(sig.score),
                                              kind="missed", note=f"IBKR blocked ({blk[:60]})",
                                              exp_ret=(self.edge.expected(sig.score, is_d2=sig.d2)
                                                       if self.edge is not None else None),
                                              shares=size_b.notional / entry_b if entry_b > 0 else 0.0,
                                              plan_price=sig.ref_close, fee_rate=None)
                        self._log("info", "order", f"[{tier}] {sym} skipped: IBKR blocked new shorts today ({blk[:100]})")
                        continue
                    setattr(b, "_borrow_stage", "decision_1545")
                    borrow = await b.borrow_check(sym, bars)
                    if sym in prelocked:
                        locked_info = prelocked.pop(sym)
                        released = await b.cancel_preborrow_orders(sym, ref="gs-preborrow")
                        locked_qty = max(float(released or 0.0), float(locked_info.quantity or 0.0))
                        if locked_qty > 0:
                            borrow = dict(borrow)
                            borrow["available"] = max(float(borrow.get("available") or 0.0), locked_qty)
                            borrow["shortable"] = borrow["available"] > 0
                            borrow["error"] = ""
                            self._log("info", "preborrow",
                                      f"Released {locked_qty:,.0f} pre-locked sh of {sym} for MOC bracket")
                    if borrow["split_flag"]:
                        note("skipped", "price history and quote disagree (split?)")
                        continue
                    entry, stop, target = compute_entry_and_brackets(
                        sig.ref_close, sig.ref_high, self.engine_cfg, is_d2=sig.d2
                    )
                    size = size_bet(self.cfg, sig, entry, acct, peak_adj, realized_ytd, self.model, year_start,
                                    gross_short=gross_short)
                    shares = size.notional / entry if entry > 0 else 0.0
                    fee = borrow["fee"]
                    mu = self.edge.expected(sig.score, is_d2=sig.d2) if self.edge is not None else None
                    twin = {"day": today, "symbol": sym, "setups": sig.setups_str, "score": float(sig.score),
                            "exp_ret": mu, "plan_price": sig.ref_close, "fee_rate": self._actual_fee(fee)}
                    if not borrow["shortable"] or borrow["available"] <= 0:
                        if borrow.get("error"):
                            b_err = f"borrow check error: {borrow['error'][:140]}"
                            note("error", b_err)
                            self.journal.twin_add(**twin, kind="missed", note="borrow check error", shares=shares)
                            self._log("warn", "data", f"{sym}: {b_err}")
                            cycle_problems.append(f"{sym}: {b_err}")
                        else:
                            note("skipped", "no shares to borrow")
                            self.journal.twin_add(**twin, kind="missed", note="no shares to borrow", shares=shares)
                        continue
                    if fee is not None and fee > self.cfg.max_borrow_annual:
                        note("skipped", f"borrow fee {fee:.0%}/yr")
                        self.journal.twin_add(**twin, kind="missed", note=f"borrow fee {fee:.0%}/yr", shares=shares)
                        continue
                    if self.cfg.mode != "demo":
                        shares = float(int(min(shares, borrow["available"])))
                    if shares <= 0 or size.notional < 100:
                        note("skipped", f"size too small ({size.capped_by})")
                        continue
                    exit_txt = f"target {target:.4g}" if target > 0 else "3d MOC exit"
                    detail = (f"{size.fraction:.1%} of equity ({self.cfg.sizing.kelly_mult:g}x Kelly), stop {stop:.4g}, "
                              f"{exit_txt}")
                    if mu is not None:
                        detail += f", expected edge {mu:+.1%}"
                    if self.read_only:
                        note("would place", detail, size.notional)
                        self.journal.twin_add(**twin, kind="shadow", note="", shares=shares)
                        self._log("info", "shadow", f"[{tier}] Would short {shares:,.0f} {sym} ({sig.setups_str}), {detail}")
                        slots -= 1
                        gross_short += shares * sig.ref_close
                        continue
                    self.journal.set(f"plan:{sym}", json.dumps({"notional": size.notional, "stop": stop, "target": target,
                                                                "ref_high": float(sig.ref_high) if _finite(sig.ref_high) else None,
                                                                "score": float(sig.score), "setups": sig.setups_str,
                                                                "tier": tier, "bet_frac": size.fraction,
                                                                "kelly_mult": self.cfg.sizing.kelly_mult,
                                                                "borrow_rate": self._actual_fee(fee)}))
                    self.journal.twin_add(**twin, kind="pending", note="", shares=shares)
                    if self.zab_peer is not None:
                        # before the whatIf margin guard in place_short_bracket: ZAB sells only what this short needs
                        try:
                            await self.zab_peer.release_for_short(today, sym, shares, sig.ref_close)
                        except Exception as exc:
                            log.warning("ZAB margin release for %s failed: %s", sym, type(exc).__name__)
                    try:
                        await b.place_short_bracket(sym, shares, size.notional, sig.ref_close * (1 - LOC_LIMIT_BELOW_LAST),
                                                    stop, target, sig.setups_str, nlv)
                    except ReadOnlyError:
                        note("would place", detail, size.notional)
                        self._twin_set_kind(today, sym, "shadow", "")
                        continue
                    except Exception as exc:
                        err_detail = str(exc).strip()[:160] or type(exc).__name__
                        if ibkr_block_reason(err_detail):
                            note("error", f"IBKR blocked: {err_detail}")
                            self._twin_set_kind(today, sym, "missed", f"IBKR blocked ({err_detail[-60:]})")
                            self._log("warn", "order", f"[{tier}] Short {sym} blocked by IBKR: {err_detail}")
                            await self.notifier.send(f"Short blocked by IBKR: {sym} ({tier})", err_detail)
                            continue
                        note("error", f"order rejected: {err_detail}")
                        self._twin_set_kind(today, sym, "missed", f"order rejected ({err_detail[:60]})")
                        self._log("error", "order", f"[{tier}] Short {sym} failed: {err_detail}")
                        cycle_problems.append(f"[{tier}] Short {sym} failed: {err_detail}")
                        await self.notifier.send(f"Short order failed: {sym} ({tier})", err_detail, "high")
                        continue
                    note("placed", detail, size.notional)
                    self._log("info", "order", f"[{tier}] Short {shares:,.0f} {sym} ({sig.setups_str}) at the close, {detail}")
                    slots -= 1
                    gross_short += shares * sig.ref_close
                    open_syms.add(sym)
                    summary["placed"] += 1
                    summary[f"placed_{tier.lower()}"] = summary.get(f"placed_{tier.lower()}", 0) + 1
            finally:
                await self._cancel_all_preborrow()
            await self._sync_fills()
            self.problem = "; ".join(cycle_problems[:3])
            self.last_decision = summary
            if summary["placed"] or summary["exits"]:
                by_tier = ", ".join(f"{summary.get(f'placed_{t.lower()}', 0)} {t}" for t in TIERS)
                await self.notifier.send("Close orders sent",
                                         f"{summary['placed']} new shorts ({by_tier}), {summary['exits']} day-3 exits")
            return summary

    async def _repeg_today_brackets(self, today: str, shorts: list, orders: list) -> bool:
        """Re-peg GTC stop/target brackets of today's newly filled MOC shorts to the actual VWAP fill price
        (using slip_per_side=0 since entry_price is already the realized fill, and the final Day-1 high for
        use_hi_stop). Runs once per trade after the closing auction settles; never leaves a short unprotected."""
        if not self.guards_on or self.read_only or not hasattr(self.broker, "cancel_orders"):
            return False
        from dataclasses import replace

        def _same_px(have, want) -> bool:
            if not (_finite(have) and _finite(want) and have > 0 and want > 0):
                return False
            rh, rw = round_price(float(have)), round_price(float(want))
            return abs(rh - rw) <= (0.005 if rw >= 1.0 else 0.00005) + 1e-9

        def _fmt(v) -> str:
            return f"{round_price(float(v)):.4g}" if _finite(v) and v > 0 else "?"

        oldest = self._open_by_symbol()
        repeg_cfg = replace(self.engine_cfg, slip_per_side=0.0)
        changed = False
        for p in shorts:
            sym = p.symbol
            t = oldest.get(sym)
            if not t or t.get("entry_date") != today or t.get("split_ratio") is not None:
                continue
            tid = int(t["id"])
            if self.journal.get(f"repegged:{tid}") == "1":
                continue
            held = abs(float(p.shares))
            if held <= 0 or abs(self._open_shares(t) - held) > 1e-6:
                continue
            entry_px = t.get("entry_price")
            if not (_finite(entry_px) and entry_px > 0):
                continue
            sym_orders = [o for o in orders if o.symbol == sym]
            if protection_status(held, sym_orders, None, None)["by"] == "closing":
                continue
            try:
                plan = json.loads(self.journal.get(f"plan:{sym}", "{}") or "{}")
            except ValueError:
                plan = {}
            day1_high = float(plan["ref_high"]) if (_finite(plan.get("ref_high")) and plan["ref_high"] > 0) else math.nan
            if hasattr(self.broker, "daily_bars"):
                try:
                    bars = await self.broker.daily_bars(sym, days=3)
                    cur_bar = next((x for x in (bars or []) if x.day[:10] == today), None)
                    if cur_bar is not None and _finite(cur_bar.high) and cur_bar.high > 0:
                        day1_high = max(day1_high, float(cur_bar.high)) if math.isfinite(day1_high) else float(cur_bar.high)
                except Exception as exc:
                    log.debug("repeg daily_bars %s failed: %s", sym, type(exc).__name__)
            is_d2 = tier_of(t.get("setups")) == TIER_D2
            _, new_stop, new_target = compute_entry_and_brackets(float(entry_px), day1_high, repeg_cfg, is_d2=is_d2)
            has_target = _finite(new_target) and new_target > 0
            old_stop, old_target = t.get("stop"), t.get("target")
            old_has_target = _finite(old_target) and old_target > 0
            cur_st = protection_status(held, sym_orders, new_stop, new_target if has_target else None)
            if (cur_st["protected"] and _same_px(old_stop, new_stop)
                    and old_has_target == has_target
                    and (not has_target or _same_px(old_target, new_target))):
                self.journal.set(f"repegged:{tid}", "1")
                continue
            try:
                _, confirmed = await self.broker.cancel_orders(sym)
                if not confirmed:
                    self._log("warn", "order", f"Re-peg {sym} skipped: IBKR did not confirm cancel of old bracket")
                    continue
                info = await self.broker.place_protective(sym, held, new_stop, new_target if has_target else 0.0)
            except (ConnectionError, OSError):
                raise
            except Exception as exc:
                err_txt = f"{type(exc).__name__}: {' '.join(str(exc).split())[:120]}"
                self._log("warn", "order", f"Re-peg {sym} bracket to fill {entry_px:.4g} failed ({err_txt}); restoring original bracket")
                await self._place_stop(p, old_stop, old_target, f"re-peg failed ({err_txt}); restoring original bracket")
                changed = True
                continue
            self.journal.set_brackets(tid, new_stop, new_target)
            self.journal.set(f"repegged:{tid}", "1")
            tgt_msg = f", target {_fmt(old_target)} -> {_fmt(new_target)}" if has_target else ""
            self._log("info", "order", f"Re-pegged {sym} bracket to fill {float(entry_px):.4g}: "
                                       f"stop {_fmt(old_stop)} -> {_fmt(new_stop)}{tgt_msg} ({info.status})")
            changed = True
        return changed

    # ----------------------------------------------------------------- after the close
    async def reconcile(self) -> dict:
        async with self.lock:
            b = self.broker
            today = b.today().isoformat()
            await self._cancel_all_preborrow()
            await self._sync_fills()
            raw_acct = await b.account()
            raw_shorts = [p for p in await b.positions() if p.shares < 0]
            if not self.read_only:
                self._accrue_borrow(today, held={p.symbol for p in raw_shorts})  # if the decision did not run today
                self._mark_borrow_base(raw_shorts)
            acct, shorts = self._strategy_account_and_shorts(raw_acct, raw_shorts)
            orders = await b.open_orders()
            if await self._repeg_today_brackets(today, shorts, orders):
                orders = await b.open_orders()
            problems = []
            if not self.read_only:
                open_by_sym = {t["symbol"]: t for t in self.journal.open_trades()}
                oldest = self._open_by_symbol()
                for p in shorts:
                    if self.guards_on:
                        # paper / live: the test the stop check applies on every pass (size, state and price)
                        t_rec = oldest.get(p.symbol, {})
                        st = protection_status(abs(p.shares), [o for o in orders if o.symbol == p.symbol],
                                               t_rec.get("stop"), t_rec.get("target"))
                        if not st["protected"]:
                            problems.append(f"{p.symbol}: NOT PROTECTED, {'; '.join(st['issues'])}")
                        elif st["by"] == "closing":
                            problems.append(f"{p.symbol}: a closing order is still working after the close, no stop")
                        if abs(self._open_shares(t_rec) - abs(p.shares)) > 1e-6:
                            problems.append(f"{p.symbol}: IBKR is short {abs(p.shares):,.0f} sh, the journal has "
                                            f"{self._open_shares(t_rec):,.0f} sh")
                        continue
                    working = [o for o in orders if o.symbol == p.symbol and o.status not in ("Cancelled", "Filled")]
                    n_stop = sum(o.role == "stop" for o in working)
                    n_target = sum(o.role == "target" for o in working)
                    t_rec = open_by_sym.get(p.symbol, {})
                    tgt_val = t_rec.get("target")
                    exp_target = (
                        0
                        if (isinstance(tgt_val, (int, float)) and tgt_val <= 0)
                        or ("D2" in (t_rec.get("setups") or ""))
                        else 1
                    )
                    if n_stop != 1 or n_target != exp_target:
                        problems.append(f"{p.symbol}: {n_stop} stop / {n_target} target orders")
                if self.guards_on:
                    for s in sorted(set(open_by_sym) - {p.symbol for p in raw_shorts}):
                        problems.append(f"{s}: journal trade open, but no short at IBKR")
                if self.cfg.mode == "demo":
                    journal_syms = {t["symbol"] for t in self.journal.open_trades()}
                    for s in sorted({p.symbol for p in raw_shorts} - journal_syms):
                        problems.append(f"{s}: position not opened by the bot")
            try:
                await self._update_twin(today)
            except Exception as exc:
                log.exception("end-of-day report update failed")
                problems.append(f"end-of-day report not updated ({type(exc).__name__})")
            _, realized_ytd = self._peak_and_ytd(today)
            nlv = acct.net_liquidation
            if math.isfinite(nlv):
                self.journal.record_equity(today, nlv, nlv - self.cfg.sizing.tax_rate * max(0.0, realized_ytd))
            self.journal.set("last_reconcile_day", today)
            for msg in problems:
                self._log("warn", "check", msg)
            if problems:
                await self.notifier.send("Check positions", "\n".join(problems), "high")
            if self.cfg.mode != "demo":
                fill_line = self._tier_fill_line(today)
                if fill_line:
                    self._log("info", "tiers", fill_line)
                prev = self.journal.last_equity_before(today)
                day_pnl = nlv - prev["nlv"] if prev and math.isfinite(nlv) else math.nan
                n_open = (len(self.journal.twin_rows(kinds=("shadow",), statuses=("waiting", "open")))
                          if self.read_only else len(shorts))
                text = f"Equity ${nlv:,.0f}, today ${day_pnl:+,.0f}, {n_open} open shorts"
                if fill_line:
                    text += f"\n{fill_line}"
                try:
                    protect_log = list(json.loads(self.journal.get(f"protect:{today}", "[]") or "[]"))
                except ValueError:
                    protect_log = []
                if protect_log:
                    text += (f"\nStop protection today ({len(protect_log)}): " + " | ".join(protect_log[:5])
                             + (" ..." if len(protect_log) > 5 else ""))
                line = edge_report.summary_line(self.journal, self.cfg.mode)
                await self.notifier.send("Daily summary", text + (f"\n{line}" if line else ""))
                await self._verdict_alerts()
            self.problem = "; ".join(problems)
            return {"day": today, "problems": problems}

    def _tier_fill_line(self, today: str) -> str:
        """Which of today's close orders filled, per tier, e.g. "Fills today: GAP ABC filled; D2 XYZ not filled"."""
        parts: dict[str, list[str]] = {t: [] for t in TIERS}
        for r in self.journal.twin_rows(day=today):
            if r["kind"] == "taken":
                what = "filled"
            elif r["kind"] == "shadow":
                what = "virtual"
            elif r["kind"] == "missed" and r["note"] == "entry not filled":
                what = "not filled"
            elif r["kind"] == "missed" and (r["note"] or "").startswith("order rejected"):
                what = "rejected"
            elif r["kind"] == "missed" and (r["note"] or "").startswith("IBKR blocked"):
                what = "blocked by IBKR"
            else:
                continue  # skipped before an order was sent (borrow, fee, pause)
            parts[tier_of(r["setups"])].append(f"{r['symbol']} {what}")
        body = "; ".join(f"{t} " + ", ".join(v) for t, v in parts.items() if v)
        return f"Fills today: {body}" if body else ""

    # ----------------------------------------------------------------- end-of-day report
    async def _update_twin(self, today: str) -> None:
        """Move every backtest twin forward to today's close and store today's report snapshot."""
        j, b = self.journal, self.broker
        for r in j.twin_rows(kinds=("pending",)):
            if r["day"] <= today:  # fills were synced first, so this order never filled
                j.twin_update(r["id"], kind="missed", note="entry not filled")
                self._log("info", "fill", f"[{tier_of(r['setups'])}] Close order for {r['symbol']} "
                                          f"({r['day']}) did not fill")
        rows = j.twin_active()
        trades = j.trades_by_id()
        requests: dict[str, int] = {}
        for r in rows:
            if r["status"] == "waiting":
                days = 280  # the full history, to re-check the signal on the final bar
            else:
                last = min(d for d in (r["m_last_day"], r["a_last_day"], today) if d)
                days = b.trading_days_between(last, today) + 5
            requests[r["symbol"]] = max(requests.get(r["symbol"], 0), days)
        bars_by = await self._fetch_bars(requests) if requests else {}
        for r in rows:
            bars = bars_by.get(r["symbol"])
            if not bars:
                continue
            upd = await self._advance_twin(r, bars, today, trades.get(r["trade_id"]))
            if upd:
                j.twin_update(r["id"], **upd)
                if self.read_only and upd.get("status") == "closed" and r["kind"] == "shadow":
                    done = {**r, **upd}
                    self._log("info", "shadow", f"Shadow book: {r['symbol']} left at {done['m_exit']:.4g} "
                                                f"({done['m_reason']}), {edge_report.model_ret(done):+.1%}")
        snap = edge_report.snapshot(j.twin_rows(), j.trades_by_id(), j.commissions_by_trade(),
                                    lambda d: b.trading_days_between(d, today), self.cfg.hold_days,
                                    self.edge.sigma if self.edge is not None else edge_report.SIGMA_FALLBACK)
        if snap["n_open"] or snap["n_closed"] or j.edge_series(1):
            j.edge_upsert(today, snap["actual"], snap["theory"], snap["expected"], snap["var"], snap["missed"],
                          snap["n_open"], snap["n_closed"])

    async def _advance_twin(self, row: dict, bars: list, today: str, trade: dict | None) -> dict:
        tdb = self.broker.trading_days_between
        r, upd = dict(row), {}
        if r["status"] == "waiting":
            idx = next((i for i, x in enumerate(bars) if x.day[:10] == r["day"]), None)
            if idx is None or not _finite(bars[idx].close) or not r["shares"]:
                if tdb(r["day"], today) > 5:
                    upd = {"status": "void", "note": (r["note"] or "") + " (no price data)"}
                return upd
            first = bars[idx]
            is_d2 = "D2" in (r.get("setups") or "")
            e = edge_report.model_entry(first.close, first.high, self.engine_cfg, is_d2=is_d2)
            e.update(m_last_day=r["day"], status="open", close_ok=int(await self._still_signal(r["symbol"],
                                                                                              bars[:idx + 1])))
            if r["kind"] == "taken":
                e.update(a_mark=first.close, a_borrow=0.0, a_last_day=r["day"])
            r.update(e)
            upd.update(e)
        for bar in bars:  # the backtest's position management, one trading day at a time
            d = bar.day[:10]
            if r["status"] != "open":
                break
            if d <= r["m_last_day"] or d > today or not _finite(bar.close):
                continue
            step = edge_report.model_step(r, d, bar, tdb(r["day"], d), tdb(r["m_last_day"], d), self.engine_cfg)
            r.update(step)
            upd.update(step)
        if r["kind"] == "taken" and trade is not None and r["a_last_day"]:
            ibkr_mode = getattr(self.cfg, "borrow_accrual_mode", "backtest") == "ibkr"
            end = trade["exit_date"] if trade["status"] == "closed" else today
            for bar in bars:  # borrow the account pays (estimated) while the real short is open
                d = bar.day[:10]
                if d <= r["a_last_day"] or d > end or not _finite(bar.close):
                    continue
                if ibkr_mode:
                    cal_d = max(0, (date.fromisoformat(d) - date.fromisoformat(r["a_last_day"])).days)
                    col_px = max(1.0, float(math.ceil(round(1.02 * float(r["a_mark"]), 8))))
                    live_r = (self.broker.current_borrow_fee(r["symbol"])
                              if hasattr(self.broker, "current_borrow_fee") else None)
                    eff_r = float(live_r) if _finite(live_r) else (r["fee_rate"] or self.cfg.borrow_annual)
                    r["a_borrow"] = (r["a_borrow"] or 0.0) + (cal_d * trade["shares"] * col_px * eff_r / 360.0)
                else:
                    r["a_borrow"] = (r["a_borrow"] or 0.0) + (tdb(r["a_last_day"], d) * trade["shares"] * r["a_mark"]
                                                              * (r["fee_rate"] or self.cfg.borrow_annual) / 252.0)
                r["a_last_day"] = d
                if trade["status"] == "open":
                    r["a_mark"] = bar.close
                upd.update(a_borrow=r["a_borrow"], a_last_day=d, a_mark=r["a_mark"])
            if trade["status"] == "closed" and today >= trade["exit_date"]:
                upd["a_done"] = 1
        return upd

    async def _still_signal(self, symbol: str, bars: list) -> bool:
        """Is it still a signal on the final daily bar? (The live decision used prices from 15 minutes earlier.)"""
        try:
            built = build_inputs(symbol, bars, await self.broker.gate_info(symbol, bars))
            return built is not None and evaluate_candidate(built[0], built[1], self._default_quote,
                                                            self.engine_cfg) is not None
        except Exception:
            return False

    async def _verdict_alerts(self) -> None:
        """Push an alert when the edge check or the execution check turns red (again only after it recovered)."""
        rep = edge_report.build_report(self.journal, self.edge, self.cfg.mode)
        for key, title in (("edge", "Edge check"), ("execution", "Execution check")):
            verdict = rep[key]["verdict"]
            prev = self.journal.get(f"verdict:{key}")
            if verdict == "bad" and prev != "bad":
                await self.notifier.send(title, rep[key]["text"], "high")
                self._log("warn", "report", f"{title}: {rep[key]['text']}")
                self.journal.set(f"verdict:{key}", "bad")
            elif verdict == "ok" or (prev is None and verdict != "bad"):
                self.journal.set(f"verdict:{key}", verdict)

    def report_view(self) -> dict:
        return edge_report.build_report(self.journal, self.edge, self.cfg.mode)

    # ----------------------------------------------------------------- phone actions
    async def pause(self) -> None:
        self.journal.set("paused", "1")
        await self._cancel_all_preborrow()
        self._log("info", "control", "Paused from the app: no new shorts (open positions keep their stops)")
        await self.notifier.send("Paused", "No new shorts until you resume")

    async def resume(self) -> None:
        self.journal.set("paused", "0")
        self._log("info", "control", "Resumed from the app")
        await self.notifier.send("Resumed", "New shorts allowed again")

    async def close_position(self, symbol: str) -> str:
        async with self.lock:
            journal_syms = {t["symbol"] for t in self.journal.open_trades()}
            pos = next(
                (
                    p for p in await self.broker.positions()
                    if p.symbol == symbol and p.shares < 0 and (self.cfg.mode == "demo" or p.symbol in journal_syms)
                ),
                None,
            )
            if pos is None:
                raise LookupError(symbol)
            how = self._manual_cover_type()
            if how == "OPG" and self.guards_on:
                # Nothing can fill outside regular hours. An order for the opening auction sent now would mean
                # cancelling the stop hours before the cover can fill, so the cover is queued instead: the stop stays
                # and the stop check sends a market order on its first pass of the session.
                self._queue_close(symbol)
                self._log("info", "order", f"Cover {abs(pos.shares):,.0f} {symbol} queued for the open "
                                           f"(closed from the app); the stop stays until then")
                return "queued for the open"
            await self._cover(symbol, pos.shares, how, "closed from the app")
            await self._sync_fills()
            return how

    async def flatten(self) -> int:
        async with self.lock:
            journal_syms = {t["symbol"] for t in self.journal.open_trades()}
            all_shorts = [p for p in await self.broker.positions() if p.shares < 0]
            shorts = all_shorts if self.cfg.mode == "demo" else [p for p in all_shorts if p.symbol in journal_syms]
            how = self._manual_cover_type()
            queued = how == "OPG" and self.guards_on    # outside regular hours: see close_position
            for p in shorts:
                try:
                    if queued:
                        self._queue_close(p.symbol)
                    else:
                        await self._cover(p.symbol, p.shares, how, "flatten from the app")
                except Exception as exc:
                    self._log("error", "order", f"Flatten {p.symbol} failed: {type(exc).__name__}")
            self.journal.set("paused", "1")
            await self._sync_fills()
            if queued:
                self._log("info", "control", f"Flatten from the app: {len(shorts)} covers queued for the open "
                                             f"(the stops stay until then), bot paused")
                await self.notifier.send("Flatten", f"{len(shorts)} covers queued for the open, sent at market then; "
                                                    f"the stops stay in place until then; bot paused", "high")
                return len(shorts)
            self._log("info", "control", f"Flatten from the app: {len(shorts)} covers sent, bot paused")
            await self.notifier.send("Flatten", f"{len(shorts)} covers sent ({how}); bot paused", "high")
            return len(shorts)

    # ----------------------------------------------------------------- views for the app
    def _next_action(self) -> dict:
        if self.cfg.mode == "demo":
            return {"name": "next demo day", "at": "", "in_minutes": None}
        now = self.broker.now()
        d = now.date()
        for _ in range(10):
            if mc.is_trading_day(d):
                close = mc.close_time(d)
                decide = close - timedelta(minutes=self.cfg.decision_minutes_before_close)
                recon = close + timedelta(minutes=self.cfg.reconcile_minutes_after_close)
                for name, at in (("decision", decide), ("reconcile", recon)):
                    if at > now:
                        return {"name": name, "at": at.strftime("%a %H:%M ET"),
                                "in_minutes": int((at - now).total_seconds() // 60)}
            d = mc.next_trading_day(d)
        return {"name": "", "at": "", "in_minutes": None}

    async def status(self) -> dict:
        b = self.broker
        connected = b.is_connected()
        w0 = float(self.cfg.initial_capital)
        out = {"strategy": "gapshort", "strategy_name": self.strategy_name, "initial_capital": w0,
               "mode": self.cfg.mode, "connected": connected, "account": mask_account(getattr(b, "account_id", "")),
               "state": "paused" if self.paused and self.state == "running" else self.state,
               "problem": self.problem, "next": self._next_action(), "last_decision": self.last_decision,
               "max_positions": self.cfg.max_positions,
               "sizing": {"mode": self.cfg.sizing.mode, "static_pct": self.cfg.sizing.static_pct,
                          "kelly_mult": self.cfg.sizing.kelly_mult,
                          "profit_kelly_mult": self.cfg.sizing.profit_kelly_mult, "dd_limit": self.cfg.sizing.dd_limit,
                          "max_gross_pct": self.cfg.sizing.max_gross_pct}}
        if self.cfg.mode == "demo":
            out["demo"] = b.progress()
        if not connected:
            return out
        try:
            raw_acct = await b.account()
            raw_shorts = [p for p in await b.positions() if p.shares < 0]
            acct, shorts = self._strategy_account_and_shorts(raw_acct, raw_shorts)
        except Exception as exc:
            out["problem"] = f"broker error: {type(exc).__name__}"
            return out
        today = b.today().isoformat()
        nlv = acct.net_liquidation
        prev = self.journal.last_equity_before(today)
        peak_adj, realized_ytd = self._peak_and_ytd(today)
        adj = nlv - self.cfg.sizing.tax_rate * max(0.0, realized_ytd)
        peak = max(peak_adj or adj, adj)
        year_start = self._year_start_adj(today)
        if year_start is None and self.cfg.mode != "demo":
            year_start = w0
        out.update({
            "net_liquidation": nlv,
            "total_return_pct": (nlv / w0 - 1.0) * 100.0 if w0 > 0 and math.isfinite(nlv) else None,
            "day_pnl": nlv - prev["nlv"] if prev else None,
            "drawdown_pct": (adj / peak - 1.0) * 100 if peak > 0 else None,
            "cushion_pct": max(0.0, adj - (1 - self.cfg.sizing.dd_limit) * peak) / nlv * 100 if nlv > 0 else None,
            "house_pct": (max(0.0, adj - year_start) / nlv * 100 if nlv > 0 and year_start is not None else None),
            "margin_use_pct": acct.maint_margin / nlv * 100 if nlv > 0 and math.isfinite(acct.maint_margin) else None,
            "gross_short_pct": (self._book_exposure(today, shorts, {p.symbol for p in shorts} if not self.read_only else
                                                    {r["symbol"] for r in self.journal.twin_rows(
                                                        kinds=("shadow",), statuses=("waiting", "open"))})
                                / nlv * 100 if nlv > 0 else None),
            "positions": (len(self.journal.twin_rows(kinds=("shadow",), statuses=("waiting", "open")))
                          if self.read_only else len(shorts)),
            "date": today,
        })
        return out

    async def positions_view(self) -> list[dict]:
        b = self.broker
        today = b.today().isoformat()
        if self.read_only:
            return self._virtual_positions(today)
        trades = {t["symbol"]: t for t in self.journal.open_trades()}
        orders = await b.open_orders()
        out = []
        for p in await b.positions():
            if p.shares >= 0:
                continue
            if self.cfg.mode != "demo" and p.symbol not in trades:
                continue
            t = trades.get(p.symbol, {})
            stop = next((o.stop_price for o in orders if o.symbol == p.symbol and o.role == "stop"), t.get("stop"))
            target = next((o.limit_price for o in orders if o.symbol == p.symbol and o.role == "target"),
                          t.get("target"))
            extra = {}
            if self.guards_on:
                # paper / live: only what is working at IBKR is shown, never the journal's stop in its place
                st = protection_status(abs(p.shares), [o for o in orders if o.symbol == p.symbol],
                                       t.get("stop"), t.get("target"))
                stop = st["stop_order"].stop_price if st["stop_order"] is not None else None
                target = st["target_order"].limit_price if st["target_order"] is not None else None
                extra = {"protected": st["protected"], "protected_by": st["by"], "stop_issue": "; ".join(st["issues"])}
            entry = t.get("entry_price") or p.avg_cost
            out.append({"symbol": p.symbol, "shares": abs(p.shares), "entry": entry, "last": p.market_price,
                        "pnl": p.unrealized_pnl,
                        "pnl_pct": (1 - p.market_price / entry) * 100 if entry else None,
                        "stop": stop, "target": target, "setups": t.get("setups", ""),
                        "day": b.trading_days_between(t["entry_date"], today) if t.get("entry_date") else None,
                        "hold_days": self.cfg.hold_days, **extra})
        return out

    def _virtual_positions(self, today: str) -> list[dict]:
        """Shadow mode: the virtual shorts, priced at the last close the bot recorded."""
        out = []
        for r in self.journal.twin_rows(kinds=("shadow",), statuses=("waiting", "open")):
            entry = r["m_entry"] or r["plan_price"]
            last = r["m_mark"] or r["plan_price"]
            priced = _finite(r["m_entry"])
            out.append({"symbol": r["symbol"], "shares": r["shares"], "entry": entry, "last": last,
                        "pnl": edge_report.model_pnl(r) if priced else None,
                        "pnl_pct": (1 - last / entry) * 100 if priced and entry else None,
                        "stop": r["m_stop"], "target": r["m_target"], "setups": r["setups"] or "",
                        "day": self.broker.trading_days_between(r["day"], today), "hold_days": self.cfg.hold_days,
                        "virtual": True})
        return out

    async def orders_view(self) -> list[dict]:
        return [{"symbol": o.symbol, "role": o.role, "action": o.action, "type": o.order_type, "qty": o.quantity,
                 "limit": o.limit_price, "stop": o.stop_price, "status": o.status}
                for o in await self.broker.open_orders()]

    def signals_view(self) -> dict:
        day = self.journal.last_signal_day()
        return {"day": day, "signals": self.journal.signals(day) if day else []}

    # ----------------------------------------------------------------- loops
    async def _heartbeat(self, ok: bool) -> None:
        if time.monotonic() - self._last_heartbeat >= HEARTBEAT_EVERY_S:
            self._last_heartbeat = time.monotonic()
            await self.notifier.heartbeat(ok)

    async def _offline_alert(self, since, last_sent: float | None) -> float | None:
        """High-priority alert while TWS is unreachable on a trading day (08:30 ET to the close), at most hourly.
        Returns the monotonic time of the last alert (None = none sent yet)."""
        now = self.broker.now()
        d = now.date()
        if not mc.is_trading_day(d) or (last_sent is not None and time.monotonic() - last_sent < OFFLINE_ALERT_EVERY_S):
            return last_sent
        start = now.replace(hour=OFFLINE_ALERT_FROM[0], minute=OFFLINE_ALERT_FROM[1], second=0, microsecond=0)
        if not start <= now < mc.close_time(d):
            return last_sent
        mins = int((now - since).total_seconds() // 60)
        msg = (f"IB Gateway not reachable since {since:%a %H:%M} ET ({mins // 60}h {mins % 60}m). "
               f"Dux (09:20 ET) and the 15:45 ET gap scan need it: check IB Gateway on the PC.")
        self._log("warn", "connection", msg)
        await self.notifier.send("Bot OFFLINE: IB Gateway", msg, "high")
        return time.monotonic()

    def _alert_priority(self) -> str:
        """'high' (loud) from 08:00 ET to the close on trading days, else 'default' (no night-time alarm)."""
        now = self.broker.now()
        d = now.date()
        if mc.is_trading_day(d) and now.replace(hour=8, minute=0, second=0, microsecond=0) <= now < mc.close_time(d):
            return "high"
        return "default"

    async def _link_alert(self, alerted: bool) -> bool:
        """IB Gateway is up but has lost IBKR's servers (error 1100) for OFFLINE_GRACE_S: alert once; say when back."""
        since = getattr(self.broker, "link_lost_since", None)
        if since is not None and not alerted and time.monotonic() - since >= OFFLINE_GRACE_S:
            mins = int((time.monotonic() - since) // 60)
            msg = f"IB Gateway has had no connection to IBKR's servers for {mins} min (no data, no orders)."
            self._log("warn", "connection", msg)
            await self.notifier.send("IBKR connection lost", msg, self._alert_priority())
            return True
        if since is None and alerted:
            self._log("info", "connection", "IB Gateway reconnected to IBKR's servers")
            await self.notifier.send("IBKR connection restored", "IB Gateway is connected to IBKR's servers again")
            return False
        return alerted

    async def run(self) -> None:
        if self.cfg.mode == "demo":
            await self.run_demo()
            return
        backoff = 5
        down_since_mono: float | None = None    # bot <-> IB Gateway socket down since (monotonic)
        down_alerted = False
        link_alerted = False                    # IB Gateway <-> IBKR servers (error 1100) alert sent
        offline_since, offline_alerted = None, None
        while not self._stop.is_set():
            try:
                if not self.broker.is_connected():
                    self.state = "connecting"
                    await self.broker.connect()
                    self._log("info", "connection", f"Connected to TWS ({self.cfg.mode})")
                    if down_alerted or offline_alerted is not None:
                        mins = int((time.monotonic() - down_since_mono) // 60) if down_since_mono else 0
                        await self.notifier.send("Bot back online",
                                                 f"Connected to IB Gateway again ({self.cfg.mode}) after {mins} min")
                    down_since_mono, down_alerted = None, False
                    offline_since, offline_alerted = None, None
                    backoff = 5
                self.state = "running"
                link_alerted = await self._link_alert(link_alerted)
                # Every pass, every day and hour, so also at start-up and right after a reconnect (paper / live).
                await self.protection_check()
                now = self.broker.now()
                d = now.date()
                if mc.is_trading_day(d):
                    close = mc.close_time(d)
                    decide = close - timedelta(minutes=self.cfg.decision_minutes_before_close)
                    recon = close + timedelta(minutes=self.cfg.reconcile_minutes_after_close)
                    iso = d.isoformat()
                    if getattr(self.cfg, "preborrow_enabled", True) and not self.read_only:
                        for pb_min in sorted(getattr(self.cfg, "preborrow_minutes_before_close", ()), reverse=True):
                            pb_at = close - timedelta(minutes=int(pb_min))
                            key = f"last_preborrow_{int(pb_min)}_day"
                            if pb_at <= now < decide - timedelta(minutes=3) and self.journal.get(key) != iso:
                                self.journal.set(key, iso)
                                try:
                                    await asyncio.wait_for(
                                        self.preborrow_cycle(),
                                        timeout=float(getattr(self.cfg, "preborrow_timeout_s", 240.0)),
                                    )
                                except asyncio.TimeoutError:
                                    self._log("warn", "preborrow",
                                              "Preborrow scan timed out; continuing so 15:45 decision is never blocked")
                                break
                    if decide <= now < close - timedelta(minutes=6) and self.journal.get("last_decision_day") != iso:
                        await self.decision_cycle()
                    if now >= recon and self.journal.get("last_reconcile_day") != iso:
                        await self.reconcile()
                await self._heartbeat(True)
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            except asyncio.TimeoutError:
                continue
            except (ConnectionError, OSError) as exc:
                self.state = "disconnected"
                self.problem = "cannot reach TWS"
                if down_since_mono is None:
                    down_since_mono = time.monotonic()
                    self._log("warn", "connection", f"TWS connection problem: {type(exc).__name__}")
                if not down_alerted and time.monotonic() - down_since_mono >= OFFLINE_GRACE_S:
                    mins = int((time.monotonic() - down_since_mono) // 60)
                    await self.notifier.send("Bot OFFLINE: IB Gateway not reachable",
                                             f"No connection to IB Gateway for {mins} min (all 3 bots are blocked). "
                                             f"Check IB Gateway / IBC on the PC.", self._alert_priority())
                    down_alerted = True
                if offline_since is None:
                    offline_since = self.broker.now()
                offline_alerted = await self._offline_alert(offline_since, offline_alerted)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)
            except Exception as exc:
                self.state = "error"
                err_txt = f"{type(exc).__name__}: {' '.join(str(exc).split())[:150]}"
                self.problem = err_txt
                log.exception("service loop error")
                self.journal.event("error", "service", f"Unexpected error: {err_txt}")
                await self.notifier.send("Gap Short error", f"{err_txt}; retrying in a minute", "high")
                await asyncio.sleep(60)

    async def run_demo(self, seconds_per_day: float | None = None, loop: bool = True) -> None:
        sim = self.broker
        pace = self.cfg.demo_seconds_per_day if seconds_per_day is None else seconds_per_day
        self.journal.reset()
        self.state = "running"
        self._log("info", "demo", "Demo started: replaying history through the mock broker")
        while not self._stop.is_set():
            if sim.finished:
                if not loop:
                    break
                sim.reset()
                self.journal.reset()
                self._log("info", "demo", "Demo restarted from the beginning")
            sim.begin_day()
            # no new shorts on the last two days of data, where their exits could not be simulated
            await self.decision_cycle(allow_entries=sim.days_left() >= 2)
            sim.end_day()
            await self.reconcile()
            if pace > 0:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=pace)
                except asyncio.TimeoutError:
                    pass
