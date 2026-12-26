"""IBKR access for the Put Ladder module (clientId = client_id + puts.client_id_offset, default 21).

  - spot: XSP index (SPX / 10) when the account has an index quote; otherwise an estimate from SPY x the last
    XSP/SPY daily-close ratio (this account has no live or delayed Cboe index quote)
  - XSP / SPY put chains (reqSecDefOptParams), contracts, minTick and two-sided option quotes
  - the account's put positions (for the morning reconciliation)
  - limit orders tagged `pl-*` (never market orders). In read-only mode (shadow, or puts.trade = false) nothing is
    ever sent or cancelled.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import date, datetime

from .broker import DONE_STATES, IBKRBroker, _num

log = logging.getLogger(__name__)

PUT_REFS = ("pl-buy", "pl-sell", "pl-emergency")
INDEX_RETRY_S = 3600.0


def _pos(x):
    v = _num(x)
    return v if (v is not None and v > 0) else None


class PutBroker(IBKRBroker):
    def __init__(self, cfg, readonly: bool, client_id_offset: int = 4):
        super().__init__(cfg, readonly=readonly, borrow=None)
        self.client_id = int(cfg.client_id) + int(client_id_offset)
        self._trades: dict = {}
        self._opt: dict = {}
        self._tick: dict = {}
        self._chain: dict = {}
        self._ratio: tuple | None = None           # (day, ratio, source)
        self._index_dead_until = 0.0               # monotonic: skip index quotes until then (no subscription)
        self._vix_cache: tuple | None = None       # (monotonic, value)
        self._md_lock = asyncio.Lock()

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

    # ------------------------------------------------------------------------------------------ market data
    async def _index(self, symbol: str):
        from ib_async import Index

        key = f"IDX:{symbol}"
        if key not in self._contracts:
            q = [c for c in await self.ib.qualifyContractsAsync(Index(symbol, "CBOE", "USD")) if c is not None]
            if not q:
                raise LookupError(symbol)
            self._contracts[key] = q[0]
        return self._contracts[key]

    async def _snap(self, contract, option: bool, wait: float = 6.0, types: tuple = (1, 3)) -> dict:
        """Streaming snapshot: live data (type 1) first, then IBKR's 15-minute delayed data (type 3). For an option,
        wait for an ask (a missing bid with an ask present is a bid of 0). Returns {bid, ask, last, close, delayed};
        missing values are None."""
        out: dict = {"bid": None, "ask": None, "last": None, "close": None, "delayed": False}
        async with self._md_lock:
            try:
                for mdt in types:
                    self.ib.reqMarketDataType(mdt)
                    t = self.ib.reqMktData(contract, "", False, False)
                    try:
                        for _ in range(max(4, int(wait / 0.25))):
                            await asyncio.sleep(0.25)
                            if option and _pos(t.ask):
                                await asyncio.sleep(0.5)          # let the bid arrive too
                                break
                            if not option and (_pos(t.last) or (_pos(t.bid) and _pos(t.ask))):
                                break
                    finally:
                        self.ib.cancelMktData(contract)
                    bid, ask = _num(t.bid), _pos(t.ask)
                    if option and ask is not None:
                        bid = max(0.0, bid) if bid is not None else 0.0
                    else:
                        bid = bid if (bid is not None and bid > 0) else None
                    q = {"bid": bid, "ask": ask, "last": _pos(t.last), "close": _pos(t.close), "delayed": mdt == 3}
                    if (option and ask is not None) or (not option and (q["last"] or (bid and ask))):
                        return q
                    if q["close"] and not out["close"]:
                        out["close"] = q["close"]
            finally:
                self.ib.reqMarketDataType(1)
        return out

    @staticmethod
    def _px(q: dict):
        if q.get("bid") and q.get("ask") and q["ask"] >= q["bid"]:
            return (q["bid"] + q["ask"]) / 2.0
        return q.get("last")

    async def _closes(self, symbol: str, contract, days: int = 12) -> dict:
        """{day_iso: close} of the last `days` daily bars (TRADES, unadjusted)."""
        bars = await self._daily_bars_raw(symbol, contract, days, "TRADES", allow_short_fallback=False)
        return {str(b.date)[:10]: float(b.close) for b in bars or [] if _pos(b.close)}

    async def xsp_spy_ratio(self, default: float = 1.003) -> tuple:
        """(ratio, source): XSP close / SPY close on the last common day before today; `default` if the index
        history is not available. Cached for the day."""
        today = self.today().isoformat()
        if self._ratio and self._ratio[0] == today:
            return self._ratio[1], self._ratio[2]
        ratio, src = float(default), "default"
        try:
            xc = await self._closes("XSP", await self._index("XSP"))
            sc = await self._closes("SPY", await self._contract("SPY"))
            common = sorted(d for d in xc if d in sc and d < today)
            if common:
                r = xc[common[-1]] / sc[common[-1]]
                if 0.97 < r < 1.04:
                    ratio, src = r, f"closes {common[-1]}"
        except Exception as exc:
            log.warning("puts: XSP/SPY ratio from daily bars failed: %s", type(exc).__name__)
        self._ratio = (today, ratio, src)
        return ratio, src

    async def spot(self, ratio_default: float = 1.003) -> dict:
        """{price (XSP terms), source, spy, ratio}. A live value is preferred: the live index quote, else live SPY x
        the XSP/SPY close ratio; the 15-minute delayed index is only the last resort."""
        out = {"price": None, "source": "", "spy": None, "ratio": None}
        try:
            out["spy"] = self._px(await self._snap(await self._contract("SPY"), option=False, wait=4.0, types=(1,)))
        except Exception as exc:
            log.warning("puts: SPY quote failed: %s", type(exc).__name__)
        if time.monotonic() >= self._index_dead_until:
            for sym, div in (("XSP", 1.0), ("SPX", 10.0)):
                try:
                    px = (await self._snap(await self._index(sym), option=False, wait=2.5, types=(1,))).get("last")
                except Exception:
                    px = None
                if px:
                    out.update(price=px / div, source=f"{sym} index")
                    break
            if out["price"] is None:                 # no live index subscription: do not ask again for an hour
                self._index_dead_until = time.monotonic() + INDEX_RETRY_S
        ratio, src = await self.xsp_spy_ratio(ratio_default)
        out["ratio"] = ratio
        if out["price"] is None and out["spy"]:
            out.update(price=out["spy"] * ratio, source=f"SPY x {ratio:.4f} ({src})")
        if out["price"] is None:
            try:
                px = (await self._snap(await self._index("XSP"), option=False, wait=2.5, types=(3,))).get("last")
            except Exception:
                px = None
            if px:
                out.update(price=px, source="XSP index (15 min delayed)")
        return out

    async def vix(self):
        """VIX for the order log (index quote, else the last daily close). None if neither is available."""
        if self._vix_cache and time.monotonic() - self._vix_cache[0] < 600:
            return self._vix_cache[1]
        val = None
        try:
            idx = await self._index("VIX")
            q = await self._snap(idx, option=False, wait=2.5)
            val = q.get("last") or q.get("close")
            if val is None:
                closes = await self._closes("VIX", idx, days=5)
                val = closes[max(closes)] if closes else None
        except Exception as exc:
            log.warning("puts: VIX unavailable: %s", type(exc).__name__)
        self._vix_cache = (time.monotonic(), val)
        return val

    async def settle_price(self, symbol: str, expiry: date, ratio_default: float = 1.003) -> tuple:
        """(closing price on the expiry day in the symbol's own terms, source). (None, '') if unknown."""
        day = expiry.isoformat()
        try:
            spy = await self._closes("SPY", await self._contract("SPY"), days=20)
        except Exception:
            spy = {}
        if symbol == "SPY":
            return (spy.get(day), "SPY close") if spy.get(day) else (None, "")
        try:
            xc = await self._closes("XSP", await self._index("XSP"), days=20)
            if xc.get(day):
                return xc[day], "XSP index close"
        except Exception:
            pass
        if spy.get(day):
            ratio, src = await self.xsp_spy_ratio(ratio_default)
            return spy[day] * ratio, f"SPY close x {ratio:.4f} ({src})"
        return None, ""

    # ------------------------------------------------------------------------------------------ chain / contracts
    async def chain(self, symbol: str) -> dict:
        """{expirations: [date], strikes: [float], multiplier, trading_class}; {} if IBKR lists none. Cached per day."""
        today = self.today().isoformat()
        hit = self._chain.get(symbol)
        if hit and hit[0] == today:
            return hit[1]
        if symbol in ("XSP", "SPX"):
            under = await self._index(symbol)
            params = await self.ib.reqSecDefOptParamsAsync(symbol, "", "IND", under.conId)
        else:
            under = await self._contract(symbol)
            params = await self.ib.reqSecDefOptParamsAsync(symbol, "", "STK", under.conId)
        best = None
        for p in params or []:
            if p.tradingClass == symbol and (best is None or p.exchange == "SMART"):
                best = p
        out: dict = {}
        if best is not None:
            out = {"expirations": sorted(datetime.strptime(e, "%Y%m%d").date() for e in best.expirations),
                   "strikes": sorted(float(k) for k in best.strikes),
                   "multiplier": float(best.multiplier or 100), "trading_class": best.tradingClass}
        self._chain[symbol] = (today, out)
        return out

    async def option(self, symbol: str, expiry: date, strike: float):
        from ib_async import Option

        key = (symbol, expiry.isoformat(), round(float(strike), 4))
        if key not in self._opt:
            c = Option(symbol, expiry.strftime("%Y%m%d"), float(strike), "P", "SMART", "100", "USD",
                       tradingClass=symbol)
            q = [x for x in await self.ib.qualifyContractsAsync(c) if x is not None and getattr(x, "conId", 0)]
            if not q:
                raise LookupError(f"{symbol} {expiry} {strike:g}P")
            self._opt[key] = q[0]
        return self._opt[key]

    async def min_tick(self, contract) -> float:
        if contract.conId not in self._tick:
            tick = 0.01
            try:
                cds = await self.ib.reqContractDetailsAsync(contract)
                if cds and _pos(cds[0].minTick):
                    tick = float(cds[0].minTick)
            except Exception as exc:
                log.warning("puts: minTick lookup failed: %s", type(exc).__name__)
            self._tick[contract.conId] = tick
        return self._tick[contract.conId]

    async def option_quote(self, symbol: str, expiry: date, strike: float) -> dict:
        """{bid, ask, last, close, mid, min_tick, conId, delayed}; bid/ask None when there is no quote."""
        c = await self.option(symbol, expiry, strike)
        q = await self._snap(c, option=True)
        mid = (q["bid"] + q["ask"]) / 2.0 if (q["ask"] is not None and q["bid"] is not None) else None
        return {**q, "mid": mid, "min_tick": await self.min_tick(c), "conId": int(c.conId)}

    async def option_positions(self, symbols: tuple = ("XSP", "SPY")) -> list[dict]:
        """The account's put positions in `symbols`: [{symbol, expiry (ISO), strike, qty, conId, avg_cost}]."""
        out = []
        for p in self.ib.positions(self.account_id):
            c = p.contract
            if c.secType != "OPT" or c.symbol not in symbols or (c.right or "")[:1].upper() != "P" or not p.position:
                continue
            raw = str(c.lastTradeDateOrContractMonth or "")[:8]
            try:
                exp = datetime.strptime(raw, "%Y%m%d").date().isoformat()
            except ValueError:
                exp = raw
            out.append({"symbol": c.symbol, "expiry": exp, "strike": float(c.strike), "qty": float(p.position),
                        "conId": int(c.conId), "avg_cost": float(p.avgCost or 0.0)})
        return out

    async def margin_snapshot(self) -> dict:
        """Account-level {nlv, elv, init_margin, maint_margin, el} from IBKR, used to confirm on paper that buying
        puts spends EquityWithLoanValue / ExcessLiquidity while NetLiquidation keeps the option mark."""
        out: dict = {}
        try:
            for v in await self.ib.accountSummaryAsync(self.account_id):
                if v.account == self.account_id and v.currency in ("USD", "BASE", ""):
                    val = _num(v.value)
                    if val is not None:
                        out[v.tag] = val
        except Exception as exc:
            log.warning("puts: account summary failed: %s", type(exc).__name__)
            return {}
        return {"nlv": out.get("NetLiquidation"), "elv": out.get("EquityWithLoanValue"),
                "init_margin": out.get("InitMarginReq"), "maint_margin": out.get("MaintMarginReq"),
                "el": out.get("ExcessLiquidity")}

    # ------------------------------------------------------------------------------------------ orders (limit only)
    async def place_limit(self, symbol: str, expiry: date, strike: float, action: str, qty: int, price: float,
                          ref: str) -> int:
        self._guard_write()
        from ib_async import Order

        if ref not in PUT_REFS:
            raise ValueError("put ladder orders must carry a pl- ref")
        qty = int(qty)
        if qty <= 0 or not (price and math.isfinite(price) and price > 0):
            raise ValueError("bad quantity or price")
        contract = await self.option(symbol, expiry, strike)
        order = Order(action=action, totalQuantity=qty, orderType="LMT", lmtPrice=float(price), tif="DAY",
                      orderRef=ref, account=self.account_id)
        trade = self.ib.placeOrder(contract, order)
        self._trades[order.orderId] = trade
        for _ in range(8):
            await asyncio.sleep(0.25)
            if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "PreSubmitted", "Submitted",
                                            "Filled"):
                break
        if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive"):
            err = self.format_req_errors([int(order.orderId or 0)])
            raise RuntimeError(f"IBKR rejected {action} {symbol} {strike:g}P (status={trade.orderStatus.status})"
                               + (f": {err}" if err else ""))
        return int(order.orderId)

    async def modify_limit(self, order_id: int, price: float) -> None:
        self._guard_write()
        tr = self._trades.get(order_id)
        if tr is not None and tr.orderStatus.status not in DONE_STATES and abs(float(tr.order.lmtPrice) - price) > 1e-9:
            tr.order.lmtPrice = float(price)
            self.ib.placeOrder(tr.contract, tr.order)

    async def cancel(self, order_id: int) -> None:
        self._guard_write()
        tr = self._trades.get(order_id)
        if tr is not None and tr.orderStatus.status not in DONE_STATES:
            self.ib.cancelOrder(tr.order)
            for _ in range(12):
                await asyncio.sleep(0.25)
                if tr.orderStatus.status in DONE_STATES:
                    break

    async def order_status(self, order_id: int) -> dict:
        tr = self._trades.get(order_id)
        if tr is None:
            return {"status": "Unknown", "filled": 0, "avg_price": None, "commission": 0.0}
        st = tr.orderStatus
        comm = sum((_num(getattr(f.commissionReport, "commission", None)) or 0.0) for f in tr.fills)
        return {"status": st.status, "filled": int(round(float(st.filled or 0.0))), "avg_price": _num(st.avgFillPrice),
                "commission": comm}
