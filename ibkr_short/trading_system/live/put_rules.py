"""Put Ladder (crash insurance): pure rules, no I/O, no clock, no broker.

Hold about 2x NLV of S&P puts struck 30% below the market: one batch of ~1.0x NLV is bought on the first trading
day of each month with ~61 days to expiry, so two batches are alive at a time. Each batch is halved once (near the
strike, or when it is worth 10x its cost); the rest is held to expiry. The module never trades for profit and never
changes another module's sizing.

All prices are option prices per unit (0.18 = $18 per contract at multiplier 100). "NLV" is the bot's own ledger
equity (the unified $100k stack), never the IBKR account's net liquidation.
"""
from __future__ import annotations

import math
from datetime import date

OPEN, CLOSED = "open", "closed"


def _f(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def hm_to_minute(hm: str) -> int:
    h, m = str(hm).strip().split(":")
    return int(h) * 60 + int(m)


# ------------------------------------------------------------------------------------------------ contract picking
def pick_expiry(today: date, expirations: list, target_days: int = 61, min_days: int = 45, max_days: int = 75):
    """Listed expiry closest to `target_days` calendar days out, inside [min_days, max_days]; a tie goes to the
    later one. None when nothing is listed in the window."""
    cands = [e for e in expirations if min_days <= (e - today).days <= max_days]
    if not cands:
        return None
    return min(cands, key=lambda e: (abs((e - today).days - target_days), -(e - today).days))


def pick_strike(spot: float, strikes: list, pct: float = 0.70):
    """Listed strike at or just below pct x spot. None when no strike is that low."""
    if not (_f(spot) and spot > 0):
        return None
    ok = [float(k) for k in strikes if float(k) <= pct * spot + 1e-9]
    return max(ok) if ok else None


def strike_ladder(strike: float, strikes: list, max_steps_up: int = 2) -> list:
    """The picked strike, then up to `max_steps_up` listed strikes above it (closer to the money), used when the
    picked strike has no quote."""
    s = sorted(float(k) for k in strikes)
    above = [k for k in s if k > strike + 1e-9][: max(0, int(max_steps_up))]
    return [float(strike)] + above


# ------------------------------------------------------------------------------------------------ sizing
def size_batch(nlv: float, spot: float, carry: float, ask: float | None = None, multiplier: float = 100.0,
               coverage: float = 1.0, max_extra: int = 1, cap_pct: float = 0.01) -> dict:
    """Contracts for one batch covering `coverage` x NLV.

        target = coverage * NLV / (multiplier * spot)
        qty    = max(1, floor(target + carry));  never more than ceil(target) + max_extra (bad-data guard)
        carry  = carry + target - qty            (persisted by the caller; keeps the average at `coverage` x NLV)

    Premium cap: at most cap_pct x NLV per batch. If the batch costs more, buy floor(cap_pct * NLV / (ask * mult))
    contracts; 0 means the batch is skipped. A cut or skipped batch is NOT added to the carry (no catch-up later).
    """
    out = {"target": 0.0, "raw_qty": 0, "qty": 0, "carry": float(carry) if _f(carry) else 0.0, "cut_by_cap": False,
           "skipped": False, "cost": 0.0, "cost_pct_nlv": 0.0, "reason": ""}
    if not (_f(nlv) and nlv > 0 and _f(spot) and spot > 0 and _f(multiplier) and multiplier > 0):
        out.update(skipped=True, reason="invalid NLV or spot")
        return out
    target = float(coverage) * float(nlv) / (float(multiplier) * float(spot))
    c0 = out["carry"]
    raw = max(1, int(math.floor(target + c0 + 1e-9)))
    raw = min(raw, int(math.ceil(target - 1e-9)) + int(max_extra))
    out.update(target=target, raw_qty=raw, qty=raw, carry=max(-1.0, min(1.0, c0 + target - raw)))
    if _f(ask) and ask > 0:
        per_contract = float(ask) * float(multiplier)
        if _f(cap_pct) and cap_pct > 0:
            qmax = int(math.floor(float(cap_pct) * float(nlv) / per_contract + 1e-9))
            if qmax < raw:
                out.update(qty=qmax, cut_by_cap=True, skipped=qmax == 0,
                           reason=f"premium cap {cap_pct:.1%} of NLV: {raw} -> {qmax} contracts")
        out["cost"] = out["qty"] * per_contract
        out["cost_pct_nlv"] = out["cost"] / float(nlv)
    return out


# ------------------------------------------------------------------------------------------------ quotes / prices
def two_sided(bid, ask) -> bool:
    """A usable quote: an ask above zero and a bid that is a number (a bid of 0 is a real quote for a far OTM put)."""
    return _f(ask) and ask > 0 and _f(bid) and bid >= 0 and ask >= bid


def mid_price(bid, ask):
    return (float(bid) + float(ask)) / 2.0 if two_sided(bid, ask) else None


def round_tick(px: float, tick: float = 0.01) -> float:
    tick = float(tick) if (_f(tick) and tick > 0) else 0.01
    return round(math.floor(px / tick + 0.5 + 1e-9) * tick, 10)


def limit_price(side: str, bid: float, ask: float, step: int, step_frac: float = 0.25, min_tick: float = 0.01):
    """Limit for a working order: step 0 = mid (rounded to the tick); every step moves `step_frac` of the spread
    toward the ask (BUY) or the bid (SELL). Never above the ask, never below the bid. A SELL with a bid of 0 is
    not sent (None)."""
    if not two_sided(bid, ask):
        return None
    side = side.upper()
    if side == "SELL" and bid <= 0:
        return None
    mid, spread = (bid + ask) / 2.0, ask - bid
    move = max(0, int(step)) * float(step_frac) * spread
    if side == "BUY":
        return max(min_tick, min(float(ask), round_tick(mid + move, min_tick)))
    return max(float(bid), round_tick(mid - move, min_tick), min_tick)


# ------------------------------------------------------------------------------------------------ exit rule
def evaluate_trigger(spot, strike: float, bid, ask, cost: float, qty: int, halved: bool, near_mult: float = 1.05,
                     rich_mult: float = 10.0, rich_bid_mult: float = 5.0) -> dict:
    """The only exit rule, checked once a day for each batch that has not been halved:

        near = spot <= 1.05 * strike
        rich = mid >= 10 * cost AND bid >= 5 * cost      (the bid test stops a stale wide quote from firing)
        if near or rich: sell qty if qty == 1 else floor(qty / 2); the rest is held to expiry
    """
    out = {"fire": False, "rule": "", "sell_qty": 0, "near": False, "rich": False, "mid": mid_price(bid, ask)}
    if halved or int(qty) <= 0:
        return out
    near = _f(spot) and _f(strike) and spot <= float(near_mult) * float(strike)
    mid = out["mid"]
    rich = (mid is not None and _f(cost) and cost > 0 and mid >= float(rich_mult) * cost
            and bid >= float(rich_bid_mult) * cost)
    out.update(near=bool(near), rich=bool(rich))
    if near or rich:
        out.update(fire=True, rule="+".join(r for r, on in (("near", near), ("rich", rich)) if on),
                   sell_qty=int(qty) if int(qty) == 1 else int(qty) // 2)
    return out


# ------------------------------------------------------------------------------------------------ coverage / value
def coverage_x(batches: list, spot_by_symbol: dict, nlv: float) -> float:
    """Notional covered by the open batches as a multiple of NLV."""
    if not (_f(nlv) and nlv > 0):
        return 0.0
    tot = 0.0
    for b in batches:
        s = spot_by_symbol.get(b["symbol"])
        if b.get("status") == OPEN and _f(s):
            tot += int(b["qty"]) * float(b.get("multiplier", 100.0)) * float(s)
    return tot / float(nlv)


def emergency_plan(items: list, nlv: float, needed: float, min_value_pct: float = 0.01) -> dict:
    """Last-resort sale when the margin guard still needs excess liquidity with ZAB already flat.

    items = [{"id", "qty", "bid", "multiplier"}]. Nothing is sold unless the puts' total bid value is at least
    min_value_pct x NLV (on a normal day they are worth ~0.2% of NLV: selling frees nothing and throws the
    insurance away). Otherwise sell whole contracts, most valuable batch first, until the proceeds cover `needed`.
    """
    vals = []
    for it in items:
        bid, qty, mult = it.get("bid"), int(it.get("qty") or 0), float(it.get("multiplier", 100.0))
        if _f(bid) and bid > 0 and qty > 0:
            vals.append({"id": it["id"], "qty": qty, "per": float(bid) * mult, "value": qty * float(bid) * mult})
    total = sum(v["value"] for v in vals)
    out = {"sell": [], "total_value": total, "proceeds": 0.0, "reason": ""}
    if not (_f(nlv) and nlv > 0 and _f(needed) and needed > 0):
        out["reason"] = "nothing needed"
        return out
    if total < float(min_value_pct) * float(nlv):
        out["reason"] = (f"puts worth ${total:,.0f} = {total / nlv:.2%} of NLV, below the {min_value_pct:.0%} "
                         f"threshold: not sold")
        return out
    got = 0.0
    for v in sorted(vals, key=lambda x: -x["value"]):
        if got >= needed:
            break
        n = min(v["qty"], int(math.ceil((needed - got) / v["per"] - 1e-9)))
        if n > 0:
            out["sell"].append({"id": v["id"], "qty": n})
            got += n * v["per"]
    out["proceeds"] = got
    out["reason"] = f"sell {sum(s['qty'] for s in out['sell'])} contract(s) for ~${got:,.0f} of ${needed:,.0f} needed"
    return out


# ------------------------------------------------------------------------------------------------ calendar
def trading_day_of_month(d: date, is_trading_day) -> int:
    """1 for the first trading day of d's month, 2 for the second, ... (0 if d is not a trading day)."""
    if not is_trading_day(d):
        return 0
    n, x = 0, date(d.year, d.month, 1)
    while x <= d:
        if is_trading_day(x):
            n += 1
        x = date.fromordinal(x.toordinal() + 1)
    return n


def monthly_buy_status(d: date, last_buy_month: str, retry_days: int, is_trading_day) -> str:
    """'done' (this month is finished), 'due' (first trading day, or one of the `retry_days` days after it),
    'late' (the retry days have passed without a fill) or 'wait' (not a trading day)."""
    if (last_buy_month or "") >= d.isoformat()[:7]:
        return "done"
    n = trading_day_of_month(d, is_trading_day)
    if n == 0:
        return "wait"
    return "due" if n <= 1 + int(retry_days) else "late"


# ------------------------------------------------------------------------------------------------ state
def new_state() -> dict:
    return {"carry": 0.0, "go_live_done": False, "last_buy_month": "", "buy": {}, "batches": [], "low_cov_days": 0,
            "cap_month": ""}


def new_batch(batch_id: str, kind: str, symbol: str, strike: float, expiry: str, qty: int, cost: float, opened: str,
              con_id: int = 0, multiplier: float = 100.0, commission: float = 0.0, note: str = "") -> dict:
    return {"id": batch_id, "kind": kind, "conId": int(con_id or 0), "symbol": symbol, "strike": float(strike),
            "expiry": expiry, "multiplier": float(multiplier), "qty0": int(qty), "qty": int(qty),
            "cost_per_contract": float(cost), "opened": opened, "halved": False, "status": OPEN, "sold": [],
            "settle": None, "commission": float(commission), "note": note}


def open_batches(state: dict) -> list:
    return [b for b in state.get("batches", []) if b.get("status") == OPEN and int(b.get("qty") or 0) > 0]


def apply_sale(batch: dict, qty: int, price: float, day: str, why: str, halve: bool, commission: float = 0.0) -> float:
    """Book a sale of `qty` contracts. Returns the proceeds in dollars. `halve` marks the once-only exit as used."""
    qty = max(0, min(int(qty), int(batch["qty"])))
    if qty <= 0:
        return 0.0
    batch["qty"] = int(batch["qty"]) - qty
    batch["sold"].append({"date": day, "qty": qty, "price": float(price), "why": why})
    batch["commission"] = float(batch.get("commission") or 0.0) + float(commission)
    if halve:
        batch["halved"] = True
    if batch["qty"] == 0:
        batch["status"] = CLOSED
        batch["note"] = (batch.get("note") or "") + f" closed by {why} {day}"
    return qty * float(price) * float(batch.get("multiplier", 100.0))


def settle_expired(batch: dict, settle_spot: float, day: str) -> float:
    """Cash settlement at expiry: intrinsic value on what is still held. Returns the payout in dollars."""
    qty, mult = int(batch["qty"]), float(batch.get("multiplier", 100.0))
    per = max(float(batch["strike"]) - float(settle_spot), 0.0) if _f(settle_spot) else 0.0
    payout = qty * per * mult
    batch["settle"] = {"date": day, "spot": float(settle_spot) if _f(settle_spot) else None, "qty": qty, "payout": payout}
    batch["qty"] = 0
    batch["status"] = CLOSED
    return payout


def cash_flow(state: dict) -> float:
    """Net cash of every batch in this state: premium paid (negative), sales and settlements (positive), minus
    commissions. In the margin maths the puts count as this cash only; their market value counts as zero."""
    tot = 0.0
    for b in state.get("batches", []):
        mult = float(b.get("multiplier", 100.0))
        tot -= int(b["qty0"]) * float(b["cost_per_contract"]) * mult
        tot += sum(int(s["qty"]) * float(s["price"]) * mult for s in b.get("sold", []))
        tot += float((b.get("settle") or {}).get("payout") or 0.0)
        tot -= float(b.get("commission") or 0.0)
    return tot


def batch_key(symbol: str, expiry: str, strike: float) -> tuple:
    return (str(symbol), str(expiry)[:10], round(float(strike), 4))


def reconcile(batches: list, positions: list) -> dict:
    """Compare the open LIVE batches with IBKR's put positions ([{symbol, expiry, strike, qty}]). IBKR is the truth.

    unknown  = puts IBKR holds that the state does not know (alert, never traded)
    missing  = batches IBKR does not hold at all (mark closed, alert)
    reduced  = batches where IBKR holds fewer contracts (IBKR sold some: follow IBKR, alert)
    extra    = batches where IBKR holds more contracts than the state (alert, the surplus is not traded)
    """
    want: dict = {}
    for b in batches:
        k = batch_key(b["symbol"], b["expiry"], b["strike"])
        want[k] = want.get(k, 0) + int(b["qty"])
    have: dict = {}
    for p in positions:
        k = batch_key(p["symbol"], p["expiry"], p["strike"])
        have[k] = have.get(k, 0) + int(round(float(p["qty"])))
    out = {"unknown": [], "missing": [], "reduced": [], "extra": []}
    for k, q in have.items():
        if k not in want and q != 0:
            out["unknown"].append({"key": k, "qty": q})
    for k, q in want.items():
        h = have.get(k, 0)
        if h <= 0:
            out["missing"].append({"key": k, "qty": q})
        elif h < q:
            out["reduced"].append({"key": k, "state_qty": q, "ibkr_qty": h})
        elif h > q:
            out["extra"].append({"key": k, "state_qty": q, "ibkr_qty": h})
    return out
