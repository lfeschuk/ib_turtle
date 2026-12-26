"""Project paths and shared constants."""

from __future__ import annotations
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PRICES = DATA / "prices"
OUT = ROOT / "out"

# SEC asks automated clients to identify themselves.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "SEPA research research@example.com")

for _p in (DATA, PRICES, OUT):
    _p.mkdir(parents=True, exist_ok=True)
