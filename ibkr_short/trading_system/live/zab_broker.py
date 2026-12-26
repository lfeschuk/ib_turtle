"""IBKR access for the ZAB intraday noise-area breakout module (clientId = client_id + zab.client_id_offset = 20).

Provides:
  - 1-minute RTH TRADES bars for QQQ (today + 20-day backfill so all 14 lookback sessions are ready on day 1)
  - Morning whatIfOrder margin-rate discovery for TQQQ and SQQQ (fallback 0.75)
  - Real-time account margin tags (NetLiquidation, InitMarginReq, MaintMarginReq, ExcessLiquidity, LookAheadMaintMarginReq)
  - Marketable-limit entry/exit orders (ask + 0.10% for buys, bid - 0.10% for sells), MOC exit orders (15:49 ET),
    and emergency market orders for the maintenance margin guard, all tagged `zb-*`.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import math
from collections import defaultdict
from datetime import date, timezone

from . import market_calendar as mc
from .broker import DONE_STATES, FillInfo, IBKRBroker, OrderInfo, PositionInfo, _num, role_for_ref
from .zab_rules import DEFAULT_CHECKPOINTS, QQQMinuteBar, extract_session_summary

log = logging.getLogger(__name__)

ZAB_REFS = ("zb-entry", "zb-exit", "zb-trim", "zb-moc", "zb-guard", "zb-stop")


def _limit_round(px: float, action: str) -> float:
    cents = px * 100.0
    return (math.ceil(cents - 1e-9) if action == "BUY" else math.floor(cents + 1e-9)) / 100.0


class ZabBroker(IBKRBroker):
    def __init__(self, cfg, readonly: bool, client_id_offset: int = 3):
        super().__init__(cfg, readonly=readonly, borrow=None)
        self.client_id = int(cfg.client_id) + int(client_id_offset)
        self._trades: dict = {}

    async def connect(self) -> None:
        from ib_async import IB

        if self.ib is None:
            self.ib = IB()
        if not self._error_hook_installed:
            self.ib.errorEvent += self._on_ib_error
            self._error_hook_installed = True
        if self.ib.isConnected():
            return
        from .broker import select_account

        wanted_acct = str(getattr(self.cfg, "account_id", "") or "").strip()
        conn_kw = {"account": wanted_acct} if wanted_acct else {}
        await self.ib.connectAsync(self.cfg.tws_host, self.cfg.tws_port, clientId=self.client_id,
                                   readonly=self.readonly, timeout=20, **conn_kw)
        self.ib.reqMarketDataType(1)
        accounts = self.ib.managedAccounts()
        if not accounts:
            self.ib.disconnect()
            raise ConnectionError("TWS reported no account")
        try:
            self.account_id = select_account(accounts, self.cfg)
        except RuntimeError:
            self.ib.disconnect()
            raise

    async def positions(self) -> list[PositionInfo]:
        out = []
        for p in self.ib.positions(self.account_id):
            if p.contract.secType != "STK" or not p.position:
                continue
            out.append(PositionInfo(p.contract.symbol, float(p.position), float(p.avgCost), math.nan, math.nan))
        return out

    async def account_margin_tags(self) -> dict[str, float]:
        """Read NetLiquidation, InitMarginReq, MaintMarginReq, ExcessLiquidity, Cushion, LookAheadMaintMarginReq."""
        values = await self.ib.accountSummaryAsync(self.account_id)
        out: dict[str, float] = {}
        wanted = {
            "NetLiquidation", "InitMarginReq", "MaintMarginReq", "ExcessLiquidity",
            "Cushion", "LookAheadInitMarginReq", "LookAheadMaintMarginReq",
            "LookAheadAvailableFunds", "AvailableFunds", "SMA", "TotalCashValue",
        }
        for v in values:
            if v.account == self.account_id and v.currency in ("USD", "BASE", "") and v.tag in wanted:
                val = _num(v.value)
                if val is not None:
                    out[v.tag] = val
        return out

    async def quote(self, symbol: str) -> dict:
        """Snapshot quote {bid, ask, last, close, price} for QQQ, TQQQ, or SQQQ."""
        contract = await self._contract(symbol)
        tickers = await self.ib.reqTickersAsync(contract)
        if not tickers:
            return {}
        t = tickers[0]
        bid, ask, last, close = _num(t.bid), _num(t.ask), _num(t.last), _num(t.close)
        bid = bid if bid and bid > 0 else None
        ask = ask if ask and ask > 0 else None
        last = last if last and last > 0 else None
        mid = (bid + ask) / 2.0 if bid and ask and ask >= bid else None
        px = mid or last or close
        return {"bid": bid, "ask": ask, "last": last, "close": close, "price": px}

    async def quotes(self, symbols: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for s in symbols:
            try:
                out[s] = await self.quote(s)
            except Exception as exc:
                log.warning("zab quote %s failed: %s", s, type(exc).__name__)
        return out

    async def whatif_margin_rate(self, symbol: str, ref_price: float | None = None,
                                 default_rate: float = 0.75) -> float:
        """Query IBKR's live initial-margin rate for `symbol` via a ~$10,000 notional whatIfOrderAsync probe
        (clears IBKR's $2,000 flat Reg-T minimum even when flat in cash or when SQQQ/SVIX trades < $25)."""
        if self.ib is None or not hasattr(self.ib, "whatIfOrderAsync"):
            return float(default_rate)
        try:
            from ib_async import Order

            contract = await self._contract(symbol)
            px = ref_price
            if not (px and math.isfinite(px) and px > 0):
                q = await self.quote(symbol)
                px = q.get("ask") or q.get("price")
            if not (px and math.isfinite(px) and px > 0):
                return float(default_rate)
            qty = float(max(100, int(math.ceil(10_000.0 / float(px)))))
            probe = Order(action="BUY", totalQuantity=qty, orderType="MKT", tif="DAY", transmit=True,
                          account=self.account_id)
            st = await self.ib.whatIfOrderAsync(contract, probe)
            if not st:
                return float(default_rate)
            init_b = _num(getattr(st, "initMarginBefore", None))
            init_a = _num(getattr(st, "initMarginAfter", None))
            if init_b is not None and init_a is not None and init_a > init_b:
                d_init = init_a - init_b
                rate = d_init / (qty * float(px))
                if self.diag is not None:
                    self.diag.record_whatif(self.cfg, self, symbol, "BUY", "MKT", qty, float(px), st,
                                            {"ok": True, "scale": 1.0, "reason": f"rate={rate:.4f}"})
                if 0.15 <= rate <= 1.25:
                    return float(rate)
        except Exception as exc:
            log.warning("zab whatIf margin rate for %s failed: %s", symbol, type(exc).__name__)
        return float(default_rate)

    async def minute_bars_today(self, symbol: str = "QQQ") -> list[QQQMinuteBar]:
        """Today's 1-minute RTH TRADES bars (09:30..15:59 ET), oldest first."""
        contract = await self._contract(symbol)
        bars = await self.ib.reqHistoricalDataAsync(
            contract, endDateTime="", durationStr="1 D", barSizeSetting="1 min",
            whatToShow="TRADES", useRTH=True, formatDate=2, timeout=25,
        )
        await asyncio.sleep(0.35)
        today = self.today()
        out: list[QQQMinuteBar] = []
        for b in bars or []:
            dt = b.date
            if getattr(dt, "tzinfo", None) is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(mc.NY)
            if dt.date() != today:
                continue
            m = dt.hour * 60 + dt.minute
            if 570 <= m < 960:
                out.append(QQQMinuteBar(m, float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume)))
        out.sort(key=lambda x: x.minute)
        return out

    async def backfill_sessions(
        self,
        symbol: str = "QQQ",
        duration_str: str = "22 D",
        checkpoints: tuple[str, ...] = DEFAULT_CHECKPOINTS,
    ) -> dict[str, dict]:
        """Fetch historical 1-minute RTH TRADES bars over `duration_str` and return {day_iso: session_summary}
        for all completed sessions strictly before today."""
        contract = await self._contract(symbol)
        bars = await self.ib.reqHistoricalDataAsync(
            contract, endDateTime="", durationStr=duration_str, barSizeSetting="1 min",
            whatToShow="TRADES", useRTH=True, formatDate=2, timeout=45,
        )
        await asyncio.sleep(0.4)
        today = self.today()
        by_day: dict[date, list[QQQMinuteBar]] = defaultdict(list)
        for b in bars or []:
            dt = b.date
            if getattr(dt, "tzinfo", None) is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(mc.NY)
            d = dt.date()
            if d >= today:
                continue
            m = dt.hour * 60 + dt.minute
            if 570 <= m < 960:
                by_day[d].append(
                    QQQMinuteBar(m, float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume))
                )
        out: dict[str, dict] = {}
        for d in sorted(by_day.keys()):
            day_bars = sorted(by_day[d], key=lambda x: x.minute)
            summ = extract_session_summary(day_bars, checkpoints=checkpoints)
            if summ is not None and len(summ["ck_closes"]) >= len(checkpoints) // 2:
                out[d.isoformat()] = summ
        return out

    # ------------------------------------------------------------------------------------------ orders
    async def place_marketable_limit(
        self,
        symbol: str,
        action: str,
        qty: int,
        ref_price: float,
        limit_offset_pct: float = 0.10,
        order_ref: str = "zb-entry",
        wait_seconds: float = 20.0,
    ) -> dict:
        """Send a marketable DAY limit order (ask + 0.10% for BUY, bid - 0.10% for SELL) and wait up to `wait_seconds`."""
        self._guard_write()
        from ib_async import Order

        qty = int(qty)
        if qty <= 0:
            raise ValueError("qty must be > 0")
        contract = await self._contract(symbol)
        mult = (1.0 + float(limit_offset_pct) / 100.0) if action == "BUY" else (1.0 - float(limit_offset_pct) / 100.0)
        lmt = _limit_round(float(ref_price) * mult, action)
        order = Order(
            action=action,
            totalQuantity=qty,
            orderType="LMT",
            lmtPrice=lmt,
            tif="DAY",
            orderRef=order_ref,
            account=self.account_id,
        )
        if action == "BUY" and getattr(self.cfg, "whatif_enabled", True) and hasattr(self.ib, "whatIfOrderAsync"):
            fail_closed = bool(getattr(self.cfg, "whatif_fail_closed", True))
            unchecked = ""       # why the margin check gave no answer ("" = it did)
            try:
                wst = await self.ib.whatIfOrderAsync(contract, order)
                init_b = _num(getattr(wst, "initMarginBefore", None))
                init_a = _num(getattr(wst, "initMarginAfter", None))
                phys_eq = _num(getattr(wst, "equityWithLoanAfter", None)) or _num(getattr(wst, "equityWithLoanBefore", None))
                if init_b is None or init_a is None or phys_eq is None or phys_eq <= 0:
                    unchecked = "whatIf returned no margin numbers"
                if init_b is not None and init_a is not None and phys_eq is not None and phys_eq > 0 and init_a > init_b + 1e-6:
                    eq, capped_eq = self._effective_whatif_equity(phys_eq)
                    if init_a > 0.98 * eq:
                        sc = max(0.0, (0.98 * eq - init_b) / (init_a - init_b))
                        new_q = int(math.floor(qty * min(1.0, sc)))
                        why_eq = f" (stack_eq=${eq:,.0f} vs acct=${phys_eq:,.0f})" if capped_eq else ""
                        if self.diag is not None:
                            self.diag.record_whatif(
                                self.cfg, self, symbol, "BUY", "LMT", float(qty), lmt, wst,
                                {"ok": False, "scale": min(1.0, sc), "reason": f"zb_buy_init {init_a / eq:.1%} > 98%{why_eq}"},
                            )
                        if new_q <= 0:
                            return {"order_id": 0, "status": "SkippedMargin", "filled": 0, "avg_price": 0.0, "limit_price": lmt}
                        log.warning("ZAB whatIf scaled BUY %s %d -> %d sh (init %.1f%% > 98%%%s)", symbol, qty, new_q, 100.0 * init_a / eq, why_eq)
                        qty = new_q
                        order.totalQuantity = qty
                    elif self.diag is not None:
                        self.diag.record_whatif(self.cfg, self, symbol, "BUY", "LMT", float(qty), lmt, wst,
                                                {"ok": True, "scale": 1.0, "reason": ""})
            except Exception as exc:
                unchecked = f"whatIf error: {type(exc).__name__}"
            if unchecked:
                # The margin check gave no answer. Buying anyway would be a guess about the account's margin:
                # the order is not sent (whatif_fail_closed = false restores the old behaviour, send unchecked).
                log.warning("ZAB BUY %s %d sh: margin check unavailable (%s); %s", symbol, qty, unchecked,
                            "order NOT sent" if fail_closed else "sent unchecked")
                if fail_closed:
                    return {"order_id": 0, "status": "SkippedMargin", "filled": 0, "avg_price": 0.0, "limit_price": lmt,
                            "reason": f"margin check unavailable ({unchecked})"}
        trade = self.ib.placeOrder(contract, order)
        self._trades[order.orderId] = trade
        steps = max(4, int(wait_seconds / 0.25))
        for _ in range(steps):
            await asyncio.sleep(0.25)
            st = trade.orderStatus.status
            if st in DONE_STATES:
                break
        st = trade.orderStatus.status
        filled = int(round(float(trade.orderStatus.filled or 0.0)))
        avg_px = _num(trade.orderStatus.avgFillPrice) or lmt
        if st not in DONE_STATES and filled < qty:
            # Cancel any unfilled remainder after wait window so no stale limit order lingers
            self.ib.cancelOrder(order)
            for _ in range(12):
                await asyncio.sleep(0.25)
                if trade.orderStatus.status in DONE_STATES:
                    break
            filled = int(round(float(trade.orderStatus.filled or 0.0)))
            avg_px = _num(trade.orderStatus.avgFillPrice) or lmt
        err = self.format_req_errors([int(order.orderId or 0)]) if (filled <= 0 and st in ("Cancelled", "ApiCancelled", "Inactive")) else ""
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol,
                "rejected" if (filled <= 0 and st in ("Cancelled", "ApiCancelled", "Inactive")) else "filled_or_done",
                action=action, order_type="LMT", tif="DAY", qty=qty, limit_px=lmt, ref=order_ref,
                status=trade.orderStatus.status, filled=filled, avg_price=float(avg_px) if filled > 0 else None,
                ref_price=ref_price, error_msg=err,
            )
        if filled <= 0 and st in ("Cancelled", "ApiCancelled", "Inactive"):
            raise RuntimeError(f"IBKR rejected ZAB {action} {symbol} (status={st})" + (f": {err}" if err else ""))
        return {
            "order_id": int(order.orderId),
            "status": trade.orderStatus.status,
            "filled": filled,
            "avg_price": float(avg_px),
            "limit_price": lmt,
        }

    async def place_moc_sell(self, symbol: str, qty: int) -> dict:
        """Submit SELL MOC order at 15:49 ET for all remaining ZAB shares."""
        self._guard_write()
        from ib_async import Order

        qty = int(qty)
        if qty <= 0:
            raise ValueError("qty must be > 0")
        contract = await self._contract(symbol)
        order = Order(action="SELL", totalQuantity=qty, orderType="MOC", tif="DAY", orderRef="zb-moc",
                      account=self.account_id)
        trade = self.ib.placeOrder(contract, order)
        self._trades[order.orderId] = trade
        for _ in range(12):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "PreSubmitted", "Submitted", "Filled"):
                break
        st = trade.orderStatus.status
        err = self.format_req_errors([int(order.orderId or 0)]) if st in ("Cancelled", "ApiCancelled", "Inactive") else ""
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol,
                "rejected" if st in ("Cancelled", "ApiCancelled", "Inactive") else "submitted",
                action="SELL", order_type="MOC", tif="DAY", qty=qty, ref="zb-moc", status=st, error_msg=err,
            )
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            raise RuntimeError(f"IBKR rejected ZAB MOC SELL {symbol} (status={st})" + (f": {err}" if err else ""))
        return {"order_id": int(order.orderId), "status": st, "qty": qty}

    async def place_market_sell(self, symbol: str, qty: int, order_ref: str = "zb-guard") -> dict:
        """Immediate SELL MKT order for margin guard trims/ejections or MOC fallback if after MOC cutoff."""
        self._guard_write()
        from ib_async import Order

        qty = int(qty)
        if qty <= 0:
            raise ValueError("qty must be > 0")
        contract = await self._contract(symbol)
        order = Order(action="SELL", totalQuantity=qty, orderType="MKT", tif="DAY", orderRef=order_ref,
                      account=self.account_id)
        trade = self.ib.placeOrder(contract, order)
        self._trades[order.orderId] = trade
        for _ in range(24):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in DONE_STATES:
                break
        st = trade.orderStatus.status
        filled = int(round(float(trade.orderStatus.filled or 0.0)))
        avg_px = _num(trade.orderStatus.avgFillPrice)
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol, "market_sell",
                action="SELL", order_type="MKT", tif="DAY", qty=qty, ref=order_ref,
                status=st, filled=filled, avg_price=avg_px,
            )
        return {"order_id": int(order.orderId), "status": st, "filled": filled, "avg_price": avg_px}

    async def place_stop_sell(self, symbol: str, qty: int, stop_price: float, order_ref: str = "zb-stop") -> dict:
        """A SELL stop (market once triggered) that rests at IBKR for today's session: it protects the shares when
        the bot is not there. Raises when IBKR does not accept it."""
        self._guard_write()
        from ib_async import Order

        qty = int(qty)
        if qty <= 0 or not (stop_price and math.isfinite(stop_price) and stop_price > 0):
            raise ValueError("qty and stop_price must be > 0")
        contract = await self._contract(symbol)
        stop = math.floor(float(stop_price) * 100.0 + 1e-9) / 100.0
        order = Order(action="SELL", totalQuantity=qty, orderType="STP", auxPrice=stop, tif="DAY", orderRef=order_ref,
                      account=self.account_id)
        trade = self.ib.placeOrder(contract, order)
        self._trades[order.orderId] = trade
        for _ in range(12):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "PreSubmitted", "Submitted", "Filled"):
                break
        st = trade.orderStatus.status
        err = self.format_req_errors([int(order.orderId or 0)]) if st in ("Cancelled", "ApiCancelled", "Inactive") else ""
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol,
                "rejected" if st in ("Cancelled", "ApiCancelled", "Inactive") else "submitted",
                action="SELL", order_type="STP", tif="DAY", qty=qty, ref=order_ref, status=st, error_msg=err,
            )
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            raise RuntimeError(f"IBKR rejected ZAB STP SELL {symbol} (status={st})" + (f": {err}" if err else ""))
        return {"order_id": int(order.orderId), "status": st, "qty": qty, "stop_price": stop}

    async def cancel_order(self, order_id: int) -> bool:
        """Cancel one zb-* order and wait until IBKR confirms it is no longer working. True = it is not working any
        more (cancelled, filled, or unknown to IBKR); False = it may still be working."""
        self._guard_write()
        order_id = int(order_id)
        trade = self._trades.get(order_id)
        if trade is None:
            from .broker import same_account

            found = [t for t in self.ib.openTrades()
                     if same_account(getattr(t.order, "account", ""), self.account_id)
                     and int(t.order.orderId or 0) == order_id
                     and t.order.orderRef in ZAB_REFS]
            trade = found[0] if found else None
        if trade is None or trade.orderStatus.status in DONE_STATES:
            return True
        self.ib.cancelOrder(trade.order)
        for _ in range(24):
            if trade.orderStatus.status in DONE_STATES:
                return True
            await asyncio.sleep(0.25)
        return trade.orderStatus.status in DONE_STATES

    async def cancel_zab_orders(self, symbol: str | None = None, refs: tuple[str, ...] = ZAB_REFS) -> int:
        self._guard_write()
        from .broker import same_account

        trades = [
            t for t in self.ib.openTrades()
            if same_account(getattr(t.order, "account", ""), self.account_id)
            and (symbol is None or t.contract.symbol == symbol)
            and t.order.orderRef in refs
            and t.orderStatus.status not in DONE_STATES
        ]
        for t in trades:
            self.ib.cancelOrder(t.order)
        for _ in range(20):
            if all(t.orderStatus.status in DONE_STATES for t in trades):
                break
            await asyncio.sleep(0.25)
        return len(trades)

    async def zab_fills_today(self) -> list:
        return [f for f in await self.fills_today() if f.role.startswith("zab-")]

    async def zab_fills_with_orders(self) -> list[tuple[FillInfo, int]]:
        """Today's ZAB executions as (fill, orderId): the order id ties each fill to the trade its order was sent for."""
        from .reset_flow import execution_is_pre_reset, read_reset_marker

        today = self.today().isoformat()
        marker = read_reset_marker(self.cfg.data_path, self.cfg.mode)
        out = []
        from .broker import same_account

        for f in self.ib.fills():
            ex = f.execution
            if not same_account(getattr(ex, "acctNumber", ""), self.account_id):
                continue
            if execution_is_pre_reset(ex, marker):
                continue
            role = role_for_ref(ex.orderRef)
            if not role.startswith("zab-"):
                continue
            day = ex.time.astimezone(mc.NY).date().isoformat() if ex.time else today
            if day != today:
                continue
            report = getattr(f, "commissionReport", None)
            commission = _num(getattr(report, "commission", None)) or 0.0
            out.append((FillInfo(ex.execId, f.contract.symbol, ex.side, float(ex.shares), float(ex.price), day, role,
                                 commission), int(getattr(ex, "orderId", 0) or 0)))
        return out

    async def order_progress(self, order_id: int) -> dict:
        """What one zb-* order has filled so far: shares, the shares-weighted price over its executions, the
        commission reported so far, and whether the order is still working at the exchange."""
        from .reset_flow import execution_is_pre_reset, read_reset_marker

        order_id = int(order_id)
        marker = read_reset_marker(self.cfg.data_path, self.cfg.mode)
        shares = value = commission = 0.0
        from .broker import same_account

        for f in self.ib.fills():
            ex = f.execution
            if not same_account(getattr(ex, "acctNumber", ""), self.account_id):
                continue
            if int(getattr(ex, "orderId", 0) or 0) != order_id or (ex.orderRef or "") not in ZAB_REFS:
                continue
            if execution_is_pre_reset(ex, marker):
                continue
            shares += float(ex.shares)
            value += float(ex.shares) * float(ex.price)
            commission += _num(getattr(getattr(f, "commissionReport", None), "commission", None)) or 0.0
        trade = self._trades.get(order_id)
        if trade is not None:
            status = trade.orderStatus.status
            working = status not in DONE_STATES
            st_filled = float(trade.orderStatus.filled or 0.0)
            st_avg = _num(trade.orderStatus.avgFillPrice)
            if st_filled > shares + 1e-9 and st_avg:      # the order status is ahead of the execution reports
                shares, value = st_filled, st_filled * st_avg
        else:                                             # an order from before a restart: only IBKR's lists know it
            open_tr = [t for t in self.ib.openTrades()
                       if same_account(getattr(t.order, "account", ""), self.account_id)
                       and int(t.order.orderId or 0) == order_id
                       and t.order.orderRef in ZAB_REFS]
            status = open_tr[0].orderStatus.status if open_tr else ""
            working = bool(open_tr) and status not in DONE_STATES
        return {"order_id": order_id, "filled": shares, "avg_price": (value / shares) if shares > 0 else None,
                "commission": commission, "working": working, "status": status}
