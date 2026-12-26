"""SQLite journal for the Golden+3P combo bot (combo-<mode>.db).

Own file, own $100k virtual ledger: kv state, daily signal snapshots (every input and decision), orders, fills,
positions, cash flows, equity snapshots, the virtual PCS book and events. The gap-short journal is never touched.
Every query is parameterized; column names only come from constant allow-lists.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals (
    day TEXT PRIMARY KEY, ts TEXT NOT NULL, session TEXT, p1 TEXT, p2 INTEGER, p3 INTEGER, golden_event TEXT,
    regt_util REAL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL,
    sleeve TEXT NOT NULL, action TEXT NOT NULL, qty REAL NOT NULL, limit_px REAL, ref TEXT NOT NULL,
    source TEXT NOT NULL, status TEXT NOT NULL, broker_id INTEGER, reason TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS fills (
    exec_id TEXT PRIMARY KEY, ts TEXT NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL, sleeve TEXT NOT NULL,
    side TEXT NOT NULL, shares REAL NOT NULL, price REAL NOT NULL, commission REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL, ref TEXT);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY, sleeve TEXT NOT NULL, shares REAL NOT NULL, avg_cost REAL NOT NULL);
CREATE TABLE IF NOT EXISTS cash (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
    amount REAL NOT NULL, balance REAL NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS equity (
    day TEXT PRIMARY KEY, nav REAL NOT NULL, cash REAL NOT NULL, gross REAL NOT NULL, golden_value REAL NOT NULL,
    threep_value REAL NOT NULL, pcs_virtual_pnl REAL NOT NULL, nav_incl_pcs REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pcs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, opened_day TEXT NOT NULL, expiry TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, contracts INTEGER NOT NULL, k_short REAL NOT NULL, k_long REAL NOT NULL,
    credit REAL NOT NULL, width REAL NOT NULL, vix REAL, spot REAL, risk_usd REAL, mark_value REAL, mark_day TEXT,
    pnl REAL, settle_px REAL, closed_day TEXT, real_credit REAL, real_delta_short REAL, real_delta_long REAL,
    expiry_source TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS orders_day ON orders(day);
CREATE INDEX IF NOT EXISTS fills_day ON fills(day);
"""
_ORDER_COLS = ("status", "broker_id", "note", "qty", "limit_px")
_PCS_COLS = ("status", "mark_value", "mark_day", "pnl", "settle_px", "closed_day", "note", "real_credit",
             "real_delta_short", "real_delta_long")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ComboJournal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = path
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.executescript(_SCHEMA)
        path.chmod(0o600)

    def _q(self, sql: str, params: tuple = ()) -> list:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _insert(self, sql: str, params: tuple) -> int:
        with self._lock:
            return int(self._db.execute(sql, params).lastrowid)

    # kv
    def get(self, key: str, default: str = "") -> str:
        rows = self._q("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self._q("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)))

    def get_json(self, key: str, default=None):
        raw = self.get(key, "")
        if not raw:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    def set_json(self, key: str, value) -> None:
        self.set(key, json.dumps(value, default=str))

    # events
    def event(self, level: str, kind: str, message: str) -> None:
        self._q("INSERT INTO events (ts, level, kind, message) VALUES (?, ?, ?, ?)", (_now(), level, kind, message))

    def events(self, limit: int = 100) -> list:
        return [dict(r) for r in self._q("SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT ?",
                                         (int(limit),))]

    # signals
    def record_signals(self, day: str, payload: dict) -> None:
        g = payload.get("golden") or {}
        p = payload.get("pillars") or {}
        self._q("INSERT INTO signals (day, ts, session, p1, p2, p3, golden_event, regt_util, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET ts = excluded.ts, "
                "session = excluded.session, p1 = excluded.p1, p2 = excluded.p2, p3 = excluded.p3, "
                "golden_event = excluded.golden_event, regt_util = excluded.regt_util, payload = excluded.payload",
                (day, _now(), payload.get("session"), (p.get("P1") or {}).get("hold"),
                 int(bool((p.get("P2") or {}).get("on"))), int(bool((p.get("P3") or {}).get("on"))),
                 g.get("event"), (payload.get("regt") or {}).get("util_after"), json.dumps(payload, default=str)))

    def signals(self, day: str):
        rows = self._q("SELECT payload FROM signals WHERE day = ?", (day,))
        return json.loads(rows[0]["payload"]) if rows else None

    def last_signals(self):
        rows = self._q("SELECT payload FROM signals ORDER BY day DESC LIMIT 1")
        return json.loads(rows[0]["payload"]) if rows else None

    def signal_rows(self, limit: int = 60) -> list:
        return [dict(r) for r in self._q("SELECT day, session, p1, p2, p3, golden_event, regt_util FROM signals "
                                         "ORDER BY day DESC LIMIT ?", (int(limit),))]

    # orders
    def record_order(self, day: str, symbol: str, sleeve: str, action: str, qty: float, limit_px, ref: str,
                     source: str, status: str, broker_id=None, reason: str = "", note: str = "") -> int:
        return self._insert("INSERT INTO orders (ts, day, symbol, sleeve, action, qty, limit_px, ref, source, status, "
                            "broker_id, reason, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (_now(), day, symbol, sleeve, action, float(qty), limit_px, ref, source, status,
                             broker_id, reason, note))

    def update_order(self, oid: int, **cols) -> None:
        for k, v in cols.items():
            if k not in _ORDER_COLS:
                raise ValueError(k)
            self._q(f"UPDATE orders SET {k} = ? WHERE id = ?", (v, int(oid)))

    def orders(self, day: str = "", limit: int = 100) -> list:
        if day:
            return [dict(r) for r in self._q("SELECT * FROM orders WHERE day = ? ORDER BY id", (day,))]
        return [dict(r) for r in self._q("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (int(limit),))]

    # fills + positions + cash (the ledger)
    def fill_seen(self, exec_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM fills WHERE exec_id = ?", (exec_id,)))

    def book_fill(self, exec_id: str, day: str, symbol: str, sleeve: str, side: str, shares: float, price: float,
                  commission: float, source: str, ref: str = "") -> bool:
        """Book one fill into fills, positions and cash in a single transaction. Returns False if already booked."""
        buy = side.upper() in ("BOT", "BUY")
        qty = abs(float(shares))
        with self._lock:
            cur = self._db.cursor()
            cur.execute("BEGIN")
            try:
                if cur.execute("SELECT 1 FROM fills WHERE exec_id = ?", (exec_id,)).fetchall():
                    cur.execute("ROLLBACK")
                    return False
                cur.execute("INSERT INTO fills (exec_id, ts, day, symbol, sleeve, side, shares, price, commission, "
                            "source, ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (exec_id, _now(), day, symbol, sleeve, "BUY" if buy else "SELL", qty, float(price),
                             float(commission or 0.0), source, ref))
                row = cur.execute("SELECT shares, avg_cost FROM positions WHERE symbol = ?", (symbol,)).fetchone()
                sh, avg = (row["shares"], row["avg_cost"]) if row else (0.0, 0.0)
                if buy:
                    new = sh + qty
                    avg = (sh * avg + qty * price) / new if new > 0 else 0.0
                else:
                    new = sh - qty
                    if new <= 1e-9:
                        new, avg = 0.0, 0.0
                cur.execute("INSERT INTO positions (symbol, sleeve, shares, avg_cost) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(symbol) DO UPDATE SET shares = excluded.shares, avg_cost = excluded.avg_cost",
                            (symbol, sleeve, new, avg))
                amount = (-qty * price if buy else qty * price) - float(commission or 0.0)
                bal = self._cash_balance(cur) + amount
                cur.execute("INSERT INTO cash (ts, day, kind, amount, balance, note) VALUES (?, ?, ?, ?, ?, ?)",
                            (_now(), day, "fill", amount, bal, f"{'BUY' if buy else 'SELL'} {qty:g} {symbol} "
                                                               f"@ {price:.4f} ({source})"))
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise
        return True

    def set_fill_commission(self, exec_id: str, commission: float) -> None:
        """Late commission report for a real fill: adjust the fill row and post the difference to cash once."""
        rows = self._q("SELECT commission, day, symbol FROM fills WHERE exec_id = ?", (exec_id,))
        if not rows or abs((rows[0]["commission"] or 0.0) - commission) < 1e-9:
            return
        diff = float(commission) - float(rows[0]["commission"] or 0.0)
        self._q("UPDATE fills SET commission = ? WHERE exec_id = ?", (float(commission), exec_id))
        self.cash_flow(rows[0]["day"], "commission", -diff, f"commission update {rows[0]['symbol']}")

    @staticmethod
    def _cash_balance(cur) -> float:
        row = cur.execute("SELECT balance FROM cash ORDER BY id DESC LIMIT 1").fetchone()
        return float(row["balance"]) if row else 0.0

    def cash(self) -> float:
        rows = self._q("SELECT balance FROM cash ORDER BY id DESC LIMIT 1")
        return float(rows[0]["balance"]) if rows else 0.0

    def cash_flow(self, day: str, kind: str, amount: float, note: str = "") -> float:
        with self._lock:
            cur = self._db.cursor()
            cur.execute("BEGIN")
            try:
                bal = self._cash_balance(cur) + float(amount)
                cur.execute("INSERT INTO cash (ts, day, kind, amount, balance, note) VALUES (?, ?, ?, ?, ?, ?)",
                            (_now(), day, kind, float(amount), bal, note))
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise
        return bal

    def cash_rows(self, limit: int = 50) -> list:
        return [dict(r) for r in self._q("SELECT ts, day, kind, amount, balance, note FROM cash ORDER BY id DESC "
                                         "LIMIT ?", (int(limit),))]

    def positions(self) -> dict:
        return {r["symbol"]: {"shares": r["shares"], "avg_cost": r["avg_cost"], "sleeve": r["sleeve"]}
                for r in self._q("SELECT symbol, sleeve, shares, avg_cost FROM positions WHERE shares > 0")}

    def shares(self) -> dict:
        return {s: p["shares"] for s, p in self.positions().items()}

    def clamp_position(self, symbol: str, shares: float) -> None:
        """Reconcile: lower the ledger's share count to what the account really holds (cost basis kept)."""
        self._q("UPDATE positions SET shares = ? WHERE symbol = ?", (max(0.0, float(shares)), symbol))

    def fills(self, limit: int = 50, day: str = "") -> list:
        if day:
            return [dict(r) for r in self._q("SELECT * FROM fills WHERE day = ? ORDER BY ts", (day,))]
        return [dict(r) for r in self._q("SELECT * FROM fills ORDER BY ts DESC, rowid DESC LIMIT ?", (int(limit),))]

    # equity
    def record_equity(self, day: str, nav: float, cash: float, gross: float, golden_value: float, threep_value: float,
                      pcs_virtual_pnl: float, nav_incl_pcs: float) -> None:
        self._q("INSERT INTO equity (day, nav, cash, gross, golden_value, threep_value, pcs_virtual_pnl, nav_incl_pcs) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET nav = excluded.nav, "
                "cash = excluded.cash, gross = excluded.gross, golden_value = excluded.golden_value, "
                "threep_value = excluded.threep_value, pcs_virtual_pnl = excluded.pcs_virtual_pnl, "
                "nav_incl_pcs = excluded.nav_incl_pcs",
                (day, nav, cash, gross, golden_value, threep_value, pcs_virtual_pnl, nav_incl_pcs))

    def equity(self, limit: int = 100000) -> list:
        rows = self._q("SELECT * FROM (SELECT * FROM equity ORDER BY day DESC LIMIT ?) ORDER BY day", (int(limit),))
        return [dict(r) for r in rows]

    # PCS
    def open_pcs(self, opened_day: str, expiry: str, source: str, contracts: int, k_short: float, k_long: float,
                 credit: float, width: float, vix: float, spot: float, risk_usd: float, expiry_source: str,
                 note: str = "") -> int:
        return self._insert("INSERT INTO pcs (opened_day, expiry, source, status, contracts, k_short, k_long, credit, "
                            "width, vix, spot, risk_usd, mark_value, mark_day, pnl, expiry_source, note) "
                            "VALUES (?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                            (opened_day, expiry, source, int(contracts), k_short, k_long, credit, width, vix, spot,
                             risk_usd, credit, opened_day, expiry_source, note))

    def update_pcs(self, pid: int, **cols) -> None:
        for k, v in cols.items():
            if k not in _PCS_COLS:
                raise ValueError(k)
            self._q(f"UPDATE pcs SET {k} = ? WHERE id = ?", (v, int(pid)))

    def pcs_rows(self, status: str = "", limit: int = 50) -> list:
        if status:
            return [dict(r) for r in self._q("SELECT * FROM pcs WHERE status = ? ORDER BY id DESC LIMIT ?",
                                             (status, int(limit)))]
        return [dict(r) for r in self._q("SELECT * FROM pcs ORDER BY id DESC LIMIT ?", (int(limit),))]

    def pcs_virtual_pnl(self) -> float:
        """Cumulative P&L (closed + marked open) of virtual spreads; never part of the ETF ledger cash."""
        rows = self._q("SELECT COALESCE(SUM(pnl), 0) AS p FROM pcs WHERE source = 'virtual'")
        return float(rows[0]["p"] or 0.0)
