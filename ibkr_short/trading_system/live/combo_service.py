"""Golden+3P combo bot as a service next to the gap-short bot (own clientId, own journal, own $100k ledger).

Daily timeline (ET, NYSE trading days; each stage runs once and is remembered in the combo journal):
  close - 14 min  decision   (15:46; 12:46 on early closes) live quotes + daily bars through t-1 ->
                             Golden events (S11 monthly, trim at 28%, January reload R1), 3-Pillar masks for the
                             next session, VIX >= 30 PCS check, Reg-T guard, two-phase orders (SELLs, then BUYs)
  close + 20 min  reconcile  book cb-* fills, clamp the ledger to the real account, cash interest, mark at the
                             close, mark / settle the virtual PCS, equity snapshot, daily summary vs the shorts ledger

Orders are real only when `combo.trade = true` and the bot runs in paper/live mode; otherwise every trade is a
virtual fill at the decision quote (BUY at ask, SELL at bid, plus `combo.slip_bps`). The PCS overlay is virtual
unless `combo.pcs_trade = true` (verify the BAG order in paper first).
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import time
from datetime import date, datetime, timedelta

from . import combo_rules as R
from .combo_broker import INDEX_SYMBOLS, order_ref

log = logging.getLogger(__name__)

STAGES = ("decision", "reconcile")
HIST_SYMBOLS = ("IEF", "GLD", "QQQ", "SPY", "TLT", "VIX", "VIX3M", "VIXY")
QUOTE_SYMBOLS = R.ALL_SYMBOLS + ("SPY", "TLT", "VIXY", "QQQ", "VIX", "VIX9D", "VIX3M", "XSP", "SPX")
HEARTBEAT_EVERY_S = 300
CC_PANEL_MAX_AGE_DAYS = 5       # Coffee-Can never ranks on a price panel whose last date is older (calendar days)
CC_FUND_MAX_AGE_DAYS = 45       # ... nor on a fundamentals file whose newest filing is older (calendar days)
CC_SPY_BARS = 300               # SPY daily bars asked from the broker: the 253 panel days of the ranking + slack


def _f(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _iso(d) -> str:
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def cc_fundamentals(fq, symbols: list, day: str) -> tuple:
    """Point-in-time (eps_yoy, rev_yoy, fund_age_days) per symbol on `day` from the quarterly table of fund_q.pkl, by
    the rule of the research panel (`sepa.fundamentals.daily_fund_panel`): a quarter is known only when its filing
    date is strictly before `day`. EPS growth is that of the latest fiscal quarter (highest `q_seq`) whose EPS is
    known by `eps_filed`, revenue growth likewise by `rev_filed`, and the age is `day` minus the `filed` date of the
    latest known quarter. The latest quarter's growth is used even when it is NaN. Growth is rounded to float32, as
    the research panel stores it, so the 15% / 10% gates and tied ranks come out the same."""
    import numpy as np
    import pandas as pd

    fq = fq[fq["ticker"].isin(set(symbols))].reset_index(drop=True)
    d = np.datetime64(day, "D")

    def latest(avail_col: str, has):
        a = fq[avail_col].to_numpy().astype("datetime64[D]")
        sub = fq[np.asarray(has, dtype=bool) & (a < d)]             # a missing date (NaT) is never < d
        return sub.loc[sub.groupby("ticker", sort=False)["q_seq"].idxmax()].set_index("ticker")

    def f32(s):
        return s.reindex(symbols).to_numpy(dtype=float).astype(np.float32).astype(np.float64)

    eps = latest("eps_filed", np.isfinite(fq["eps_diluted"].to_numpy(dtype=float)))["eps_yoy"]
    rev = latest("rev_filed", fq["revenue"].notna().to_numpy())["rev_yoy"]
    filed = latest("filed", fq["filed"].notna().to_numpy())["filed"]
    age = (pd.Timestamp(day) - filed.reindex(symbols)).dt.days.to_numpy(dtype=float)
    return f32(eps), f32(rev), age


def cc_panel_inputs(panel_path, fund_path, day: str) -> dict:
    """Read the Coffee-Can inputs for `day` from the two local files: the last `combo_rules.CC_PANEL_ROWS` rows of the
    price panel (npz: dates, tickers, close, raw_close, dollar_vol) ending at its last date on or before `day`, and
    the point-in-time fundamentals (fund_q.pkl). Returns {'why': reason} and no data when ranking would use stale or
    too little data: the panel's last date is more than CC_PANEL_MAX_AGE_DAYS calendar days before `day`, or the
    newest filing date in the fundamentals file is more than CC_FUND_MAX_AGE_DAYS days before `day`."""
    import numpy as np
    import pandas as pd

    today = date.fromisoformat(day)
    z = np.load(panel_path, allow_pickle=True)
    dates = [str(d)[:10] for d in z["dates"]]
    idx = max((i for i, d in enumerate(dates) if d <= day), default=-1)
    if idx < 0:
        return {"why": f"the Coffee-Can data file has no prices on or before {day}: {panel_path}"}
    why = []
    age = (today - date.fromisoformat(dates[idx])).days
    if age > CC_PANEL_MAX_AGE_DAYS:
        why.append(f"the Coffee-Can data file is stale: its last date is {dates[idx]}, {age} days before {day} "
                   f"(limit {CC_PANEL_MAX_AGE_DAYS} days): {panel_path}")
    # TODO(security): fund_q.pkl is a pickle (the only format the data build writes); it must stay the owner's own file.
    fq = pd.read_pickle(fund_path)
    newest = fq["filed"].max()
    if pd.isna(newest):
        why.append(f"the Coffee-Can fundamentals file has no filing dates: {fund_path}")
    elif (today - newest.date()).days > CC_FUND_MAX_AGE_DAYS:
        why.append(f"the Coffee-Can fundamentals file is stale: its newest filing date is {newest.date()}, "
                   f"{(today - newest.date()).days} days before {day} (limit {CC_FUND_MAX_AGE_DAYS} days): {fund_path}")
    lo = idx + 1 - R.CC_PANEL_ROWS
    if lo < 0 and not why:
        why.append(f"the Coffee-Can data file has only {idx + 1} days of prices up to {dates[idx]} "
                   f"({R.CC_PANEL_ROWS} are needed): {panel_path}")
    if why:
        return {"why": "; ".join(why)}
    tickers = [str(s) for s in z["tickers"]]
    k_c = "close" if "close" in z.files else "C"
    k_v = "volume" if "volume" in z.files else "V"
    close = np.asarray(z[k_c][lo:idx + 1], dtype=float)
    raw = np.asarray(z["raw_close"][lo:idx + 1], dtype=float) if "raw_close" in z.files else close
    if "dollar_vol" in z.files:
        dv = np.asarray(z["dollar_vol"][lo:idx + 1], dtype=float)
    else:
        dv = close * np.nan_to_num(np.asarray(z[k_v][lo:idx + 1], dtype=float), nan=0.0)
    eps, rev, f_age = cc_fundamentals(fq, tickers, day)
    return {"why": "", "symbols": tickers, "dates": dates[lo:idx + 1], "close": close, "raw_close": raw,
            "dollar_vol": dv, "eps_yoy": eps, "rev_yoy": rev, "fund_age_days": f_age}


class ComboService:
    strategy_id = "combo"
    strategy_name = "Golden+3P: Golden 80/20 (S11 + 20% TQQQ) + 3-Pillar calendar/VIX sleeve"
    ORDER_POLL_S = 1.0

    def __init__(self, cfg, broker, journal, notifier, shorts_journal=None, peer_pnl_fn=None, zab_shares_fn=None,
                 zab_peer=None):
        self.cfg = cfg
        self.c = cfg.combo
        self.broker = broker
        self.journal = journal
        self.notifier = notifier
        self.shorts_journal = shorts_journal      # gap-short Journal (equity for the comparison), read only
        self.peer_pnl_fn = peer_pnl_fn            # callable returning Gap+D2 + Dux + ZAB cumulative P&L on the shared $100k stack
        self.zab_shares_fn = zab_shares_fn        # callable returning {symbol: open_zab_shares} so Golden's TQQQ is isolated
        self.zab_peer = zab_peer                  # optional ZabService: frees intraday ZAB margin before 15:46 Combo BUYs
        self.lock = asyncio.Lock()
        self.state = "starting"
        self.problem = ""
        self.order_timeout_s = float(self.c.order_timeout_s)
        self._stop = asyncio.Event()
        self._last_heartbeat = 0.0

    # ------------------------------------------------------------------------------------------------ helpers
    @property
    def trading_enabled(self) -> bool:
        return bool(self.c.trade) and self.cfg.mode in ("paper", "live")

    @property
    def pcs_real(self) -> bool:
        return bool(self.c.pcs_enabled and self.c.pcs_trade) and self.trading_enabled

    @property
    def paused(self) -> bool:
        return self.journal.get("paused", "0") == "1"

    def stop(self) -> None:
        self._stop.set()

    def _log(self, level: str, kind: str, message: str) -> None:
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(message)
        self.journal.event(level, kind, message)

    def _done(self, stage: str, day: str) -> bool:
        return self.journal.get(f"done:{stage}", "") == day

    def _mark(self, stage: str, day: str) -> None:
        self.journal.set(f"done:{stage}", day)

    def _ensure_capital(self, day: str) -> None:
        if not self.journal.cash_rows(1):
            self.journal.cash_flow(day, "deposit", float(self.c.initial_capital), "initial combo capital")
            self._log("info", "ledger", f"combo ledger opened with ${self.c.initial_capital:,.0f}")

    def _golden_kv(self) -> dict:
        return self.journal.get_json("golden", {}) or {}

    def _prev_month_end(self, d: date) -> str:
        first = date(d.year, d.month, 1)
        return _iso(self.broker.prev_trading_day(first))

    def _calendar_next(self, d: date) -> dict:
        nxt = self.broker.next_trading_day(d)
        tdm, td_rem, dow = R.month_calendar(nxt, self.broker.month_trading_days(nxt))
        return {"t": _iso(d), "t_next": _iso(nxt), "tdm": tdm, "td_rem": td_rem, "dow": dow}

    async def _history(self, today: date) -> dict:
        """{symbol: [(day, close)]} NYSE days strictly before today."""
        out = {}
        for s in HIST_SYMBOLS:
            n = 260 if s in ("IEF", "GLD", "QQQ") else 40
            try:
                bars = await self.broker.daily_bars(s, days=n)
            except Exception as exc:
                log.warning("combo bars %s: %s", s, type(exc).__name__)
                bars = []
            rows = []
            for b in bars:
                d = b.day[:10]
                if d < _iso(today) and self.broker.is_trading_day(date.fromisoformat(d)) and _f(b.close) and b.close > 0:
                    rows.append((d, float(b.close)))
            out[s] = rows
        return out

    async def _quotes(self, extra: list | None = None) -> dict:
        syms = list(QUOTE_SYMBOLS)
        for s in list(self.journal.shares().keys()) + list(extra or ()):
            if s not in syms:
                syms.append(s)
        try:
            return await self.broker.quotes(syms)
        except Exception as exc:
            log.warning("combo quotes: %s", type(exc).__name__)
            return {}

    async def _cc_candidates(self, day: str) -> tuple[list[dict], bool, str]:
        """Coffee-Can candidate metrics from the broker hook (`cc_candidates`), else from the local price panel
        (`cc_panel_path`), the fundamentals file (`cc_fund_path`) and SPY daily bars from the broker (prior closes: the
        ranking uses SPY only up to 21 trading days back, so today's quote plays no part).
        Returns (metrics, use_fund, why). Without metrics, `why` says in plain words what is wrong (a file is missing,
        stale or unreadable, SPY history is short), so the user is told why Coffee-Can did not rebalance."""
        if hasattr(self.broker, "cc_candidates"):
            res = self.broker.cc_candidates(day)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, tuple) and len(res) == 2:
                return list(res[0] or []), bool(res[1]), ""
            return list(res or []), True, ""
        from pathlib import Path

        panel_path = str(getattr(self.c, "cc_panel_path", "") or "").strip()
        fund_path = str(getattr(self.c, "cc_fund_path", "") or "").strip()
        if not panel_path or not fund_path:
            missing = "combo.cc_panel_path" if not panel_path else "combo.cc_fund_path"
            return [], True, f"no Coffee-Can data file is configured ({missing} is empty)"
        pp, fp = Path(panel_path).expanduser(), Path(fund_path).expanduser()
        for path, what in ((pp, "data"), (fp, "fundamentals")):
            if not path.exists():
                return [], True, f"the Coffee-Can {what} file is missing: {path}"
        try:
            inp = cc_panel_inputs(pp, fp, day)
        except Exception as exc:
            log.warning("combo cc_candidates panel load failed: %s: %s", type(exc).__name__, exc)
            return [], True, f"the Coffee-Can data files could not be read ({type(exc).__name__}: {exc}): {pp}, {fp}"[:400]
        if inp["why"]:
            return [], True, inp["why"]
        try:
            # The backtest ranks against SPY closes without dividend adjustment; use them when the broker has them.
            spy_bars = getattr(self.broker, "daily_bars_unadjusted", None) or self.broker.daily_bars
            bars = await spy_bars("SPY", days=CC_SPY_BARS)
        except Exception as exc:
            log.warning("combo cc_candidates SPY bars: %s: %s", type(exc).__name__, exc)
            return [], True, f"SPY daily bars for the Coffee-Can ranking are unavailable ({type(exc).__name__})"
        rows = sorted((b.day[:10], float(b.close)) for b in bars if _f(b.close) and b.close > 0)
        spy_days = [d for d, _ in rows]
        need = inp["dates"][-253:]                              # panel days t-252..t
        spy, found = [], 0
        for k, d in enumerate(need):
            i = bisect.bisect_right(spy_days, d) - 1            # last SPY close on or before d (the research fills forward)
            spy.append(rows[i][1] if i >= 0 else float("nan"))
            found += k < 232 and i >= 0 and spy_days[i] == d
        if found < 225 or not _f(spy[0]):
            return [], True, (f"SPY daily bars from the broker do not cover the Coffee-Can ranking window "
                              f"{need[0]}..{need[231]} ({found} of 232 days found)")
        try:
            metrics = R.cc_panel_metrics(inp["symbols"], inp["close"], inp["raw_close"], inp["dollar_vol"], spy,
                                         inp["eps_yoy"], inp["rev_yoy"], inp["fund_age_days"])
        except Exception as exc:
            log.warning("combo cc_candidates metrics failed: %s: %s", type(exc).__name__, exc)
            return [], True, f"the Coffee-Can ranking inputs could not be computed ({type(exc).__name__}: {exc})"[:400]
        if not metrics:
            return [], True, f"the Coffee-Can data file gave no usable prices for {need[-1]}: {pp}"
        return metrics, True, ""

    def _ledger_value(self, prices: dict, shares: dict = None, include_peers: bool = True) -> dict:
        shares = self.journal.shares() if shares is None else shares
        vals, missing = {}, []
        marks = self.journal.get_json("marks", {}) or {}
        for s, q in shares.items():
            px = prices.get(s)
            if not _f(px):
                px = marks.get(s)
                missing.append(s)
            vals[s] = q * px if _f(px) else 0.0
        cash = self.journal.cash()
        pcs_liab = self._pcs_real_liability()
        peer_pnl = 0.0
        if include_peers and self.peer_pnl_fn is not None:
            try:
                v = self.peer_pnl_fn()
                if _f(v):
                    peer_pnl = float(v)
            except Exception:
                peer_pnl = 0.0
        golden = sum(v for s, v in vals.items() if R.SLEEVE_OF.get(s) == "golden")
        threep = sum(v for s, v in vals.items() if R.SLEEVE_OF.get(s) == "3p")
        cc = sum(v for s, v in vals.items() if R.SLEEVE_OF.get(s, "cc") == "cc")
        return {"nav": cash + golden + threep + cc - pcs_liab + peer_pnl, "cash": cash, "values": vals,
                "golden": golden, "threep": threep, "cc": cc, "gross": golden + threep + cc, "missing": missing,
                "pcs_liability": pcs_liab, "peer_pnl": peer_pnl}

    def _pcs_real_liability(self) -> float:
        tot = 0.0
        for p in self.journal.pcs_rows(status="open"):
            if p["source"] == "real":
                tot += (p["mark_value"] if _f(p["mark_value"]) else p["credit"]) * R.XSP_MULTIPLIER * p["contracts"]
        return tot

    # ------------------------------------------------------------------------------------------------ decision
    async def stage_decision(self, day: str) -> dict:
        today = date.fromisoformat(day)
        self._ensure_capital(day)
        prev_day = _iso(self.broker.prev_trading_day(today))
        hist = await self._history(today)
        q = await self._quotes()
        live = {s: v.get("price") for s, v in q.items() if _f(v.get("price"))}
        problems = []
        led = self._ledger_value(live)
        nav = led["nav"]
        if led["missing"]:
            problems.append("no live price for held " + ", ".join(led["missing"]) + " (last mark used)")
        cal = self._calendar_next(today)
        q_end = R.is_quarter_end(today, date.fromisoformat(cal["t_next"]))
        payload = {"day": day, "session": cal["t_next"], "calendar": cal, "nav": nav, "cash": led["cash"],
                   "paused": self.paused, "mode": self.cfg.mode, "trading": self.trading_enabled,
                   "quotes": {s: {k: v.get(k) for k in ("bid", "ask", "last", "price")} for s, v in q.items()}}
        # ---- Golden
        gk = self._golden_kv()
        gs = R.golden_signals({s: hist.get(s, []) for s in ("IEF", "GLD", "QQQ")}, prev_day)
        month, year = day[:7], day[:4]
        new_month = gk.get("month") != month
        new_year = gk.get("year") != year
        golden_new = dict(gk)
        g_vals_etf = {s: led["values"].get(s, 0.0) for s in R.GOLDEN_SYMBOLS}
        sgov_cash_mode = bool(getattr(self.c, "sgov_as_cash", False))
        b_cash_prev = float(gk.get("b_cash", 0.0) or 0.0) if sgov_cash_mode else 0.0
        T, I, G = g_vals_etf["TQQQ"], g_vals_etf["IEF"], g_vals_etf["GLD"]
        # b_cash is the whole T-bill reserve as of the last decision. SGOV still held (sale skipped, partly filled,
        # or the first day in cash mode) is part of that reserve, not on top of it: take the larger, never the sum.
        B = max(g_vals_etf["SGOV"], b_cash_prev)
        g_vals = {"TQQQ": T, "IEF": I, "GLD": G, "SGOV": B}
        state = tuple(gk.get("state") or (0.5, 0.5, 0.0))
        g_event, forced, g_targets, g_note = None, (), dict(g_vals), ""
        req_g_syms = ("TQQQ", "IEF", "GLD") if (sgov_cash_mode and g_vals_etf["SGOV"] <= 0) else R.GOLDEN_SYMBOLS
        golden_ok = all(_f(live.get(s)) for s in req_g_syms)
        if gs["s11"] is None and (new_month or not gk.get("initialized")):
            g_note = "S11 inputs missing/stale (" + ", ".join(gs["stale"]) + "): Golden holds"
            problems.append(g_note)
        elif not golden_ok:
            g_note = "missing live Golden ETF quote: Golden holds"
            problems.append(g_note)
        elif not gk.get("initialized"):
            st = tuple(gs["s11"]["weights"])
            tgt = R.golden_initial(self.c.golden_weight * nav, st, self.c.tq_weight)
            g_targets = dict(zip(R.GOLDEN_SYMBOLS, tgt))
            g_event, forced = "initial", R.GOLDEN_SYMBOLS
            golden_new.update(initialized=True, state=list(st), pending=False, month=month, year=year,
                              b_cash=round(float(g_targets["SGOV"]), 2) if sgov_cash_mode else 0.0)
        else:
            new_state = tuple(gs["s11"]["weights"]) if new_month else state
            res = R.golden_step(T, I, G, B, state, bool(gk.get("pending")), new_state, new_year,
                                gs["qqq_up"], gs["qqq_up103"], self.c.tq_weight, self.c.tq_cap, self.c.reload_mode)
            g_event = res["event"]
            T2, I2, G2, B2 = res["T"], res["I"], res["G"], res["B"]
            cc_on = bool(getattr(self.c, "cc_enabled", False))
            cc_init_needed = cc_on and not (self.journal.get_json("cc", {}) or {}).get("initialized")
            rescale_now = (q_end or cc_init_needed or bool(gk.get("pending_rescale"))) if cc_on else new_month
            if rescale_now:
                T2, I2, G2, B2 = R.golden_rescale(T2, I2, G2, B2, self.c.golden_weight * nav, res["state"],
                                                  proportional=cc_on)
            if g_event or rescale_now:
                g_targets = dict(zip(R.GOLDEN_SYMBOLS, (T2, I2, G2, B2)))
                forced = R.GOLDEN_SYMBOLS
            golden_new.update(state=list(res["state"]), pending=res["pending"], month=month, year=year,
                              pending_rescale=False,
                              b_cash=round(float(B2), 2) if sgov_cash_mode else 0.0)
        g_total = sum(g_targets.values())
        if sgov_cash_mode:
            g_targets["SGOV"] = 0.0
            if g_vals_etf["SGOV"] > 0 and "SGOV" not in forced:
                forced = tuple(forced) + ("SGOV",)
        payload["golden"] = {
            "event": g_event, "note": g_note, "new_month": new_month, "new_year": new_year,
            "state": golden_new.get("state"), "pending": golden_new.get("pending", False), "s11": gs["s11"],
            "qqq_up": gs["qqq_up"], "qqq_up103": gs["qqq_up103"], "qqq_last": gs["qqq_last"], "qqq_sma": gs["qqq_sma"],
            "stale": gs["stale"], "values": g_vals, "targets": g_targets, "b_cash": golden_new.get("b_cash", 0.0),
            "tq_share": (T / sum(g_vals.values())) if sum(g_vals.values()) > 0 else None, "tq_cap": self.c.tq_cap}
        # ---- Coffee-Can 6/18 (optional equity sleeve, rebalanced at quarter-ends)
        cc_shares = {s: sh for s, sh in self.journal.shares().items() if R.SLEEVE_OF.get(s, "cc") == "cc" and sh > 0}
        cc_vals = {s: led["values"].get(s, 0.0) for s in cc_shares}
        cc_targets: dict[str, float] = dict(cc_vals)
        cc_forced: tuple = ()
        cc_kv = self.journal.get_json("cc", {}) or {}
        cc_new = dict(cc_kv)
        if bool(getattr(self.c, "cc_enabled", False)):
            cc_event, cc_note = None, ""
            if not cc_kv.get("initialized") or q_end:
                metrics, use_fund, cc_why = await self._cc_candidates(day)
                if not metrics:
                    cc_note = (f"Coffee-Can holds, no rebalance: {cc_why}" if cc_why
                               else "Coffee-Can candidate metrics unavailable: holding")
                    problems.append(cc_note)
                else:
                    rk = R.cc_rank_candidates(metrics, set(cc_shares), use_fund=use_fund,
                                              keep_sma_mult=float(getattr(self.c, "cc_keep_sma_mult", 0.95)))
                    plan = R.cc_plan_targets(
                        cc_vals, rk["ranks"], rk["eligible_ordered"], rk["above_keep_sma"],
                        float(self.c.cc_weight) * nav, top_n=int(self.c.cc_top_n), keep_n=int(self.c.cc_keep_n),
                        max_name_pct=float(self.c.cc_max_name_pct), nav=nav,
                        prev_sleeve_cash=float(cc_kv.get("sleeve_cash", 0.0) or 0.0))
                    cc_targets = plan["targets"]
                    cc_event = "initial" if not cc_kv.get("initialized") else "quarter_rebal"
                    cc_forced = tuple(cc_targets.keys())
                    need_q = [s for s in cc_targets if s not in live]
                    if need_q:
                        extra_q = await self._quotes(need_q)
                        for s, v in extra_q.items():
                            q[s] = v
                            if _f(v.get("price")):
                                live[s] = v["price"]
                                payload["quotes"][s] = {k: v.get(k) for k in ("bid", "ask", "last", "price")}
                    by_m = {m["symbol"]: m["close"] for m in metrics if _f(m.get("close"))}
                    for s in cc_targets:
                        if s not in live and s in by_m:
                            px = by_m[s]
                            live[s] = px
                            q.setdefault(s, {"bid": px, "ask": px, "last": px, "price": px})
                            payload["quotes"][s] = {k: q[s].get(k) for k in ("bid", "ask", "last", "price")}
                    cc_new.update(initialized=True, last_rebal=day, sleeve_cash=plan["sleeve_cash"],
                                  kept=plan["kept"], dropped=plan["dropped"], added=plan["added"],
                                  targets=cc_targets)
            elif cc_kv.get("pending_targets"):
                pend_raw = dict(cc_kv.get("pending_targets") or {})
                retries = int(cc_kv.get("pending_retries", 0) or 0)
                if retries >= 5:
                    cc_note = f"Coffee-Can pending BUYs abandoned after {retries} retries: {', '.join(sorted(pend_raw))}"
                    problems.append(cc_note)
                    cc_new.pop("pending_targets", None)
                    cc_new.pop("pending_retries", None)
                else:
                    pend = {s: float(v) for s, v in pend_raw.items()
                            if _f(v) and float(v) > 0 and cc_vals.get(s, 0.0) < float(v)}
                    if pend:
                        cc_budget = max(0.0, float(self.c.cc_weight) * nav)
                        held_other = sum(v for s, v in cc_vals.items() if s not in pend)
                        avail_pend = max(0.0, cc_budget - held_other)
                        pend_sum = sum(pend.values())
                        if pend_sum > avail_pend > 0:
                            sc = avail_pend / pend_sum
                            pend = {s: v * sc for s, v in pend.items()}
                        for s, v in pend.items():
                            cc_targets[s] = max(cc_vals.get(s, 0.0), v)
                        cc_event = "pending_retry"
                        cc_forced = tuple(sorted(pend.keys()))
                        need_q = [s for s in pend if s not in live]
                        if need_q:
                            extra_q = await self._quotes(need_q)
                            for s, v in extra_q.items():
                                q[s] = v
                                if _f(v.get("price")):
                                    live[s] = v["price"]
                                    payload["quotes"][s] = {k: v.get(k) for k in ("bid", "ask", "last", "price")}
                        cc_new["pending_retries"] = retries + 1
                    else:
                        cc_new.pop("pending_targets", None)
                        cc_new.pop("pending_retries", None)
            payload["cc"] = {"enabled": True, "quarter_end": q_end, "event": cc_event, "note": cc_note,
                             "values": cc_vals, "targets": cc_targets, "kept": cc_new.get("kept", []),
                             "dropped": cc_new.get("dropped", []), "added": cc_new.get("added", [])}
        # ---- 3-Pillar
        prev_days, x = [], today
        for _ in range(9):
            x = self.broker.prev_trading_day(x)
            prev_days.insert(0, _iso(x))
        dose = float(getattr(self.c, "threep_dose", 0.0) or 0.0)
        p3_on = bool(getattr(self.c, "p3_enabled", True))
        svix_cap = float(getattr(self.c, "svix_max_pct", 0.0) or 0.0)
        if dose > 0 and p3_on and svix_cap <= 0.0:
            log.warning("combo: threep_dose=%.2f with svix_max_pct=0 means UNCAPPED SVIX (%.1f%% NAV); "
                        "set p3_enabled=false to disable SVIX", dose, 0.5 * 7.6 * 0.24 * dose * 100.0)
        tp = R.threep_evaluate(prev_day, self._prev_month_end(today), cal["tdm"], cal["td_rem"], cal["dow"], live,
                               hist, 1.0, 1.0, self.c.p3_weight, prev_days, dose=dose, svix_max_pct=svix_cap,
                               p3_enabled=p3_on)
        sleeve = nav if dose > 0 else self.c.threep_weight * nav
        p_targets = {s: tp["weights"][s] * sleeve for s in R.THREEP_SYMBOLS}
        for s in R.THREEP_SYMBOLS:
            if p_targets[s] > 0 and not _f(live.get(s)):
                problems.append(f"{s}: no live quote -> pillar flat")
                p_targets[s] = 0.0
        for k in ("P1", "P2", "P3"):
            tp[k]["target"] = {"P1": p_targets.get(tp["P1"].get("hold") or "", 0.0), "P2": p_targets["UGL"],
                               "P3": p_targets["SVIX"]}[k]
            if "missing" in str(tp[k].get("reason", "")):
                problems.append(f"{k}: {tp[k]['reason']}")
        payload["pillars"] = tp
        # ---- PCS (decide before Reg-T so a real spread's risk is counted)
        pcs_info = await self._pcs_decide(day, today, hist, q, g_total, nav)
        payload["pcs"] = pcs_info
        pcs_risk = pcs_info.get("real_risk_usd", 0.0) if self.pcs_real else 0.0
        # ---- Reg-T + orders (re-plannable if a pre-trade whatIf blocks a 3-Pillar BUY before Phase-1 trims)
        all_syms = list(R.ALL_SYMBOLS) + sorted(s for s in (set(cc_shares) | set(cc_targets)) if s not in R.ALL_SYMBOLS)
        cur = {s: self.journal.shares().get(s, 0.0) for s in all_syms}

        def _build_plan(cur_p_targets: dict):
            t_all = dict(g_targets)
            t_all.update(cc_targets)
            t_all.update(cur_p_targets)
            rg_ = R.regt_scale_3p(t_all, nav, self.c.regt_max_util, pcs_risk)
            t_scaled = rg_["targets"]
            raw_orders = R.plan_orders(cur, live, t_scaled, nav, self.c.min_trade_usd, self.c.drift_band_pct,
                                       tuple(forced) + tuple(cc_forced))
            grd, sp_probs = [], []
            for o in raw_orders:
                qs = q.get(o["symbol"], {})
                sp = R.spread_bps(qs.get("bid"), qs.get("ask"))
                if sp is None or sp > self.c.max_spread_bps:
                    o["skipped"] = f"spread {'n/a' if sp is None else f'{sp:.0f} bps'} > {self.c.max_spread_bps:.0f} bps"
                    sp_probs.append(f"{o['symbol']}: {o['skipped']}, order skipped")
                grd.append(o)
            return rg_, t_scaled, grd, sp_probs

        rg, targets, guarded, spread_probs = _build_plan(p_targets)
        active_orders = [o for o in guarded if not o.get("skipped")]

        # ---- Free ZAB intraday margin BEFORE pre-trade whatIf and Combo execution (15:46 ET)
        if not self.paused and self.trading_enabled and self.zab_peer is not None:
            active_buys = [o for o in active_orders if o["action"] == "BUY"]
            if active_buys:
                exit_sells = [o for o in active_orders if o["action"] == "SELL" and o["reason"] == "exit"]
                need_init = max(0.0, sum(o["qty"] * o["price"] * self._init_rate(o["symbol"]) for o in active_buys)
                                - sum(o["qty"] * o["price"] * self._init_rate(o["symbol"]) for o in exit_sells))
                need_maint = max(0.0, sum(o["qty"] * o["price"] * self._maint_rate(o["symbol"]) for o in active_buys)
                                 - sum(o["qty"] * o["price"] * self._maint_rate(o["symbol"]) for o in exit_sells))
                if need_init > 0 or need_maint > 0:
                    try:
                        trimmed_z = await self.zab_peer.release_for_combo(
                            day, need_init, need_maint, symbols=",".join(o["symbol"] for o in active_buys)
                        )
                        if trimmed_z > 0:
                            self._log("info", "funds",
                                      f"ZAB released {trimmed_z} sh before Combo BUYs ({','.join(o['symbol'] for o in active_buys)})")
                    except Exception as exc:
                        log.warning("combo: ZAB margin release failed: %s", type(exc).__name__)

        # ---- Pre-check 3-Pillar BUYs before executing Phase-1 crowding trims (prevents selling TMV/UGL for a blocked BUY)
        if not self.paused and self.trading_enabled and hasattr(self.broker, "preview_buy_margin"):
            tp_buys = [o for o in active_orders if o["sleeve"] == "3p" and o["action"] == "BUY"]
            tp_trims = [o for o in active_orders if o["sleeve"] == "3p" and o["action"] == "SELL" and o["reason"] != "exit"]
            if tp_buys and tp_trims:
                sells_all = [o for o in active_orders if o["action"] == "SELL"]
                sell_init_credit = sum(o["qty"] * o["price"] * R.REGT_RATE.get(o["symbol"], 0.5) for o in sells_all)
                sell_maint_credit = sum(o["qty"] * o["price"] * self._maint_rate(o["symbol"]) for o in sells_all)
                blocked_3p: dict[str, str] = {}
                for o in tp_buys:
                    lim = self._limit(o, q.get(o["symbol"], {}))
                    ref = order_ref(o["sleeve"], o["symbol"])
                    try:
                        wm = await self.broker.preview_buy_margin(o["symbol"], int(o["qty"]), lim, ref)
                    except Exception as exc:
                        wm = {"ok": False, "scale": 0.0, "init_pct": None, "reason": f"preview error: {type(exc).__name__}"}
                    why = self._blocked_buy_reason(o, wm, sell_init_credit, sell_maint_credit)
                    if why:
                        blocked_3p[o["symbol"]] = why
                if blocked_3p:
                    for sym, why in blocked_3p.items():
                        p_targets[sym] = 0.0
                        msg = f"{sym}: pre-trade whatIf blocked ({why}) -> skipped before trimming other 3P legs"
                        problems.append(msg)
                        self._log("warn", "funds", msg)
                    for k in ("P1", "P2", "P3"):
                        tp[k]["target"] = {"P1": p_targets.get(tp["P1"].get("hold") or "", 0.0), "P2": p_targets["UGL"],
                                           "P3": p_targets["SVIX"]}[k]
                    payload["whatif_blocked"] = blocked_3p
                    rg, targets, guarded, spread_probs = _build_plan(p_targets)
                    active_orders = [o for o in guarded if not o.get("skipped")]

        problems.extend(spread_probs)
        payload["regt"] = {k: rg[k] for k in ("scale", "req_before", "req_after", "util_after")}
        if rg["scale"] < 1.0:
            self._log("warn", "regt", f"Reg-T guard: 3-Pillar targets scaled x{rg['scale']:.2f} "
                                      f"(req {rg['req_before']:,.0f} > {self.c.regt_max_util:.0%} of NAV)")
        payload["targets"] = targets
        payload["orders_planned"] = guarded
        executed = {"sent": 0, "filled": 0, "skipped": sum(1 for o in guarded if o.get("skipped")), "failed_symbols": []}
        if self.paused:
            payload["note"] = "paused: signals only, no orders"
        else:
            executed = await self._execute(day, active_orders, q, executed)
            failed_set = set(executed.get("failed_symbols") or ())
            # Golden state advances only when Golden orders actually succeeded (otherwise retry next session)
            golden_planned = [o for o in guarded if o["sleeve"] == "golden"]
            golden_failed = sorted({o["symbol"] for o in golden_planned
                                    if o.get("skipped") or o["symbol"] in failed_set})
            if golden_failed and (g_event or (not gk.get("initialized")) or bool(payload["golden"].get("new_month"))
                                  or bool(payload["golden"].get("new_year")) or q_end or bool(gk.get("pending_rescale"))):
                gk_hold = dict(gk)
                if q_end or bool(gk.get("pending_rescale")):
                    gk_hold["pending_rescale"] = True
                self.journal.set_json("golden", gk_hold)
                payload["golden"]["incomplete"] = True
                problems.append(f"Golden orders incomplete ({', '.join(golden_failed)}): state held for retry next session")
            else:
                self.journal.set_json("golden", golden_new)
            # Coffee-Can carries forward any blocked/unfilled BUYs so quarter-end failures never sit in cash for 3 months
            if bool(getattr(self.c, "cc_enabled", False)):
                cc_buy_planned = [o for o in guarded if o["sleeve"] == "cc" and o["action"] == "BUY"]
                cc_failed = {o["symbol"]: round(float(targets.get(o["symbol"], 0.0)), 2)
                             for o in cc_buy_planned
                             if (o.get("skipped") or o["symbol"] in failed_set) and float(targets.get(o["symbol"], 0.0)) > 0}
                for sym_f in cc_forced:
                    tgt_f = float(targets.get(sym_f, 0.0))
                    if tgt_f > cc_vals.get(sym_f, 0.0) and not _f(live.get(sym_f)):
                        cc_failed[sym_f] = round(tgt_f, 2)
                if cc_failed:
                    cc_new["pending_targets"] = cc_failed
                    if cc_event != "pending_retry":
                        cc_new["pending_retries"] = 0
                    problems.append(f"Coffee-Can BUYs incomplete ({', '.join(sorted(cc_failed))}): queued for retry next session")
                else:
                    cc_new.pop("pending_targets", None)
                    cc_new.pop("pending_retries", None)
                self.journal.set_json("cc", cc_new)
        payload["executed"] = executed
        payload["problems"] = problems
        self.journal.set_json("marks", {**(self.journal.get_json("marks", {}) or {}), **live})
        self.journal.record_signals(day, payload)
        for msg in problems:
            self._log("warn", "check", msg)
        if problems:
            await self.notifier.send("Golden+3P: check", "\n".join(problems[:8]), "high")
        p1 = tp["P1"].get("hold") or "-"
        p3_txt = "SVIX" if tp["P3"]["on"] else ("off" if not p3_on else "-")
        text = (f"session {cal['t_next']}: P1 {p1}, P2 {'UGL' if tp['P2']['on'] else '-'}, "
                f"P3 {p3_txt}; Golden {g_event or 'hold'}; "
                f"{executed['sent']} orders ({executed['filled']} filled)" + (" [PAUSED]" if self.paused else ""))
        self._log("info", "decision", text)
        return {"orders": executed["sent"], "filled": executed["filled"], "golden": g_event,
                "p1": tp["P1"].get("hold"), "p2": tp["P2"]["on"], "p3": tp["P3"]["on"], "nav": round(nav, 2)}

    @staticmethod
    def _init_rate(symbol: str) -> float:
        if symbol in ("TQQQ", "SQQQ", "TMF", "TMV"):
            return 0.7875
        if symbol == "UGL":
            return 0.525
        return float(R.REGT_RATE.get(symbol, 0.50))

    @staticmethod
    def _maint_rate(symbol: str) -> float:
        if symbol in ("TQQQ", "SQQQ", "TMF", "TMV"):
            return 0.75
        if symbol in ("UGL", "SVIX", "SVXY"):
            return 0.50
        if symbol in ("IEF", "GLD", "SGOV"):
            return 0.25
        return 0.30

    def _blocked_buy_reason(self, order: dict, wm: dict, sell_init_credit: float, sell_maint_credit: float) -> str:
        """Return a non-empty reason when a previewed BUY will still be zeroed out even after planned SELLs fill."""
        if wm.get("ok"):
            return ""
        if wm.get("ibkr_block") or wm.get("init_pct") is None:
            return str(wm.get("reason") or "whatIf unavailable")
        qty = int(order.get("qty") or 0)
        scale = float(wm.get("scale") or 0.0)
        d_init = float(wm.get("d_init") or 0.0)
        if d_init <= 1e-6:
            # Non-additive margin floor (e.g. concentrated short): selling ETFs frees $0 of InitMarginReq.
            return str(wm.get("reason") or "margin floor blocked") if int(math.floor(qty * scale)) <= 0 else ""
        eq = float(wm.get("effective_eq") or 0.0)
        ia = wm.get("init_after")
        ma = wm.get("maint_after")
        d_maint = float(wm.get("d_maint") or 0.0)
        proj_scale = 1.0
        if eq > 0 and _f(ia):
            max_i = float(getattr(self.cfg, "whatif_max_init_pct", 0.85)) * eq
            post_i = float(ia) - max(0.0, float(sell_init_credit))
            if post_i > max_i:
                base_post_i = max(0.0, post_i - d_init)
                proj_scale = min(proj_scale, max(0.0, (max_i - base_post_i) / d_init))
        if eq > 0 and _f(ma) and d_maint > 0:
            max_m = float(getattr(self.cfg, "whatif_max_maint_pct", 0.80)) * eq
            post_m = float(ma) - max(0.0, float(sell_maint_credit))
            if post_m > max_m:
                base_post_m = max(0.0, post_m - d_maint)
                proj_scale = min(proj_scale, max(0.0, (max_m - base_post_m) / d_maint))
        if int(math.floor(qty * proj_scale)) <= 0:
            return str(wm.get("reason") or "whatIf margin blocked even after trims")
        return ""

    # ------------------------------------------------------------------------------------------------ execution
    async def _execute(self, day: str, orders: list, q: dict, executed: dict) -> dict:
        executed.setdefault("failed_symbols", [])
        sells = [o for o in orders if o["action"] == "SELL"]
        buys = [o for o in orders if o["action"] == "BUY"]
        if not self.trading_enabled:
            for o in sells + buys:
                self._virtual_fill(day, o, q)
                executed["sent"] += 1
                executed["filled"] += 1
            return executed
        # real: phase 1 SELLs, wait, phase 2 BUYs clamped so the initial margin they need fits AvailableFunds - buffer
        executed = await self._send_phase(day, sells, q, executed)
        if buys:
            try:
                funds = await self.broker.account_funds()
            except Exception as exc:
                funds = {}
                self._log("warn", "funds", f"account funds unavailable ({type(exc).__name__}): BUYs skipped")
            avail, nlv = funds.get("AvailableFunds"), funds.get("NetLiquidation")
            if not (_f(avail) and _f(nlv)):
                self._log("warn", "funds", "AvailableFunds/NetLiquidation unknown: BUYs skipped")
                executed["failed_symbols"] = sorted(set(executed["failed_symbols"]) | {o["symbol"] for o in buys})
                return executed
            eff_avail = float(avail)
            for k in ("LookAheadAvailableFunds", "SMA"):
                v = funds.get(k)
                if _f(v):
                    eff_avail = min(eff_avail, float(v))
            budget = eff_avail - self.c.account_buffer_pct * nlv
            buys2, f = R.clamp_buys(buys, budget, R.REGT_RATE)
            if f < 1.0:
                self._log("warn", "funds", f"BUYs scaled x{f:.2f}: their initial margin must fit AvailableFunds/EOD-RegT - "
                                           f"{self.c.account_buffer_pct:.0%} NLV buffer (budget ${budget:,.0f})")
                kept_qty = {o["symbol"]: int(o["qty"]) for o in buys2}
                clamped_out = {o["symbol"] for o in buys if kept_qty.get(o["symbol"], 0) < int(o["qty"])}
                executed["failed_symbols"] = sorted(set(executed["failed_symbols"]) | clamped_out)
            executed = await self._send_phase(day, buys2, q, executed)
        return executed

    def _limit(self, o: dict, qs: dict) -> float:
        slip = self.c.limit_slip_bps / 1e4
        if o["action"] == "BUY":
            ref = qs.get("ask") or o["price"]
            return ref * (1 + slip)
        ref = qs.get("bid") or o["price"]
        return ref * (1 - slip)

    async def _send_phase(self, day: str, orders: list, q: dict, executed: dict) -> dict:
        sent = []
        if orders and not self.journal.get("real_since", ""):
            self.journal.set("real_since", day)   # account NLV includes combo P&L from here (see compare())
        for o in orders:
            ref = order_ref(o["sleeve"], o["symbol"])
            lim = self._limit(o, q.get(o["symbol"], {}))
            oid = self.journal.record_order(day, o["symbol"], o["sleeve"], o["action"], o["qty"], lim, ref, "real",
                                            "sending", reason=o["reason"])
            try:
                bid = await self.broker.place_limit(o["symbol"], o["action"], int(o["qty"]), lim, ref)
            except Exception as exc:
                self.journal.update_order(oid, status="error", note=f"{type(exc).__name__}: {exc}"[:200])
                self._log("error", "order", f"{o['action']} {o['qty']} {o['symbol']} failed: {type(exc).__name__}")
                executed["failed_symbols"] = sorted(set(executed.get("failed_symbols") or ()) | {o["symbol"]})
                continue
            self.journal.update_order(oid, status="submitted", broker_id=bid)
            sent.append((oid, bid, o))
            executed["sent"] += 1
        deadline = time.monotonic() + self.order_timeout_s
        pending = list(sent)
        while pending and time.monotonic() < deadline:
            still = []
            for oid, bid, o in pending:
                st = await self.broker.order_status(bid)
                if st["status"] in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                    self.journal.update_order(oid, status=st["status"])
                    if st["status"] == "Filled":
                        executed["filled"] += 1
                        filled_qty = float(st.get("filled") or 0.0)
                        if filled_qty > 0 and filled_qty + 1e-6 < int(o["qty"]):
                            executed["failed_symbols"] = sorted(set(executed.get("failed_symbols") or ()) | {o["symbol"]})
                    else:
                        executed["failed_symbols"] = sorted(set(executed.get("failed_symbols") or ()) | {o["symbol"]})
                else:
                    still.append((oid, bid, o))
            pending = still
            if pending:
                await asyncio.sleep(self.ORDER_POLL_S)
        for oid, bid, o in pending:
            try:
                await self.broker.cancel_order(bid)
            except Exception:
                pass
            st = await self.broker.order_status(bid)
            self.journal.update_order(oid, status="timeout-cancelled", note=f"filled {st.get('filled', 0):g}")
            self._log("warn", "order", f"{o['action']} {o['symbol']} not filled in {self.order_timeout_s:.0f}s: "
                                       f"cancelled (filled {st.get('filled', 0):g})")
            if float(st.get("filled") or 0.0) + 1e-6 < int(o["qty"]):
                executed["failed_symbols"] = sorted(set(executed.get("failed_symbols") or ()) | {o["symbol"]})
        await self._sync_fills(day)
        return executed

    def _virtual_fill(self, day: str, o: dict, q: dict) -> None:
        qs = q.get(o["symbol"], {})
        slip = self.c.slip_bps / 1e4
        if o["action"] == "BUY":
            px = (qs.get("ask") or o["price"]) * (1 + slip)
        else:
            px = (qs.get("bid") or o["price"]) * (1 - slip)
        ref = order_ref(o["sleeve"], o["symbol"])
        oid = self.journal.record_order(day, o["symbol"], o["sleeve"], o["action"], o["qty"], px, ref, "virtual",
                                        "Filled", reason=o["reason"])
        self.journal.book_fill(f"v{oid}", day, o["symbol"], o["sleeve"], o["action"], o["qty"], px, 0.0, "virtual", ref)

    async def _sync_fills(self, day: str) -> int:
        """Book real cb-* ETF fills (combo-golden / combo-3p roles) into the combo ledger, once each."""
        n = 0
        try:
            fills = await self.broker.combo_fills_today()
        except Exception as exc:
            log.warning("combo fills: %s", type(exc).__name__)
            return 0
        for f in fills:
            if not f.role.startswith("combo-") or f.role == "combo-pcs":
                continue          # PCS legs are accounted in the pcs table, not as ETF positions
            if self.journal.fill_seen(f.exec_id):
                if f.commission:
                    self.journal.set_fill_commission(f.exec_id, f.commission)
                continue
            sleeve = f.role.split("-", 1)[1]
            if self.journal.book_fill(f.exec_id, f.day or day, f.symbol, sleeve, f.side, f.shares, f.price,
                                      f.commission or 0.0, "real", f"cb-{sleeve}-{f.symbol}"):
                n += 1
        return n

    # ------------------------------------------------------------------------------------------------ PCS
    def _spot(self, q: dict):
        x = (q.get("XSP") or {}).get("price")
        if _f(x) and x > 0:
            return x, "XSP"
        s = (q.get("SPX") or {}).get("price")
        if _f(s) and s > 0:
            return s / 10.0, "SPX/10"
        return None, ""

    async def _pcs_decide(self, day: str, today: date, hist: dict, q: dict, golden_value: float, nav: float) -> dict:
        info = {"enabled": bool(self.c.pcs_enabled), "trade": bool(self.c.pcs_trade), "threshold": self.c.pcs_vix_threshold}
        open_rows = self.journal.pcs_rows(status="open")
        info["open"] = open_rows[:1]
        vix_hist = hist.get("VIX") or []
        vix_prev = vix_hist[-1][1] if vix_hist and vix_hist[-1][0] == _iso(self.broker.prev_trading_day(today)) else None
        info["vix_prev_close"] = vix_prev
        info["vix_live"] = (q.get("VIX") or {}).get("price")
        if not self.c.pcs_enabled:
            info["action"] = "off"
            return info
        if open_rows:
            info["action"] = "hold (spread open)"
            return info
        if vix_prev is None:
            info["action"] = "skip: VIX prior close missing"
            return info
        if vix_prev < self.c.pcs_vix_threshold:
            info["action"] = f"no entry: VIX close {vix_prev:.2f} < {self.c.pcs_vix_threshold:.0f}"
            return info
        S, src = self._spot(q)
        vix_now = info["vix_live"] if _f(info["vix_live"]) else vix_prev
        if S is None:
            info["action"] = "skip: no XSP/SPX quote"
            self._log("warn", "pcs", "PCS trigger but no XSP/SPX quote: not opened")
            return info
        expiry, exp_src = None, "synthetic"
        chain = None
        try:
            chain = await self.broker.xsp_chain()
            expiry = R.choose_expiry(today, chain.get("expirations") or []) if chain else None
            if expiry:
                exp_src = "chain"
        except Exception:
            chain = None
        if expiry is None:
            expiry = R.synthetic_expiry(today, self.broker.is_trading_day)
        T = (expiry - today).days / 365.0
        plan = R.pcs_plan(S, vix_now, T, r=self.c.pcs_rate)
        if chain and chain.get("strikes"):
            ks_ = min(chain["strikes"], key=lambda k: abs(k - plan["ks"]))
            kl_ = min([k for k in chain["strikes"] if k < ks_] or [ks_ - 1.0], key=lambda k: abs(k - plan["kl"]))
            if (ks_, kl_) != (plan["ks"], plan["kl"]):
                credit = (R.pcs_spread_value(S, ks_, kl_, T, self.c.pcs_rate, 0.013, vix_now)) * 0.98
                plan.update(ks=ks_, kl=kl_, width=ks_ - kl_, credit=credit, risk_per_unit=ks_ - kl_ - credit)
        budget = self.c.pcs_risk_pct * golden_value
        n = R.pcs_contracts(budget, plan["width"], plan["credit"])
        risk_usd = n * plan["risk_per_unit"] * R.XSP_MULTIPLIER
        info.update(plan={k: plan[k] for k in ("ks", "kl", "credit", "width", "risk_per_unit", "delta_short", "delta_long")},
                    spot=S, spot_source=src, vix_used=vix_now, expiry=_iso(expiry), expiry_source=exp_src,
                    budget=budget, contracts=n, risk_usd=risk_usd, risk_pct_nav=risk_usd / nav if nav > 0 else None)
        if n <= 0:
            info["action"] = (f"too small: budget ${budget:,.0f} < 1 contract "
                              f"(${plan['risk_per_unit'] * R.XSP_MULTIPLIER:,.0f} risk each)")
            self._log("info", "pcs", "PCS " + info["action"])
            return info
        if self.paused:
            info["action"] = "paused: spread not opened"
            return info
        real_credit = d_s = d_l = None
        if chain:
            try:
                quotes = await self.broker.xsp_put_quotes(expiry, [plan["ks"], plan["kl"]])
                qs_, ql_ = quotes.get(plan["ks"]) or {}, quotes.get(plan["kl"]) or {}
                if _f(qs_.get("mid")) and _f(ql_.get("mid")):
                    real_credit = qs_["mid"] - ql_["mid"]
                d_s, d_l = qs_.get("delta"), ql_.get("delta")
            except Exception:
                pass
        source = "virtual"
        credit = plan["credit"]
        if self.pcs_real:
            natural = None
            try:
                quotes = await self.broker.xsp_put_quotes(expiry, [plan["ks"], plan["kl"]])
                qs_, ql_ = quotes.get(plan["ks"]) or {}, quotes.get(plan["kl"]) or {}
                if _f(qs_.get("bid")) and _f(ql_.get("ask")):
                    natural = qs_["bid"] - ql_["ask"]
            except Exception:
                pass
            if real_credit is None or natural is None:
                info["action"] = "real PCS skipped: no XSP option quotes"
                self._log("warn", "pcs", info["action"])
                return info
            res = await self.broker.place_xsp_spread(expiry, plan["ks"], plan["kl"], n, real_credit, natural,
                                                     plan["width"])
            if res.get("status") != "Filled":
                info["action"] = f"real PCS not filled ({res.get('status')}: {res.get('reason', '')})"
                self._log("warn", "pcs", info["action"])
                return info
            source, credit = "real", float(res["credit"])
            self.journal.cash_flow(day, "pcs-credit", credit * R.XSP_MULTIPLIER * n,
                                   f"PCS {plan['ks']:g}/{plan['kl']:g} x{n} credit")
            info["real_risk_usd"] = n * (plan["width"] - credit) * R.XSP_MULTIPLIER
        pid = self.journal.open_pcs(day, _iso(expiry), source, n, plan["ks"], plan["kl"], credit, plan["width"],
                                    vix_now, S, n * (plan["width"] - credit) * R.XSP_MULTIPLIER, exp_src)
        if real_credit is not None or d_s is not None:
            self.journal.update_pcs(pid, real_credit=real_credit, real_delta_short=d_s, real_delta_long=d_l)
        info["action"] = f"opened {source} {n}x {plan['ks']:g}/{plan['kl']:g}P exp {_iso(expiry)}"
        self._log("info", "pcs", f"PCS {info['action']}, credit {credit:.2f}, risk ${info['risk_usd']:,.0f} "
                                 f"({(info['risk_pct_nav'] or 0):.1%} of NAV)")
        await self.notifier.send("Golden+3P PCS", info["action"])
        return info

    def _pcs_mark(self, day: str, q: dict) -> float:
        """Mark open spreads with the model (VIX + spot at the close); settle at expiry. Returns virtual P&L total."""
        today = date.fromisoformat(day)
        S, _ = self._spot(q)
        vix = (q.get("VIX") or {}).get("price")
        for p in self.journal.pcs_rows(status="open", limit=10):
            exp = date.fromisoformat(p["expiry"])
            mult = R.XSP_MULTIPLIER * p["contracts"]
            if S is None:
                continue
            if today >= exp:
                pay = R.pcs_payoff(S, p["k_short"], p["k_long"])
                pnl = (p["credit"] - pay) * mult
                self.journal.update_pcs(p["id"], status="closed", mark_value=pay, mark_day=day, pnl=pnl, settle_px=S,
                                        closed_day=day)
                if p["source"] == "real":
                    self.journal.cash_flow(day, "pcs-settle", -pay * mult, f"PCS {p['k_short']:g}/{p['k_long']:g} settle")
                self._log("info", "pcs", f"PCS {p['k_short']:g}/{p['k_long']:g} settled at {S:.2f}: P&L ${pnl:+,.0f}")
                continue
            if not _f(vix):
                continue
            T = (exp - today).days / 365.0
            val = R.pcs_spread_value(S, p["k_short"], p["k_long"], T, self.c.pcs_rate, 0.013, vix)
            self.journal.update_pcs(p["id"], mark_value=val, mark_day=day, pnl=(p["credit"] - val) * mult)
        return self.journal.pcs_virtual_pnl()

    # ------------------------------------------------------------------------------------------------ reconcile
    async def stage_reconcile(self, day: str) -> dict:
        self._ensure_capital(day)
        problems = []
        if self.trading_enabled:
            await self._sync_fills(day)
            try:
                acct = {p.symbol: p.shares for p in await self.broker.positions()}
            except Exception as exc:
                acct = None
                problems.append(f"account positions unavailable ({type(exc).__name__})")
            if acct is not None:
                zab_open = {}
                if self.zab_shares_fn is not None:
                    try:
                        zab_open = self.zab_shares_fn() or {}
                    except Exception:
                        zab_open = {}
                for s, sh in self.journal.shares().items():
                    real = max(0.0, acct.get(s, 0.0) - float(zab_open.get(s, 0) or 0.0))
                    if sh > real + 1e-6:
                        self.journal.clamp_position(s, real)
                        problems.append(f"{s}: ledger {sh:g} sh > account {real:g} sh -> ledger clamped")
        # interest on ledger cash (calendar days since the last accrual)
        last = self.journal.get("interest_day", "")
        cash = self.journal.cash()
        if last:
            days = (date.fromisoformat(day) - date.fromisoformat(last)).days
            if days > 0:
                rate = self.c.cash_rate_annual if cash >= 0 else self.c.margin_rate_annual
                amt = cash * rate * days / 365.0
                if amt:
                    self.journal.cash_flow(day, "interest", amt, f"{days}d at {rate:.2%} on ${cash:,.0f}")
        self.journal.set("interest_day", day)
        q = await self._quotes()
        marks = {}
        for s, v in q.items():
            px = v.get("last") if _f(v.get("last")) else v.get("price")
            if _f(px):
                marks[s] = px
        pcs_pnl = self._pcs_mark(day, {s: {"price": marks.get(s)} for s in marks})
        led = self._ledger_value(marks)
        if led["missing"]:
            problems.append("no close for " + ", ".join(led["missing"]) + " (last mark used)")
        self.journal.set_json("marks", {**(self.journal.get_json("marks", {}) or {}), **marks})
        nav = led["nav"]
        self.journal.record_equity(day, nav, led["cash"], led["gross"], led["golden"], led["threep"], pcs_pnl,
                                   nav + pcs_pnl)
        for msg in problems:
            self._log("warn", "check", msg)
        if problems:
            await self.notifier.send("Golden+3P: check positions", "\n".join(problems), "high")
        eq = self.journal.equity(limit=2)
        day_pnl = nav - eq[-2]["nav"] if len(eq) >= 2 else nav - self.c.initial_capital
        shorts_txt = ""
        if self.shorts_journal is not None:
            try:
                se = self.shorts_journal.equity(limit=2)
                if len(se) >= 2:
                    shorts_txt = f"; shorts ledger day ${se[-1]['nlv'] - se[-2]['nlv']:+,.0f}"
            except Exception:
                shorts_txt = ""
        text = (f"combo NAV ${nav:,.0f} (day ${day_pnl:+,.0f}), incl. virtual PCS ${nav + pcs_pnl:,.0f}; "
                f"gross {led['gross'] / nav if nav else 0:.2f}x{shorts_txt}")
        self._log("info", "summary", text)
        await self.notifier.send("Golden+3P daily summary", text)
        self.problem = "; ".join(problems)
        return {"nav": round(nav, 2), "day_pnl": round(day_pnl, 2), "pcs_pnl": round(pcs_pnl, 2)}

    # ------------------------------------------------------------------------------------------------ loop
    def _schedule(self, d: date) -> list:
        close = self.broker.close_time(d)
        dec = close - timedelta(minutes=self.c.decision_minutes_before_close)
        rec = close + timedelta(minutes=self.c.reconcile_minutes_after_close)
        return [("decision", dec, close - timedelta(minutes=2)), ("reconcile", rec, close + timedelta(hours=4))]

    def next_action(self) -> dict:
        now = self.broker.now()
        d = now.date()
        for _ in range(10):
            if self.broker.is_trading_day(d):
                for stage, start, end in self._schedule(d):
                    if now <= end and not self._done(stage, _iso(d)):
                        return {"stage": stage, "at": start.isoformat(timespec="minutes")}
            d = d + timedelta(days=1)
        return {"stage": None, "at": None}

    async def tick(self) -> list:
        """Run every stage that is due now (used by the loop and by tests with a simulated clock)."""
        ran = []
        now = self.broker.now()
        d = now.date()
        if not self.broker.is_trading_day(d):
            return ran
        day = _iso(d)
        for stage, start, end in self._schedule(d):
            if start <= now <= end and not self._done(stage, day):
                async with self.lock:
                    t0 = time.monotonic()
                    try:
                        res = await getattr(self, f"stage_{stage}")(day)
                    except Exception as exc:
                        self._mark(stage, day)       # never retried: no double orders
                        self._log("error", "stage", f"{stage} failed: {type(exc).__name__}: {exc}"[:240])
                        await self.notifier.send(f"Golden+3P {stage} failed", f"{type(exc).__name__}", "high")
                        continue
                    self._mark(stage, day)
                    self._log("info", "stage", f"{stage}: {res} ({time.monotonic() - t0:.0f}s)")
                    self.journal.set(f"last:{stage}", json.dumps({"day": day, "result": res}, default=str))
                ran.append(stage)
        return ran

    async def run(self) -> None:
        if not self.c.enabled or self.cfg.mode == "demo":
            self.state = "off"
            await self._stop.wait()      # never finish early: main.py stops everything when one task ends
            return
        backoff = 5
        while not self._stop.is_set():
            try:
                if not self.broker.is_connected():
                    self.state = "connecting"
                    await self.broker.connect()
                    self._log("info", "connection", f"Golden+3P connected to TWS (client {self.broker.client_id})")
                    backoff = 5
                self._ensure_capital(self.broker.today().isoformat())
                self.state = "running"
                await self.tick()
                await self._heartbeat(True)
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            except asyncio.TimeoutError:
                continue
            except (ConnectionError, OSError) as exc:
                self.state = "disconnected"
                self.problem = "cannot reach TWS"
                log.warning("combo connection: %s", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
            except Exception as exc:
                self.state = "error"
                self.problem = type(exc).__name__
                log.exception("combo loop error")
                self.journal.event("error", "service", f"Unexpected error: {type(exc).__name__}")
                await self.notifier.send("Golden+3P error", f"{type(exc).__name__}; retrying in a minute", "high")
                await asyncio.sleep(60)

    async def _heartbeat(self, ok: bool) -> None:
        if time.monotonic() - self._last_heartbeat >= HEARTBEAT_EVERY_S:
            self._last_heartbeat = time.monotonic()

    # ------------------------------------------------------------------------------------------------ controls
    async def pause(self) -> None:
        self.journal.set("paused", "1")
        self._log("info", "control", "Golden+3P paused: signals only, no orders")

    async def resume(self) -> None:
        self.journal.set("paused", "0")
        self._log("info", "control", "Golden+3P resumed")

    async def flatten(self) -> int:
        """Sell every combo ETF position now and pause (app 'Close all'). Real orders only in regular hours."""
        now = self.broker.now()
        d = now.date()
        n = 0
        async with self.lock:
            self.journal.set("paused", "1")
            shares = self.journal.shares()
            q = await self._quotes()
            orders = []
            for s, sh in shares.items():
                px = (q.get(s) or {}).get("price") or (self.journal.get_json("marks", {}) or {}).get(s)
                if sh > 0 and _f(px):
                    orders.append({"symbol": s, "sleeve": R.SLEEVE_OF.get(s, "cc"), "action": "SELL",
                                   "qty": int(sh), "price": px, "notional": sh * px, "reason": "flatten"})
            if self.trading_enabled:
                rth = self.broker.is_trading_day(d) and now.replace(hour=9, minute=30, second=0, microsecond=0) <= now \
                    < self.broker.close_time(d) - timedelta(minutes=1)
                if not rth:
                    self._log("warn", "control", "Golden+3P flatten outside regular hours: paused, no orders sent; "
                                                 "flatten again during market hours")
                    return 0
                res = await self._send_phase(_iso(d), orders, q, {"sent": 0, "filled": 0})
                n = res["sent"]
            else:
                for o in orders:
                    self._virtual_fill(_iso(d), o, q)
                    n += 1
        self._log("info", "control", f"Golden+3P flatten: {n} sell orders, combo paused")
        return n

    # ------------------------------------------------------------------------------------------------ views
    def status(self) -> dict:
        today = self.broker.today().isoformat()
        marks = self.journal.get_json("marks", {}) or {}
        led = self._ledger_value(marks)
        sig = self.journal.last_signals() or {}
        eq = self.journal.equity(limit=1)
        pcs_pnl = self.journal.pcs_virtual_pnl()
        targets = sig.get("targets") or {}
        positions = []
        held = self.journal.positions()
        cc_syms = sorted(s for s in (set(held) | set(targets)) if s not in R.ALL_SYMBOLS)
        for s in list(R.ALL_SYMBOLS) + cc_syms:
            p = held.get(s, {})
            positions.append({"symbol": s, "sleeve": R.SLEEVE_OF.get(s, "cc"), "shares": p.get("shares", 0.0),
                              "avg_cost": p.get("avg_cost"), "mark": marks.get(s), "value": led["values"].get(s, 0.0),
                              "target": targets.get(s)})
        return {
            "strategy": self.strategy_id, "strategy_name": self.strategy_name, "state": self.state,
            "problem": self.problem, "enabled": bool(self.c.enabled), "trading": self.trading_enabled,
            "trade_flag": bool(self.c.trade), "pcs_trade": bool(self.c.pcs_trade), "paused": self.paused,
            "mode": self.cfg.mode, "today": today, "connected": bool(self.broker.is_connected()),
            "client_id": getattr(self.broker, "client_id", None), "next_action": self.next_action(),
            "stages": {s: self._done(s, today) for s in STAGES},
            "ledger": {"nav": led["nav"], "cash": led["cash"], "gross": led["gross"], "golden": led["golden"],
                       "threep": led["threep"], "cc": led["cc"], "pcs_virtual_pnl": pcs_pnl,
                       "nav_incl_pcs": led["nav"] + pcs_pnl, "initial_capital": self.c.initial_capital,
                       "last_equity_day": eq[-1]["day"] if eq else None},
            "weights": {"golden": self.c.golden_weight, "threep": self.c.threep_weight,
                        "threep_dose": getattr(self.c, "threep_dose", 0.0),
                        "cc": self.c.cc_weight if getattr(self.c, "cc_enabled", False) else 0.0,
                        "tq": self.c.tq_weight, "tq_cap": self.c.tq_cap, "p3": self.c.p3_weight,
                        "regt_max_util": self.c.regt_max_util},
            "signals": {k: sig.get(k) for k in ("day", "session", "calendar", "pillars", "golden", "cc", "pcs", "regt",
                                               "problems", "note", "executed")},
            "positions": positions,
            "pcs_open": self.journal.pcs_rows(status="open", limit=5),
            "pcs_history": self.journal.pcs_rows(limit=10),
            "fills": self.journal.fills(limit=20),
            "orders": self.journal.orders(limit=20),
        }

    def equity_rows(self) -> list:
        return self.journal.equity()

    def compare(self) -> dict:
        """Shorts ledger (gap-short journal equity = account NLV, which includes Dux/ZAB) vs the combo ledger.
        Once the combo sends real orders into the same account, the account NLV also contains the combo's P&L;
        that part (combo standalone ETF-ledger NAV change since the day before the first real order) is backed out."""
        from .scoreboard import _combo_own_nav

        shorts = []
        if self.shorts_journal is not None:
            shorts = [(r["day"], r["nlv"]) for r in self.shorts_journal.equity(limit=100000)]
        rows = self.journal.equity()
        own = [
            (
                r["day"],
                _combo_own_nav(r, pcs_trade=True),
                _combo_own_nav(r, pcs_trade=bool(self.c.pcs_trade)),
            )
            for r in rows
        ]
        real_since = self.journal.get("real_since", "")
        if real_since and shorts and own:
            base_rows = [x for x in own if x[0] < real_since]
            base = base_rows[-1][1] if base_rows else float(self.c.initial_capital)
            navs = sorted((x[0], x[1]) for x in own)
            adj, i, cur = [], 0, None
            for d, v in sorted(shorts):
                while i < len(navs) and navs[i][0] <= d:
                    cur = navs[i][1]
                    i += 1
                adj.append((d, v - (cur - base) if d >= real_since and cur is not None else v))
            shorts = adj
        out = R.compare_curves(shorts, own)
        out["shorts_adjusted_from"] = real_since or None
        return out
