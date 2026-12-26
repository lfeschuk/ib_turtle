"""IBKR access for the Dux setups: its own TWS client id, 1-minute bars, pre-market stats, market cap, and
intraday short orders tagged `dx-*` so the gap-short service never mistakes them for its own.

Read-only (shadow mode) never sends or cancels orders, like the gap-short broker.
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import timezone

from . import market_calendar as mc
from . import mcap_web
from .broker import DONE_STATES, IBKRBroker, OrderInfo, round_price, _num
from .dux_rules import MinuteBar

log = logging.getLogger(__name__)

DUX_REFS = ("dx-entry", "dx-stop", "dx-exit", "dx-preborrow")
DUX_ENTRY_REFS = ("dx-entry", "dx-stop", "dx-preborrow")
IB_FUNDAMENTALS_DENIED = 10358   # "Fundamentals data is not allowed." (no fundamentals permission on the account)


class DuxBroker(IBKRBroker):
    def __init__(self, cfg, readonly: bool, borrow, client_id_offset: int = 1):
        super().__init__(cfg, readonly=readonly, borrow=borrow)
        self.client_id = int(cfg.client_id) + int(client_id_offset)
        self._ib_fundamentals_denied_day = None   # NY date IBKR last answered 10358
        self._ib_fundamentals_denied = False      # once IBKR answers 10358, stop probing tick 258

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

    async def positions(self) -> list:
        """Account positions from IBKR's position stream (updates right after each fill, unlike the portfolio feed)."""
        from .broker import PositionInfo

        out = []
        for p in self.ib.positions(self.account_id):
            if p.contract.secType != "STK" or not p.position:
                continue
            out.append(PositionInfo(p.contract.symbol, float(p.position), float(p.avgCost), math.nan, math.nan))
        return out

    # ------------------------------------------------------------------------------------------------ market data
    async def minute_bars(self, symbol: str, rth: bool = True) -> list[MinuteBar]:
        """Today's 1-minute TRADES bars (regular hours, or 4:00-20:00 with rth=False), oldest first."""
        contract = await self._contract(symbol)
        bars = await self.ib.reqHistoricalDataAsync(contract, endDateTime="", durationStr="1 D",
                                                    barSizeSetting="1 min", whatToShow="TRADES", useRTH=rth,
                                                    formatDate=2, timeout=30)
        await asyncio.sleep(0.4)
        today = self.today()
        out = []
        for b in bars or []:
            dt = b.date
            if getattr(dt, "tzinfo", None) is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(mc.NY)
            if dt.date() != today:
                continue
            out.append(MinuteBar(dt.hour * 60 + dt.minute, float(b.open), float(b.high), float(b.low),
                                 float(b.close), float(b.volume)))
        return out

    async def premarket(self, symbol: str, prev_close: float) -> dict:
        """Pre-market (before 9:30 ET) last price, high, share volume and dollar volume from 1-minute bars."""
        pm = [b for b in await self.minute_bars(symbol, rth=False) if b.minute < 570]
        if not pm:
            return {"pm_bars": 0}
        last = pm[-1].close
        return {"pm_bars": len(pm), "pm_last": last, "pm_high": max(b.high for b in pm),
                "pm_volume": sum(b.volume for b in pm), "pm_dollar_vol": sum(b.close * b.volume for b in pm),
                "pm_gap": last / prev_close - 1.0 if prev_close > 0 else None, "pm_last_minute": pm[-1].minute}

    async def last_price(self, symbol: str) -> float | None:
        contract = await self._contract(symbol)
        tickers = await asyncio.wait_for(self.ib.reqTickersAsync(contract), timeout=12.0)
        if not tickers:
            return None
        t = tickers[0]
        for x in (t.last, t.marketPrice(), t.close):
            v = _num(x)
            if v is not None and v > 0:
                return v
        return None

    async def market_cap(self, symbol: str) -> float | None:
        """Market cap in dollars: public Nasdaq quote API (`mcap_web`) first so accounts without IBKR
        Refinitiv fundamentals never trigger daily 10358 errors; falls back to IBKR tick 258 only when web
        returns None and IBKR has not refused fundamentals."""
        cap = await asyncio.to_thread(mcap_web.market_cap, symbol)
        if (
            cap is None
            and not getattr(self, "_ib_fundamentals_denied", False)
            and self._ib_fundamentals_denied_day != mc.now_ny().date()
        ):
            cap = await self._ib_market_cap(symbol)
        return cap

    async def _ib_market_cap(self, symbol: str) -> float | None:
        """Market cap in dollars from IBKR fundamental ratios (generic tick 258, MKTCAP in $M); None if unavailable."""
        contract = await self._contract(symbol)
        ticker = self.ib.reqMktData(contract, "258", False, False)
        try:
            for _ in range(12):
                await asyncio.sleep(0.25)
                fr = getattr(ticker, "fundamentalRatios", None)
                v = _num(getattr(fr, "MKTCAP", None)) if fr is not None else None
                if v is not None and v > 0:
                    return v * 1e6
                # only this method requests fundamentals, so any recent 10358 means the account has no permission
                if any(c == IB_FUNDAMENTALS_DENIED for _, c, _m in self._recent_errors[-20:]):
                    self._ib_fundamentals_denied = True
                    self._ib_fundamentals_denied_day = mc.now_ny().date()
                    log.info("IBKR has no fundamentals permission (10358): using Nasdaq quote API only")
                    break
        finally:
            self.ib.cancelMktData(contract)
        return None

    # ------------------------------------------------------------------------------------------------ orders
    async def place_short_with_stop(self, symbol: str, shares: float, stop_price: float) -> OrderInfo:
        """Market short now + attached DAY buy-stop. Raises if IBKR rejects the order."""
        self._guard_write()
        from ib_async import Order

        contract = await self._contract(symbol)
        qty = int(shares)
        if qty <= 0:
            raise ValueError("order size rounds to zero shares")
        acct = self.account_id
        parent = Order(action="SELL", totalQuantity=qty, orderType="MKT", tif="DAY", transmit=False,
                       orderRef="dx-entry", account=acct)
        wm = await self.whatif_margin_check(contract, parent, is_short=True)
        if wm["scale"] < 1.0:
            new_qty = int(math.floor(qty * wm["scale"]))
            if new_qty <= 0:
                raise RuntimeError(f"whatIf margin guard blocked {symbol} Dux short ({wm['reason']})")
            log.warning("whatIf margin guard scaled %s Dux short %d -> %d sh (%s)", symbol, qty, new_qty, wm["reason"])
            qty = new_qty
            parent.totalQuantity = qty
        parent.orderId = self.ib.client.getReqId()
        stop = Order(action="BUY", totalQuantity=qty, orderType="STP", auxPrice=round_price(stop_price), tif="DAY",
                     parentId=parent.orderId, transmit=True, orderRef="dx-stop", account=acct)
        trade = self.ib.placeOrder(contract, parent)
        child = self.ib.placeOrder(contract, stop)
        for _ in range(12):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                break
        st = trade.orderStatus.status
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            self.ib.cancelOrder(parent)          # cancelling the parent also removes the attached stop
            if child.orderStatus.status not in DONE_STATES:
                self.ib.cancelOrder(child.order)
            err = self.format_req_errors([int(parent.orderId or 0), int(stop.orderId or 0)])
            raise RuntimeError(f"IBKR rejected the short (status={st})" + (f": {err}" if err else ""))
        return OrderInfo(parent.orderId, symbol, "SELL", "MKT", qty, None, None, st, "dux-entry")

    async def cancel_dux_orders(self, symbol: str, refs: tuple = DUX_REFS) -> int:
        from .broker import same_account

        self._guard_write()
        trades = [t for t in self.ib.openTrades()
                  if same_account(getattr(t.order, "account", ""), self.account_id)
                  and t.contract.symbol == symbol and t.order.orderRef in refs
                  and t.orderStatus.status not in DONE_STATES]
        for t in trades:
            self.ib.cancelOrder(t.order)
        for _ in range(40):
            if all(t.orderStatus.status in DONE_STATES for t in trades):
                break
            await asyncio.sleep(0.25)
        return len(trades)

    async def working_exit_qty(self, symbol: str) -> float:
        """Shares already on the way out in working dx-exit orders (so a retry never covers twice)."""
        from .broker import same_account

        return sum(float(t.order.totalQuantity) - float(t.orderStatus.filled or 0.0) for t in self.ib.openTrades()
                   if same_account(getattr(t.order, "account", ""), self.account_id)
                   and t.contract.symbol == symbol and t.order.orderRef == "dx-exit"
                   and t.orderStatus.status not in DONE_STATES)

    async def cover_dux(self, symbol: str, shares: float, how: str = "MKT") -> OrderInfo:
        """Buy to cover (MKT now, MOC at the close, or OPG at the next open). Raises if IBKR rejects it."""
        self._guard_write()
        from ib_async import Order

        contract = await self._contract(symbol)
        qty = int(round(abs(shares)))
        if qty <= 0:
            raise ValueError("nothing to cover")
        if how not in ("MOC", "MKT", "OPG"):
            raise ValueError(how)
        order = Order(action="BUY", totalQuantity=qty, orderType="MOC" if how == "MOC" else "MKT",
                      tif="OPG" if how == "OPG" else "DAY", orderRef="dx-exit", account=self.account_id)
        trade = self.ib.placeOrder(contract, order)
        for _ in range(12):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "Filled", "Submitted"):
                break
        st = trade.orderStatus.status
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            err = self.format_req_errors([int(order.orderId or 0)])
            raise RuntimeError(f"IBKR rejected the {how} cover (status={st})" + (f": {err}" if err else ""))
        return OrderInfo(order.orderId, symbol, "BUY", how, qty, None, None, st, "dux-exit")

    async def dux_fills_today(self) -> list:
        return [f for f in await self.fills_today() if f.role.startswith("dux-")]

    async def dux_open_orders(self) -> list:
        return [o for o in await self.open_orders() if o.role.startswith("dux-")]


def finite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)
