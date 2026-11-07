"""Download Binance USDT-M futures history from data.binance.vision.

- Lists symbols straight from the bucket, so delisted contracts are included
  (no survivorship bias from today's exchangeInfo).
- Prefers monthly archives; fills the current, incomplete month with dailies.
- Verifies every zip against its .CHECKSUM (SHA-256) before keeping it.
"""
from __future__ import annotations

import hashlib
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import requests

from perp.config import RAW_DIR

LIST_URL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
FILE_URL = "https://data.binance.vision/"
UM = "data/futures/um"
_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
_session = requests.Session()


def _get(url: str, params: dict | None = None, tries: int = 5) -> requests.Response:
    delay = 2.0
    for i in range(tries):
        try:
            r = _session.get(url, params=params, timeout=60)
            if r.status_code == 200:
                return r
            if r.status_code == 404:
                r.raise_for_status()
        except requests.HTTPError:
            raise
        except requests.RequestException:
            if i == tries - 1:
                raise
        time.sleep(delay)
        delay *= 2
    r.raise_for_status()
    return r


def list_prefix(prefix: str) -> tuple[list[str], list[str]]:
    """Return (sub-prefixes, keys) under prefix, following S3 pagination."""
    dirs: list[str] = []
    keys: list[str] = []
    marker = ""
    while True:
        params = {"delimiter": "/", "prefix": prefix}
        if marker:
            params["marker"] = marker
        root = ET.fromstring(_get(LIST_URL, params).content)
        page_dirs = [e.text for e in root.findall("s3:CommonPrefixes/s3:Prefix", _NS)]
        page_keys = [e.text for e in root.findall("s3:Contents/s3:Key", _NS)]
        dirs += page_dirs
        keys += page_keys
        if root.findtext("s3:IsTruncated", namespaces=_NS) != "true":
            break
        marker = root.findtext("s3:NextMarker", namespaces=_NS) or max(page_dirs + page_keys)
    return dirs, keys


def list_symbols(dataset: str = "klines", freq: str = "monthly", quote: str = "USDT") -> list[str]:
    dirs, _ = list_prefix(f"{UM}/{freq}/{dataset}/")
    syms = [d.rstrip("/").rsplit("/", 1)[-1] for d in dirs]
    # USDT-margined perpetuals only: plain SYMBOLUSDT, no dated delivery contracts (_YYMMDD)
    return sorted(s for s in syms if s.endswith(quote) and "_" not in s)


@dataclass(frozen=True)
class RemoteFile:
    key: str  # path under bucket root

    @property
    def name(self) -> str:
        return self.key.rsplit("/", 1)[-1]

    @property
    def period(self) -> str:
        """'YYYY-MM' or 'YYYY-MM-DD' taken from the file name."""
        m = re.search(r"(\d{4}-\d{2}(?:-\d{2})?)\.zip$", self.name)
        return m.group(1) if m else ""     # a few archives have malformed names; callers skip them


def _sub(dataset: str, symbol: str, interval: str | None) -> str:
    return f"{dataset}/{symbol}/" + (f"{interval}/" if interval else "")


def plan_files(dataset: str, symbol: str, interval: str | None, start: str, end: str) -> list[RemoteFile]:
    """Monthly archives where available; daily files for days not covered by a month."""
    sub = _sub(dataset, symbol, interval)
    out: list[RemoteFile] = []
    months: set[str] = set()
    try:
        _, mkeys = list_prefix(f"{UM}/monthly/{sub}")
    except requests.HTTPError:
        mkeys = []
    for k in mkeys:
        if not k.endswith(".zip"):
            continue
        f = RemoteFile(k)
        if f.period and start[:7] <= f.period <= end[:7]:
            out.append(f)
            months.add(f.period)
    if dataset in ("fundingRate",):  # monthly only
        return out
    try:
        _, dkeys = list_prefix(f"{UM}/daily/{sub}")
    except requests.HTTPError:
        dkeys = []
    for k in dkeys:
        if not k.endswith(".zip"):
            continue
        f = RemoteFile(k)
        if f.period and start <= f.period <= end and f.period[:7] not in months:
            out.append(f)
    return sorted(out, key=lambda f: f.period)


def local_path(f: RemoteFile) -> Path:
    return RAW_DIR / f.key.removeprefix(UM + "/")


def download(f: RemoteFile) -> tuple[Path, str]:
    """Download and checksum-verify. Returns (path, sha256). Idempotent."""
    dst = local_path(f)
    ok_marker = dst.with_suffix(".zip.ok")
    if dst.exists() and ok_marker.exists():
        return dst, ok_marker.read_text().strip()
    dst.parent.mkdir(parents=True, exist_ok=True)
    expected = _get(FILE_URL + f.key + ".CHECKSUM").text.split()[0].strip().lower()
    body = _get(FILE_URL + f.key).content
    digest = hashlib.sha256(body).hexdigest()
    if digest != expected:
        raise ValueError(f"checksum mismatch {f.key}: {digest} != {expected}")
    tmp = dst.with_suffix(".zip.part")
    tmp.write_bytes(body)
    tmp.replace(dst)
    ok_marker.write_text(digest)
    return dst, digest


def download_many(files: list[RemoteFile], workers: int = 16) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Returns ({key: sha256}, [(key, error)])."""
    done: dict[str, str] = {}
    errors: list[tuple[str, str]] = []
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(download, f): f for f in files}
        for fut in as_completed(futs):
            f = futs[fut]
            try:
                _, h = fut.result()
                done[f.key] = h
            except Exception as e:  # noqa: BLE001 - report every failure
                errors.append((f.key, repr(e)))
    return done, errors


def listing_months(symbols: list[str], workers: int = 16) -> dict[str, str]:
    """Earliest monthly 1d-kline archive per symbol ('YYYY-MM'), i.e. its listing month
    as far as Binance Vision knows. Symbols with only daily files map to their first day."""
    def one(sym: str) -> tuple[str, str | None]:
        for freq in ("monthly", "daily"):
            try:
                _, keys = list_prefix(f"{UM}/{freq}/klines/{sym}/1d/")
            except requests.HTTPError:
                continue
            periods = [RemoteFile(k).period for k in keys if k.endswith(".zip")]
            if periods:
                return sym, min(periods)
        return sym, None
    with ThreadPoolExecutor(workers) as ex:
        return {s: p for s, p in ex.map(one, symbols) if p}
