"""IBKR short-stock availability and fee file (ftp2.interactivebrokers.com/usa.txt), without research imports."""
from __future__ import annotations

import ftplib
import io
import logging
import math
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)


def _parse_avail(raw: str) -> float | None:
    s = raw.strip().lstrip(">").replace(",", "")
    if not s or s.upper() == "NA":
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return max(0.0, v) if math.isfinite(v) else None


class BorrowTable:
    """Annual borrow fee, rebate, and FTP availability from IBKR's short-stock file (refreshed every ~15 min)."""

    def __init__(self, cache_path: Path, max_age_s: float = 900.0):
        self.cache_path = cache_path
        self.max_age_s = float(max_age_s)
        self._fees: dict[str, float] = {}
        self._rebates: dict[str, float] = {}
        self._avail: dict[str, float] = {}
        self._file_ts: str = ""
        self._loaded_at = 0.0
        self._loaded_mtime = 0.0

    def _download(self) -> None:
        ftp = ftplib.FTP("ftp2.interactivebrokers.com", timeout=20)
        try:
            ftp.login("shortstock", "")
            buf = io.BytesIO()
            ftp.retrbinary("RETR usa.txt", buf.write)
        finally:
            ftp.close()
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_bytes(buf.getvalue())
        os.replace(tmp, self.cache_path)

    def _parse(self) -> None:
        fees: dict[str, float] = {}
        rebates: dict[str, float] = {}
        avail: dict[str, float] = {}
        file_ts = ""
        for line in self.cache_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("#"):
                up = line.lstrip("#").strip()
                if up.startswith("BOF|"):
                    bparts = up.split("|")
                    if len(bparts) >= 3:
                        file_ts = f"{bparts[1].strip()} {bparts[2].strip()}"
                continue
            parts = line.split("|")
            if len(parts) < 8 or parts[0] == "SYM":
                continue
            sym = parts[0].strip()
            if not sym:
                continue
            try:
                fee = float(parts[6]) / 100.0
            except ValueError:
                continue
            if math.isfinite(fee):
                fees[sym] = max(0.0, fee)
            try:
                reb = float(parts[5]) / 100.0
                if math.isfinite(reb):
                    rebates[sym] = reb
            except ValueError:
                pass
            av = _parse_avail(parts[7])
            if av is not None:
                avail[sym] = av
        self._fees = fees
        self._rebates = rebates
        self._avail = avail
        self._file_ts = file_ts
        self._loaded_at = time.time()
        try:
            self._loaded_mtime = self.cache_path.stat().st_mtime
        except OSError:
            self._loaded_mtime = self._loaded_at

    def refresh(self, force: bool = False) -> None:
        now = time.time()
        exists = self.cache_path.exists()
        mtime = self.cache_path.stat().st_mtime if exists else 0.0
        fresh_file = exists and 0.0 <= (now - mtime) < self.max_age_s
        downloaded = False
        if force or not fresh_file:
            try:
                self._download()
                downloaded = True
                exists = self.cache_path.exists()
                mtime = self.cache_path.stat().st_mtime if exists else 0.0
            except Exception as exc:  # keep the last good copy
                log.warning("could not refresh the IBKR short-stock file: %s", type(exc).__name__)
        if exists and (downloaded or not self._fees or mtime != self._loaded_mtime):
            self._parse()
        elif exists:
            self._loaded_at = now

    def _ensure_loaded(self) -> None:
        now = time.time()
        if not self._fees or (now - self._loaded_at) > self.max_age_s:
            self.refresh()
        elif self.cache_path.exists():
            try:
                if self.cache_path.stat().st_mtime != self._loaded_mtime:
                    self._parse()
            except OSError:
                pass

    def fee(self, symbol: str) -> float | None:
        self._ensure_loaded()
        return self._fees.get(symbol)

    def info(self, symbol: str) -> dict:
        self._ensure_loaded()
        age_s = None
        if self.cache_path.exists():
            try:
                age_s = round(max(0.0, time.time() - self.cache_path.stat().st_mtime), 1)
            except OSError:
                age_s = None
        return {
            "fee": self._fees.get(symbol),
            "rebate": self._rebates.get(symbol),
            "ftp_available": self._avail.get(symbol),
            "file_ts": self._file_ts,
            "file_age_s": age_s,
        }
