"""从 data.binance.vision 下载 USDT-M 永续 K 线与资金费率月度归档。

- 每个 zip 用官方 .CHECKSUM 校验 SHA256；
- 合并为 data/{SYMBOL}_{INTERVAL}.csv 与 data/{SYMBOL}_funding.csv；
- 检查 K 线连续性并写出 data/manifest.json（文件摘要、时间范围、缺口）。

用法：python fetch_data.py [--symbols BTCUSDT ETHUSDT]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import time
import urllib.error
import urllib.request
import zipfile

import pandas as pd

import config as C

BASE = "https://data.binance.vision/data/futures/um/monthly"
KLINE_COLS = [
    "open_time", "open", "high", "low", "close", "volume", "close_time",
    "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore",
]


def months(start: str, end: str) -> list[str]:
    return [p.strftime("%Y-%m") for p in pd.period_range(start, end, freq="M")]


def _get(url: str, retries: int = 4) -> bytes | None:
    for i in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except Exception as e:  # 网络抖动
            err = e
        time.sleep(2 ** (i + 1))
    raise RuntimeError(f"下载失败 {url}: {err}")


def fetch_zip(url: str, cache_dir) -> bytes | None:
    """下载并校验 zip；已缓存且校验通过时直接复用。"""
    name = url.rsplit("/", 1)[-1]
    path = cache_dir / name
    checksum = _get(url + ".CHECKSUM")
    if checksum is None:
        return None
    expect = checksum.decode().split()[0]
    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == expect:
        return path.read_bytes()
    blob = _get(url)
    if blob is None:
        return None
    got = hashlib.sha256(blob).hexdigest()
    if got != expect:
        raise RuntimeError(f"SHA256 不匹配 {name}: {got} != {expect}")
    path.write_bytes(blob)
    return blob


def read_zip_csv(blob: bytes, cols: list[str] | None) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        raw = z.read(z.namelist()[0])
    first = raw.split(b"\n", 1)[0]
    has_header = not first[:1].isdigit()
    df = pd.read_csv(io.BytesIO(raw), header=0 if has_header else None)
    if cols is not None:
        df.columns = cols
    return df


def fetch_symbol(symbol: str) -> dict:
    cache = C.DATA_DIR / "raw" / symbol
    cache.mkdir(parents=True, exist_ok=True)
    kl, fr, missing_k = [], [], []
    for m in months(C.DATA_START, C.DATA_END):
        url = f"{BASE}/klines/{symbol}/{C.INTERVAL}/{symbol}-{C.INTERVAL}-{m}.zip"
        blob = fetch_zip(url, cache)
        if blob is None:
            missing_k.append(m)
        else:
            kl.append(read_zip_csv(blob, KLINE_COLS))
        furl = f"{BASE}/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip"
        fblob = fetch_zip(furl, cache)
        if fblob is not None:
            fr.append(read_zip_csv(fblob, None))
    if not kl:
        raise RuntimeError(f"{symbol} 没有任何 K 线数据")

    df = pd.concat(kl, ignore_index=True)
    df = df.drop(columns=["ignore"]).astype({"open_time": "int64"})
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    diffs = df["open_time"].diff().dropna()
    gaps = df.loc[diffs.index[diffs != C.BAR_MS], "open_time"]
    gap_list = [
        {
            "after": pd.to_datetime(int(df.loc[i - 1, "open_time"]), unit="ms").isoformat(),
            "before": pd.to_datetime(int(t), unit="ms").isoformat(),
            "missing_bars": int((t - df.loc[i - 1, "open_time"]) // C.BAR_MS - 1),
        }
        for i, t in gaps.items()
    ]
    out = C.DATA_DIR / f"{symbol}_{C.INTERVAL}.csv"
    df.to_csv(out, index=False)

    info = {
        "symbol": symbol,
        "kline_file": out.name,
        "kline_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
        "rows": len(df),
        "first_open": pd.to_datetime(int(df.open_time.iloc[0]), unit="ms").isoformat(),
        "last_open": pd.to_datetime(int(df.open_time.iloc[-1]), unit="ms").isoformat(),
        "missing_months": missing_k,
        "gaps": gap_list,
    }
    if fr:
        f = pd.concat(fr, ignore_index=True)
        f.columns = [str(c) for c in f.columns]
        tcol = "calc_time" if "calc_time" in f.columns else f.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in f.columns else f.columns[-1]
        f = f[[tcol, rcol]].rename(columns={tcol: "time", rcol: "rate"})
        f = f.drop_duplicates("time").sort_values("time")
        fout = C.DATA_DIR / f"{symbol}_funding.csv"
        f.to_csv(fout, index=False)
        info.update(
            funding_file=fout.name,
            funding_rows=len(f),
            funding_first=pd.to_datetime(int(f.time.iloc[0]), unit="ms").isoformat(),
            funding_sha256=hashlib.sha256(fout.read_bytes()).hexdigest(),
        )
    return info


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="*", default=C.SYMBOLS)
    args = ap.parse_args()
    C.DATA_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {"source": BASE, "interval": C.INTERVAL, "symbols": {}}
    for s in args.symbols:
        info = fetch_symbol(s)
        manifest["symbols"][s] = info
        print(f"{s}: {info['rows']} 行 {info['first_open']} → {info['last_open']} "
              f"缺口 {len(info['gaps'])} 处, 缺月 {info['missing_months'][:3]}"
              f"{'…' if len(info['missing_months']) > 3 else ''}")
    (C.DATA_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
