"""Put Ladder service: crash insurance next to the other modules (own clientId, own journal, shared $100k ledger).

Daily timeline (New York time; trigger / mark / sell times move with the close on half days):
  09:25            morning   settle expired batches (cash settlement at intrinsic), reconcile with IBKR positions
  10:00-15:30      buy       go-live day: two batches (one 25-44 days out, one 45-75); afterwards one batch on the
                             first trading day of each month, retried for `buy_retry_days` more days
  close - 40 min   trigger   15:20: for each batch not yet halved: near (spot <= 1.05 x strike) or rich
                             (mid >= 10 x cost and bid >= 5 x cost) -> sell half (a single contract is sold);
                             sales may work until close + 10 min (16:10)
  close - 10 min   mark      15:50: log each batch's value (mid) as % of NLV, check coverage

Orders are limit orders only, never before 10:00: start at mid, move 25% of the spread every 5 minutes, never
through the far side of the quote. Shadow mode (`puts.trade = false`, or the bot in shadow mode) sends nothing:
every pick, size and trigger is journaled and "filled" virtually at the far side of the quote, in its own state.

Margin: the puts count as spent cash only. Their market value is never added to equity in any margin gate (IBKR's
Reg-T margin equity excludes long option value), and the margin guard never trims them, except as a last resort:
with ZAB already flat and margin still over the line, `emergency_sale` sells puts, and only if their bid value is at
least `emergency_min_value_pct_nlv` of NLV.
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, datetime, timedelta

from . import market_calendar as mc
from . import put_rules as PR

log = logging.getLogger(__name__)

STAGES = ("morning", "buy", "trigger", "mark")
_DONE = ("Filled", "Cancelled", "ApiCancelled", "Inactive")


def _f(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class PutService:
    strategy_id = "puts"
    strategy_name = "Put Ladder: ~2x NLV of S&P puts 30% below the market (crash insurance)"

    def __init__(self, cfg, broker, journal, notifier, stack_fn=None):
        self.cfg = cfg
        self.p = cfg.puts
        self.broker = broker
        self.journal = journal
        self.notifier = notifier
        self.stack_fn = stack_fn        # async () -> {"nlv", "init_margin", "maint_margin"} of the unified ledger
        self.lock = asyncio.Lock()
        self.state_name = "starting"
        self.problem = ""
        self._stop = asyncio.Event()
        self._sleep = asyncio.sleep
        self._next_try: dict = {}
        self._fails: dict = {}
        self._emergency_task = None

    # ------------------------------------------------------------------------------------------------ helpers
    @property
    def trading_enabled(self) -> bool:
        return bool(self.p.trade) and self.cfg.mode in ("paper", "live")

    @property
    def kind(self) -> str:
        return "live" if self.trading_enabled else "virtual"

    @property
    def paused(self) -> bool:
        return self.journal.get("paused", "0") == "1"

    def stop(self) -> None:
        self._stop.set()

    def _log(self, level: str, kind: str, message: str) -> None:
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(message)
        self.journal.event(level, kind, message)

    async def _alert(self, title: str, body: str, priority: str = "default") -> None:
        tag = "" if self.trading_enabled else " [shadow]"
        try:
            await self.notifier.send(title + tag, body, priority)
        except Exception as exc:
            log.warning("puts alert failed: %s", type(exc).__name__)

    def _done(self, stage: str, day: str) -> bool:
        return self.journal.get(f"done:{self.kind}:{stage}", "") == day

    def _mark(self, stage: str, day: str) -> None:
        self.journal.set(f"done:{self.kind}:{stage}", day)

    async def _acct_snap(self) -> dict:
        fn = getattr(self.broker, "margin_snapshot", None)
        if fn is None:
            return {}
        try:
            return await fn() or {}
        except Exception:
            return {}

    def _state(self) -> dict:
        st = self.journal.state(self.kind) or {}
        for k, v in PR.new_state().items():
            st.setdefault(k, v)
        return st

    def _save(self, st: dict) -> None:
        self.journal.save_state(self.kind, st)

    def has_open_batches(self) -> bool:
        return bool(PR.open_batches(self._state()))

    def cash_pnl(self) -> float:
        """Net cash of the LIVE put batches (premium, sales, settlements). This is all the puts contribute to the
        ledger equity used in margin maths: their market value counts as zero."""
        return PR.cash_flow(self.journal.state("live") or {})

    async def _stack(self) -> dict:
        """Unified ledger equity and margin. nlv is None when the ledger is configured but unreadable right now."""
        if self.stack_fn is None:
            return {"nlv": float(self.cfg.initial_capital), "init_margin": None, "maint_margin": None,
                    "source": "initial_capital"}
        try:
            s = await self.stack_fn() or {}
        except Exception as exc:
            log.warning("puts: stack ledger unavailable: %s", type(exc).__name__)
            s = {}
        nlv = s.get("nlv")
        return {"nlv": float(nlv) if (_f(nlv) and nlv > 0) else None, "init_margin": s.get("init_margin"),
                "maint_margin": s.get("maint_margin"), "source": "stack ledger"}

    async def _spots(self) -> dict:
        """{"XSP": price, "SPY": price, "source": str}; a missing price is None."""
        s = await self.broker.spot(self.p.spy_ratio_default)
        return {"XSP": s.get("price") if _f(s.get("price")) else None, "SPY": s.get("spy") if _f(s.get("spy")) else None,
                "source": s.get("source", "")}

    async def _quote(self, b: dict) -> dict:
        return await self.broker.option_quote(b["symbol"], date.fromisoformat(b["expiry"]), float(b["strike"]))

    # ------------------------------------------------------------------------------------------------ orders
    async def _work_order(self, day: str, side: str, symbol: str, expiry: date, strike: float, qty: int,
                          deadline: datetime, step_s: float, ref: str, why: str, batch_id: str | None = None,
                          spot: float | None = None) -> dict:
        """Work one limit order (or, in shadow mode, book a virtual fill at the far side of the quote) and journal
        it. Returns {filled, price, mid_at_send, bid, ask, steps, status, commission}."""
        q = await self.broker.option_quote(symbol, expiry, strike)
        bid, ask = q.get("bid"), q.get("ask")
        res = {"filled": 0, "price": None, "mid_at_send": PR.mid_price(bid, ask), "bid": bid, "ask": ask, "steps": 0,
               "status": "", "commission": 0.0}
        if not PR.two_sided(bid, ask):
            res["status"] = "no quote"
        elif side == "SELL" and bid <= 0:
            res["status"] = "bid 0: not sold"
        elif not self.trading_enabled:
            res.update(filled=int(qty), price=float(ask if side == "BUY" else bid), status="virtual")
        else:
            res.update(await self._work_live(side, symbol, expiry, strike, int(qty), deadline, step_s, ref, q))
        try:
            vix = await self.broker.vix()
        except Exception:
            vix = None
        self.journal.record_order(day, self.kind, side, int(qty), int(res["filled"]), batch_id=batch_id, symbol=symbol,
                                  expiry=expiry.isoformat(), strike=float(strike), price=res["price"],
                                  mid_at_send=res["mid_at_send"], bid=bid, ask=ask, vix=vix, spot=spot,
                                  steps=res["steps"], why=why, status=res["status"])
        return res

    async def _work_live(self, side: str, symbol: str, expiry: date, strike: float, qty: int, deadline: datetime,
                         step_s: float, ref: str, q: dict) -> dict:
        tick = q.get("min_tick") or 0.01
        order_id, step, status = None, 0, ""
        try:
            while self.broker.now() < deadline:
                if step > 0:
                    q = await self.broker.option_quote(symbol, expiry, strike)
                px = PR.limit_price(side, q.get("bid"), q.get("ask"), step, self.p.step_frac_of_spread, tick)
                if px is None and order_id is None:
                    status = "no quote" if not PR.two_sided(q.get("bid"), q.get("ask")) else "bid 0: not sold"
                    break
                if px is not None:
                    if order_id is None:
                        order_id = await self.broker.place_limit(symbol, expiry, strike, side, qty, px, ref)
                    else:
                        await self.broker.modify_limit(order_id, px)
                t_end = min(deadline, self.broker.now() + timedelta(seconds=float(step_s)))
                st = await self.broker.order_status(order_id)
                while self.broker.now() < t_end and st["filled"] < qty and st["status"] not in _DONE:
                    await self._sleep(min(2.0, float(step_s)))
                    st = await self.broker.order_status(order_id)
                if st["filled"] >= qty or st["status"] in _DONE:
                    break
                step += 1
        finally:
            st = {"status": status or "not sent", "filled": 0, "avg_price": None, "commission": 0.0}
            if order_id is not None:
                st = await self.broker.order_status(order_id)
                if st["status"] not in _DONE:
                    await self.broker.cancel(order_id)       # never leave a put order working past its window
                    st = await self.broker.order_status(order_id)
        filled = int(st.get("filled") or 0)
        return {"filled": filled, "price": st.get("avg_price") if filled else None, "steps": step,
                "status": st.get("status") or "", "commission": float(st.get("commission") or 0.0)}

    # ------------------------------------------------------------------------------------------------ morning
    async def stage_morning(self, day: str) -> dict:
        st = self._state()
        today = date.fromisoformat(day)
        settled, notes = 0, []
        for b in PR.open_batches(st):
            exp = date.fromisoformat(b["expiry"])
            if exp >= today:
                continue
            px, src = await self.broker.settle_price(b["symbol"], exp, self.p.spy_ratio_default)
            payout = PR.settle_expired(b, px, day)
            settled += 1
            if px is None:
                notes.append(f"{b['id']}: expired {exp}, settlement price unknown: payout not booked, check IBKR")
            self._log("info", "expiry", f"batch {b['id']} {b['symbol']} {b['strike']:g}P expired {exp}: "
                                        f"settle {px if px is not None else 'n/a'} ({src or 'unknown'}), "
                                        f"payout ${payout:,.0f}")
            if payout > 0:
                await self._alert("Put ladder: expiry payout", f"{b['id']} {b['strike']:g}P settled in the money: "
                                                               f"${payout:,.0f}", "high")
        if self.trading_enabled:
            pos = await self.broker.option_positions(tuple(s for s in (self.p.symbol, self.p.fallback_symbol) if s))
            rec = PR.reconcile(PR.open_batches(st), pos)
            for m in rec["missing"]:
                for b in PR.open_batches(st):
                    if PR.batch_key(b["symbol"], b["expiry"], b["strike"]) == m["key"]:
                        b["status"], b["qty"] = PR.CLOSED, 0
                        b["note"] = (b.get("note") or "") + f" not held at IBKR on {day}: closed"
                notes.append(f"{m['key']}: {m['qty']} contract(s) in the state but not at IBKR -> marked closed "
                             f"(not re-bought)")
            for r in rec["reduced"]:
                left = int(r["ibkr_qty"])
                for b in PR.open_batches(st):
                    if PR.batch_key(b["symbol"], b["expiry"], b["strike"]) == r["key"]:
                        take = min(left, int(b["qty"]))
                        left -= take
                        b["qty"] = take
                        if take == 0:
                            b["status"] = PR.CLOSED
                notes.append(f"{r['key']}: IBKR holds {r['ibkr_qty']} of {r['state_qty']} -> state follows IBKR "
                             f"(not re-bought)")
            for u in rec["unknown"]:
                notes.append(f"{u['key']}: IBKR holds {u['qty']} put(s) the state does not know -> not traded")
            for e in rec["extra"]:
                notes.append(f"{e['key']}: IBKR holds {e['ibkr_qty']}, state {e['state_qty']} -> surplus not traded")
        self._save(st)
        for n in notes:
            self._log("warn", "reconcile", n)
        if notes:
            await self._alert("Put ladder: state vs IBKR mismatch", "\n".join(notes[:8]), "high")
        return {"settled": settled, "mismatches": len(notes), "open": len(PR.open_batches(st))}

    # ------------------------------------------------------------------------------------------------ buy
    async def _listed(self, symbol: str, expiry: date, strike: float) -> bool:
        try:
            await self.broker.option(symbol, expiry, strike)
            return True
        except Exception:
            return False

    async def _pick_contract(self, today: date, spots: dict, target: int, lo: int, hi: int) -> dict | None:
        """Section 2: strike at or just below 0.70 x spot, expiry closest to `target` days inside [lo, hi]. If that
        strike has no quote, step up to `max_strike_steps_up` listed strikes; then the SPY fallback."""
        for sym in (self.p.symbol, self.p.fallback_symbol):
            s = spots.get(sym)
            if not sym or not _f(s):
                continue
            try:
                chain = await self.broker.chain(sym)
            except Exception as exc:
                log.warning("puts: %s chain failed: %s", sym, type(exc).__name__)
                chain = {}
            if not chain:
                continue
            exp = PR.pick_expiry(today, chain["expirations"], target, lo, hi)
            if exp is None:
                continue
            below = sorted((k for k in chain["strikes"] if k <= self.p.strike_pct_of_spot * s + 1e-9), reverse=True)
            k0 = None
            for k in below[:8]:                       # the chain lists strikes of every expiry: take the first one
                if await self._listed(sym, exp, k):   # that exists for this expiry
                    k0 = k
                    break
            if k0 is None:
                continue
            tried = 0
            for k in [k0] + sorted(x for x in chain["strikes"] if x > k0):
                if k != k0 and not await self._listed(sym, exp, k):
                    continue
                q = await self.broker.option_quote(sym, exp, k)
                if PR.two_sided(q.get("bid"), q.get("ask")):
                    return {"symbol": sym, "expiry": exp, "strike": float(k), "quote": q, "spot": float(s),
                            "multiplier": float(chain.get("multiplier") or 100.0), "fallback": sym != self.p.symbol,
                            "stepped_up": k != k0, "days": (exp - today).days}
                tried += 1
                if tried > int(self.p.max_strike_steps_up):
                    break
        return None

    async def _buy_batch(self, day: str, st: dict, label: str, target: int, lo: int, hi: int, nlv: float,
                         spots: dict) -> bool:
        """Buy one batch. True when the batch is finished for good (filled, or skipped by the premium cap)."""
        today = date.fromisoformat(day)
        pick = await self._pick_contract(today, spots, target, lo, hi)
        if pick is None:
            if self.journal.get(f"noquote:{self.kind}:{label}", "") != day:
                self.journal.set(f"noquote:{self.kind}:{label}", day)
                self._log("warn", "buy", f"{label}: no listed contract with a quote ({lo}-{hi} days, "
                                         f"{self.p.strike_pct_of_spot:.0%} of spot), also not in the SPY fallback")
                await self._alert("Put ladder: no quote", f"{label} batch: no XSP or SPY put with a bid/ask "
                                                          f"({lo}-{hi} days). Retrying.", "high")
            return False
        q, sym, exp, k, mult = pick["quote"], pick["symbol"], pick["expiry"], pick["strike"], pick["multiplier"]
        sz = PR.size_batch(nlv, pick["spot"], st["carry"], ask=q["ask"], multiplier=mult,
                           coverage=self.p.coverage_per_batch_nlv, max_extra=self.p.max_extra_contracts,
                           cap_pct=self.p.max_premium_pct_nlv)
        desc = (f"{sym} {k:g}P {exp} ({pick['days']}d, strike {k / pick['spot']:.1%} of spot {pick['spot']:.2f}; "
                f"bid {q['bid']:.2f} / ask {q['ask']:.2f})")
        if sz["cut_by_cap"]:
            st["cap_month"] = day[:7]
        if sz["skipped"]:
            st["carry"] = sz["carry"]
            self._save(st)
            self._log("warn", "buy", f"{label}: skipped, {sz['reason'] or 'size 0'}: {desc}; one contract costs "
                                     f"${q['ask'] * mult:,.0f} = {q['ask'] * mult / nlv:.2%} of ${nlv:,.0f} NLV")
            await self._alert("Put ladder: batch skipped by the premium cap",
                              f"{label}: one {sym} {k:g}P costs ${q['ask'] * mult:,.0f} = {q['ask'] * mult / nlv:.2%} "
                              f"of NLV, above the {self.p.max_premium_pct_nlv:.1%} cap. No purchase this month.", "high")
            return True
        now = self.broker.now()
        b1 = now.replace(hour=PR.hm_to_minute(self.p.buy_window[1]) // 60, minute=PR.hm_to_minute(self.p.buy_window[1]) % 60,
                         second=0, microsecond=0)
        deadline = min(now + timedelta(minutes=int(self.p.max_work_minutes)), b1,
                       mc.close_time(today) - timedelta(minutes=30))
        acct0 = await self._acct_snap() if self.trading_enabled else {}
        res = await self._work_order(day, "BUY", sym, exp, k, sz["qty"], deadline, 60.0 * self.p.step_minutes,
                                     "pl-buy", label, spot=pick["spot"])
        if res["filled"] <= 0:
            if self.journal.get(f"unfilled:{self.kind}:{label}", "") != day:
                self.journal.set(f"unfilled:{self.kind}:{label}", day)
                self._log("warn", "buy", f"{label}: BUY {sz['qty']} {desc} not filled ({res['status']})")
                await self._alert("Put ladder: buy not filled", f"{label}: {sz['qty']} x {sym} {k:g}P {exp} not "
                                                                f"filled within the window ({res['status']}). Retrying.",
                                  "high")
            return False
        month = day[:7]
        bid_ = month if label == "month" else f"{month}-{label}"
        ids = {b["id"] for b in st["batches"]}
        n = 2
        while bid_ in ids:
            bid_, n = f"{month}-{label}-{n}", n + 1
        batch = PR.new_batch(bid_, self.kind, sym, k, exp.isoformat(), res["filled"], res["price"], day,
                             con_id=q.get("conId") or 0, multiplier=mult, commission=res["commission"],
                             note=("SPY fallback; " if pick["fallback"] else "")
                                  + ("strike stepped up (no quote); " if pick["stepped_up"] else ""))
        st["batches"].append(batch)
        st["carry"] = sz["carry"]
        self._save(st)                                           # the state is written after every fill
        cost = res["filled"] * res["price"] * mult
        pct = cost / nlv
        extra = ""
        if res["filled"] < sz["qty"]:
            extra += f"; partial fill {res['filled']} of {sz['qty']}"
        if sz["cut_by_cap"]:
            extra += f"; cut by the premium cap from {sz['raw_qty']}"
        if pick["fallback"]:
            extra += "; SPY FALLBACK used (American, physically settled)"
        if pick["stepped_up"]:
            extra += "; strike stepped up (the picked strike had no quote)"
        text = (f"{res['filled']} x {sym} {k:g}P {exp} at {res['price']:.2f} (mid at send "
                f"{res['mid_at_send'] if res['mid_at_send'] is not None else float('nan'):.2f}): strike "
                f"{k / pick['spot']:.1%} of spot, cost ${cost:,.0f} = {pct:.2%} of ${nlv:,.0f} NLV, target "
                f"{sz['target']:.2f} contracts, carry {sz['carry']:+.2f}{extra}")
        self._log("info", "buy", f"{label} [{self.kind}]: bought {text}")
        loud = pct > self.p.alert_cost_pct_nlv or pick["fallback"] or sz["cut_by_cap"]
        await self._alert("Put ladder: batch bought" + (f" (cost {pct:.2%} of NLV)" if pct > self.p.alert_cost_pct_nlv
                                                         else ""), text, "high" if loud else "default")
        if self.trading_enabled:
            acct1 = await self._acct_snap()
            if _f(acct0.get("nlv")) and _f(acct1.get("nlv")) and _f(acct0.get("elv")) and _f(acct1.get("elv")):
                el0, el1 = acct0.get("el"), acct1.get("el")
                el_txt = f", ExcessLiq {el0:,.2f} -> {el1:,.2f}" if (_f(el0) and _f(el1)) else ""
                self._log("info", "margin",
                          f"{label}: IBKR NLV {acct0['nlv']:,.2f} -> {acct1['nlv']:,.2f} "
                          f"({acct1['nlv'] - acct0['nlv']:+,.2f}), ELV {acct0['elv']:,.2f} -> {acct1['elv']:,.2f} "
                          f"({acct1['elv'] - acct0['elv']:+,.2f}){el_txt} (spent ${cost + res['commission']:,.2f})")
            s2 = await self._stack()
            if _f(s2.get("init_margin")) and _f(s2.get("nlv")) and s2["init_margin"] / s2["nlv"] > self.p.alert_init_margin_pct:
                await self._alert("Put ladder: initial margin high after the purchase",
                                  f"initial margin {s2['init_margin'] / s2['nlv']:.1%} of NLV "
                                  f"(> {self.p.alert_init_margin_pct:.0%})", "high")
        return True

    async def stage_buy(self, day: str) -> str:
        """'done' when nothing (more) is to be bought today, 'retry' to try again later in the window."""
        if self.paused:
            return "retry"
        st = self._state()
        today = date.fromisoformat(day)
        month = day[:7]
        normal = ("month", int(self.p.target_days), int(self.p.min_days), int(self.p.max_days))
        if not st["go_live_done"]:
            plan = [("golive", int(self.p.golive_target_days), int(self.p.golive_min_days), int(self.p.golive_max_days)),
                    normal]
        else:
            status = PR.monthly_buy_status(today, st["last_buy_month"], self.p.buy_retry_days, mc.is_trading_day)
            if status in ("done", "wait"):
                return "done"
            if status == "late":
                st["last_buy_month"], st["buy"] = month, {}
                self._save(st)
                self._log("warn", "buy", f"monthly buy for {month} not filled in {1 + self.p.buy_retry_days} days: given up")
                await self._alert("Put ladder: monthly buy missed", f"No fill for {month} after "
                                                                    f"{1 + self.p.buy_retry_days} trading days.", "high")
                return "done"
            plan = [normal]
        buy = st["buy"] if (st.get("buy") or {}).get("month") == month else {"month": month, "done": []}
        stack = await self._stack()
        spots = await self._spots()
        nlv_val = stack.get("nlv")
        min_valid_nlv = min(100.0, 0.01 * max(1.0, float(self.cfg.initial_capital)))
        bad_nlv = (nlv_val is None) or (not _f(nlv_val)) or (float(nlv_val) <= min_valid_nlv)
        if bad_nlv or not _f(spots.get("XSP")):
            self.problem = "no ledger NLV" if bad_nlv else "no spot price"
            self._log("warn", "buy", f"buy postponed: {self.problem}")
            return "retry"
        for label, target, lo, hi in plan:
            if label in buy["done"]:
                continue
            if await self._buy_batch(day, st, label, target, lo, hi, stack["nlv"], spots):
                buy["done"].append(label)
            st["buy"] = buy
            self._save(st)
        if all(label in buy["done"] for label, *_ in plan):
            st["go_live_done"], st["last_buy_month"], st["buy"] = True, month, {}
            self._save(st)
            return "done"
        return "retry"

    # ------------------------------------------------------------------------------------------------ trigger
    async def stage_trigger(self, day: str) -> dict:
        st = self._state()
        today = date.fromisoformat(day)
        close = mc.close_time(today)
        deadline = close + timedelta(minutes=int(self.p.sell_until_minutes_after_close))
        spots = await self._spots()
        stack = await self._stack()
        nlv = stack["nlv"] or float(self.cfg.initial_capital)
        fired, checked = 0, 0
        for b in PR.open_batches(st):
            s = spots.get(b["symbol"])
            exp = date.fromisoformat(b["expiry"])
            mult = float(b.get("multiplier", 100.0))
            if b["symbol"] == "SPY" and exp <= today and _f(s) and s < b["strike"]:
                # SPY options are American and physically settled: never carry an in-the-money put into expiry
                res = await self._work_order(day, "SELL", "SPY", exp, b["strike"], b["qty"],
                                             close - timedelta(minutes=30), float(self.p.emergency_step_seconds),
                                             "pl-sell", "spy_expiry", b["id"], s)
                if res["filled"] > 0:
                    got = PR.apply_sale(b, res["filled"], res["price"], day, "spy_expiry", False, res["commission"])
                    self._save(st)
                await self._alert("Put ladder: SPY put closed before expiry",
                                  f"{b['id']}: sold {res['filled']} of the in-the-money SPY {b['strike']:g}P "
                                  f"({res['status']})" + (f", ${got:,.0f}" if res["filled"] > 0 else
                                                          ". NOT SOLD: close it by hand before 16:00."), "high")
                continue
            if b["halved"]:
                continue
            checked += 1
            q = await self._quote(b)
            tr = PR.evaluate_trigger(s, b["strike"], q.get("bid"), q.get("ask"), b["cost_per_contract"], b["qty"],
                                     b["halved"], self.p.near_strike_mult, self.p.rich_multiple,
                                     self.p.rich_bid_multiple)
            mid = tr["mid"]
            self._log("info", "trigger",
                      f"{b['id']} {b['symbol']} {b['strike']:g}P x{b['qty']}: spot "
                      f"{s if _f(s) else float('nan'):.2f} vs near line {self.p.near_strike_mult * b['strike']:.2f}; mid "
                      f"{mid if mid is not None else float('nan'):.2f} vs rich line "
                      f"{self.p.rich_multiple * b['cost_per_contract']:.2f} -> {tr['rule'] or 'hold'}")
            if not tr["fire"]:
                continue
            qty0 = int(b["qty"])
            res = await self._work_order(day, "SELL", b["symbol"], exp, b["strike"], tr["sell_qty"], deadline,
                                         60.0 * self.p.step_minutes, "pl-sell", tr["rule"], b["id"], s)
            if res["filled"] > 0:
                got = PR.apply_sale(b, res["filled"], res["price"], day, tr["rule"], True, res["commission"])
                self._save(st)
                fired += 1
                text = (f"{b['id']}: rule {tr['rule']}; sold {res['filled']} of {qty0} {b['symbol']} {b['strike']:g}P "
                        f"{b['expiry']} at {res['price']:.2f} = ${got:,.0f} ({got / nlv:.2%} of NLV, "
                        f"{res['price'] / b['cost_per_contract']:.1f}x cost); {b['qty']} held to expiry")
                self._log("warn", "trigger", f"[{self.kind}] " + text)
                await self._alert("Put ladder: trigger sale", text, "high")
            else:
                text = (f"{b['id']}: rule {tr['rule']} fired but {tr['sell_qty']} x {b['symbol']} {b['strike']:g}P "
                        f"not sold ({res['status']}); checked again tomorrow")
                self._log("warn", "trigger", text)
                await self._alert("Put ladder: trigger sale not filled", text, "high")
        return {"checked": checked, "fired": fired}

    # ------------------------------------------------------------------------------------------------ mark
    async def stage_mark(self, day: str) -> dict:
        st = self._state()
        spots = await self._spots()
        stack = await self._stack()
        nlv = stack["nlv"] or float(self.cfg.initial_capital)
        live = PR.open_batches(st)
        cov = PR.coverage_x(live, spots, nlv)
        total = 0.0
        for b in live:
            try:
                q = await self._quote(b)
            except Exception as exc:
                log.warning("puts mark %s: %s", b["id"], type(exc).__name__)
                q = {}
            mid = PR.mid_price(q.get("bid"), q.get("ask"))
            val = int(b["qty"]) * mid * float(b.get("multiplier", 100.0)) if mid is not None else None
            total += val or 0.0
            self.journal.record_mark(day, b["id"], self.kind, qty=int(b["qty"]), bid=q.get("bid"), ask=q.get("ask"),
                                     mid=mid, value=val, pct_nlv=(val / nlv if val is not None else None),
                                     spot=spots.get(b["symbol"]), nlv=nlv, coverage=cov)
        # coverage alert: below the line for 2 trading days in a row, unless a halving, a trigger / emergency sale
        # or the premium cap explains it
        prev_month = (date.fromisoformat(day).replace(day=1) - timedelta(days=1)).isoformat()[:7]
        explained = (any(b["halved"] for b in live) or (st.get("cap_month") or "") >= prev_month
                     or any(b["status"] == PR.CLOSED and b["expiry"] >= day and b.get("sold")
                            for b in st["batches"]))
        if st["go_live_done"] and cov < float(self.p.alert_min_coverage_nlv) and not explained:
            st["low_cov_days"] = int(st.get("low_cov_days") or 0) + 1
            if st["low_cov_days"] == 2:
                await self._alert("Put ladder: coverage low", f"coverage {cov:.2f}x NLV for 2 trading days "
                                                              f"(alert line {self.p.alert_min_coverage_nlv:.1f}x)", "high")
        else:
            st["low_cov_days"] = 0
        self._save(st)
        self._log("info", "mark", f"[{self.kind}] {len(live)} batch(es), coverage {cov:.2f}x of ${nlv:,.0f} NLV, "
                                  f"value ${total:,.0f} = {total / nlv:.2%} of NLV, cash spent so far "
                                  f"${-PR.cash_flow(st):,.0f}")
        return {"batches": len(live), "coverage": round(cov, 3), "value": round(total, 2)}

    # ------------------------------------------------------------------------------------------------ emergency
    async def emergency_sale(self, needed: float, nlv: float, reason: str = "") -> dict:
        """Last resort for the margin guard (ZAB already flat, margin still over the line): sell puts, most valuable
        batch first, until `needed` dollars are raised. Nothing is sold unless the puts' bid value is material."""
        if self._emergency_task is not None and not self._emergency_task.done():
            return {"action": "WORKING"}
        st = self._state()
        items = []
        for b in PR.open_batches(st):
            try:
                q = await self._quote(b)
            except Exception:
                continue
            items.append({"id": b["id"], "qty": b["qty"], "bid": q.get("bid"), "multiplier": b.get("multiplier", 100.0)})
        plan = PR.emergency_plan(items, nlv, needed, self.p.emergency_min_value_pct_nlv)
        if not plan["sell"]:
            return {"action": "NONE", "reason": plan["reason"]}
        day = self.broker.today().isoformat()
        if not self.trading_enabled:
            if self.journal.get("emergency_note_day", "") != day:
                self.journal.set("emergency_note_day", day)
                self._log("warn", "emergency", f"shadow: the guard would sell puts ({plan['reason']}; {reason})")
                await self._alert("Put ladder: emergency sale (not sent)", f"{plan['reason']}; {reason}", "high")
            return {"action": "SHADOW", **plan}
        self._emergency_task = asyncio.create_task(self._run_emergency(day, plan, nlv, reason))
        return {"action": "SELLING", **plan}

    async def _run_emergency(self, day: str, plan: dict, nlv: float, reason: str) -> None:
        try:
            async with self.lock:
                st = self._state()
                total, lines = 0.0, []
                for s in plan["sell"]:
                    b = next((x for x in PR.open_batches(st) if x["id"] == s["id"]), None)
                    if b is None:
                        continue
                    res = await self._work_order(day, "SELL", b["symbol"], date.fromisoformat(b["expiry"]), b["strike"],
                                                 min(int(s["qty"]), int(b["qty"])),
                                                 self.broker.now() + timedelta(minutes=10),
                                                 float(self.p.emergency_step_seconds), "pl-emergency", "emergency",
                                                 b["id"])
                    if res["filled"] > 0:
                        got = PR.apply_sale(b, res["filled"], res["price"], day, "emergency", False, res["commission"])
                        self._save(st)
                        total += got
                        lines.append(f"{b['id']}: sold {res['filled']} at {res['price']:.2f} = ${got:,.0f}")
                    else:
                        lines.append(f"{b['id']}: NOT sold ({res['status']})")
                text = f"{reason}: raised ${total:,.0f} ({total / nlv:.2%} of NLV). " + "; ".join(lines)
                self._log("warn", "emergency", text)
                await self._alert("Put ladder: EMERGENCY sale", text, "high")
        except Exception as exc:
            self._log("error", "emergency", f"emergency sale failed: {type(exc).__name__}: {exc}"[:240])
            await self._alert("Put ladder: emergency sale FAILED", f"{type(exc).__name__}", "high")

    # ------------------------------------------------------------------------------------------------ loop
    def _schedule(self, d: date) -> list:
        close = mc.close_time(d)

        def at(hm: str) -> datetime:
            m = PR.hm_to_minute(hm)
            return close.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)

        buy_end = min(at(self.p.buy_window[1]), close - timedelta(minutes=30))
        return [("morning", at("09:25"), close),
                ("buy", at(self.p.buy_window[0]), buy_end),
                ("trigger", close - timedelta(minutes=int(self.p.trigger_minutes_before_close)),
                 close + timedelta(minutes=int(self.p.sell_until_minutes_after_close))),
                ("mark", close - timedelta(minutes=int(self.p.mark_minutes_before_close)), close + timedelta(hours=4))]

    async def tick(self) -> list:
        """Run every stage that is due now (used by the loop and by tests with a simulated clock)."""
        now = self.broker.now()
        d = now.date()
        if not mc.is_trading_day(d):
            return []
        day = d.isoformat()
        ran = []
        for stage, start, end in self._schedule(d):
            if not (start <= now <= end) or self._done(stage, day):
                continue
            nxt = self._next_try.get(stage)
            if nxt is not None and now < nxt:
                continue
            async with self.lock:
                self.state_name = stage
                try:
                    res = await getattr(self, f"stage_{stage}")(day)
                except Exception as exc:
                    n = self._fails.get(stage, 0) + 1
                    self._fails[stage] = n
                    self._log("error", "stage", f"{stage} failed ({n}): {type(exc).__name__}: {exc}"[:240])
                    if n >= 3:                       # give up for today; the other stages still run
                        self._fails[stage] = 0
                        self._mark(stage, day)
                        await self._alert(f"Put ladder: {stage} failed", f"{type(exc).__name__}: {exc}"[:200], "high")
                    else:
                        self._next_try[stage] = now + timedelta(minutes=5)
                    continue
                finally:
                    self.state_name = "idle"
                self._fails[stage] = 0
                if stage == "buy" and res == "retry":
                    self._next_try[stage] = now + timedelta(minutes=int(self.p.step_minutes))
                else:
                    self._next_try.pop(stage, None)
                    self._mark(stage, day)
                    self._log("info", "stage", f"{stage}: {res}")
                ran.append(stage)
        return ran

    async def run(self) -> None:
        if not self.p.enabled or self.cfg.mode == "demo":
            self.state_name = "off"
            await self._stop.wait()
            return
        self._log("info", "start", f"Put ladder starting (mode={self.cfg.mode}, "
                                   f"{'orders on' if self.trading_enabled else 'shadow: no orders'})")
        while not self._stop.is_set():
            try:
                if not self.broker.is_connected():
                    await self.broker.connect()
                await self.tick()
                self.problem = ""
            except Exception as exc:             # this loop must never end: it runs next to the trading services
                self.problem = f"{type(exc).__name__}: {exc}"[:200]
                log.warning("puts loop error: %s", self.problem)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------------------------------------ views
    def status(self) -> dict:
        st = self._state()
        live = PR.open_batches(st)
        return {"strategy": self.strategy_id, "strategy_name": self.strategy_name, "state": self.state_name,
                "problem": self.problem, "enabled": bool(self.p.enabled), "trading": self.trading_enabled,
                "kind": self.kind, "paused": self.paused, "carry": st["carry"], "go_live_done": st["go_live_done"],
                "last_buy_month": st["last_buy_month"], "open_batches": live,
                "closed_batches": [b for b in st["batches"] if b["status"] == PR.CLOSED][-12:],
                "cash_flow": PR.cash_flow(st), "marks": self.journal.marks(limit=12),
                "orders": self.journal.orders(limit=20)}
