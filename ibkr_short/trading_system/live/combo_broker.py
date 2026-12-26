"""IBKR access for the Golden+3P combo bot: its own TWS client id, ETF / index daily bars and snapshot quotes,
account funds, marketable-limit ETF orders tagged `cb-<sleeve>-<SYMBOL>`, and the XSP option chain / BAG order
for the (flagged, off by default) real PCS path. `FakeComboBroker` replays local closes for tests and backtests.

Read-only (shadow mode, or `combo.trade = false`) never sends or cancels orders, like the gap-short broker.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import math
from datetime import date, datetime, time as dtime, timedelta, timezone

from . import market_calendar as mc
from .broker import DONE_STATES, Bar, FillInfo, IBKRBroker, OrderInfo, PositionInfo, _num, role_for_ref
from .combo_rules import ALL_SYMBOLS, SLEEVE_OF

log = logging.getLogger(__name__)

INDEX_SYMBOLS = ("VIX", "VIX9D", "VIX3M", "SPX", "XSP")
COMBO_ROLES = ("combo-golden", "combo-3p", "combo-cc", "combo-pcs")


def order_ref(sleeve: str, symbol: str) -> str:
    return f"cb-{sleeve}-{symbol}"


def _limit_round(px: float, action: str) -> float:
    """Marketable limit rounded to the cent away from the market (BUY up, SELL down)."""
    cents = px * 100.0
    return (math.ceil(cents - 1e-9) if action == "BUY" else math.floor(cents + 1e-9)) / 100.0


class ComboCalendar:
    """NYSE calendar helpers (market_calendar), shared by the IBKR and fake brokers."""

    def is_trading_day(self, d: date) -> bool:
        return mc.is_trading_day(d)

    def close_time(self, d: date) -> datetime:
        return mc.close_time(d)

    def next_trading_day(self, d: date) -> date:
        return mc.next_trading_day(d)

    def prev_trading_day(self, d: date) -> date:
        d = d - timedelta(days=1)
        while not self.is_trading_day(d):
            d -= timedelta(days=1)
        return d

    def month_trading_days(self, d: date) -> list:
        out, x = [], date(d.year, d.month, 1)
        while x.month == d.month:
            if self.is_trading_day(x):
                out.append(x)
            x += timedelta(days=1)
        return out


class ComboBroker(ComboCalendar, IBKRBroker):
    """TWS / IB Gateway on clientId = client_id + combo.client_id_offset (default 19)."""

    def __init__(self, cfg, readonly: bool, client_id_offset: int = 2):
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

    # ------------------------------------------------------------------------------------------ account
    async def account_funds(self) -> dict:
        """NetLiquidation / AvailableFunds / LookAheadAvailableFunds / SMA / ExcessLiquidity of the shared account."""
        values = await self.ib.accountSummaryAsync(self.account_id)
        out: dict = {}
        wanted = {
            "NetLiquidation", "AvailableFunds", "ExcessLiquidity", "BuyingPower",
            "TotalCashValue", "InitMarginReq", "MaintMarginReq",
            "LookAheadAvailableFunds", "LookAheadInitMarginReq", "LookAheadMaintMarginReq",
            "LookAheadExcessLiquidity", "SMA",
        }
        for v in values:
            if v.account == self.account_id and v.currency in ("USD", "BASE", "") and v.tag in wanted:
                val = _num(v.value)
                if val is not None:
                    out[v.tag] = val
        return out

    async def positions(self) -> list:
        """Account stock/ETF positions from IBKR's position stream (all symbols; the service filters its own 8)."""
        out = []
        for p in self.ib.positions(self.account_id):
            if p.contract.secType != "STK" or not p.position:
                continue
            out.append(PositionInfo(p.contract.symbol, float(p.position), float(p.avgCost), math.nan, math.nan))
        return out

    # ------------------------------------------------------------------------------------------ contracts
    async def _index(self, symbol: str):
        from ib_async import Index

        key = f"IDX:{symbol}"
        if key not in self._contracts:
            qualified = await self.ib.qualifyContractsAsync(Index(symbol, "CBOE", "USD"))
            if not qualified:
                raise LookupError(symbol)
            self._contracts[key] = qualified[0]
        return self._contracts[key]

    async def _any(self, symbol: str):
        return await (self._index(symbol) if symbol in INDEX_SYMBOLS else self._contract(symbol))

    # ------------------------------------------------------------------------------------------ market data
    async def daily_bars(self, symbol: str, days: int = 260) -> list:
        """Daily bars, oldest first: ADJUSTED_LAST for ETFs (split/dividend adjusted), TRADES for CBOE indices.
        Today's unfinished bar (if any) is dropped, so the list ends at the prior close t-1."""
        contract = await self._any(symbol)
        is_index = symbol in INDEX_SYMBOLS
        bars = await self._daily_bars_raw(symbol, contract, days, "TRADES" if is_index else "ADJUSTED_LAST",
                                          allow_short_fallback=False)
        today = self.today().isoformat()
        out = [Bar(str(b.date), float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume or 0))
               for b in bars if str(b.date) < today]
        return out[-days:]

    async def daily_bars_unadjusted(self, symbol: str, days: int = 260) -> list:
        """Daily bars as traded (TRADES: split-adjusted, dividends not taken out), oldest first, ending at the
        prior close like `daily_bars`. The Coffee-Can ranking uses these for SPY, as the backtest's SPY file."""
        contract = await self._any(symbol)
        bars = await self._daily_bars_raw(symbol, contract, days, "TRADES", allow_short_fallback=False)
        today = self.today().isoformat()
        out = [Bar(str(b.date), float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume or 0))
               for b in bars if str(b.date) < today]
        return out[-days:]

    async def quotes(self, symbols: list) -> dict:
        """Snapshot quotes {symbol: {bid, ask, last, close, price}}; price = mid if bid/ask are valid, else last.
        Missing data is simply absent / None (the service treats that as missing input)."""
        contracts = {}
        for s in symbols:
            try:
                contracts[s] = await self._any(s)
            except Exception as exc:
                log.warning("combo: no contract for %s: %s", s, type(exc).__name__)
        out: dict = {}
        if not contracts:
            return out

        def _read(t):
            bid, ask, last, close = _num(t.bid), _num(t.ask), _num(t.last), _num(t.close)
            bid = bid if bid and bid > 0 else None
            ask = ask if ask and ask > 0 else None
            last = last if last and last > 0 else None
            mid = (bid + ask) / 2.0 if bid and ask and ask >= bid else None
            return {"bid": bid, "ask": ask, "last": last, "close": close, "price": mid or last}

        is_mock = getattr(self.ib, "_ex", None) is not None or getattr(self.ib, "ex", None) is not None
        use_stream_idx = (not is_mock) and hasattr(self.ib, "reqMktData") and hasattr(self.ib, "cancelMktData")
        snap_contracts = contracts if not use_stream_idx else {s: c for s, c in contracts.items() if s not in INDEX_SYMBOLS}
        idx_contracts = {} if not use_stream_idx else {s: c for s, c in contracts.items() if s in INDEX_SYMBOLS}

        if snap_contracts:
            tickers = await self.ib.reqTickersAsync(*snap_contracts.values())
            by_id = {t.contract.conId: t for t in tickers}
            for s, c in snap_contracts.items():
                t = by_id.get(c.conId)
                if t is not None:
                    out[s] = _read(t)

        # Live CBOE streaming indices (VIX, VIX9D, VIX3M, XSP, SPX) do not populate `last` on IBKR snapshot=True
        # (`reqTickersAsync`) once a live CBOE subscription is active. Use streaming reqMktData(snapshot=False)
        # under MarketDataType=2 (live during RTH, frozen after close), then fresh 1-min TRADES bar fallback,
        # and only then MarketDataType=3 delayed snapshot (for unsubscribed accounts).
        if idx_contracts:
            err_mark = len(self._recent_errors)
            streamed: list[tuple[str, object, object]] = []
            try:
                self.ib.reqMarketDataType(2)
                for s, c in idx_contracts.items():
                    streamed.append((s, c, self.ib.reqMktData(c, "", False, False)))
                for step in range(64):  # up to 16 s (CBOE indices print up to every 15 s; normally <1 s)
                    await asyncio.sleep(0.25)
                    for s, _c, t in streamed:
                        qd = _read(t)
                        if qd["price"]:
                            out[s] = qd
                    if all((out.get(s) or {}).get("price") for s in idx_contracts):
                        break
                    if step >= 6 and any(c in (354, 10197) for _, c, _m in self._recent_errors[err_mark:]):
                        break
            except Exception as exc:
                log.warning("combo: streaming index quotes failed: %s", type(exc).__name__)
            finally:
                for _s, c, _t in streamed:
                    try:
                        self.ib.cancelMktData(c)
                    except Exception:
                        pass
                self.ib.reqMarketDataType(1)

        # Fallback 1: latest today's 1-minute TRADES bar (works even when streaming is blocked, e.g. code 10197)
        missing_idx = [s for s in contracts if s in INDEX_SYMBOLS and not (out.get(s) or {}).get("price")]
        if missing_idx and hasattr(self.ib, "reqHistoricalDataAsync"):
            now_ny = mc.now_ny()
            today = self.today()
            in_rth = dtime(9, 30) <= now_ny.time() <= self.close_time(today).time()
            got_1m: list[str] = []
            for s in list(missing_idx):
                try:
                    bars = await self.ib.reqHistoricalDataAsync(
                        contracts[s], endDateTime="", durationStr="3600 S", barSizeSetting="1 min",
                        whatToShow="TRADES", useRTH=True, formatDate=2, timeout=10,
                    )
                    if not bars:
                        continue
                    b = bars[-1]
                    px = _num(getattr(b, "close", None))
                    if not px or px <= 0:
                        continue
                    dt = b.date
                    if isinstance(dt, datetime):
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        dt_ny = dt.astimezone(mc.NY)
                        if dt_ny.date() != today:
                            continue
                        is_delayed = in_rth and (now_ny - dt_ny).total_seconds() > 600
                    else:
                        if str(dt)[:10] != today.isoformat():
                            continue
                        is_delayed = False
                    qd = {"bid": None, "ask": None, "last": px, "close": None, "price": px}
                    if is_delayed:
                        qd["delayed"] = True
                    out[s] = qd
                    got_1m.append(s)
                except Exception as exc:
                    log.warning("combo: 1m bar fallback for %s failed: %s", s, type(exc).__name__)
            if got_1m:
                log.info("combo: 1-min bar fallback used for %s", ", ".join(got_1m))

        # Fallback 2: CBOE indices without a live subscription (IBKR error 354) -> free 15-minute-delayed snapshot.
        missing_idx = [s for s in contracts if s in INDEX_SYMBOLS and not (out.get(s) or {}).get("price")]
        if missing_idx:
            try:
                self.ib.reqMarketDataType(3)
                dts = await self.ib.reqTickersAsync(*(contracts[s] for s in missing_idx))
                dby = {t.contract.conId: t for t in dts}
                for s in missing_idx:
                    t = dby.get(contracts[s].conId)
                    if t is None:
                        continue
                    qd = _read(t)
                    if qd["price"] is None and _num(t.close) and _num(t.close) > 0:
                        qd["price"] = _num(t.close)
                    if qd["price"]:
                        qd["delayed"] = True
                        out[s] = qd
                got = [s for s in missing_idx if (out.get(s) or {}).get("delayed")]
                if got:
                    log.info("combo: delayed (15 min) quotes used for %s (no live CBOE index subscription)",
                             ", ".join(got))
            except Exception as exc:
                log.warning("combo: delayed index quotes failed: %s", type(exc).__name__)
            finally:
                self.ib.reqMarketDataType(1)
        return out

    # ------------------------------------------------------------------------------------------ ETF orders
    async def preview_buy_margin(self, symbol: str, qty: int, limit: float, ref: str) -> dict:
        """Read-only pre-trade whatIf margin probe for a planned combo BUY (never sends an order)."""
        from ib_async import Order

        contract = await self._contract(symbol)
        qty = int(qty)
        if qty <= 0:
            return {"ok": False, "scale": 0.0, "init_pct": None, "maint_pct": None, "reason": "zero qty"}
        order = Order(action="BUY", totalQuantity=qty, orderType="LMT", lmtPrice=_limit_round(limit, "BUY"),
                      tif="DAY", orderRef=ref, account=self.account_id)
        return await self.whatif_margin_check(contract, order, is_short=False, ref_price=limit)

    async def place_limit(self, symbol: str, action: str, qty: int, limit: float, ref: str) -> int:
        """Marketable DAY limit order tagged with `ref` (cb-<sleeve>-<SYMBOL>). Returns the order id."""
        self._guard_write()
        from ib_async import Order

        if not ref.startswith("cb-"):
            raise ValueError("combo orders must carry a cb- ref")
        contract = await self._contract(symbol)
        qty = int(qty)
        if qty <= 0:
            raise ValueError("order size rounds to zero shares")
        order = Order(action=action, totalQuantity=qty, orderType="LMT", lmtPrice=_limit_round(limit, action),
                      tif="DAY", orderRef=ref, account=self.account_id)
        if action == "BUY":
            wm = await self.whatif_margin_check(contract, order, is_short=False)
            if wm["scale"] < 1.0:
                new_qty = int(math.floor(qty * wm["scale"]))
                if new_qty <= 0:
                    raise RuntimeError(f"whatIf margin guard blocked BUY {symbol} ({wm['reason']})")
                log.warning("whatIf margin guard scaled BUY %s %d -> %d sh (%s)", symbol, qty, new_qty, wm["reason"])
                qty = new_qty
                order.totalQuantity = qty
        trade = self.ib.placeOrder(contract, order)
        self._trades[order.orderId] = trade
        for _ in range(8):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "PreSubmitted", "Submitted",
                                            "Filled"):
                break
        st = trade.orderStatus.status
        err = self.format_req_errors([int(order.orderId or 0)]) if st in ("Cancelled", "ApiCancelled", "Inactive") else ""
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol,
                "rejected" if st in ("Cancelled", "ApiCancelled", "Inactive") else "submitted",
                action=action, order_type="LMT", tif="DAY", qty=qty, limit_px=order.lmtPrice, ref=ref,
                status=st, filled=_num(trade.orderStatus.filled), avg_price=_num(trade.orderStatus.avgFillPrice),
                ref_price=limit, error_msg=err,
            )
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            raise RuntimeError(f"IBKR rejected {action} {symbol} (status={st})"
                               + (f": {err}" if err else ""))
        return int(order.orderId)

    async def order_status(self, order_id: int) -> dict:
        tr = self._trades.get(order_id)
        if tr is None:
            return {"status": "Unknown", "filled": 0.0, "remaining": None, "avg_price": None}
        st = tr.orderStatus
        return {"status": st.status, "filled": float(st.filled or 0.0), "remaining": float(st.remaining or 0.0),
                "avg_price": _num(st.avgFillPrice)}

    async def cancel_order(self, order_id: int) -> None:
        self._guard_write()
        tr = self._trades.get(order_id)
        if tr is not None and tr.orderStatus.status not in DONE_STATES:
            self.ib.cancelOrder(tr.order)

    async def combo_fills_today(self) -> list:
        return [f for f in await self.fills_today() if f.role.startswith("combo-")]

    async def combo_open_orders(self) -> list:
        return [o for o in await self.open_orders() if o.role.startswith("combo-")]

    # ------------------------------------------------------------------------------------------ XSP (PCS)
    async def xsp_chain(self) -> dict:
        """XSP option chain parameters (CBOE, European, cash-settled): expirations (date) and strikes."""
        idx = await self._index("XSP")
        params = await self.ib.reqSecDefOptParamsAsync("XSP", "", "IND", idx.conId)
        best = None
        for p in params or []:
            if p.exchange in ("CBOE", "SMART") and p.tradingClass == "XSP":
                best = p if best is None or p.exchange == "CBOE" else best
        if best is None:
            return {}
        exps = sorted(datetime.strptime(e, "%Y%m%d").date() for e in best.expirations)
        return {"expirations": exps, "strikes": sorted(float(k) for k in best.strikes),
                "multiplier": float(best.multiplier or 100), "trading_class": best.tradingClass}

    async def _xsp_option(self, expiry: date, strike: float):
        from ib_async import Option

        opt = Option("XSP", expiry.strftime("%Y%m%d"), float(strike), "P", "CBOE", "100", "USD", tradingClass="XSP")
        q = await self.ib.qualifyContractsAsync(opt)
        if not q:
            raise LookupError(f"XSP {expiry} {strike}P")
        return q[0]

    async def xsp_put_quotes(self, expiry: date, strikes: list) -> dict:
        """{strike: {bid, ask, mid, delta}} for XSP puts (IBKR model delta when available)."""
        out = {}
        for k in strikes:
            try:
                c = await self._xsp_option(expiry, k)
                t = (await self.ib.reqTickersAsync(c))[0]
            except Exception as exc:
                log.warning("combo: XSP quote %s %s failed: %s", expiry, k, type(exc).__name__)
                continue
            bid, ask = _num(t.bid), _num(t.ask)
            greeks = t.modelGreeks
            out[k] = {"bid": bid, "ask": ask, "mid": (bid + ask) / 2 if bid and ask else None,
                      "delta": _num(getattr(greeks, "delta", None)) if greeks else None}
        return out

    async def place_xsp_spread(self, expiry: date, k_short: float, k_long: float, contracts: int,
                               mid_credit: float, natural_credit: float, width: float) -> dict:
        """Real PCS (behind combo.pcs_trade; VERIFY IN PAPER FIRST): 2-leg BAG limit order at the mid credit,
        walking 0.05 toward natural every 15 s for up to 60 s; abort below 0.08 x width. Returns fill info."""
        self._guard_write()
        from ib_async import ComboLeg, Contract, Order

        short_c = await self._xsp_option(expiry, k_short)
        long_c = await self._xsp_option(expiry, k_long)
        bag = Contract(symbol="XSP", secType="BAG", exchange="CBOE", currency="USD",
                       comboLegs=[ComboLeg(conId=short_c.conId, ratio=1, action="SELL", exchange="CBOE"),
                                  ComboLeg(conId=long_c.conId, ratio=1, action="BUY", exchange="CBOE")])
        floor_credit = 0.08 * width
        credit = round(mid_credit / 0.05) * 0.05
        if credit < floor_credit:
            return {"status": "aborted", "reason": f"mid credit {mid_credit:.2f} < floor {floor_credit:.2f}"}
        # IBKR BAG convention: a credit is a negative limit on a BUY of the combo as defined (SELL short leg).
        order = Order(action="BUY", totalQuantity=int(contracts), orderType="LMT", lmtPrice=-round(credit, 2),
                      tif="DAY", orderRef="cb-pcs-XSP", account=self.account_id)
        trade = self.ib.placeOrder(bag, order)
        for step in range(5):
            await asyncio.sleep(15)
            if trade.orderStatus.status == "Filled":
                break
            nxt = credit - 0.05
            if nxt < max(floor_credit, natural_credit) or step == 4:
                break
            credit = nxt
            order.lmtPrice = -round(credit, 2)
            trade = self.ib.placeOrder(bag, order)
        st = trade.orderStatus
        if st.status != "Filled":
            if st.status not in DONE_STATES:
                self.ib.cancelOrder(order)
            return {"status": "unfilled", "filled": float(st.filled or 0.0), "credit": credit}
        return {"status": "Filled", "filled": float(st.filled or 0.0), "credit": abs(_num(st.avgFillPrice) or credit),
                "order_id": int(order.orderId)}


# ---------------------------------------------------------------------------------------------------- fake
class FakeComboBroker(ComboCalendar):
    """Replays daily closes {symbol: [(day_iso, close), ...]} for tests / backtests. Calendar = the days in
    `calendar_days` (else the union of all series days). Decision quotes = today's close (+/- half spread);
    marketable limits fill at once at bid/ask (when they cross), else rest until cancelled."""

    def __init__(self, series: dict, calendar_days=None, spread_bps: float = 4.0, funds: dict = None,
                 readonly: bool = False, fill_mode: str = "auto"):
        self.series = {}
        for s, rows in series.items():
            rows = sorted((d, float(v)) for d, v in rows if v is not None and math.isfinite(float(v)) and v > 0)
            self.series[s] = ([d for d, _ in rows], [v for _, v in rows])
        days = calendar_days if calendar_days is not None else sorted({d for ds, _ in self.series.values() for d in ds})
        self.days = sorted(days)
        self._dayset = set(self.days)
        self.default_spread = float(spread_bps)
        self.symbol_spread: dict = {}       # per-symbol override in bps (spread-guard tests)
        self.funds = dict(funds or {"NetLiquidation": 1e9, "AvailableFunds": 1e9, "ExcessLiquidity": 1e9})
        self.readonly = readonly
        self.fill_mode = fill_mode          # "auto" = fill marketable at once; "never" = rest until cancel
        self.client_id = 19
        self._now = datetime.combine(date.fromisoformat(self.days[0]), dtime(9, 0), tzinfo=mc.NY)
        self.connected = False
        self.orders: list = []             # every placed order in placement order
        self._fills: list = []
        self.account_positions: dict = {}  # real-account shares of every symbol (incl. non-combo)
        self.chain = None
        self._oid = 100

    # clock / calendar
    def set_now(self, dt: datetime) -> None:
        self._now = dt if dt.tzinfo else dt.replace(tzinfo=mc.NY)

    def now(self) -> datetime:
        return self._now

    def today(self) -> date:
        return self._now.date()

    def is_trading_day(self, d: date) -> bool:
        return d.isoformat() in self._dayset

    def close_time(self, d: date) -> datetime:
        return mc.close_time(d) if d.year in (2026, 2027) else datetime.combine(d, dtime(16, 0), tzinfo=mc.NY)

    def next_trading_day(self, d: date) -> date:
        i = bisect.bisect_right(self.days, d.isoformat())
        if i < len(self.days):
            return date.fromisoformat(self.days[i])
        return mc.next_trading_day(d)

    def prev_trading_day(self, d: date) -> date:
        i = bisect.bisect_left(self.days, d.isoformat())
        return date.fromisoformat(self.days[i - 1]) if i > 0 else d - timedelta(days=1)

    def month_trading_days(self, d: date) -> list:
        key = d.isoformat()[:7]
        lo = bisect.bisect_left(self.days, key + "-00")
        hi = bisect.bisect_right(self.days, key + "-99")
        return [date.fromisoformat(x) for x in self.days[lo:hi]]

    def trading_days_between(self, d0: str, d1: str) -> int:
        return max(0, bisect.bisect_right(self.days, d1) - bisect.bisect_right(self.days, d0))

    # connection
    async def connect(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.connected = False

    # data
    def close_on(self, symbol: str, day: str):
        ds, vs = self.series.get(symbol, ([], []))
        i = bisect.bisect_left(ds, day)
        return vs[i] if i < len(ds) and ds[i] == day else None

    async def daily_bars(self, symbol: str, days: int = 260) -> list:
        ds, vs = self.series.get(symbol, ([], []))
        hi = bisect.bisect_left(ds, self.today().isoformat())
        lo = max(0, hi - days)
        return [Bar(ds[i], vs[i], vs[i], vs[i], vs[i], 0.0) for i in range(lo, hi)]

    async def quotes(self, symbols: list) -> dict:
        day = self.today().isoformat()
        out = {}
        for s in symbols:
            px = self.close_on(s, day)
            if px is None:
                continue
            half = self.symbol_spread.get(s, self.default_spread) / 2e4
            bid, ask = (px, px) if s in INDEX_SYMBOLS else (px * (1 - half), px * (1 + half))
            out[s] = {"bid": bid, "ask": ask, "last": px, "close": None, "price": (bid + ask) / 2}
        return out

    async def account_funds(self) -> dict:
        return dict(self.funds)

    async def positions(self) -> list:
        return [PositionInfo(s, float(q), 0.0, math.nan, math.nan) for s, q in self.account_positions.items() if q]

    # orders
    def _guard_write(self) -> None:
        from .broker import ReadOnlyError

        if self.readonly:
            raise ReadOnlyError("read-only mode: no orders")
        if not self.connected:
            raise ConnectionError("not connected")

    async def place_limit(self, symbol: str, action: str, qty: int, limit: float, ref: str) -> int:
        self._guard_write()
        self._oid += 1
        q = (await self.quotes([symbol])).get(symbol)
        o = {"id": self._oid, "symbol": symbol, "action": action, "qty": int(qty), "limit": float(limit), "ref": ref,
             "status": "Submitted", "filled": 0.0, "avg_price": None, "ts": self._now}
        self.orders.append(o)
        if self.fill_mode == "auto" and q is not None:
            px = q["ask"] if action == "BUY" else q["bid"]
            if (action == "BUY" and limit >= px) or (action == "SELL" and limit <= px):
                o.update(status="Filled", filled=float(qty), avg_price=px)
                self._fills.append(FillInfo(f"fx{self._oid}", symbol, "BOT" if action == "BUY" else "SLD",
                                            float(qty), px, self.today().isoformat(), role_for_ref(ref), 1.0))
                sgn = 1 if action == "BUY" else -1
                self.account_positions[symbol] = self.account_positions.get(symbol, 0) + sgn * int(qty)
                cash = -sgn * qty * px
                self.funds["AvailableFunds"] = self.funds.get("AvailableFunds", 0.0) + cash
        return self._oid

    async def order_status(self, order_id: int) -> dict:
        o = next((x for x in self.orders if x["id"] == order_id), None)
        if o is None:
            return {"status": "Unknown", "filled": 0.0, "remaining": None, "avg_price": None}
        return {"status": o["status"], "filled": o["filled"], "remaining": o["qty"] - o["filled"],
                "avg_price": o["avg_price"]}

    async def cancel_order(self, order_id: int) -> None:
        self._guard_write()
        for o in self.orders:
            if o["id"] == order_id and o["status"] not in DONE_STATES:
                o["status"] = "Cancelled"

    async def fills_today(self) -> list:
        day = self.today().isoformat()
        return [f for f in self._fills if f.day == day]

    async def combo_fills_today(self) -> list:
        return [f for f in await self.fills_today() if f.role.startswith("combo-")]

    async def open_orders(self) -> list:
        return [OrderInfo(o["id"], o["symbol"], o["action"], "LMT", o["qty"], o["limit"], None, o["status"],
                          role_for_ref(o["ref"])) for o in self.orders if o["status"] not in DONE_STATES]

    async def combo_open_orders(self) -> list:
        return [o for o in await self.open_orders() if o.role.startswith("combo-")]

    async def xsp_chain(self) -> dict:
        if self.chain is None:
            raise LookupError("no option chains in the fake broker")
        return self.chain

    async def xsp_put_quotes(self, expiry: date, strikes: list) -> dict:
        return {}


def combo_symbols_needed() -> list:
    """Every symbol the decision needs: 8 tradables + SPY/TLT (P1 MTD), VIXY (P3), QQQ (Golden reload)."""
    return list(ALL_SYMBOLS) + ["SPY", "TLT", "VIXY", "QQQ"]


__all__ = ["ComboBroker", "FakeComboBroker", "order_ref", "COMBO_ROLES", "SLEEVE_OF", "combo_symbols_needed"]
