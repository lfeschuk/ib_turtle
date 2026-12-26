"""Market cap from the public Nasdaq quote API, used when IBKR refuses fundamentals (error 10358).

Standard library only, HTTPS only, no key. The answer is treated as untrusted: the symbol is checked against an
allow-list pattern before it goes into the URL, the response size is capped, and only a finite, plausible dollar
value is accepted. Any failure returns None, which the Dux rules already handle as "market cap unknown" (the
First Red Day trade is then tracked as a virtual trade only), so a broken or blocked source can never size an order.

The API covers every US-listed stock (Nasdaq, NYSE, AMEX), not only Nasdaq listings. ETFs and ETNs have no market
cap there and return None. Yahoo was tested as well: it gives the same numbers but needs a cookie + crumb and
rejects plain Python clients with HTTP 429, so it is not used.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

NASDAQ_URL = "https://api.nasdaq.com/api/quote/{symbol}/summary?assetclass=stocks"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/126.0 Safari/537.36")
TIMEOUT_S = 8.0
MAX_BYTES = 200_000                 # a normal answer is ~2 KB
MIN_CAP, MAX_CAP = 1e3, 2e13        # dollars; outside this the number is not a market cap
CACHE_TTL_S = 6 * 3600              # the dollar-block tiers are coarse; one lookup per symbol per session is enough
MISS_TTL_S = 15 * 60                # retry a failed lookup after a while, not on every call
_SYMBOL_RE = re.compile(r"^[A-Z]{1,6}([. ][A-Z]{1,2})?$")
_cache: dict[str, tuple[float, float | None]] = {}


def nasdaq_symbol(symbol: str) -> str | None:
    """IBKR symbol -> Nasdaq API symbol ('BRK B' -> 'BRK.B'); None if it is not a plain US stock symbol."""
    s = (symbol or "").strip().upper()
    if not _SYMBOL_RE.match(s):
        return None
    return s.replace(" ", ".")


def parse_nasdaq_market_cap(payload) -> float | None:
    """Dollar market cap out of the decoded JSON answer; None when absent ('N/A', ETFs) or implausible."""
    try:
        raw = payload["data"]["summaryData"]["MarketCap"]["value"]
    except (KeyError, TypeError):
        return None
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        return None
    text = str(raw).replace(",", "").replace("$", "").strip()
    if not re.fullmatch(r"\d{1,15}(\.\d{1,4})?", text):
        return None
    cap = float(text)
    if not math.isfinite(cap) or not (MIN_CAP <= cap <= MAX_CAP):
        return None
    return cap


def _fetch(symbol: str) -> float | None:
    url = NASDAQ_URL.format(symbol=urllib.parse.quote(symbol, safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        if resp.status != 200 or not resp.geturl().startswith("https://api.nasdaq.com/"):
            return None
        body = resp.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        return None
    return parse_nasdaq_market_cap(json.loads(body.decode("utf-8")))


def market_cap(symbol: str, fetch=_fetch, now=time.monotonic) -> float | None:
    """Blocking lookup (call it through asyncio.to_thread). Never raises; None = unknown."""
    sym = nasdaq_symbol(symbol)
    if sym is None:
        return None
    hit = _cache.get(sym)
    if hit is not None and now() - hit[0] < (CACHE_TTL_S if hit[1] is not None else MISS_TTL_S):
        return hit[1]
    try:
        cap = fetch(sym)
    except Exception as exc:
        log.warning("web market cap for %s failed: %s", sym, type(exc).__name__)
        cap = None
    _cache[sym] = (now(), cap)
    return cap
