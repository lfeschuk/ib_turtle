"""Broker connections behind one interface: IBKR TWS through ib_async, and a simulated broker for demo mode."""
from __future__ import annotations

import asyncio
import logging
import math
import time
import zlib
from dataclasses import dataclass
from datetime import date, datetime, time as dtime

from . import market_calendar as mc
from .borrow import BorrowTable
from .config import LiveConfig

log = logging.getLogger(__name__)

DONE_STATES = {"Cancelled", "ApiCancelled", "Inactive", "Filled"}
# States in which IBKR holds or works an order, so it acts when its condition is met: "Submitted" (at the exchange)
# and "PreSubmitted" (held and triggered by IBKR's own servers: how IBKR runs stop orders on most US venues, and how
# an order sent outside regular hours waits for the open). NOT working: "PendingSubmit" / "ApiPending" (sent, not
# acknowledged by IBKR), "PendingCancel", and DONE_STATES ("Inactive" = rejected or dead). "PreSubmitted" is also the
# state of a bracket leg whose parent has not filled, so it only proves protection once the short exists.
WORKING_STATES = {"PreSubmitted", "Submitted"}
ROLE_BY_REF = {"gs-entry": "entry", "gs-stop": "stop", "gs-target": "target", "gs-exit": "exit", "gs-manual": "manual",
               "gs-preborrow": "preborrow",
               # Dux intraday setups (separate service, own journal); the gap-short service ignores these roles.
               "dx-entry": "dux-entry", "dx-stop": "dux-stop", "dx-exit": "dux-exit", "dx-preborrow": "dux-preborrow",
               # ZAB intraday QQQ noise-area breakout (separate service, own journal); ignored by other services.
               "zb-entry": "zab-entry", "zb-exit": "zab-exit", "zb-trim": "zab-trim", "zb-moc": "zab-moc",
               "zb-guard": "zab-guard", "zb-stop": "zab-stop",
               # Put Ladder crash insurance (separate service, own journal); ignored by other services.
               "pl-buy": "put-buy", "pl-sell": "put-sell", "pl-emergency": "put-emergency"}
IB_INFO_CODES = {300, 2103, 2104, 2105, 2106, 2107, 2108, 2119, 2158, 2172}


def role_for_ref(ref: str) -> str:
    """Order role from an orderRef. Golden+3P combo orders use `cb-<sleeve>-<SYMBOL>` -> `combo-<sleeve>`
    (separate service, own journal); the gap-short and Dux services ignore every `combo-*` role."""
    ref = ref or ""
    if ref in ROLE_BY_REF:
        return ROLE_BY_REF[ref]
    if ref.startswith("cb-"):
        parts = ref.split("-")
        return "combo-" + (parts[1] if len(parts) > 1 and parts[1] else "other")
    return "other"
IB_MKT_DATA_SUB_CODES = {354, 10089, 10090, 10167, 10197}
# IBKR refuses to open the position at all (not a margin shortfall): risk-desk closing-only status, compliance
# restriction, no trading permission. Error 201 is also used for margin rejections ("EQUITY WITH LOAN ... MUST
# EXCEED"), which do not contain these phrases.
IBKR_BLOCK_CODES = {201, 203}
_IBKR_BLOCK_PHRASES = ("closing-only", "no trading permission", "customer ineligible", "no opening trades",
                       "compliance restriction", "not available for short sale")


def ibkr_block_reason(text: str) -> bool:
    """True when an IBKR error text means IBKR will not let the account open this position today."""
    low = (text or "").lower()
    return any(p in low for p in _IBKR_BLOCK_PHRASES)


class ReadOnlyError(RuntimeError):
    """Raised when something tries to send or cancel an order in read-only (shadow) mode."""


@dataclass
class Bar:
    day: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    raw_close: float | None = None
    dollar_vol: float | None = None


@dataclass
class PositionInfo:
    symbol: str
    shares: float          # negative for a short
    avg_cost: float
    market_price: float
    unrealized_pnl: float


@dataclass
class OrderInfo:
    order_id: int
    symbol: str
    action: str
    order_type: str
    quantity: float
    limit_price: float | None
    stop_price: float | None
    status: str
    role: str
    parent_id: int = 0
    remaining: float | None = None   # quantity not filled yet (None: not reported, use `quantity`)


@dataclass
class FillInfo:
    exec_id: str
    symbol: str
    side: str
    shares: float
    price: float
    day: str
    role: str
    commission: float = 0.0


@dataclass
class AccountInfo:
    account_id: str
    net_liquidation: float
    cash: float
    maint_margin: float
    excess_liquidity: float


def round_price(price: float) -> float:
    """US stock tick size: a cent at $1 and above, 1/100 cent below $1."""
    return round(price, 2) if price >= 1.0 else round(price, 4)


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and abs(v) < 1e300 else None


def same_account(val: str | None, acct: str) -> bool:
    """True when an IBKR order/execution belongs to `acct` (empty val/acct allowed for mocks/tests)."""
    v = str(val or "").strip()
    a = str(acct or "").strip()
    return (not v) or (not a) or (v == a)


def select_account(accounts: list[str], cfg: LiveConfig) -> str:
    """Choose the target IBKR account and enforce live/paper & multi-account safety."""
    wanted = str(getattr(cfg, "account_id", "") or "").strip()
    if wanted:
        if wanted not in accounts:
            raise RuntimeError(f"configured account_id {wanted!r} not in TWS managed accounts {accounts}")
        acct = wanted
    elif cfg.mode == "live" and len(accounts) > 1:
        raise RuntimeError(
            f"live mode with multiple TWS accounts {accounts} requires explicit account_id in config.toml"
        )
    else:
        acct = accounts[0]
    paper = acct.startswith("DU")
    if cfg.mode == "paper" and not paper:
        raise RuntimeError(f"paper mode, but selected account {acct} is a live account")
    if cfg.mode == "live" and paper:
        raise RuntimeError(f"live mode, but selected account {acct} is a paper account")
    return acct


def symbol_index(symbol: str) -> int:
    """Stable integer per symbol, used only to break exact score ties the same way every run."""
    return zlib.crc32(symbol.encode()) & 0x7FFFFFFF


class IBKRBroker:
    """TWS or IB Gateway through ib_async. In read-only mode it never sends or cancels orders."""

    def __init__(self, cfg: LiveConfig, readonly: bool, borrow: BorrowTable):
        self.cfg = cfg
        self.readonly = readonly
        self.borrow = borrow
        self.ib = None
        self.account_id = ""
        self._contracts: dict = {}
        self._stock_types: dict[str, str] = {}      # symbol -> IBKR stockType ("COMMON", "ETF", ...), see stock_type
        self._errors_by_req: dict[int, list[tuple[int, str]]] = {}
        self._recent_errors: list[tuple[int, int, str]] = []
        self._error_hook_installed = False
        self.link_lost_since: float | None = None   # monotonic time IB Gateway lost IBKR's servers (error 1100)
        self.diag = None
        self.whatif_equity_fn = None                # optional () -> float virtual stack equity cap (paper mode only)

    def _diag_cid(self) -> int:
        return int(getattr(self.ib, "clientId", 0) or getattr(self, "client_id", getattr(self.cfg, "client_id", 17)) or 0)

    def _on_ib_error(self, reqId: int, errorCode: int, errorString: str, contract=None) -> None:
        code = int(errorCode or 0)
        if code == 1100 and self.link_lost_since is None:
            self.link_lost_since = time.monotonic()
        elif code in (1101, 1102):
            self.link_lost_since = None
        if code in IB_INFO_CODES:
            return
        msg = (errorString or "").replace("\n", " ").strip()
        if "closing-only status" in msg.lower():
            msg = "Order rejected: symbol is in IBKR closing-only status (new positions blocked by IBKR risk desk)"
        else:
            msg = msg[:200]
        rid = int(reqId or 0)
        bucket = self._errors_by_req.setdefault(rid, [])
        if (code, msg) not in bucket:
            bucket.append((code, msg))
            if len(bucket) > 5:
                del bucket[:-5]
        if len(self._errors_by_req) > 300:
            self._errors_by_req.pop(next(iter(self._errors_by_req)))
        self._recent_errors.append((rid, code, msg))
        if len(self._recent_errors) > 80:
            del self._recent_errors[:-80]
        if self.diag is not None and (rid > 0 or code in (200, 201, 202, 203, 103, 110, 404)):
            if code not in IB_MKT_DATA_SUB_CODES and code != 162:
                self.diag.record_order_event(
                    self.cfg, self._diag_cid(), rid, getattr(contract, "symbol", "") or "",
                    "error", error_code=code, error_msg=msg,
                )

    def ibkr_block_since(self, mark: int) -> str:
        """"[code] message" of the first IBKR refusal (see ibkr_block_reason) logged after `mark`, else ""."""
        errs = getattr(self, "_recent_errors", None) or []
        for _, code, msg in errs[max(0, min(int(mark), len(errs))):]:
            if code in IBKR_BLOCK_CODES and ibkr_block_reason(msg):
                return f"[{code}] {msg}"
        return ""

    def format_req_errors(self, req_ids: list[int]) -> str:
        parts: list[str] = []
        for rid in req_ids:
            for code, msg in self._errors_by_req.get(int(rid), ()):
                entry = f"[{code}] {msg}"
                if entry not in parts:
                    parts.append(entry)
        return "; ".join(parts)[:240]

    async def connect(self) -> None:
        from ib_async import IB  # imported here so demo mode runs without TWS

        if self.ib is None:
            self.ib = IB()
        if not self._error_hook_installed:
            self.ib.errorEvent += self._on_ib_error
            self._error_hook_installed = True
        if self.ib.isConnected():
            return
        wanted_acct = str(getattr(self.cfg, "account_id", "") or "").strip()
        conn_kw = {"account": wanted_acct} if wanted_acct else {}
        await self.ib.connectAsync(self.cfg.tws_host, self.cfg.tws_port, clientId=self.cfg.client_id,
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

    def is_connected(self) -> bool:
        return self.ib is not None and self.ib.isConnected()

    async def disconnect(self) -> None:
        if self.is_connected():
            self.ib.disconnect()

    def now(self) -> datetime:
        return mc.now_ny()

    def today(self) -> date:
        return self.now().date()

    def trading_days_between(self, d0: str, d1: str) -> int:
        return mc.trading_days_between(date.fromisoformat(d0), date.fromisoformat(d1))

    async def account(self) -> AccountInfo:
        values = await asyncio.wait_for(self.ib.accountSummaryAsync(self.account_id), timeout=15.0)
        d: dict[str, float] = {}
        for v in values:
            if v.account == self.account_id and v.currency in ("USD", "BASE", ""):
                val = _num(v.value)
                if val is not None:
                    d[v.tag] = val
        nan = float("nan")
        return AccountInfo(self.account_id, d.get("NetLiquidation", nan), d.get("TotalCashValue", nan),
                           d.get("MaintMarginReq", nan), d.get("ExcessLiquidity", nan))

    async def positions(self) -> list[PositionInfo]:
        out = []
        for item in self.ib.portfolio(self.account_id):
            if item.contract.secType != "STK" or not item.position:
                continue
            out.append(PositionInfo(item.contract.symbol, float(item.position), float(item.averageCost),
                                    float(item.marketPrice), float(item.unrealizedPNL)))
        return out

    async def open_orders(self) -> list[OrderInfo]:
        out = []
        for tr in self.ib.openTrades():
            o = tr.order
            if not same_account(getattr(o, "account", ""), self.account_id):
                continue
            out.append(OrderInfo(o.orderId, tr.contract.symbol, o.action, o.orderType, float(o.totalQuantity),
                                 _num(o.lmtPrice), _num(o.auxPrice), tr.orderStatus.status,
                                 role_for_ref(o.orderRef), o.parentId,
                                 max(0.0, float(o.totalQuantity) - float(getattr(tr.orderStatus, "filled", 0.0) or 0.0))))
        return out

    async def fills_today(self) -> list[FillInfo]:
        from .reset_flow import execution_is_pre_reset, read_reset_marker

        today = self.today().isoformat()
        marker = read_reset_marker(self.cfg.data_path, self.cfg.mode)
        out = []
        for f in self.ib.fills():
            ex = f.execution
            if not same_account(getattr(ex, "acctNumber", ""), self.account_id):
                continue
            if execution_is_pre_reset(ex, marker):
                continue
            day = ex.time.astimezone(mc.NY).date().isoformat() if ex.time else today
            if day == today:
                report = getattr(f, "commissionReport", None)
                commission = _num(getattr(report, "commission", None)) or 0.0
                out.append(FillInfo(ex.execId, f.contract.symbol, ex.side, float(ex.shares), float(ex.price), day,
                                    role_for_ref(ex.orderRef), commission))
        return out

    async def _req_scanner_data(self, sub, filters: list, timeout: float | None = None) -> list:
        """Fetch IBKR scanner rows with a hard timeout and guaranteed subscription cleanup.
        `ib_async.IB.reqScannerDataAsync` has no timeout, so a dropped `scannerDataEnd` from IBKR
        would otherwise hang the caller loop until TWS disconnects."""
        to = float(getattr(self, "scanner_timeout_s", 15.0) if timeout is None else timeout)
        if (hasattr(self.ib, "reqScannerSubscription") and hasattr(self.ib, "cancelScannerSubscription")
                and hasattr(self.ib, "wrapper")):
            data_list = self.ib.reqScannerSubscription(sub, [], filters)
            fut = self.ib.wrapper.startReq(data_list.reqId, container=data_list)
            try:
                return list(await asyncio.wait_for(fut, timeout=to))
            finally:
                try:
                    self.ib.cancelScannerSubscription(data_list)
                except Exception:
                    pass
                try:
                    self.ib.wrapper._endReq(data_list.reqId, [], success=True)
                except Exception:
                    pass
        return list(await asyncio.wait_for(self.ib.reqScannerDataAsync(sub, [], filters), timeout=to))

    async def movers(self) -> list[str]:
        from ib_async import ScannerSubscription, TagValue

        usd_filters = [TagValue("usdVolumeAbove", "5000000")]
        legacy_filters = [TagValue("priceAbove", "0.5"), TagValue("priceBelow", "100"),
                          TagValue("volumeAbove", "100000")]
        symbols: list[str] = []
        for code in ("TOP_PERC_GAIN", "HOT_BY_VOLUME", "HOT_BY_PRICE_RANGE"):
            sub = ScannerSubscription(instrument="STK", locationCode="STK.US.MAJOR", scanCode=code, numberOfRows=50,
                                      abovePrice=0.5, belowPrice=75.0, aboveVolume=100_000)
            try:
                rows = await self._req_scanner_data(sub, usd_filters)
            except asyncio.TimeoutError:
                log.warning("IBKR scanner %s timed out after %.0fs; skipping scan code",
                            code, float(getattr(self, "scanner_timeout_s", 15.0)))
                continue
            except Exception:
                if code == "HOT_BY_PRICE_RANGE":
                    continue
                sub = ScannerSubscription(instrument="STK", locationCode="STK.US.MAJOR", scanCode=code, numberOfRows=50)
                try:
                    rows = await self._req_scanner_data(sub, legacy_filters)
                except (asyncio.TimeoutError, Exception) as exc:
                    log.warning("IBKR scanner %s (legacy) failed: %s", code, type(exc).__name__)
                    continue
            for row in rows:
                sym = row.contractDetails.contract.symbol
                if sym not in symbols:
                    symbols.append(sym)
        return symbols

    async def _contract(self, symbol: str):
        if symbol not in self._contracts:
            from ib_async import Stock

            qualified = await asyncio.wait_for(self.ib.qualifyContractsAsync(Stock(symbol, "SMART", "USD")), timeout=12.0)
            if not qualified:
                raise LookupError(symbol)
            self._contracts[symbol] = qualified[0]
        return self._contracts[symbol]

    async def stock_type(self, symbol: str) -> str:
        """IBKR's security type of a US stock symbol, upper case: "COMMON", "ADR", "REIT", "ETF", "ETN", ...; "" when
        IBKR gives none. Asked once per symbol per run (an empty answer is not kept, so it is asked again)."""
        if symbol not in self._stock_types:
            details = await asyncio.wait_for(self.ib.reqContractDetailsAsync(await self._contract(symbol)), timeout=12.0)
            kind = str(getattr(details[0], "stockType", "") or "").strip().upper() if details else ""
            if not kind:
                return ""
            self._stock_types[symbol] = kind
        return self._stock_types[symbol]

    async def _daily_bars_raw(self, symbol: str, contract, days: int, what_to_show: str,
                              allow_short_fallback: bool = True) -> list:
        """Fetch daily bars with one fast retry on transient HMDS errors and shorter-duration fallbacks."""
        # IBKR requires durations > 365 days ("12 M") to be requested in years ("1 Y", "2 Y").
        if days > 240:
            durations: tuple[str, ...] = ("2 Y", "1 Y", "60 D") if allow_short_fallback else ("2 Y", "1 Y")
        elif days > 60:
            durations = ("1 Y", "60 D") if allow_short_fallback else ("1 Y",)
        else:
            primary = f"{days * 2 + 5} D"
            durations = (primary, "60 D") if allow_short_fallback and days * 2 + 5 > 60 else (primary,)

        last_err = ""
        for idx, dur in enumerate(durations):
            attempts = 2 if idx == 0 else 1
            for attempt in range(attempts):
                err_mark = len(self._recent_errors)
                t0 = time.monotonic()
                bars = await self.ib.reqHistoricalDataAsync(
                    contract, endDateTime="", durationStr=dur, barSizeSetting="1 day",
                    whatToShow=what_to_show, useRTH=True, formatDate=1,
                    timeout=12.0 if idx == 0 else 10.0)
                await asyncio.sleep(0.4)  # stay well inside IBKR's history request pacing
                if bars:
                    if idx > 0:
                        log.info("%s: daily_bars fell back to %s (%d bars)", symbol, dur, len(bars))
                    return bars
                new_errs = [f"[{c}] {m}" for _, c, m in self._recent_errors[err_mark:]
                            if c not in IB_MKT_DATA_SUB_CODES]
                if new_errs:
                    last_err = new_errs[-1]
                # Only retry the same duration if it failed quickly (transient HMDS error, not a timeout hang).
                if attempt + 1 < attempts and time.monotonic() - t0 < 6.0:
                    await asyncio.sleep(0.6)
                else:
                    break
        if last_err:
            raise RuntimeError(f"{symbol} daily_bars empty: {last_err}")
        return []

    async def daily_bars(self, symbol: str, days: int = 280) -> list[Bar]:
        contract = await self._contract(symbol)
        bars = await self._daily_bars_raw(symbol, contract, days, "TRADES", allow_short_fallback=True)
        out = [Bar(str(b.date), float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume))
               for b in bars]
        return out[-days:]

    async def gate_info(self, symbol: str, bars: list[Bar]) -> dict:
        prior = bars[:-1]
        nan = float("nan")
        return dict(ticker_idx=symbol_index(symbol), prev_raw_vol=prior[-1].volume if prior else 0.0,
                    is_top500_prev=False,  # irrelevant here: candidates must trade under $50M/day on average
                    prior_lifetime_bars=sum(1 for b in prior if b.close > 0 and b.volume > 100),
                    split_in_window=False, corrupt_vendor_bar=False, pit_mcap_prev=nan, pit_shares_prev=nan)

    def refresh_borrow(self, force: bool = False) -> None:
        if self.borrow is not None:
            self.borrow.refresh(force=force)

    def current_borrow_fee(self, symbol: str) -> float | None:
        return self.borrow.fee(symbol) if self.borrow is not None else None

    async def _poll_borrow_ticker(self, contract, mdt: int, steps: int):
        self.ib.reqMarketDataType(mdt)
        err_mark = len(self._recent_errors)
        ticker = self.ib.reqMktData(contract, "236", False, False)
        sub_err = ""
        try:
            for i in range(steps):
                await asyncio.sleep(0.25)
                sh_shares = _num(ticker.shortableShares)
                sh_level = _num(getattr(ticker, "shortable", None))
                if sh_shares is not None and _num(ticker.close) is not None:
                    break
                # TWS omits tick 89 (shortableShares) when tick 46 (shortable) <= 2.5 (0 SLB pool / locate-only).
                # Wait one extra 0.25s step in case an odd-lot (<1,000 share) tick 89 packet trails tick 46.
                if sh_shares is None and sh_level is not None and 0.0 <= sh_level <= 2.5 and i >= 1:
                    break
                if mdt == 1:
                    sub_hits = [f"[{c}] {m}" for _, c, m in self._recent_errors[err_mark:] if c in IB_MKT_DATA_SUB_CODES]
                    if sub_hits:
                        sub_err = sub_hits[-1]
                        break
        finally:
            self.ib.cancelMktData(contract)
        cls_px = _num(ticker.close)
        if cls_px is None and mdt in (3, 4):
            cls_px = _num(getattr(ticker, "delayedClose", None))
        bid, ask, last = _num(getattr(ticker, "bid", None)), _num(getattr(ticker, "ask", None)), _num(getattr(ticker, "last", None))
        mid = (bid + ask) / 2.0 if (bid and ask and bid > 0 and ask >= bid) else None
        mark_px = mid or (last if last and last > 0 else None) or cls_px
        raw_shares = _num(ticker.shortableShares)
        sh_level = _num(getattr(ticker, "shortable", None))
        if raw_shares is None and sh_level is not None and 0.0 <= sh_level <= 2.5:
            raw_shares = 0.0
        return raw_shares, sh_level, cls_px, mark_px, sub_err

    async def borrow_check(self, symbol: str, bars: list[Bar], stage: str = "decision") -> dict:
        """Shortable shares from TWS (live MDT=1 with automatic MDT=3 delayed fallback), borrow fee, and split check."""
        override_stage = getattr(self, "_borrow_stage", None)
        if override_stage:
            stage = str(override_stage)
            self._borrow_stage = None
        contract = await self._contract(symbol)
        raw_shares, sh_level, prev_close, mark_px, sub_err = await self._poll_borrow_ticker(contract, mdt=1, steps=10)
        data_mode = "live"
        if raw_shares is None:
            raw_shares, sh_level_3, prev_close_3, mark_px_3, _ = await self._poll_borrow_ticker(contract, mdt=3, steps=16)
            self.ib.reqMarketDataType(1)
            if prev_close is None:
                prev_close = prev_close_3
            if mark_px is None:
                mark_px = mark_px_3
            if sh_level is None:
                sh_level = sh_level_3
            if raw_shares is not None:
                data_mode = "delayed"
        shares = raw_shares if raw_shares is not None else 0.0
        err_txt = "" if raw_shares is not None else (sub_err or "shortableShares tick (236) returned NaN")
        if mark_px is None and bars:
            mark_px = _num(bars[-1].close)
        # Yesterday's close from the quote should match the history; a mismatch usually means a split today.
        split_flag = prev_close is not None and len(bars) >= 2 and abs(prev_close / bars[-2].close - 1.0) > 0.05
        b_info = self.borrow.info(symbol) if self.borrow is not None else {}
        out = {
            "shortable": shares > 0,
            "available": shares,
            "shortable_level": sh_level,
            "fee": b_info.get("fee"),
            "rebate": b_info.get("rebate"),
            "ftp_available": b_info.get("ftp_available"),
            "ftp_file_ts": b_info.get("file_ts") or "",
            "ftp_age_s": b_info.get("file_age_s"),
            "mark_px": mark_px,
            "split_flag": split_flag,
            "data_mode": data_mode,
            "error": err_txt,
        }
        if self.diag is not None and hasattr(self.diag, "record_borrow"):
            self.diag.record_borrow(self.cfg, self, symbol, stage, out)
        return out

    def _guard_write(self) -> None:
        if self.readonly or self.cfg.mode == "shadow":
            raise ReadOnlyError("read-only mode: no orders")
        if not self.is_connected():
            raise ConnectionError("not connected to TWS")

    async def _account_tags_for_whatif(self) -> dict[str, float]:
        out: dict[str, float] = {}
        if self.ib is None:
            return out
        try:
            rows = self.ib.accountValues(self.account_id) if hasattr(self.ib, "accountValues") else []
            if not rows and hasattr(self.ib, "accountSummaryAsync"):
                rows = await asyncio.wait_for(self.ib.accountSummaryAsync(self.account_id), timeout=15.0)
            for v in rows:
                if v.account == self.account_id and v.currency in ("USD", "BASE", ""):
                    fv = _num(v.value)
                    if fv is not None:
                        out[v.tag] = fv
        except Exception:
            pass
        return out

    def _effective_whatif_equity(self, physical_eq: float, stack_equity: float | None = None) -> tuple[float, bool]:
        """In paper mode, cap the whatIf equity denominator at the virtual stack equity (never above physical equity)
        so a large paper account enforces the same margin thresholds as a real account sized to the stack."""
        if getattr(self.cfg, "mode", "") != "paper":
            return physical_eq, False
        cand = _num(stack_equity)
        eq_fn = getattr(self, "whatif_equity_fn", None)
        if cand is None and callable(eq_fn):
            try:
                cand = _num(eq_fn())
            except Exception:
                cand = None
        if cand is not None and 0.0 < cand < physical_eq:
            return cand, True
        return physical_eq, False

    async def whatif_margin_check(self, contract, order, is_short: bool = False,
                                  ref_price: float | None = None,
                                  stack_equity: float | None = None) -> dict:
        """Pre-trade IBKR whatIfOrderAsync margin check before sending an entry order.
        Enforces initMarginAfter <= whatif_max_init_pct (85%), maintMarginAfter <= whatif_max_maint_pct (80%),
        (for shorts) short maintenance margin <= whatif_max_short_maint_pct (40%) of EquityWithLoan (capped at virtual
        stack equity in paper mode when provided), and (for overnight MOC orders) EOD Reg-T LookAheadInitMarginReq."""
        if (not getattr(self.cfg, "whatif_enabled", True) or self.ib is None
                or not hasattr(self.ib, "whatIfOrderAsync")):
            return {"ok": True, "scale": 1.0, "init_pct": None, "maint_pct": None, "short_maint_pct": None,
                    "reason": ""}
        import copy

        probe = copy.copy(order)
        probe.parentId = 0
        probe.ocaGroup = ""
        probe.transmit = True
        def _no_answer(why: str) -> dict:
            # The check gave no answer. With whatif_fail_closed (default) the entry is blocked: sending it would be
            # a guess about the account's margin. whatif_fail_closed = false restores the old behaviour (send it).
            closed = bool(getattr(self.cfg, "whatif_fail_closed", True))
            log.warning("whatIf margin check gave no answer for %s (%s): entry %s", getattr(contract, "symbol", "?"),
                        why, "BLOCKED" if closed else "sent unchecked")
            return {"ok": not closed, "scale": 0.0 if closed else 1.0, "init_pct": None, "maint_pct": None,
                    "short_maint_pct": None, "reason": f"margin check unavailable ({why})"}

        async def _no_answer_or_block(why: str) -> dict:
            # IBKR answers a whatIf for a symbol it will not let us open with Error 201/203 instead of margin numbers.
            # That is IBKR's refusal, not a margin question: report it as such (the order would be rejected too).
            blk = self.ibkr_block_since(err_mark)
            if not blk:
                await asyncio.sleep(0.3)        # the error can trail the empty whatIf answer
                blk = self.ibkr_block_since(err_mark)
            if blk:
                log.warning("IBKR refuses new positions in %s: %s", getattr(contract, "symbol", "?"), blk)
                return {"ok": False, "scale": 0.0, "init_pct": None, "maint_pct": None, "short_maint_pct": None,
                        "reason": f"IBKR blocked the order: {blk}", "ibkr_block": blk}
            return _no_answer(why)

        err_mark = len(getattr(self, "_recent_errors", None) or [])
        try:
            st = await asyncio.wait_for(self.ib.whatIfOrderAsync(contract, probe), timeout=12.0)
        except Exception as exc:
            return await _no_answer_or_block(f"whatIf error: {type(exc).__name__}")
        if not st:
            return await _no_answer_or_block("whatIf returned nothing")
        init_b = _num(getattr(st, "initMarginBefore", None))
        init_a = _num(getattr(st, "initMarginAfter", None))
        maint_b = _num(getattr(st, "maintMarginBefore", None))
        maint_a = _num(getattr(st, "maintMarginAfter", None))
        phys_eq = (_num(getattr(st, "equityWithLoanAfter", None))
                   or _num(getattr(st, "equityWithLoanBefore", None)))
        if phys_eq is None or phys_eq <= 0:
            return _no_answer("whatIf returned no equity")
        if init_a is None and maint_a is None:
            return _no_answer("whatIf returned no margin numbers")
        eq, capped_eq = self._effective_whatif_equity(phys_eq, stack_equity=stack_equity)
        max_init = float(getattr(self.cfg, "whatif_max_init_pct", 0.85))
        max_maint = float(getattr(self.cfg, "whatif_max_maint_pct", 0.80))
        max_smaint = float(getattr(self.cfg, "whatif_max_short_maint_pct", 0.40))
        d_init = max(0.0, init_a - (init_b if init_b is not None else init_a)) if init_a is not None else 0.0
        d_maint = max(0.0, maint_a - (maint_b if maint_b is not None else maint_a)) if maint_a is not None else 0.0
        base_i = init_b if init_b is not None else ((init_a or 0.0) - d_init)
        init_pct = init_a / eq if init_a is not None else None
        maint_pct = maint_a / eq if maint_a is not None else None
        scale = 1.0
        reasons: list[str] = []
        if init_pct is not None and init_pct > max_init:
            s_i = max(0.0, (max_init * eq - base_i) / d_init) if d_init > 0 else 0.0
            scale = min(scale, s_i)
            reasons.append(f"init {init_pct:.1%} > {max_init:.0%}")
        if getattr(order, "orderType", "") == "MOC" and init_a is not None:
            tags = await self._account_tags_for_whatif()
            la_init = tags.get("LookAheadInitMarginReq")
            cur_init = tags.get("InitMarginReq")
            regt_m = tags.get("RegTMargin")
            sma_val = tags.get("SMA")
            qty_f = float(getattr(order, "totalQuantity", 0) or 0.0)
            px_est = _num(ref_price) or _num(getattr(order, "lmtPrice", None)) or 0.0
            if is_short and px_est > 0 and qty_f > 0:
                from ..sizing import short_initial_per_share

                regt_d_init = qty_f * short_initial_per_share(px_est)
            else:
                regt_d_init = d_init
            # Live IBKR often keeps LookAheadInitMarginReq == InitMarginReq even near 15:50 while exposing 50% EOD
            # Reg-T in RegTMargin and enforcing it immediately on MOC orders via SMA.
            eod_refs = [x for x in (la_init, regt_m) if x is not None]
            if eod_refs:
                eod_ref = max(eod_refs)
                if cur_init is not None and eod_ref > cur_init + 1.0 and base_i < eod_ref - 1.0:
                    eod_base_i = base_i + (eod_ref - cur_init)
                    eod_d_init = max(d_init, regt_d_init)
                else:
                    eod_base_i = max(base_i, eod_ref)
                    eod_d_init = max(d_init, regt_d_init) if is_short else d_init
                eod_init_pct = (eod_base_i + eod_d_init) / eq
                if eod_init_pct > max_init:
                    s_eod = max(0.0, (max_init * eq - eod_base_i) / eod_d_init) if eod_d_init > 0 else 0.0
                    scale = min(scale, s_eod)
                    reasons.append(f"eod_regt_init {eod_init_pct:.1%} > {max_init:.0%}")
            if sma_val is not None and not capped_eq:
                sma_buf = float(getattr(getattr(self.cfg, "combo", None), "account_buffer_pct", 0.05) or 0.05) * eq
                sma_room = max(0.0, sma_val - sma_buf)
                moc_regt_req = max(d_init, regt_d_init)
                if moc_regt_req > sma_room and moc_regt_req > 0:
                    s_sma = max(0.0, sma_room / moc_regt_req)
                    scale = min(scale, s_sma)
                    reasons.append(f"eod_sma req ${moc_regt_req:,.0f} > room ${sma_room:,.0f} (SMA ${sma_val:,.0f})")
        if maint_pct is not None and maint_pct > max_maint:
            base_m = maint_b if maint_b is not None else (maint_a - d_maint)
            s_m = max(0.0, (max_maint * eq - base_m) / d_maint) if d_maint > 0 else 0.0
            scale = min(scale, s_m)
            reasons.append(f"maint {maint_pct:.1%} > {max_maint:.0%}")
        short_maint_pct = None
        stress_floor = False
        if is_short and maint_a is not None:
            from ..sizing import short_maintenance_per_share

            existing_sm = 0.0
            has_open_short = False
            if hasattr(self.ib, "portfolio"):
                for item in self.ib.portfolio(self.account_id):
                    if item.contract.secType == "STK" and item.position < 0:
                        has_open_short = True
                        px = _num(item.marketPrice) or _num(item.averageCost) or 0.0
                        if px > 0:
                            existing_sm += short_maintenance_per_share(px) * abs(float(item.position))
            # IBKR applies a non-additive worst-case single-stock stress floor (init/maint ~= 1.10 vs normal 1.05) on
            # volatile small-cap shorts: max(portfolio_margin, short_stress). When that floor overtakes an existing ETF
            # book, d_maint only shows the small increment above the ETFs, hiding the short's true standalone floor
            # (maint_a). Likewise, if an open short already pins the book at 1.10x, existing_sm is at least maint_b.
            qty_s = float(getattr(order, "totalQuantity", 0) or 0.0)
            px_s = _num(ref_price) or _num(getattr(order, "lmtPrice", None)) or 0.0
            regt_d_maint = (qty_s * short_maintenance_per_share(px_s)) if (qty_s > 0 and px_s > 0) else 0.0
            ratio_a = (init_a / maint_a) if (init_a is not None and maint_a > 0) else None
            ratio_b = (init_b / maint_b) if (init_b is not None and maint_b is not None and maint_b > 0) else None
            in_stress_a = ratio_a is not None and 1.095 <= ratio_a <= 1.105
            in_stress_b = ratio_b is not None and 1.095 <= ratio_b <= 1.105
            eff_existing_sm = max(existing_sm, maint_b) if (has_open_short and in_stress_b and maint_b is not None) else existing_sm
            if in_stress_a and d_maint > 0 and (ratio_b is None or ratio_b < 1.08) and d_maint > regt_d_maint:
                stress_floor = True
                eff_order_maint = maint_a
                sm_after = eff_existing_sm + eff_order_maint
            else:
                eff_order_maint = d_maint
                sm_after = eff_existing_sm + d_maint
            short_maint_pct = sm_after / eq
            if short_maint_pct > max_smaint:
                s_sm = max(0.0, (max_smaint * eq - eff_existing_sm) / eff_order_maint) if eff_order_maint > 0 else 0.0
                scale = min(scale, s_sm)
                tag = "short_stress_maint" if stress_floor else "short_maint"
                reasons.append(f"{tag} {short_maint_pct:.1%} > {max_smaint:.0%}")
            if stress_floor and init_pct is not None and init_pct > max_init and init_a is not None and init_a > 0:
                # Under a non-additive floor, scaling quantity shrinks the stress floor proportionally to init_a.
                scale = min(scale, max(0.0, (max_init * eq) / init_a))
        if capped_eq and reasons:
            reasons.append(f"stack_eq=${eq:,.0f} vs acct=${phys_eq:,.0f}")
        res = {"ok": scale >= 1.0 - 1e-9, "scale": max(0.0, min(1.0, scale)), "init_pct": init_pct,
               "maint_pct": maint_pct, "short_maint_pct": short_maint_pct, "effective_eq": eq,
               "init_before": init_b, "init_after": init_a, "d_init": d_init,
               "maint_before": maint_b, "maint_after": maint_a, "d_maint": d_maint,
               "stress_floor": stress_floor,
               "reason": "; ".join(reasons)}
        if self.diag is not None:
            self.diag.record_whatif(
                self.cfg, self, getattr(contract, "symbol", ""), getattr(order, "action", ""),
                getattr(order, "orderType", ""), float(getattr(order, "totalQuantity", 0) or 0),
                _num(ref_price) or _num(getattr(order, "lmtPrice", None)), st, res,
            )
        return res

    async def place_short_bracket(self, symbol: str, shares: float, notional: float, limit_price: float,
                                  stop_price: float, target_price: float, tag: str, equity: float) -> OrderInfo:
        self._guard_write()
        from ib_async import Order

        contract = await self._contract(symbol)
        qty = int(shares)
        if qty <= 0:
            raise ValueError("order size rounds to zero shares")
        acct = self.account_id
        has_target = target_price > 0
        ref_px = (notional / shares) if shares and shares > 0 else None
        # Entry = plain market-on-close (fills in the closing auction, as the backtest assumes). The former
        # LOC floor (3% below the 15:45 price) skipped shorts that fell into the close; `limit_price` is ignored.
        parent = Order(action="SELL", totalQuantity=qty, orderType="MOC", tif="DAY", transmit=False,
                       orderRef="gs-entry", account=acct)
        stack_eq = equity if (equity and math.isfinite(equity) and equity > 0) else None
        wm = await self.whatif_margin_check(contract, parent, is_short=True, ref_price=ref_px, stack_equity=stack_eq)
        if wm.get("ibkr_block"):
            raise RuntimeError(f"IBKR blocked {symbol} short ({wm['ibkr_block']})")
        if wm["scale"] < 1.0:
            new_qty = int(math.floor(qty * wm["scale"]))
            if new_qty <= 0:
                raise RuntimeError(f"whatIf margin guard blocked {symbol} short ({wm['reason']})")
            log.warning("whatIf margin guard scaled %s short %d -> %d sh (%s)", symbol, qty, new_qty, wm["reason"])
            qty = new_qty
            parent.totalQuantity = qty
        parent.orderId = self.ib.client.getReqId()
        oca = f"gs-{symbol}-{self.today().isoformat()}"
        stop = Order(action="BUY", totalQuantity=qty, orderType="STP", auxPrice=round_price(stop_price), tif="GTC",
                     parentId=parent.orderId, ocaGroup=oca, ocaType=1, transmit=not has_target, orderRef="gs-stop",
                     account=acct)
        trade = self.ib.placeOrder(contract, parent)
        children = [self.ib.placeOrder(contract, stop)]
        if has_target:  # D2 brackets have no target leg (stop + day-3 MOC exit)
            target = Order(action="BUY", totalQuantity=qty, orderType="LMT", lmtPrice=round_price(target_price),
                           tif="GTC", parentId=parent.orderId, ocaGroup=oca, ocaType=1, transmit=True,
                           orderRef="gs-target", account=acct)
            children.append(self.ib.placeOrder(contract, target))
        for _ in range(8):
            await asyncio.sleep(0.25)
            st = trade.orderStatus.status
            if st in ("Cancelled", "ApiCancelled", "Inactive", "PreSubmitted", "Submitted", "Filled"):
                break
        st = trade.orderStatus.status
        err_txt = self.format_req_errors([int(parent.orderId or 0)] + [int(c.order.orderId or 0) for c in children])
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(parent.orderId or 0), symbol,
                "rejected" if st in ("Cancelled", "ApiCancelled", "Inactive") else "submitted",
                action="SELL", order_type="MOC", tif="DAY", qty=qty, stop_px=round_price(stop_price),
                ref="gs-entry", status=st, filled=_num(trade.orderStatus.filled),
                avg_price=_num(trade.orderStatus.avgFillPrice), ref_price=notional / shares if shares else None,
                error_msg=err_txt,
            )
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            for child_tr in children:
                if child_tr.orderStatus.status not in DONE_STATES:
                    self.ib.cancelOrder(child_tr.order)
            raise RuntimeError(f"IBKR rejected MOC bracket (status={st})" + (f": {err_txt}" if err_txt else ""))
        return OrderInfo(parent.orderId, symbol, "SELL", "MOC", qty, None, None, st,
                         "entry")

    async def cancel_brackets(self, symbol: str) -> int:
        self._guard_write()
        trades = [t for t in self.ib.openTrades()
                  if same_account(getattr(t.order, "account", ""), self.account_id)
                  and t.contract.symbol == symbol and t.order.orderRef in ("gs-entry", "gs-stop", "gs-target")]
        for t in trades:
            self.ib.cancelOrder(t.order)
        for _ in range(40):
            if all(t.orderStatus.status in DONE_STATES for t in trades):
                break
            await asyncio.sleep(0.25)
        return len(trades)

    async def cancel_orders(self, symbol: str, refs: tuple[str, ...] = ("gs-stop", "gs-target")) -> tuple[int, bool]:
        """Cancel this symbol's open orders with the given references (default: the protective stop and target).
        Returns (orders cancelled, whether IBKR confirmed every cancel within 10 s)."""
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
        return len(trades), all(t.orderStatus.status in DONE_STATES for t in trades)

    async def place_protective(self, symbol: str, shares: float, stop_price: float,
                               target_price: float = 0.0) -> OrderInfo:
        """A GTC buy-stop for an EXISTING short (no parent order), plus the target in one OCA group when
        `target_price` > 0. Used to put protection back (broker cancelled the stop, a split, a rejected bracket leg,
        a closing order that failed). Returns only when IBKR holds the stop in a working state; otherwise whatever
        was sent is withdrawn and RuntimeError is raised. Can be sent outside regular hours: it works from the open."""
        self._guard_write()
        from ib_async import Order

        self._contracts.pop(symbol, None)   # a split can give the stock a new contract id: qualify again
        contract = await self._contract(symbol)
        qty = int(round(abs(shares)))
        if qty <= 0:
            raise ValueError("protective stop size rounds to zero shares")
        acct = self.account_id
        has_target = target_price is not None and target_price > 0
        stop = Order(action="BUY", totalQuantity=qty, orderType="STP", auxPrice=round_price(stop_price), tif="GTC",
                     transmit=True, orderRef="gs-stop", account=acct)
        stop.orderId = self.ib.client.getReqId()
        if has_target:
            stop.ocaGroup, stop.ocaType = f"gs-{symbol}-p{stop.orderId}", 1
        trades = [self.ib.placeOrder(contract, stop)]
        if has_target:
            target = Order(action="BUY", totalQuantity=qty, orderType="LMT", lmtPrice=round_price(target_price),
                           tif="GTC", ocaGroup=stop.ocaGroup, ocaType=1, transmit=True, orderRef="gs-target",
                           account=acct)
            trades.append(self.ib.placeOrder(contract, target))
        for _ in range(20):
            if all(t.orderStatus.status in WORKING_STATES or t.orderStatus.status in DONE_STATES for t in trades):
                break
            await asyncio.sleep(0.25)
        states = [t.orderStatus.status for t in trades]
        # Working, or one leg filled on the spot (a stop at or below the market, a target at or above it), which
        # closes the short and cancels the other leg through the OCA group.
        if not (all(s in WORKING_STATES for s in states) or "Filled" in states):
            for t in trades:
                if t.orderStatus.status not in DONE_STATES:
                    self.ib.cancelOrder(t.order)
            err_txt = self.format_req_errors([int(t.order.orderId or 0) for t in trades])
            raise RuntimeError(f"IBKR did not accept the protective stop (status={'/'.join(states)})"
                               + (f": {err_txt}" if err_txt else ""))
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(stop.orderId or 0), symbol, "protective",
                action="BUY", order_type="STP", tif="GTC", qty=qty, stop_px=round_price(stop_price),
                ref="gs-stop", status="/".join(states),
            )
        return OrderInfo(stop.orderId, symbol, "BUY", "STP", qty, None, round_price(stop_price), states[0], "stop", 0,
                         float(qty))

    async def cover(self, symbol: str, shares: float, how: str, ref: str | None = None) -> OrderInfo:
        """Buy back a short: MOC (the day-3 exit, `gs-exit`), MKT or OPG (`gs-manual`). `ref` overrides the order
        reference, so a day-3 exit that has to go out as a market order is still booked as the time exit."""
        self._guard_write()
        from ib_async import Order

        if ref is not None and ref not in ("gs-exit", "gs-manual"):
            raise ValueError(ref)
        contract = await self._contract(symbol)
        qty = int(round(abs(shares)))
        if how == "MOC":
            order = Order(action="BUY", totalQuantity=qty, orderType="MOC", tif="DAY", orderRef="gs-exit",
                          account=self.account_id)
        elif how == "MKT":
            order = Order(action="BUY", totalQuantity=qty, orderType="MKT", tif="DAY", orderRef="gs-manual",
                          account=self.account_id)
        elif how == "OPG":
            order = Order(action="BUY", totalQuantity=qty, orderType="MKT", tif="OPG", orderRef="gs-manual",
                          account=self.account_id)
        else:
            raise ValueError(how)
        if ref is not None:
            order.orderRef = ref
        trade = self.ib.placeOrder(contract, order)
        # The caller cancelled the stop for this order, so it must know whether IBKR took it: a closing order that
        # is rejected (cutoff, no auction, halt) or never acknowledged is withdrawn and reported, not assumed sent.
        st = trade.orderStatus.status
        for _ in range(12):
            if st in WORKING_STATES or st in DONE_STATES:
                break
            await asyncio.sleep(0.25)
            st = trade.orderStatus.status
        if st not in WORKING_STATES and st != "Filled":
            if st not in DONE_STATES:
                self.ib.cancelOrder(trade.order)
            err_txt = self.format_req_errors([int(order.orderId or 0)])
            raise RuntimeError(f"IBKR did not accept the {how} cover (status={st})" + (f": {err_txt}" if err_txt else ""))
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol, "cover",
                action="BUY", order_type=order.orderType, tif=order.tif, qty=qty, ref=order.orderRef,
                status=st, filled=_num(trade.orderStatus.filled), avg_price=_num(trade.orderStatus.avgFillPrice),
            )
        return OrderInfo(order.orderId, symbol, "BUY", order.orderType, qty, None, None, st,
                         ROLE_BY_REF[order.orderRef])

    async def _whatif_preborrow_scale(self, contract, order, ref_price: float | None = None) -> dict:
        """Guard temporary daytime preborrow locks against IBKR Error 201 (ELV < InitMarginAfter) without
        falsely blocking locates when ZAB temporarily holds 85-95% intraday margin or when d_init == 0."""
        if (not getattr(self.cfg, "whatif_enabled", True) or self.ib is None
                or not hasattr(self.ib, "whatIfOrderAsync")):
            return {"ok": True, "scale": 1.0, "reason": ""}
        import copy

        probe = copy.copy(order)
        probe.parentId = 0
        probe.ocaGroup = ""
        probe.transmit = True
        try:
            st = await asyncio.wait_for(self.ib.whatIfOrderAsync(contract, probe), timeout=12.0)
        except Exception as exc:
            return {"ok": True, "scale": 1.0, "reason": f"whatIf error: {type(exc).__name__}"}
        if not st:
            return {"ok": True, "scale": 1.0, "reason": ""}
        init_b = _num(getattr(st, "initMarginBefore", None))
        init_a = _num(getattr(st, "initMarginAfter", None))
        maint_b = _num(getattr(st, "maintMarginBefore", None))
        maint_a = _num(getattr(st, "maintMarginAfter", None))
        phys_eq = _num(getattr(st, "equityWithLoanAfter", None)) or _num(getattr(st, "equityWithLoanBefore", None))
        if phys_eq is None or phys_eq <= 0:
            return {"ok": True, "scale": 1.0, "reason": ""}
        eq, capped_eq = self._effective_whatif_equity(phys_eq)
        d_init = max(0.0, init_a - (init_b if init_b is not None else init_a)) if init_a is not None else 0.0
        d_maint = max(0.0, maint_a - (maint_b if maint_b is not None else maint_a)) if maint_a is not None else 0.0
        scale = 1.0
        reasons: list[str] = []
        if init_a is not None and d_init > 0 and init_a / eq > 0.97:
            base_i = init_b if init_b is not None else (init_a - d_init)
            scale = min(scale, max(0.0, (0.97 * eq - base_i) / d_init))
            reasons.append(f"preborrow init {init_a / eq:.1%} > 97%")
        if maint_a is not None and d_maint > 0 and maint_a / eq > 0.92:
            base_m = maint_b if maint_b is not None else (maint_a - d_maint)
            scale = min(scale, max(0.0, (0.92 * eq - base_m) / d_maint))
            reasons.append(f"preborrow maint {maint_a / eq:.1%} > 92%")
        if capped_eq and reasons:
            reasons.append(f"stack_eq=${eq:,.0f} vs acct=${phys_eq:,.0f}")
        res = {
            "ok": scale >= 1.0 - 1e-9,
            "scale": max(0.0, min(1.0, scale)),
            "init_pct": (init_a / eq) if init_a is not None else None,
            "maint_pct": (maint_a / eq) if maint_a is not None else None,
            "short_maint_pct": None,
            "effective_eq": eq,
            "reason": "; ".join(reasons),
        }
        if self.diag is not None:
            self.diag.record_whatif(
                self.cfg, self, getattr(contract, "symbol", ""), getattr(order, "action", ""),
                getattr(order, "orderType", ""), float(getattr(order, "totalQuantity", 0) or 0),
                _num(ref_price) or _num(getattr(order, "lmtPrice", None)), st, res,
            )
        return res

    async def place_preborrow_lock(self, symbol: str, shares: float, high_limit_price: float,
                                   ref: str = "gs-preborrow", ref_price: float | None = None) -> OrderInfo:
        """Place a resting high-limit DAY short order (outsideRth=False) far above the market to reserve an IBKR SLB
        locate before the pool drains. Guarded by whatIfOrderAsync so resting locks never trigger Error 201."""
        self._guard_write()
        from ib_async import Order

        contract = await self._contract(symbol)
        qty = int(shares)
        if qty <= 0:
            raise ValueError("preborrow lock size rounds to zero shares")
        lmt = round_price(max(float(high_limit_price), 1.0))
        order = Order(action="SELL", totalQuantity=qty, orderType="LMT", lmtPrice=lmt, tif="DAY",
                      outsideRth=False, transmit=True, orderRef=ref, account=self.account_id)
        wm = await self._whatif_preborrow_scale(contract, order, ref_price=ref_price or (lmt / 3.5))
        if wm["scale"] < 1.0:
            new_qty = int(math.floor(qty * wm["scale"]))
            if new_qty <= 0:
                log.info("whatIf margin guard skipped preborrow lock %s (%s)", symbol, wm["reason"])
                if self.diag is not None:
                    self.diag.record_order_event(
                        self.cfg, self._diag_cid(), 0, symbol, "preborrow_skipped",
                        action="SELL", order_type="LMT", tif="DAY", qty=0.0, limit_px=lmt, ref=ref,
                        status="SkippedMargin", error_msg=wm["reason"],
                    )
                return OrderInfo(0, symbol, "SELL", "LMT", 0.0, lmt, None, "SkippedMargin", role_for_ref(ref))
            log.info("whatIf margin guard scaled preborrow lock %s %d -> %d sh (%s)", symbol, qty, new_qty, wm["reason"])
            qty = new_qty
            order.totalQuantity = qty
        order.orderId = self.ib.client.getReqId()
        trade = self.ib.placeOrder(contract, order)
        for _ in range(8):
            await asyncio.sleep(0.25)
            st = trade.orderStatus.status
            if st in ("Cancelled", "ApiCancelled", "Inactive", "PreSubmitted", "Submitted", "Filled"):
                break
        st = trade.orderStatus.status
        if self.diag is not None:
            self.diag.record_order_event(
                self.cfg, self._diag_cid(), int(order.orderId or 0), symbol,
                "rejected" if st in ("Cancelled", "ApiCancelled", "Inactive") else "preborrow",
                action="SELL", order_type="LMT", tif="DAY", qty=qty, limit_px=lmt, ref=ref, status=st,
            )
        if st in ("Cancelled", "ApiCancelled", "Inactive"):
            err_txt = self.format_req_errors([int(order.orderId or 0)])
            raise RuntimeError(f"IBKR rejected preborrow lock (status={st})" + (f": {err_txt}" if err_txt else ""))
        return OrderInfo(order.orderId, symbol, "SELL", "LMT", qty, lmt, None, st, role_for_ref(ref))

    async def preborrow_orders(self, ref: str = "gs-preborrow") -> dict[str, OrderInfo]:
        """Working preborrow lock orders keyed by symbol (summing open quantity if multiple exist)."""
        out: dict[str, OrderInfo] = {}
        if not self.is_connected():
            return out
        for tr in self.ib.openTrades():
            o = tr.order
            st = tr.orderStatus.status
            if not same_account(getattr(o, "account", ""), self.account_id):
                continue
            if o.orderRef != ref or st in DONE_STATES:
                continue
            rem = max(0.0, float(o.totalQuantity) - float(tr.orderStatus.filled or 0.0))
            if rem <= 0:
                continue
            sym = tr.contract.symbol
            lmt = _num(o.lmtPrice)
            if sym in out:
                prev = out[sym]
                min_lmt = min(x for x in (prev.limit_price, lmt) if x is not None) if (prev.limit_price or lmt) else None
                out[sym] = OrderInfo(prev.order_id, sym, "SELL", "LMT", prev.quantity + rem, min_lmt, None, st,
                                     role_for_ref(ref))
            else:
                out[sym] = OrderInfo(o.orderId, sym, "SELL", "LMT", rem, lmt, None, st, role_for_ref(ref))
        return out

    async def cancel_preborrow_orders(self, symbol: str | None = None, ref: str = "gs-preborrow") -> float:
        """Cancel working preborrow lock orders (for one symbol or all symbols) and return total released shares."""
        self._guard_write()
        trades = [t for t in self.ib.openTrades()
                  if same_account(getattr(t.order, "account", ""), self.account_id)
                  and t.order.orderRef == ref and t.orderStatus.status not in DONE_STATES
                  and (symbol is None or t.contract.symbol == symbol)]
        if not trades:
            return 0.0
        released = sum(max(0.0, float(t.order.totalQuantity) - float(t.orderStatus.filled or 0.0)) for t in trades)
        for t in trades:
            self.ib.cancelOrder(t.order)
        for _ in range(24):
            if all(t.orderStatus.status in DONE_STATES for t in trades):
                break
            await asyncio.sleep(0.20)
        return released


class SimBroker:
    """Demo mode: replays history through the mock IBKR broker, one trading day per step."""

    def __init__(self, cfg: LiveConfig):
        import numpy as np
        import pandas as pd

        from ..adapters import YahooReplayAdapter
        from ..models import EngineConfig

        self._np, self._pd = np, pd
        self.cfg = cfg
        self.adp = YahooReplayAdapter(use_nasdaq_verified_bars=True, include_edgar_pit=True)
        self.engine_cfg = EngineConfig(initial_capital=cfg.initial_capital,
                                       pos_pct=cfg.sizing.static_pct, locate_fee_pct=0.0,
                                       borrow_annual=cfg.borrow_annual, max_borrow_annual=cfg.max_borrow_annual,
                                       slip_per_side=cfg.slip_per_side, tax_rate=0.25, enforce_clean_data=True,
                                       enforce_whale_gate=False, max_positions=cfg.max_positions,
                                       hold_days=cfg.hold_days, cooldown_days=cfg.cooldown_days,
                                       enable_d2=cfg.enable_d2)
        self.t0 = int(np.searchsorted(self.adp.dates, pd.Timestamp(cfg.demo_start)))
        self.reset()

    def reset(self) -> None:
        from ..mock_ibkr import MockIBKRBroker

        self.mock = MockIBKRBroker(self.adp, self.engine_cfg, account_id="DU-DEMO-0001")
        self.mock.connect()
        self.account_id = self.mock.account_id
        self.t = self.t0 - 1

    @property
    def finished(self) -> bool:
        return self.t >= self.adp.T - 1

    def days_left(self) -> int:
        return self.adp.T - 1 - self.t

    def progress(self) -> dict:
        return {"day": self.today().isoformat(), "done": self.t - self.t0 + 1, "total": self.adp.T - self.t0}

    def begin_day(self) -> None:
        self.t += 1
        self.mock.step_market_open_and_intraday(self.t, is_first_day=(self.t == self.t0))
        self.mock.step_eod_decision_window(self.t)

    def end_day(self) -> None:
        self.mock.step_eod_close(self.t)

    async def connect(self) -> None:
        return None

    def is_connected(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    def today(self) -> date:
        return self.adp.dates[max(self.t, self.t0)].date()

    def now(self) -> datetime:
        return datetime.combine(self.today(), dtime(15, 45), tzinfo=mc.NY)

    def _index(self, day: str) -> int:
        return int(self._np.searchsorted(self.adp.dates, self._pd.Timestamp(day)))

    def trading_days_between(self, d0: str, d1: str) -> int:
        return max(0, self._index(d1) - self._index(d0))

    async def account(self) -> AccountInfo:
        from ..sizing import short_maintenance_per_share

        s = self.mock.accountSummary()
        maint = sum(short_maintenance_per_share(p.raw_mark_price) * abs(p.position) for p in self.mock.positions())
        return AccountInfo(self.account_id, s["NetLiquidation"], s["TotalCashValue"], maint,
                           s["NetLiquidation"] - maint)

    async def positions(self) -> list[PositionInfo]:
        return [PositionInfo(p.contract.symbol, p.position, p.avgCost, p.raw_mark_price,
                             p.notional_0 * (1.0 - p.raw_mark_price / p.avgCost)) for p in self.mock.positions()]

    async def open_orders(self) -> list[OrderInfo]:
        role = {"BRACKET_STOP": "stop", "BRACKET_TARGET": "target"}
        return [OrderInfo(tr.order.orderId, tr.contract.symbol, tr.order.action, tr.order.orderType,
                          tr.order.totalQuantity, tr.order.lmtPrice or None, tr.order.auxPrice or None,
                          tr.orderStatus.status, role.get(tr.order.orderRef, "other"), tr.order.parentId)
                for tr in self.mock.openTrades()]

    async def fills_today(self) -> list[FillInfo]:
        role = {"entry": "entry", "stop": "stop", "target": "target", "time": "exit"}
        out = []
        for ex in self.mock.executions(today_only=True):
            r = "manual" if ex.orderRef == "MANUAL_COVER" else role.get(ex.exit_reason, "other")
            out.append(FillInfo(ex.execId, ex.symbol, ex.side, ex.shares, ex.price, str(ex.time.date()), r))
        return out

    async def movers(self) -> list[str]:
        return [c.symbol for c in self.mock.reqScannerData()]

    async def daily_bars(self, symbol: str, days: int = 260) -> list[Bar]:
        from ..mock_ibkr import MockIBContract

        bars = self.mock.reqHistoricalData(MockIBContract(symbol), durationStr=f"{days} D")
        return [Bar(str(b.date.date()), b.open, b.high, b.low, b.close, b.volume, b.raw_close, b.dollar_vol)
                for b in bars]

    async def gate_info(self, symbol: str, bars: list[Bar]) -> dict:
        from ..mock_ibkr import MockIBContract

        return self.mock.reqContractMetadata(MockIBContract(symbol))

    def refresh_borrow(self, force: bool = False) -> None:
        return None

    def current_borrow_fee(self, symbol: str) -> float | None:
        from ..mock_ibkr import MockIBContract

        return self.mock.reqShortableQuote(MockIBContract(symbol)).fee_rate_annual

    async def borrow_check(self, symbol: str, bars: list[Bar], stage: str = "decision") -> dict:
        from ..mock_ibkr import MockIBContract

        q = self.mock.reqShortableQuote(MockIBContract(symbol))
        return {"shortable": q.shortable, "available": q.available_shares, "fee": q.fee_rate_annual,
                "split_flag": False}

    async def place_short_bracket(self, symbol: str, shares: float, notional: float, limit_price: float,
                                  stop_price: float, target_price: float, tag: str, equity: float) -> OrderInfo:
        from ..mock_ibkr import MockIBContract, MockIBOrder

        contract = self.mock.qualifyContracts(MockIBContract(symbol))[0]
        has_target = target_price > 0
        pid, sid = self.mock.getReqId(), self.mock.getReqId()
        tid = self.mock.getReqId() if has_target else 0
        oca = f"OCA_{symbol}_{self.t}_{pid}"
        extra = self.engine_cfg.slip_per_side + self.engine_cfg.stop_extra_slip
        stop = MockIBOrder(orderId=sid, parentId=pid, action="BUY", totalQuantity=shares, orderType="STPLMT",
                           auxPrice=stop_price, lmtPrice=stop_price * (1.0 + extra), tif="GTC", ocaGroup=oca,
                           ocaType=1, outsideRth=True, transmit=not has_target, orderRef="BRACKET_STOP")
        parent = MockIBOrder(orderId=pid, action="SELL", totalQuantity=shares, orderType="LMT", lmtPrice=limit_price,
                             auxPrice=equity, tif="DAY", transmit=False, orderRef=f"ENTRY_SHORT_{tag}",
                             notional_dollars=notional, setups_str=tag)
        # children first, then the parent, as the mock (and IBKR's transmit flag) expects
        self.mock.placeOrder(contract, stop)
        if has_target:
            target = MockIBOrder(orderId=tid, parentId=pid, action="BUY", totalQuantity=shares, orderType="LMT",
                                 lmtPrice=target_price, tif="GTC", ocaGroup=oca, ocaType=1, outsideRth=True,
                                 transmit=True, orderRef="BRACKET_TARGET")
            self.mock.placeOrder(contract, target)
        trade = self.mock.placeOrder(contract, parent)
        return OrderInfo(pid, symbol, "SELL", "LOC", shares, limit_price, None, trade.orderStatus.status, "entry")

    async def cancel_brackets(self, symbol: str) -> int:
        n = 0
        for tr in self.mock.openTrades():
            if tr.contract.symbol == symbol:
                self.mock.cancelOrder(tr.order)
                n += 1
        return n

    async def cover(self, symbol: str, shares: float, how: str) -> OrderInfo:
        from ..mock_ibkr import MockIBOrder

        pos = next((p for p in self.mock.positions() if p.contract.symbol == symbol), None)
        if pos is None:
            raise LookupError(symbol)
        phase = self.mock.clock_phase
        self.mock.clock_phase = "EOD_1550_DECISION"  # the mock fills covers at the day's close
        try:
            order = MockIBOrder(action="BUY", totalQuantity=abs(pos.position), orderType="LMT", tif="DAY",
                                ocaGroup=pos.oca_group, ocaType=1, transmit=True,
                                orderRef="TIME_EXIT_T3" if how == "MOC" else "MANUAL_COVER")
            trade = self.mock.placeOrder(pos.contract, order)
        finally:
            self.mock.clock_phase = phase
        return OrderInfo(order.orderId, symbol, "BUY", how, abs(pos.position), None, None, trade.orderStatus.status,
                         "exit" if how == "MOC" else "manual")

    async def place_preborrow_lock(self, symbol: str, shares: float, high_limit_price: float,
                                   ref: str = "gs-preborrow", ref_price: float | None = None) -> OrderInfo:
        qty = int(shares)
        lmt = round_price(max(float(high_limit_price), 1.0))
        info = OrderInfo(self.mock.getReqId(), symbol, "SELL", "LMT", qty, lmt, None, "Submitted", role_for_ref(ref))
        if not hasattr(self, "_preborrow"):
            self._preborrow = {}
        self._preborrow.setdefault(ref, {})[symbol] = info
        return info

    async def preborrow_orders(self, ref: str = "gs-preborrow") -> dict[str, OrderInfo]:
        return dict(getattr(self, "_preborrow", {}).get(ref, {}))

    async def cancel_preborrow_orders(self, symbol: str | None = None, ref: str = "gs-preborrow") -> float:
        bucket = getattr(self, "_preborrow", {}).get(ref, {})
        if symbol is None:
            rel = sum(o.quantity for o in bucket.values())
            bucket.clear()
            return float(rel)
        info = bucket.pop(symbol, None)
        return float(info.quantity) if info is not None else 0.0
