"""CLI: download Binance Vision archives, verify, convert to Parquet, write a manifest.

    python -m perp.data.fetch klines --interval 1d --symbols ALL
    python -m perp.data.fetch klines --interval 1m --symbols-file data/universe_1m.txt --start 2024-01-01
    python -m perp.data.fetch fundingRate --symbols ALL
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import polars as pl

from perp.config import DATA_DIR, DATA_START, HOLDOUT_END, PARQUET_DIR
from perp.data import vision

KLINE_COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time",
              "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
KLINE_SCHEMA = {"open_time": pl.Int64, "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
                "close": pl.Float64, "volume": pl.Float64, "close_time": pl.Int64,
                "quote_volume": pl.Float64, "count": pl.Int64, "taker_buy_volume": pl.Float64,
                "taker_buy_quote_volume": pl.Float64}
KLINE_DATASETS = {"klines", "markPriceKlines", "indexPriceKlines", "premiumIndexKlines"}


def _read_csv_from_zip(path: Path) -> bytes:
    with zipfile.ZipFile(path) as z:
        return z.read(z.namelist()[0])


def parse(dataset: str, path: Path, prune: bool = False) -> pl.DataFrame:
    raw = _read_csv_from_zip(path)
    has_header = not raw[:1].isdigit()
    if dataset in KLINE_DATASETS:
        df = pl.read_csv(io.BytesIO(raw), has_header=has_header, new_columns=KLINE_COLS,
                         schema_overrides=KLINE_SCHEMA, infer_schema_length=0)
        df = df.drop("ignore").with_columns([pl.col(c).cast(t) for c, t in KLINE_SCHEMA.items()])
        if dataset != "klines":   # mark/index/premium: volume columns are meaningless
            df = df.select("open_time", "open", "high", "low", "close", "close_time")
        # some archives use microseconds; normalise to ms
        df = df.with_columns([
            pl.when(pl.col(c) > 10**14).then(pl.col(c) // 1000).otherwise(pl.col(c)).alias(c)
            for c in ("open_time", "close_time")])
        df = df.unique("open_time", keep="last").sort("open_time")
        return df.drop("close_time", "volume", "taker_buy_volume", strict=False) if prune else df
    if dataset == "fundingRate":
        df = pl.read_csv(io.BytesIO(raw), has_header=True)
        return df.rename({"calc_time": "time"}).with_columns(
            pl.col("time").cast(pl.Int64), pl.col("funding_interval_hours").cast(pl.Int64),
            pl.col("last_funding_rate").cast(pl.Float64)).sort("time")
    if dataset == "metrics":
        df = pl.read_csv(io.BytesIO(raw), has_header=True, infer_schema_length=0)
        df = df.with_columns(
            pl.col("create_time").str.to_datetime("%Y-%m-%d %H:%M:%S", time_zone="UTC")
            .dt.epoch("ms").alias("time")).drop("create_time", "symbol")
        return df.with_columns([pl.col(c).cast(pl.Float64) for c in df.columns if c != "time"]) \
                 .unique("time", keep="last").sort("time")
    raise ValueError(dataset)


def parquet_path(f: vision.RemoteFile) -> Path:
    return PARQUET_DIR / vision.local_path(f).relative_to(vision.RAW_DIR).with_suffix(".parquet")


def convert(dataset: str, f: vision.RemoteFile, keep_zip: bool, prune: bool = False) -> tuple[str, int]:
    src = vision.local_path(f)
    dst = parquet_path(f)
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        df = parse(dataset, src, prune)
        df.write_parquet(dst, compression="zstd")
    n = pl.scan_parquet(dst).select(pl.len()).collect().item()
    if not keep_zip:
        src.unlink(missing_ok=True)  # .ok marker keeps the verified sha256
    return f.key, n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset", choices=sorted(KLINE_DATASETS | {"fundingRate", "metrics"}))
    ap.add_argument("--interval")
    ap.add_argument("--symbols", default="")
    ap.add_argument("--symbols-file")
    ap.add_argument("--start", default=DATA_START)
    ap.add_argument("--end", default=HOLDOUT_END)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--keep-zip", action="store_true")
    ap.add_argument("--plan-file", help="parquet with (symbol, m) rows: download only these months")
    ap.add_argument("--prune", action="store_true", help="drop columns the research never uses")
    a = ap.parse_args(argv)

    month_filter: dict[str, set[str]] | None = None
    if a.plan_file:
        plan = pl.read_parquet(a.plan_file)
        month_filter = {}
        for sym, m in zip(plan["symbol"].to_list(), plan["m"].to_list()):
            month_filter.setdefault(sym, set()).add(f"{m.year:04d}-{m.month:02d}")
        symbols = sorted(month_filter)
    elif a.symbols_file:
        symbols = [s.strip() for s in Path(a.symbols_file).read_text().split() if s.strip()]
    elif a.symbols.upper() == "ALL":
        freq = "daily" if a.dataset == "metrics" else "monthly"
        symbols = sorted(set(vision.list_symbols(a.dataset, freq)) | set(vision.list_symbols(a.dataset, "daily"))) \
            if a.dataset != "fundingRate" else vision.list_symbols(a.dataset, "monthly")
    else:
        symbols = [s for s in a.symbols.split(",") if s]
    interval = a.interval if a.dataset in KLINE_DATASETS else None
    print(f"[plan] {a.dataset} {interval or ''} {len(symbols)} symbols {a.start}..{a.end}", flush=True)

    with ThreadPoolExecutor(a.workers) as ex:
        plans = list(ex.map(lambda s: vision.plan_files(a.dataset, s, interval, a.start, a.end), symbols))
    files = [f for p in plans for f in p]
    if month_filter is not None:
        files = [f for f in files if f.period[:7] in month_filter.get(f.key.split("/")[-3 if interval else -2], set())]
    print(f"[plan] {len(files)} files", flush=True)

    hashes, errors = vision.download_many(files, workers=a.workers)
    print(f"[download] ok={len(hashes)} errors={len(errors)}", flush=True)
    ok_files = [f for f in files if f.key in hashes]
    rows: dict[str, int] = {}
    conv_errors: list[tuple[str, str]] = []

    def _conv(f):
        try:
            return convert(a.dataset, f, a.keep_zip, a.prune)
        except Exception as e:  # noqa: BLE001
            conv_errors.append((f.key, repr(e)))
            return None
    with ThreadPoolExecutor(max(1, a.workers // 4)) as ex:
        for r in ex.map(_conv, ok_files):
            if r:
                rows[r[0]] = r[1]
    print(f"[convert] ok={len(rows)} errors={len(conv_errors)}", flush=True)

    tag = f"{a.dataset}_{interval}" if interval else a.dataset
    man_path = DATA_DIR / "manifests" / f"{tag}.json"
    man_path.parent.mkdir(parents=True, exist_ok=True)
    old = json.loads(man_path.read_text()) if man_path.exists() else {"files": {}}
    for k, h in hashes.items():
        if k in rows:
            old["files"][k] = {"sha256": h, "rows": rows[k]}
    old["updated_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old["errors"] = errors + conv_errors
    man_path.write_text(json.dumps(old, indent=1, sort_keys=True))
    for k, e in (errors + conv_errors)[:20]:
        print("[error]", k, e, file=sys.stderr)
    return 0 if not (errors or conv_errors) else 1


if __name__ == "__main__":
    raise SystemExit(main())
