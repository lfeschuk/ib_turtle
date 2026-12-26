"""SQLite journal for the Put Ladder module (puts-<mode>.db).

  kv      state as JSON (one per kind: 'state:virtual' for shadow mode, 'state:live' for real orders), written
          after every fill; stage done-flags
  orders  every order worked (or virtual fill): fill price, mid at send time, bid/ask, VIX and spot, for the monthly
          fill-vs-model review
  marks   the daily 15:50 value of each batch (mid) as a share of NLV, and the coverage
  events  structured log
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, day TEXT NOT NULL, batch_id TEXT, kind TEXT NOT NULL,
    symbol TEXT, expiry TEXT, strike REAL, side TEXT NOT NULL, qty INTEGER NOT NULL, filled INTEGER NOT NULL,
    price REAL, mid_at_send REAL, bid REAL, ask REAL, vix REAL, spot REAL, steps INTEGER, why TEXT, status TEXT);
CREATE INDEX IF NOT EXISTS orders_day ON orders (day);
CREATE TABLE IF NOT EXISTS marks (
    day TEXT NOT NULL, batch_id TEXT NOT NULL, kind TEXT NOT NULL, qty INTEGER, bid REAL, ask REAL, mid REAL,
    value REAL, pct_nlv REAL, spot REAL, nlv REAL, coverage REAL, PRIMARY KEY (day, batch_id, kind));
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PutJournal:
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

    # events
    def event(self, level: str, kind: str, message: str) -> None:
        self._q("INSERT INTO events (ts, level, kind, message) VALUES (?, ?, ?, ?)", (_now(), level, kind, message))

    def events(self, limit: int = 100) -> list[dict]:
        return [dict(r) for r in self._q("SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT ?",
                                         (int(limit),))]

    # kv
    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self._q("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set(self, key: str, value: str) -> None:
        self._q("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value))

    # state (JSON, one per kind)
    def state(self, kind: str) -> dict | None:
        raw = self.get(f"state:{kind}")
        if not raw:
            return None
        try:
            st = json.loads(raw)
        except ValueError:
            return None
        return st if isinstance(st, dict) else None

    def save_state(self, kind: str, state: dict) -> None:
        self.set(f"state:{kind}", json.dumps(state, sort_keys=True))

    # orders
    def record_order(self, day: str, kind: str, side: str, qty: int, filled: int, **f) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO orders (ts, day, batch_id, kind, symbol, expiry, strike, side, qty, filled, price, "
                "mid_at_send, bid, ask, vix, spot, steps, why, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_now(), day, f.get("batch_id"), kind, f.get("symbol"), f.get("expiry"), f.get("strike"), side,
                 int(qty), int(filled), f.get("price"), f.get("mid_at_send"), f.get("bid"), f.get("ask"),
                 f.get("vix"), f.get("spot"), int(f.get("steps") or 0), f.get("why") or "", f.get("status") or ""))
            return int(cur.lastrowid)

    def orders(self, day: str | None = None, limit: int = 200) -> list[dict]:
        if day:
            rows = self._q("SELECT * FROM orders WHERE day = ? ORDER BY id DESC LIMIT ?", (day, int(limit)))
        else:
            rows = self._q("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]

    # marks
    def record_mark(self, day: str, batch_id: str, kind: str, **f) -> None:
        self._q(
            "INSERT INTO marks (day, batch_id, kind, qty, bid, ask, mid, value, pct_nlv, spot, nlv, coverage) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day, batch_id, kind) DO UPDATE SET "
            "qty = excluded.qty, bid = excluded.bid, ask = excluded.ask, mid = excluded.mid, value = excluded.value, "
            "pct_nlv = excluded.pct_nlv, spot = excluded.spot, nlv = excluded.nlv, coverage = excluded.coverage",
            (day, batch_id, kind, f.get("qty"), f.get("bid"), f.get("ask"), f.get("mid"), f.get("value"),
             f.get("pct_nlv"), f.get("spot"), f.get("nlv"), f.get("coverage")))

    def marks(self, day: str | None = None, limit: int = 200) -> list[dict]:
        if day:
            rows = self._q("SELECT * FROM marks WHERE day = ? ORDER BY batch_id", (day,))
        else:
            rows = self._q("SELECT * FROM marks ORDER BY day DESC, batch_id LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]
