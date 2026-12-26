"""Stock universe: currently listed US common stocks (Nasdaq Trader directories) + SEC CIKs.

Note: this is a list of *today's* listings, so any backtest on it is survivorship-biased
(stocks that were delisted, went bust or were acquired are missing).
"""

from __future__ import annotations
import io
import re

import pandas as pd
import requests

from .paths import DATA, SEC_USER_AGENT

NASDAQ_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
SEC_URL = "https://www.sec.gov/files/company_tickers_exchange.json"

BENCHMARKS = ["SPY", "QQQ", "IWM", "MDY", "RSP", "^GSPC", "^IXIC", "^IRX"]

# Securities that are not plain operating-company common stock.
_EXCLUDE_NAME = re.compile(
    r"warrant|\brights?\b|\bunits?\b|preferred|\bpfd\b|\bnotes?\b|debenture|%|\bfund\b|"
    r"closed[- ]end|acquisition corp|acquisition company|blank check|beneficial interest|"
    r"\betn\b|exchange[- ]traded|liquidating|\bbaby bond|subordinated|contingent value",
    re.I,
)


def _read_pipe(url: str) -> pd.DataFrame:
    txt = requests.get(url, timeout=60).text
    lines = [ln for ln in txt.splitlines() if not ln.startswith("File Creation Time")]
    # keep_default_na=False: tickers such as "NA" must not become NaN.
    return pd.read_csv(io.StringIO("\n".join(lines)), sep="|", dtype=str, keep_default_na=False)


def _yahoo_symbol(sym: str) -> str | None:
    if any(ch in sym for ch in "$^+=*#"):
        return None
    if "." in sym:
        base, suf = sym.split(".", 1)
        if len(suf) == 1 and suf in "ABCDEFK":  # share classes such as BRK.B
            return f"{base}-{suf}"
        return None  # .WS / .U / .R and friends
    return sym


def build_universe(save: bool = True) -> pd.DataFrame:
    nas = _read_pipe(NASDAQ_URL)
    nas = nas[(nas["ETF"] == "N") & (nas["Test Issue"] == "N") & (nas["NextShares"] != "Y")]
    nas = pd.DataFrame({"symbol": nas["Symbol"], "name": nas["Security Name"], "exchange": "NASDAQ"})

    oth = _read_pipe(OTHER_URL)
    oth = oth[(oth["ETF"] == "N") & (oth["Test Issue"] == "N")]
    exch_map = {"N": "NYSE", "A": "NYSE American", "P": "NYSE Arca", "Z": "Cboe BZX", "V": "IEX"}
    oth = pd.DataFrame(
        {"symbol": oth["ACT Symbol"], "name": oth["Security Name"], "exchange": oth["Exchange"].map(exch_map)}
    )

    uni = pd.concat([nas, oth], ignore_index=True)
    uni = uni[~uni["name"].str.contains(_EXCLUDE_NAME)]
    uni["ticker"] = uni["symbol"].map(_yahoo_symbol)
    uni = uni.dropna(subset=["ticker"]).drop_duplicates("ticker")

    sec = requests.get(SEC_URL, headers={"User-Agent": SEC_USER_AGENT}, timeout=60).json()
    sec = pd.DataFrame(sec["data"], columns=sec["fields"])
    sec["ticker"] = sec["ticker"].str.upper().str.replace(".", "-", regex=False)
    sec = sec.drop_duplicates("ticker")[["ticker", "cik"]]
    uni = uni.merge(sec, on="ticker", how="left")
    uni["cik"] = uni["cik"].astype("Int64")
    uni = uni.sort_values("ticker").reset_index(drop=True)[["ticker", "name", "exchange", "cik"]]
    if save:
        uni.to_csv(DATA / "universe.csv", index=False)
    return uni


def load_universe() -> pd.DataFrame:
    return pd.read_csv(DATA / "universe.csv", dtype={"ticker": str}, keep_default_na=False,
                       converters={"cik": lambda s: int(s) if s else None})


if __name__ == "__main__":
    u = build_universe()
    print(len(u), "tickers;", u["cik"].notna().sum(), "with CIK")
    print(u["exchange"].value_counts())
