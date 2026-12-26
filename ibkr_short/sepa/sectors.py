"""Sector labels: SEC SIC codes (bulk submissions.zip) mapped to Ken French's 12 industries."""

from __future__ import annotations
import io
import json
import re
import zipfile

import pandas as pd
import requests

from .paths import DATA, SEC_USER_AGENT
from .universe import load_universe

SUB_URL = "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"
FF12_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/Siccodes12.zip"
FF12_NAMES = {1: "NoDur", 2: "Durbl", 3: "Manuf", 4: "Enrgy", 5: "Chems", 6: "BusEq", 7: "Telcm", 8: "Utils",
              9: "Shops", 10: "Hlth", 11: "Money", 12: "Other"}


def ff12_ranges() -> list[tuple[int, int, int]]:
    """(lo, hi, industry) SIC ranges from French's Siccodes12 definition file."""
    z = zipfile.ZipFile(io.BytesIO(requests.get(FF12_URL, timeout=60).content))
    txt = z.read(z.namelist()[0]).decode("latin-1")
    out, cur = [], None
    for line in txt.splitlines():
        m = re.match(r"^\s*(\d+)\s+\w+", line)
        r = re.match(r"^\s*(\d{4})-(\d{4})", line)
        if r and cur is not None:
            out.append((int(r.group(1)), int(r.group(2)), cur))
        elif m and not r:
            cur = int(m.group(1))
    return out


def sic_to_ff12(sic: int | None, ranges) -> int:
    if sic is None or sic != sic:
        return 12
    for lo, hi, ind in ranges:
        if lo <= sic <= hi:
            return ind
    return 12


def build_sectors(refresh: bool = False) -> pd.DataFrame:
    path = DATA / "edgar" / "submissions.zip"
    if refresh or not path.exists():
        with requests.get(SUB_URL, headers={"User-Agent": SEC_USER_AGENT}, stream=True, timeout=600) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_content(1 << 22):
                    f.write(chunk)
    uni = load_universe()
    ciks = {int(c) for c in uni["cik"].dropna()}
    sic = {}
    with zipfile.ZipFile(path) as z:
        for cik in ciks:
            name = f"CIK{cik:010d}.json"
            try:
                d = json.loads(z.read(name))
            except KeyError:
                continue
            s = d.get("sic")
            sic[cik] = int(s) if s not in (None, "") else None
    ranges = ff12_ranges()
    uni["sic"] = uni["cik"].map(lambda c: sic.get(int(c)) if c == c and c is not None else None)
    uni["ff12"] = uni["sic"].map(lambda s: sic_to_ff12(s, ranges))
    uni["sector"] = uni["ff12"].map(FF12_NAMES)
    uni[["ticker", "cik", "sic", "ff12", "sector"]].to_csv(DATA / "sectors.csv", index=False)
    return uni


def load_sectors() -> pd.DataFrame:
    return pd.read_csv(DATA / "sectors.csv", keep_default_na=False, na_values=[""])


if __name__ == "__main__":
    u = build_sectors()
    print(u["sector"].value_counts())
    print("with SIC:", u["sic"].notna().sum(), "of", len(u))
