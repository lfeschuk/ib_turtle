"""Runtime diagnostics, IBKR margin/order telemetry, and invariant checks (`diagnostics-<mode>.db`).

Completely separate from the trading journals (`gapshort-*.db`, `combo-*.db`, `zab-*.db`, `dux-*.db`):
  - Every write is wrapped so a diagnostics error can never block, delay, or alter any trading order or stop.
  - Records every `whatIfOrder` probe (inputs, raw IBKR before/after margin, portfolio & working orders at that moment),
    scheduled account/margin snapshots (including `LookAhead*` and `SMA` tags), order lifecycle + IBKR error codes,
    and deterministic invariant checks (stop coverage, positions vs journals, books vs account, margin, duplicates,
    missed stages).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

from . import market_calendar as mc

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS whatif_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    client_id INTEGER NOT NULL,
    sleeve TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty REAL NOT NULL,
    ref_price REAL,
    init_before REAL,
    init_after REAL,
    init_change REAL,
    maint_before REAL,
    maint_after REAL,
    maint_change REAL,
    elv_before REAL,
    elv_after REAL,
    short_maint_pct REAL,
    scale REAL,
    ok INTEGER,
    reason TEXT,
    positions_json TEXT,
    working_orders_json TEXT
);

CREATE TABLE IF NOT EXISTS account_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    label TEXT NOT NULL,
    nlv REAL,
    cash REAL,
    elv REAL,
    init_margin REAL,
    maint_margin REAL,
    avail_funds REAL,
    excess_liq REAL,
    cushion REAL,
    lookahead_init REAL,
    lookahead_maint REAL,
    lookahead_avail REAL,
    lookahead_excess REAL,
    sma REAL,
    gross_pos_val REAL,
    books_nlv REAL,
    books_diff REAL,
    positions_json TEXT,
    working_orders_json TEXT,
    extra_tags_json TEXT
);

CREATE TABLE IF NOT EXISTS order_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    client_id INTEGER NOT NULL,
    sleeve TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT,
    order_type TEXT,
    tif TEXT,
    qty REAL,
    limit_px REAL,
    stop_px REAL,
    ref TEXT,
    event TEXT NOT NULL,
    status TEXT,
    filled REAL,
    avg_price REAL,
    ref_price REAL,
    slip_bps REAL,
    error_code INTEGER,
    error_msg TEXT
);

CREATE TABLE IF NOT EXISTS invariant_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    label TEXT NOT NULL,
    code TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL,
    alerted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS borrow_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    sleeve TEXT NOT NULL,
    stage TEXT NOT NULL,
    symbol TEXT NOT NULL,
    held_shares REAL,
    mark_px REAL,
    collateral_px REAL,
    tws_available REAL,
    tws_level REAL,
    data_mode TEXT,
    ftp_fee REAL,
    ftp_rebate REAL,
    ftp_available REAL,
    ftp_file_ts TEXT,
    ftp_age_s REAL,
    entry_fee REAL,
    est_daily_bt REAL,
    est_daily_ibkr REAL
);

CREATE TABLE IF NOT EXISTS margin_probes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    label TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty REAL NOT NULL,
    limit_px REAL,
    mark_px REAL,
    notional REAL,
    init_before REAL,
    init_after REAL,
    d_init REAL,
    maint_before REAL,
    maint_after REAL,
    d_maint REAL,
    eff_init_rate REAL,
    eff_maint_rate REAL
);

CREATE INDEX IF NOT EXISTS idx_whatif_day ON whatif_log(day, symbol);
CREATE INDEX IF NOT EXISTS idx_snap_day ON account_snapshots(day, label);
CREATE INDEX IF NOT EXISTS idx_ord_day ON order_events(day, event);
CREATE INDEX IF NOT EXISTS idx_inv_day ON invariant_checks(day, status);
CREATE INDEX IF NOT EXISTS idx_borrow_day ON borrow_log(day, symbol);
CREATE INDEX IF NOT EXISTS idx_mprobe_day ON margin_probes(day, label);
"""

REJECT_ERROR_CODES = {103, 110, 135, 161, 200, 201, 202, 203, 399, 404, 417, 434, 460, 512, 10147, 10148}
NON_ORDER_ERROR_CODES = {165, 10358}  # HMDS info & fundamentals permission errors, not order rejections
ENTRY_REFS = {"gs-entry", "dx-entry", "zb-entry"}


def _f(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and abs(v) < 1e300 else None


def _sleeve_for_client(cfg, client_id: int | None, ref: str = "") -> str:
    r = ref or ""
    if r.startswith("gs-"):
        return "gap"
    if r.startswith("dx-"):
        return "dux"
    if r.startswith("cb-"):
        return "combo"
    if r.startswith("zb-"):
        return "zab"
    if r.startswith("pl-"):
        return "puts"
    if client_id is None:
        return "unknown"
    base = int(getattr(cfg, "client_id", 17))
    if client_id == base:
        return "gap"
    if client_id == base + int(getattr(getattr(cfg, "dux", None), "client_id_offset", 1)):
        return "dux"
    if client_id == base + int(getattr(getattr(cfg, "combo", None), "client_id_offset", 2)):
        return "combo"
    if client_id == base + int(getattr(getattr(cfg, "zab", None), "client_id_offset", 3)):
        return "zab"
    if client_id == base + int(getattr(getattr(cfg, "puts", None), "client_id_offset", 4)):
        return "puts"
    return f"client-{client_id}"


def _ib_portfolio_dict(ib, account_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if ib is None or not hasattr(ib, "portfolio"):
        return out
    try:
        for item in ib.portfolio(account_id):
            if getattr(item.contract, "secType", "") != "STK" or not item.position:
                continue
            out[item.contract.symbol] = {
                "shares": float(item.position),
                "avg_cost": _f(item.averageCost),
                "mark": _f(item.marketPrice),
                "val": _f(item.marketValue),
            }
    except Exception:
        pass
    return out


def _ib_working_orders_list(brokers: list) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[int, int]] = set()
    for br in brokers:
        ib = getattr(br, "ib", None)
        if ib is None or not br.is_connected() or not hasattr(ib, "openTrades"):
            continue
        cid = int(getattr(ib, "clientId", 0) or getattr(br, "client_id", 0) or 0)
        try:
            acct = str(getattr(br, "account_id", "") or "")
            for tr in ib.openTrades():
                o, st = tr.order, tr.orderStatus
                o_acct = str(getattr(o, "account", "") or "")
                if acct and o_acct and o_acct != acct:
                    continue
                oid = int(getattr(o, "orderId", 0) or 0)
                if (cid, oid) in seen or st.status in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                    continue
                seen.add((cid, oid))
                rem = _f(st.remaining)
                qty = _f(o.totalQuantity) or 0.0
                out.append({
                    "client_id": cid,
                    "order_id": oid,
                    "symbol": getattr(tr.contract, "symbol", ""),
                    "action": getattr(o, "action", ""),
                    "type": getattr(o, "orderType", ""),
                    "tif": getattr(o, "tif", ""),
                    "qty": qty,
                    "rem": rem if rem is not None else qty,
                    "lmt": _f(getattr(o, "lmtPrice", None)),
                    "aux": _f(getattr(o, "auxPrice", None)),
                    "ref": getattr(o, "orderRef", "") or "",
                    "parent": int(getattr(o, "parentId", 0) or 0),
                    "status": st.status,
                    "why_held": str(getattr(st, "whyHeld", "") or ""),
                })
        except Exception:
            pass
    return out


class DiagnosticsStore:
    """Append-only SQLite telemetry store (`diagnostics-<mode>.db`). Never raises into callers."""

    def __init__(self, path: str | Path, enabled: bool = True):
        self.path = Path(path)
        self.enabled = bool(enabled)
        self._brokers: list = []
        if not self.enabled:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self._conn() as con:
                con.executescript(SCHEMA)
                cols = {r["name"] for r in con.execute("PRAGMA table_info(account_snapshots)").fetchall()}
                if "extra_tags_json" not in cols:
                    con.execute("ALTER TABLE account_snapshots ADD COLUMN extra_tags_json TEXT")
            os.chmod(self.path, 0o600)
        except Exception as exc:
            log.warning("diagnostics store init failed (%s): disabling diagnostics", type(exc).__name__)
            self.enabled = False

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def register_broker(self, broker) -> None:
        if broker is not None and broker not in self._brokers:
            self._brokers.append(broker)
            broker.diag = self

    def _now_str(self) -> tuple[str, str]:
        now = mc.now_ny()
        return now.strftime("%Y-%m-%d %H:%M:%S"), now.date().isoformat()

    def get(self, key: str, default: str | None = None) -> str | None:
        if not self.enabled:
            return default
        try:
            with self._conn() as con:
                row = con.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                return row["value"] if row else default
        except Exception:
            return default

    def set(self, key: str, value: str) -> None:
        if not self.enabled:
            return
        try:
            with self._conn() as con:
                con.execute(
                    "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )
        except Exception:
            pass

    def record_whatif(
        self,
        cfg,
        broker,
        symbol: str,
        action: str,
        order_type: str,
        qty: float,
        ref_price: float | None,
        state,
        result: dict,
    ) -> None:
        if not self.enabled:
            return
        try:
            ts, day = self._now_str()
            ib = getattr(broker, "ib", None)
            cid = int(getattr(ib, "clientId", 0) or getattr(broker, "client_id", getattr(cfg, "client_id", 17)) or 0)
            sleeve = _sleeve_for_client(cfg, cid)
            ib_b = _f(getattr(state, "initMarginBefore", None)) if state else None
            ib_a = _f(getattr(state, "initMarginAfter", None)) if state else None
            ib_c = _f(getattr(state, "initMarginChange", None)) if state else None
            mb_b = _f(getattr(state, "maintMarginBefore", None)) if state else None
            mb_a = _f(getattr(state, "maintMarginAfter", None)) if state else None
            mb_c = _f(getattr(state, "maintMarginChange", None)) if state else None
            elv_b = _f(getattr(state, "equityWithLoanBefore", None)) if state else None
            elv_a = _f(getattr(state, "equityWithLoanAfter", None)) if state else None
            if ib_c is None and ib_a is not None and ib_b is not None:
                ib_c = ib_a - ib_b
            if mb_c is None and mb_a is not None and mb_b is not None:
                mb_c = mb_a - mb_b
            pos = _ib_portfolio_dict(ib, getattr(broker, "account_id", ""))
            work = _ib_working_orders_list(self._brokers or [broker])
            with self._conn() as con:
                con.execute(
                    """INSERT INTO whatif_log(
                        ts, day, client_id, sleeve, symbol, action, order_type, qty, ref_price,
                        init_before, init_after, init_change, maint_before, maint_after, maint_change,
                        elv_before, elv_after, short_maint_pct, scale, ok, reason,
                        positions_json, working_orders_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ts, day, cid, sleeve, symbol, action, order_type, float(qty), _f(ref_price),
                        ib_b, ib_a, ib_c, mb_b, mb_a, mb_c, elv_b, elv_a,
                        _f(result.get("short_maint_pct")), _f(result.get("scale")),
                        1 if result.get("ok", True) else 0, str(result.get("reason") or "")[:300],
                        json.dumps(pos, separators=(",", ":")),
                        json.dumps(work, separators=(",", ":")),
                    ),
                )
        except Exception as exc:
            log.debug("diagnostics record_whatif failed: %s", type(exc).__name__)

    def record_order_event(
        self,
        cfg,
        client_id: int,
        order_id: int,
        symbol: str,
        event: str,
        *,
        action: str = "",
        order_type: str = "",
        tif: str = "",
        qty: float | None = None,
        limit_px: float | None = None,
        stop_px: float | None = None,
        ref: str = "",
        status: str = "",
        filled: float | None = None,
        avg_price: float | None = None,
        ref_price: float | None = None,
        error_code: int | None = None,
        error_msg: str = "",
    ) -> None:
        if not self.enabled:
            return
        if event == "error" and error_code is not None and int(error_code) in NON_ORDER_ERROR_CODES:
            return
        try:
            ts, day = self._now_str()
            sleeve = _sleeve_for_client(cfg, client_id, ref)
            slip_bps = None
            ap, rp = _f(avg_price), _f(ref_price)
            if ap and rp and rp > 0 and action in ("BUY", "SELL"):
                # Positive slip_bps = worse than ref_price (paid higher on BUY, sold lower on SELL)
                raw = (ap / rp - 1.0) if action == "BUY" else (1.0 - ap / rp)
                slip_bps = round(raw * 10_000.0, 2)
            with self._conn() as con:
                con.execute(
                    """INSERT INTO order_events(
                        ts, day, client_id, sleeve, order_id, symbol, action, order_type, tif,
                        qty, limit_px, stop_px, ref, event, status, filled, avg_price, ref_price,
                        slip_bps, error_code, error_msg
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ts, day, int(client_id or 0), sleeve, int(order_id or 0), symbol or "",
                        action, order_type, tif, _f(qty), _f(limit_px), _f(stop_px), ref or "",
                        event, status or "", _f(filled), ap, rp, slip_bps,
                        int(error_code) if error_code is not None else None, (error_msg or "")[:300],
                    ),
                )
        except Exception as exc:
            log.debug("diagnostics record_order_event failed: %s", type(exc).__name__)

    def record_snapshot(self, day: str, label: str, tags: dict, books_nlv: float | None,
                        positions: dict, working_orders: list) -> int:
        if not self.enabled:
            return 0
        try:
            ts, _ = self._now_str()
            nlv = _f(tags.get("NetLiquidation"))
            b_nlv = _f(books_nlv)
            b_diff = (b_nlv - nlv) if (b_nlv is not None and nlv is not None) else None
            extra_keys = (
                "AccruedCash", "SettledCash", "BuyingPower", "RegTEquity", "RegTMargin",
                "FullInitMarginReq", "FullMaintMarginReq", "LookAheadNextChange", "DayTradesRemaining",
            )
            extra = {k: _f(tags[k]) for k in extra_keys if k in tags and _f(tags[k]) is not None}
            with self._conn() as con:
                cur = con.execute(
                    """INSERT INTO account_snapshots(
                        ts, day, label, nlv, cash, elv, init_margin, maint_margin, avail_funds,
                        excess_liq, cushion, lookahead_init, lookahead_maint, lookahead_avail,
                        lookahead_excess, sma, gross_pos_val, books_nlv, books_diff,
                        positions_json, working_orders_json, extra_tags_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ts, day, label, nlv, _f(tags.get("TotalCashValue")),
                        _f(tags.get("EquityWithLoanValue")), _f(tags.get("InitMarginReq")),
                        _f(tags.get("MaintMarginReq")), _f(tags.get("AvailableFunds")),
                        _f(tags.get("ExcessLiquidity")), _f(tags.get("Cushion")),
                        _f(tags.get("LookAheadInitMarginReq")), _f(tags.get("LookAheadMaintMarginReq")),
                        _f(tags.get("LookAheadAvailableFunds")), _f(tags.get("LookAheadExcessLiquidity")),
                        _f(tags.get("SMA")), _f(tags.get("GrossPositionValue")),
                        b_nlv, b_diff,
                        json.dumps(positions, separators=(",", ":")),
                        json.dumps(working_orders, separators=(",", ":")),
                        json.dumps(extra, separators=(",", ":")),
                    ),
                )
                return int(cur.lastrowid or 0)
        except Exception as exc:
            log.debug("diagnostics record_snapshot failed: %s", type(exc).__name__)
            return 0

    def record_borrow(
        self,
        cfg,
        broker,
        symbol: str,
        stage: str,
        info: dict,
        *,
        held_shares: float = 0.0,
        entry_fee: float | None = None,
    ) -> None:
        if not self.enabled:
            return
        try:
            ts, day = self._now_str()
            ib = getattr(broker, "ib", None)
            cid = int(getattr(ib, "clientId", 0) or getattr(broker, "client_id", getattr(cfg, "client_id", 17)) or 0)
            sleeve = _sleeve_for_client(cfg, cid)
            mk = _f(info.get("mark_px"))
            col_px = max(1.0, float(math.ceil(round(1.02 * mk, 8)))) if (mk and mk > 0) else None
            fee = _f(info.get("fee"))
            sh = abs(float(held_shares or 0.0))
            cal_days = 3.0 if date.fromisoformat(day).weekday() == 4 else 1.0
            est_bt = (sh * mk * fee / 252.0) if (sh > 0 and mk and fee is not None) else None
            est_ib = (cal_days * sh * col_px * fee / 360.0) if (sh > 0 and col_px and fee is not None) else None
            with self._conn() as con:
                con.execute(
                    """INSERT INTO borrow_log(
                        ts, day, sleeve, stage, symbol, held_shares, mark_px, collateral_px,
                        tws_available, tws_level, data_mode, ftp_fee, ftp_rebate, ftp_available,
                        ftp_file_ts, ftp_age_s, entry_fee, est_daily_bt, est_daily_ibkr
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ts, day, sleeve, stage, symbol, sh if sh > 0 else None, mk, col_px,
                        _f(info.get("available")), _f(info.get("shortable_level")),
                        str(info.get("data_mode") or ""), fee, _f(info.get("rebate")),
                        _f(info.get("ftp_available")), str(info.get("ftp_file_ts") or "")[:40],
                        _f(info.get("ftp_age_s")), _f(entry_fee), est_bt, est_ib,
                    ),
                )
        except Exception as exc:
            log.debug("diagnostics record_borrow failed: %s", type(exc).__name__)

    def record_margin_probe(
        self,
        day: str,
        label: str,
        symbol: str,
        action: str,
        order_type: str,
        qty: float,
        limit_px: float | None,
        mark_px: float | None,
        state,
    ) -> None:
        if not self.enabled or state is None:
            return
        try:
            ts, _ = self._now_str()
            ib_b = _f(getattr(state, "initMarginBefore", None))
            ib_a = _f(getattr(state, "initMarginAfter", None))
            mb_b = _f(getattr(state, "maintMarginBefore", None))
            mb_a = _f(getattr(state, "maintMarginAfter", None))
            d_i = (ib_a - ib_b) if (ib_a is not None and ib_b is not None) else _f(getattr(state, "initMarginChange", None))
            d_m = (mb_a - mb_b) if (mb_a is not None and mb_b is not None) else _f(getattr(state, "maintMarginChange", None))
            mk = _f(mark_px)
            notional = (float(qty) * mk) if (mk and mk > 0) else None
            eff_i = (d_i / notional) if (d_i is not None and notional and notional > 0) else None
            eff_m = (d_m / notional) if (d_m is not None and notional and notional > 0) else None
            with self._conn() as con:
                con.execute(
                    """INSERT INTO margin_probes(
                        ts, day, label, symbol, action, order_type, qty, limit_px, mark_px, notional,
                        init_before, init_after, d_init, maint_before, maint_after, d_maint,
                        eff_init_rate, eff_maint_rate
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ts, day, label, symbol, action, order_type, float(qty), _f(limit_px), mk, notional,
                        ib_b, ib_a, d_i, mb_b, mb_a, d_m, eff_i, eff_m,
                    ),
                )
        except Exception as exc:
            log.debug("diagnostics record_margin_probe failed: %s", type(exc).__name__)

    def record_invariant(self, day: str, label: str, code: str, status: str, detail: str, alerted: bool = False) -> None:
        if not self.enabled:
            return
        try:
            ts, _ = self._now_str()
            with self._conn() as con:
                con.execute(
                    """INSERT INTO invariant_checks(ts, day, label, code, status, detail, alerted)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (ts, day, label, code, status, str(detail)[:500], 1 if alerted else 0),
                )
        except Exception as exc:
            log.debug("diagnostics record_invariant failed: %s", type(exc).__name__)

    # --------------------------------------------------------------------------------------------- queries
    def _q(self, sql: str, params: tuple = ()) -> list[dict]:
        if not self.enabled or not self.path.exists():
            return []
        try:
            with self._conn() as con:
                return [dict(r) for r in con.execute(sql, params).fetchall()]
        except Exception:
            return []

    def whatif_rows(self, day: str | None = None, limit: int = 1000) -> list[dict]:
        if day:
            return self._q("SELECT * FROM whatif_log WHERE day = ? ORDER BY id ASC LIMIT ?", (day, int(limit)))
        return self._q("SELECT * FROM whatif_log ORDER BY id DESC LIMIT ?", (int(limit),))

    def snapshots(self, day: str | None = None, limit: int = 1000) -> list[dict]:
        if day:
            return self._q("SELECT * FROM account_snapshots WHERE day = ? ORDER BY id ASC LIMIT ?", (day, int(limit)))
        return self._q("SELECT * FROM account_snapshots ORDER BY id DESC LIMIT ?", (int(limit),))

    def order_rows(self, day: str | None = None, event: str | None = None, limit: int = 2000) -> list[dict]:
        if day and event:
            return self._q("SELECT * FROM order_events WHERE day = ? AND event = ? ORDER BY id ASC LIMIT ?",
                           (day, event, int(limit)))
        if day:
            return self._q("SELECT * FROM order_events WHERE day = ? ORDER BY id ASC LIMIT ?", (day, int(limit)))
        if event:
            return self._q("SELECT * FROM order_events WHERE event = ? ORDER BY id DESC LIMIT ?", (event, int(limit)))
        return self._q("SELECT * FROM order_events ORDER BY id DESC LIMIT ?", (int(limit),))

    def invariants(self, day: str | None = None, only_problems: bool = False, limit: int = 2000) -> list[dict]:
        if day and only_problems:
            return self._q(
                "SELECT * FROM invariant_checks WHERE day = ? AND status != 'ok' ORDER BY id ASC LIMIT ?",
                (day, int(limit)),
            )
        if day:
            return self._q("SELECT * FROM invariant_checks WHERE day = ? ORDER BY id ASC LIMIT ?", (day, int(limit)))
        if only_problems:
            return self._q("SELECT * FROM invariant_checks WHERE status != 'ok' ORDER BY id DESC LIMIT ?", (int(limit),))
        return self._q("SELECT * FROM invariant_checks ORDER BY id DESC LIMIT ?", (int(limit),))

    def borrow_rows(self, day: str | None = None, limit: int = 1000) -> list[dict]:
        if day:
            return self._q("SELECT * FROM borrow_log WHERE day = ? ORDER BY id ASC LIMIT ?", (day, int(limit)))
        return self._q("SELECT * FROM borrow_log ORDER BY id DESC LIMIT ?", (int(limit),))

    def margin_probe_rows(self, day: str | None = None, limit: int = 1000) -> list[dict]:
        if day:
            return self._q("SELECT * FROM margin_probes WHERE day = ? ORDER BY id ASC LIMIT ?", (day, int(limit)))
        return self._q("SELECT * FROM margin_probes ORDER BY id DESC LIMIT ?", (int(limit),))

    def summary_counts(self) -> dict:
        if not self.enabled or not self.path.exists():
            return {"whatif": 0, "snapshots": 0, "order_events": 0, "rejections": 0,
                    "borrows": 0, "margin_probes": 0, "invariants_warn": 0, "invariants_bad": 0}
        return {
            "whatif": (self._q("SELECT COUNT(*) AS n FROM whatif_log") or [{"n": 0}])[0]["n"],
            "snapshots": (self._q("SELECT COUNT(*) AS n FROM account_snapshots") or [{"n": 0}])[0]["n"],
            "order_events": (self._q("SELECT COUNT(*) AS n FROM order_events") or [{"n": 0}])[0]["n"],
            "rejections": (self._q("SELECT COUNT(*) AS n FROM order_events WHERE event = 'error'") or [{"n": 0}])[0]["n"],
            "borrows": (self._q("SELECT COUNT(*) AS n FROM borrow_log") or [{"n": 0}])[0]["n"],
            "margin_probes": (self._q("SELECT COUNT(*) AS n FROM margin_probes") or [{"n": 0}])[0]["n"],
            "invariants_warn": (self._q("SELECT COUNT(*) AS n FROM invariant_checks WHERE status = 'warn'") or [{"n": 0}])[0]["n"],
            "invariants_bad": (self._q("SELECT COUNT(*) AS n FROM invariant_checks WHERE status = 'bad'") or [{"n": 0}])[0]["n"],
        }


class DiagnosticsRunner:
    """Isolated background runner that captures scheduled account snapshots and evaluates invariants."""

    def __init__(
        self,
        cfg,
        store: DiagnosticsStore,
        notifier,
        *,
        gap_service=None,
        dux_service=None,
        combo_service=None,
        zab_service=None,
        brokers: list | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.gap_service = gap_service
        self.dux_service = dux_service
        self.combo_service = combo_service
        self.zab_service = zab_service
        self.brokers = [b for b in (brokers or []) if b is not None]
        self._stop = None
        self._stopped = False
        saved_err_id = self.store.get("last_error_id")
        self._last_error_id = int(saved_err_id) if saved_err_id is not None else 0
        self._probe_contracts: dict[str, object | None] = {}

    def stop(self) -> None:
        self._stopped = True
        if self._stop is not None:
            self._stop.set()

    def _checkpoints_for_day(self, d: date) -> list[tuple[str, datetime]]:
        close = mc.close_time(d)
        tz = close.tzinfo
        pts = [
            ("pre_open", datetime.combine(d, dtime(9, 28), tzinfo=tz)),
            ("pre_short", close - timedelta(minutes=16)),
            ("post_combo", close - timedelta(minutes=11, seconds=30)),
            ("post_regt_eod", close - timedelta(minutes=9)),
            ("post_recon", close + timedelta(minutes=28)),
        ]
        return sorted(pts, key=lambda x: x[1])

    def _connected_broker(self):
        for b in self.brokers:
            if getattr(b, "ib", None) is not None and b.is_connected():
                return b
        return None

    async def _read_account_tags(self, br) -> dict[str, float]:
        tags: dict[str, float] = {}
        ib = getattr(br, "ib", None)
        if ib is None or not hasattr(ib, "accountSummaryAsync"):
            return tags
        for v in await ib.accountSummaryAsync(br.account_id):
            if v.account == br.account_id and v.currency in ("USD", "BASE", ""):
                fv = _f(v.value)
                if fv is not None:
                    tags[v.tag] = fv
        return tags

    def _compute_books_nlv(self, positions: dict[str, dict]) -> float | None:
        """Expected single-account equity from journals (excluding gap/zab cash interest)."""
        try:
            total = float(self.cfg.initial_capital)
            if self.gap_service is not None:
                j = self.gap_service.journal
                total += float(j.realized_net_since("0000-01-01") or 0.0) - float(j.open_borrow_fees() or 0.0)
                for t in j.open_trades():
                    rem = max(0.0, float(t["shares"] or 0.0) - float(t["exit_shares"] or 0.0))
                    ep = _f(t.get("entry_price"))
                    mk = _f((positions.get(t["symbol"]) or {}).get("mark")) or ep
                    if rem > 0 and ep and mk:
                        total += rem * (ep - mk)
            if self.dux_service is not None and self.dux_service.journal is not None:
                dj = self.dux_service.journal
                total += float(dj.realized_pnl_since("0000-01-01") or 0.0)
                if self.dux_service.trading_enabled:
                    for t in dj.trades(statuses=("open",), kind="live"):
                        sh = abs(float(t.get("filled_shares") or t.get("shares") or 0.0))
                        ep = _f(t.get("entry_px"))
                        mk = _f((positions.get(t["symbol"]) or {}).get("mark")) or ep
                        if sh > 0 and ep and mk:
                            total += sh * (ep - mk)
            if self.zab_service is not None and self.zab_service.journal is not None:
                zj = self.zab_service.journal
                if self.zab_service.trading_enabled:
                    total += float(zj.realized_pnl_since("0000-01-01", include_virtual=False) or 0.0)
                    for t in zj.open_trades(kind="live"):
                        rem = float(t.get("remaining_shares") or 0.0)
                        ep = _f(t.get("entry_px"))
                        mk = _f((positions.get(t["symbol"]) or {}).get("mark")) or ep
                        if rem > 0 and ep and mk:
                            total += rem * (mk - ep)
            if self.combo_service is not None and self.combo_service.trading_enabled:
                cj = self.combo_service.journal
                if cj.cash_rows(1):
                    marks = {s: float(v["mark"]) for s, v in positions.items() if _f(v.get("mark"))}
                    marks.update({k: float(v) for k, v in (cj.get_json("marks", {}) or {}).items()
                                  if k not in marks and _f(v)})
                    led = self.combo_service._ledger_value(marks, include_peers=False)
                    total += float(led["nav"]) - float(self.cfg.combo.initial_capital)
            return total
        except Exception:
            return None

    def _expected_journal_shares(self) -> dict[str, float]:
        """Net expected account shares per symbol summed across all live-trading sleeves."""
        exp: dict[str, float] = {}
        if self.gap_service is not None and not self.gap_service.read_only:
            for t in self.gap_service.journal.open_trades():
                rem = max(0.0, float(t["shares"] or 0.0) - float(t["exit_shares"] or 0.0))
                if rem > 1e-6:
                    exp[t["symbol"]] = exp.get(t["symbol"], 0.0) - rem
        if self.dux_service is not None and self.dux_service.trading_enabled:
            for t in self.dux_service.journal.trades(statuses=("open",), kind="live"):
                sh = abs(float(t.get("filled_shares") or t.get("shares") or 0.0))
                if sh > 1e-6:
                    exp[t["symbol"]] = exp.get(t["symbol"], 0.0) - sh
        if self.combo_service is not None and self.combo_service.trading_enabled:
            for sym, sh in self.combo_service.journal.shares().items():
                if abs(float(sh or 0.0)) > 1e-6:
                    exp[sym] = exp.get(sym, 0.0) + float(sh)
        if self.zab_service is not None and self.zab_service.trading_enabled:
            for sym, sh in self.zab_service.journal.open_shares_by_symbol().items():
                if abs(float(sh or 0.0)) > 1e-6:
                    exp[sym] = exp.get(sym, 0.0) + float(sh)
        return {s: v for s, v in exp.items() if abs(v) > 1e-6}

    async def _alert_once(self, day: str, code: str, title: str, detail: str) -> bool:
        if not getattr(self.cfg.diagnostics, "alert_on_bad", True) or self.notifier is None:
            return False
        key = f"alerted:{day}:{code}"
        if self.store.get(key) == "1":
            return False
        self.store.set(key, "1")
        try:
            await self.notifier.send(title, detail[:400], "high")
            return True
        except Exception:
            return False

    async def _poll_open_borrows(self, day: str, label: str, positions: dict[str, dict]) -> list[str]:
        """Record live borrow fee, rebate, FTP availability, and TWS shortable shares for every open short."""
        spikes: list[str] = []
        if not getattr(self.cfg.diagnostics, "poll_open_borrows", True) or label not in ("pre_open", "pre_short", "post_recon"):
            return spikes
        gbr = getattr(self.gap_service, "broker", None) if self.gap_service is not None else None
        if gbr is None or getattr(gbr, "borrow", None) is None:
            return spikes
        try:
            if label == "pre_short" and hasattr(gbr, "refresh_borrow"):
                gbr.refresh_borrow(force=True)
            entry_fees: dict[str, float] = {}
            if self.gap_service is not None:
                for t in self.gap_service.journal.open_trades():
                    ef = _f(t.get("borrow_rate"))
                    if ef is not None:
                        entry_fees[t["symbol"]] = ef
            ib = getattr(gbr, "ib", None)
            ex_obj = getattr(ib, "_ex", None) or getattr(ib, "ex", None)
            is_mock = ex_obj is not None
            for sym, p in sorted(positions.items()):
                sh = float(p.get("shares") or 0.0)
                if sh >= -1e-6:
                    continue
                mk = _f(p.get("mark")) or _f(p.get("avg_cost"))
                if not is_mock and ib is not None and gbr.is_connected() and hasattr(gbr, "_poll_borrow_ticker"):
                    contract = await gbr._contract(sym)
                    raw_sh, sh_lvl, _, mk_live, _ = await gbr._poll_borrow_ticker(contract, mdt=1, steps=4)
                    b_info = gbr.borrow.info(sym)
                    info = {
                        "available": raw_sh,
                        "shortable_level": sh_lvl,
                        "data_mode": "live" if raw_sh is not None else "ftp_only",
                        "fee": b_info.get("fee"),
                        "rebate": b_info.get("rebate"),
                        "ftp_available": b_info.get("ftp_available"),
                        "ftp_file_ts": b_info.get("file_ts") or "",
                        "ftp_age_s": b_info.get("file_age_s"),
                        "mark_px": mk_live or mk,
                    }
                else:
                    b_info = gbr.borrow.info(sym)
                    tws_av = ex_obj.shortable_shares_for(sym) if (is_mock and hasattr(ex_obj, "shortable_shares_for")) else None
                    info = {
                        "available": tws_av,
                        "shortable_level": (3.0 if (tws_av or 0) > 0 else 1.5) if tws_av is not None else None,
                        "data_mode": "mock" if is_mock else "ftp_only",
                        "fee": b_info.get("fee"),
                        "rebate": b_info.get("rebate"),
                        "ftp_available": b_info.get("ftp_available"),
                        "ftp_file_ts": b_info.get("file_ts") or "",
                        "ftp_age_s": b_info.get("file_age_s"),
                        "mark_px": mk,
                    }
                ef = entry_fees.get(sym)
                self.store.record_borrow(self.cfg, gbr, sym, f"open_{label}", info,
                                         held_shares=abs(sh), entry_fee=ef)
                lf = _f(info.get("fee"))
                max_b = float(getattr(self.cfg, "max_borrow_annual", 3.0) or 3.0)
                if lf is not None and (lf > max_b or (ef is not None and lf - ef >= 1.50)):
                    spikes.append(f"{sym} ({abs(sh):,.0f} sh: entry {ef or 0:.0%} -> live {lf:.0%}/yr)")
        except Exception as exc:
            log.debug("diagnostics _poll_open_borrows failed: %s", type(exc).__name__)
        return spikes

    async def _run_margin_probes(self, br, day: str, label: str, positions: dict[str, dict],
                                 tags: dict | None = None) -> None:
        """Read-only whatIfOrderAsync probes at 09:28, 15:44, and 15:51 ET to measure live IBKR margin rates
        (1x SPY MKT vs MOC, 3x TQQQ, 1x SVIX, and short MKT vs MOC vs LMT@3.5x vs LMT@$25)."""
        if not getattr(self.cfg.diagnostics, "probe_margins", True):
            return
        if label not in ("pre_open", "pre_short", "post_regt_eod"):
            return
        ib = getattr(br, "ib", None)
        if ib is None or not hasattr(ib, "whatIfOrderAsync"):
            return
        try:
            from ib_async import Order, Stock

            tmap = tags or {}
            avail = _f(tmap.get("AvailableFunds")) or _f(tmap.get("ExcessLiquidity")) or _f(tmap.get("NetLiquidation"))

            def _probe_notional(sym_name: str, default_usd: float, frac: float, floor_usd: float) -> float:
                if avail is None or avail <= 0:
                    return default_usd
                return min(default_usd, max(floor_usd, avail * frac))

            async def _qualify(sym: str):
                if sym in self._probe_contracts:
                    return self._probe_contracts[sym]
                c = Stock(sym, "SMART", "USD")
                if hasattr(ib, "qualifyContractsAsync"):
                    qs = await ib.qualifyContractsAsync(c)
                    if not qs:
                        self._probe_contracts[sym] = None
                        return None
                    c = qs[0]
                self._probe_contracts[sym] = c
                return c

            async def _mark_for(sym: str) -> tuple[object | None, float | None]:
                c = await _qualify(sym)
                if c is None:
                    return None, None
                if sym in positions and _f(positions[sym].get("mark")):
                    return c, float(positions[sym]["mark"])
                if hasattr(ib, "reqTickersAsync"):
                    tks = await ib.reqTickersAsync(c)
                    if tks:
                        t = tks[0]
                        b, a, ls, cl = _f(t.bid), _f(t.ask), _f(t.last), _f(t.close)
                        px = ((b + a) / 2.0 if (b and a and b > 0 and a >= b) else None) or (ls if ls and ls > 0 else None) or cl
                        if px and px > 0:
                            return c, float(px)
                return c, None

            specs: list[tuple[str, str, str, float | None]] = [
                ("SPY", "BUY", "MKT", None),
                ("TQQQ", "BUY", "MKT", None),
                ("SVIX", "BUY", "MKT", None),
            ]
            if label == "pre_short":
                specs.append(("SPY", "BUY", "MOC", None))
            for sym, act, otype, _ in specs:
                try:
                    c, px = await _mark_for(sym)
                    if c is None or not (px and px > 0):
                        continue
                    frac = 0.50 if sym == "SPY" else 0.25
                    target_usd = _probe_notional(sym, 10_000.0, frac, 1_000.0)
                    qty = float(max(1, int(math.ceil(target_usd / px))))
                    o = Order(action=act, totalQuantity=qty, orderType=otype, tif="DAY",
                              transmit=True, account=br.account_id)
                    st = await ib.whatIfOrderAsync(c, o)
                    self.store.record_margin_probe(day, label, sym, act, otype, qty, None, px, st)
                except Exception:
                    continue

            if label in ("pre_short", "post_regt_eod"):
                short_syms = [s for s, p in sorted(positions.items())
                              if float(p.get("shares") or 0.0) < -1e-6 and (_f(p.get("mark")) or 0) > 0]
                if short_syms:
                    ssym = short_syms[0]
                    c, px = await _mark_for(ssym)
                    if c is not None and px and px > 0:
                        starget_usd = _probe_notional(ssym, 5_000.0, 0.08, 250.0)
                        sqty = float(max(1, int(math.ceil(starget_usd / px))))
                        probe_orders = [("MKT", None), ("MOC", None), ("LMT", round(px * 3.5, 2)),
                                        ("LMT", round(max(px * 3.5, 25.0), 2))]
                        for otype, lpx in probe_orders:
                            try:
                                kw = {"lmtPrice": lpx, "outsideRth": False} if otype == "LMT" else {}
                                o = Order(action="SELL", totalQuantity=sqty, orderType=otype, tif="DAY",
                                          transmit=True, account=br.account_id, **kw)
                                st = await ib.whatIfOrderAsync(c, o)
                                self.store.record_margin_probe(day, label, ssym, "SELL", otype, sqty, lpx, px, st)
                            except Exception:
                                continue
        except Exception as exc:
            log.debug("diagnostics _run_margin_probes failed: %s", type(exc).__name__)

    async def run_checkpoint(self, day: str, label: str) -> list[dict]:
        br = self._connected_broker()
        if br is None:
            self.store.record_invariant(day, label, "CONNECTION", "warn", "no connected broker at snapshot time")
            return []
        tags = await self._read_account_tags(br)
        positions = _ib_portfolio_dict(br.ib, br.account_id)
        working = _ib_working_orders_list(self.brokers)
        books_nlv = self._compute_books_nlv(positions)
        self.store.record_snapshot(day, label, tags, books_nlv, positions, working)
        borrow_spikes = await self._poll_open_borrows(day, label, positions)
        await self._run_margin_probes(br, day, label, positions, tags=tags)

        checks: list[tuple[str, str, str]] = []
        if borrow_spikes:
            checks.append(("BORROW_SPIKE", "warn", "elevated borrow on open short(s): " + "; ".join(borrow_spikes[:5])))

        # 1. Every short position must have working BUY stop or closing coverage.
        # After a bracket parent fills, IBKR keeps order.parentId on the GTC stop until the next session reset while
        # removing the filled parent from openTrades() and dropping "child" from whyHeld. Exclude a PreSubmitted child
        # only while its parent is still working or IBKR still marks whyHeld with "child".
        working_oids = {int(o["order_id"]) for o in working if o.get("order_id")}

        def _child_waiting(o: dict) -> bool:
            parent = int(o.get("parent") or 0)
            if not parent:
                return False
            if parent in working_oids:
                return True
            held = {tok.strip().lower() for tok in str(o.get("why_held") or "").split(",") if tok.strip()}
            return "child" in held

        unprotected = []
        for sym, p in sorted(positions.items()):
            sh = float(p.get("shares") or 0.0)
            if sh >= -1e-6:
                continue
            need = -sh
            stop_q = sum(float(o["rem"]) for o in working if o["symbol"] == sym and o["action"] == "BUY"
                         and o["type"] in ("STP", "STP LMT")
                         and (o["status"] == "Submitted" or (o["status"] == "PreSubmitted" and not _child_waiting(o))))
            close_q = sum(float(o["rem"]) for o in working if o["symbol"] == sym and o["action"] == "BUY"
                          and o["type"] in ("MOC", "MKT") and o["status"] in ("PreSubmitted", "Submitted")
                          and not _child_waiting(o))
            if stop_q < need - 1e-6 and close_q < need - 1e-6:
                unprotected.append(f"{sym} ({need:g} sh, stop={stop_q:g}, close={close_q:g})")
        if unprotected:
            checks.append(("SHORT_UNPROTECTED", "bad", "short without full stop/close: " + "; ".join(unprotected)))
        else:
            n_sh = sum(1 for p in positions.values() if float(p.get("shares") or 0.0) < -1e-6)
            checks.append(("SHORT_UNPROTECTED", "ok", f"{n_sh} short position(s) protected"))

        # 2. Margin health (ExcessLiquidity, MaintMarginReq, LookAheadMaintMarginReq)
        nlv = _f(tags.get("NetLiquidation"))
        maint = _f(tags.get("MaintMarginReq"))
        ex_liq = _f(tags.get("ExcessLiquidity"))
        la_maint = _f(tags.get("LookAheadMaintMarginReq"))
        if nlv and nlv > 0:
            m_pct = (maint / nlv) if maint is not None else 0.0
            la_pct = (la_maint / nlv) if la_maint is not None else 0.0
            if (ex_liq is not None and ex_liq <= 0) or m_pct >= 0.95:
                checks.append(("MARGIN_HEALTH", "bad",
                               f"margin breach: maint={m_pct:.1%}, excess_liq=${ex_liq or 0:,.0f}, NLV=${nlv:,.0f}"))
            elif m_pct >= 0.88 or la_pct >= 0.88:
                checks.append(("MARGIN_HEALTH", "warn",
                               f"high margin: maint={m_pct:.1%}, lookahead_maint={la_pct:.1%}, NLV=${nlv:,.0f}"))
            else:
                checks.append(("MARGIN_HEALTH", "ok", f"maint={m_pct:.1%}, excess_liq=${ex_liq or 0:,.0f}"))

        # 3. Duplicate working entry orders per (ref, symbol)
        entry_counts: dict[tuple[str, str], int] = {}
        for o in working:
            ref = o["ref"]
            if ref in ENTRY_REFS or (ref.startswith("cb-") and not o["parent"]):
                k = (ref, o["symbol"])
                entry_counts[k] = entry_counts.get(k, 0) + 1
        dups = [f"{r}:{s} x{n}" for (r, s), n in sorted(entry_counts.items()) if n > 1]
        checks.append(("DUPLICATE_ENTRY", "bad" if dups else "ok",
                       ("duplicate working orders: " + ", ".join(dups)) if dups else "no duplicate working entries"))

        # 4. Recent IBKR order rejections since last checkpoint (scoped to today so restarts never replay prior days)
        errs = self.store._q(
            "SELECT id, sleeve, symbol, error_code, error_msg FROM order_events "
            "WHERE id > ? AND day = ? AND event = 'error' ORDER BY id ASC",
            (self._last_error_id, day),
        )
        if errs:
            self._last_error_id = max(int(r["id"]) for r in errs)
            self.store.set("last_error_id", str(self._last_error_id))
            order_errs = [r for r in errs if int(r.get("error_code") or 0) not in NON_ORDER_ERROR_CODES]
            if order_errs:
                bad_errs = [r for r in order_errs if int(r.get("error_code") or 0) == 201]
                st = "bad" if bad_errs else "warn"
                sample = "; ".join(
                    f"{r['sleeve']}:{r['symbol']}[{r['error_code']}] {r['error_msg'][:80]}"
                    for r in order_errs[:4]
                )
                checks.append(("ORDER_ERRORS", st, f"{len(order_errs)} error(s): {sample}"))

        # 5. End-of-day post-reconcile cross-sleeve invariants
        if label == "post_recon" and self.cfg.mode in ("paper", "live"):
            exp_sh = self._expected_journal_shares()
            act_sh = {s: float(p["shares"]) for s, p in positions.items() if abs(float(p["shares"])) > 1e-6}
            mism = []
            for sym in sorted(set(exp_sh) | set(act_sh)):
                e_v, a_v = exp_sh.get(sym, 0.0), act_sh.get(sym, 0.0)
                if abs(e_v - a_v) > 0.5:
                    mism.append(f"{sym} acct={a_v:g} vs journals={e_v:g}")
            checks.append(("POS_VS_JOURNALS", "bad" if mism else "ok",
                           ("mismatch after reconcile: " + "; ".join(mism)) if mism
                           else f"{len(act_sh)} symbol(s) match journals"))

            if nlv and nlv > 0 and books_nlv is not None:
                drift = abs(books_nlv - nlv) / nlv
                warn_th = float(getattr(self.cfg.diagnostics, "nlv_drift_warn_pct", 0.06))
                bad_th = float(getattr(self.cfg.diagnostics, "nlv_drift_bad_pct", 0.15))
                st = "bad" if drift >= bad_th else "warn" if drift >= warn_th else "ok"
                checks.append(("BOOKS_VS_ACCOUNT", st,
                               f"books=${books_nlv:,.0f} vs account=${nlv:,.0f} (diff=${books_nlv - nlv:+,.0f}, {drift:.1%})"))

            missed = []
            if self.gap_service is not None and getattr(self.cfg, "max_positions", 0) > 0:
                # Only expect gap decision when gap sleeve is active (check last_decision_day or signals)
                if self.gap_service.journal.get("last_reconcile_day") != day:
                    missed.append("gap.reconcile")
            if self.combo_service is not None and getattr(self.cfg.combo, "enabled", False):
                for stg in ("decision", "reconcile"):
                    if self.combo_service.journal.get(f"done:{stg}", "") != day:
                        missed.append(f"combo.{stg}")
                stale = [e["message"] for e in self.combo_service.journal.events(50)
                         if e["ts"][:10] == day and "stale" in (e.get("message") or "").lower()]
                if stale:
                    checks.append(("STALE_CC_DATA", "bad", stale[0][:240]))
            if self.zab_service is not None and getattr(self.cfg.zab, "enabled", False):
                if self.zab_service.journal.get("done:reconcile", "") != day:
                    missed.append("zab.reconcile")
            checks.append(("STAGE_SCHEDULE", "bad" if missed else "ok",
                           ("missed: " + ", ".join(missed)) if missed else "all enabled reconciles completed"))

        out = []
        for code, status, detail in checks:
            alerted = False
            if status == "bad":
                alerted = await self._alert_once(day, code, f"Diagnostics BAD: {code}", f"[{day} {label}] {detail}")
            self.store.record_invariant(day, label, code, status, detail, alerted=alerted)
            out.append({"code": code, "status": status, "detail": detail, "alerted": alerted})
        return out

    async def run(self) -> None:
        self._stop = asyncio.Event()
        if self._stopped:
            self._stop.set()
        if not self.store.enabled or self.cfg.mode == "demo":
            await self._stop.wait()
            return
        while not self._stop.is_set():
            try:
                now = mc.now_ny()
                d = now.date()
                next_sleep = 60.0
                if mc.is_trading_day(d):
                    iso = d.isoformat()
                    pts = self._checkpoints_for_day(d)
                    ran_any = False
                    for label, at in pts:
                        key = f"snap:{iso}:{label}"
                        if now >= at and self.store.get(key) != "1":
                            # Skip stale daytime snapshots if we jumped way past them (e.g. startup at night), except post_recon
                            if (now - at).total_seconds() <= 600 or label == "post_recon":
                                self.store.set(key, "1")
                                await self.run_checkpoint(iso, label)
                                ran_any = True
                            else:
                                self.store.set(key, "1")
                    if not ran_any:
                        upcoming = [(at - now).total_seconds() for lbl, at in pts
                                    if at > now and self.store.get(f"snap:{iso}:{lbl}") != "1"]
                        if upcoming:
                            next_sleep = max(1.0, min(upcoming))
                        else:
                            # Sleep until tomorrow morning 09:00 ET
                            tmr = datetime.combine(d + timedelta(days=1), dtime(9, 0), tzinfo=now.tzinfo)
                            next_sleep = max(5.0, (tmr - now).total_seconds())
                else:
                    tmr = datetime.combine(d + timedelta(days=1), dtime(9, 0), tzinfo=now.tzinfo)
                    next_sleep = max(5.0, (tmr - now).total_seconds())
                if ran_any if mc.is_trading_day(d) else False:
                    continue
                await asyncio.wait_for(self._stop.wait(), timeout=min(next_sleep, 3600.0))
            except asyncio.TimeoutError:
                continue
            except Exception as exc:
                log.debug("diagnostics runner error: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=60.0)
                except asyncio.TimeoutError:
                    pass
