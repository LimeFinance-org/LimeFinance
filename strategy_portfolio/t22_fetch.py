"""第 1 项检验的数据：2022–2024 年、原 12 个币以外的币（这段时间从未被任何研究线使用）。

选币规则（预先写死，只用测试期之前的信息）
1. 全部 USDT 永续（名称以 USDT 结尾、不含“_”），排除原 12 个币与指数类合约；
2. 2021-12 的月度日线归档存在（即 2021 年底前已上线）；之后是否下架不影响入选（下架的币保留，检查幸存者偏差）；
3. 按 2021-10 → 2021-12 日线的日均成交额（quote volume）降序，取前 100 个。
下载 2021-12 → 2024-12 的 1m K 线与资金费率（SHA256 校验；只存需要的列；合并后删除原始 zip）。
中途下架的币：数据到下架为止；中间缺月的币照常保留，缺口在回测中按“不连续”处理。
输出 t22/selected.json、t22/data/{SYM}_1m.parquet
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_fast_move_ml"))
from fetch_data import BASE, KLINE_COLS, _get, fetch_zip, months, read_zip_csv  # noqa: E402
from nb_select import NON_ASSET, symbols  # noqa: E402

ORIG12 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT", "DOTUSDT", "TRXUSDT"]
N = 100
OUT = ROOT / "t22" / "data"
COLS = ["open_time", "open", "high", "low", "close", "volume", "quote_volume"]


def qvol_2021q4(sym):
    try:
        return _qvol(sym)
    except Exception as e:  # 网络错误：记为未入选并打印
        print("qvol failed", sym, e, flush=True)
        return sym, None


def _qvol(sym):
    if _get(f"{BASE}/klines/{sym}/1d/{sym}-1d-2021-12.zip.CHECKSUM", retries=2) is None:
        return sym, None
    tot, days = 0.0, 0
    for m in ("2021-10", "2021-11", "2021-12"):
        b = _get(f"{BASE}/klines/{sym}/1d/{sym}-1d-{m}.zip", retries=3)
        if b is None:
            continue
        with zipfile.ZipFile(io.BytesIO(b)) as z:
            raw = z.read(z.namelist()[0])
        df = pd.read_csv(io.BytesIO(raw), header=None if raw[:1].isdigit() else 0)
        tot += float(pd.to_numeric(df.iloc[:, 7], errors="coerce").sum()); days += len(df)
    return sym, (tot / days if days else None)


def one(sym, start="2021-12"):
    out = OUT
    cache = out / "raw" / sym; cache.mkdir(parents=True, exist_ok=True)
    kl, fr, have = [], [], []
    for m in months(start, "2024-12"):
        b = fetch_zip(f"{BASE}/klines/{sym}/1m/{sym}-1m-{m}.zip", cache)
        if b is not None:
            kl.append(read_zip_csv(b, KLINE_COLS)); have.append(m)
        fb = fetch_zip(f"{BASE}/fundingRate/{sym}/{sym}-fundingRate-{m}.zip", cache)
        if fb is not None:
            fr.append(read_zip_csv(fb, None))
    shutil.rmtree(cache, ignore_errors=True)
    if not kl:
        return sym, {"months": []}
    df = pd.concat(kl, ignore_index=True)[COLS].astype({"open_time": "int64"})
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype("float64")
    df[["volume", "quote_volume"]] = df[["volume", "quote_volume"]].astype("float32")
    p = OUT / f"{sym}_1m.parquet"; df.to_parquet(p, index=False, compression="zstd")
    if fr:
        f = pd.concat(fr, ignore_index=True); f.columns = [str(c) for c in f.columns]
        tcol = "calc_time" if "calc_time" in f.columns else f.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in f.columns else f.columns[-1]
        f[[tcol, rcol]].rename(columns={tcol: "time", rcol: "rate"}).drop_duplicates("time").sort_values("time").to_csv(OUT / f"{sym}_funding.csv", index=False)
    print(sym, len(df), have[0], have[-1], flush=True)
    return sym, {"months": have, "first": have[0], "last": have[-1], "rows": len(df), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    syms = [s for s in symbols() if s.isascii() and s.endswith("USDT") and "_" not in s and s not in ORIG12 and s not in NON_ASSET]
    with ThreadPoolExecutor(16) as ex:
        vol = dict(ex.map(qvol_2021q4, syms))
    ranked = sorted([(s, v) for s, v in vol.items() if v], key=lambda x: -x[1])
    pick = [s for s, _ in ranked[:N]]
    print("listed by 2021-12:", len(ranked), "| picked", len(pick), pick, flush=True)
    with ThreadPoolExecutor(6) as ex:
        info = dict(ex.map(one, pick))
    exp = len(months("2021-12", "2024-12"))
    (ROOT / "t22" / "selected.json").write_text(json.dumps({
        "rule": __doc__, "n_listed_by_2021_12": len(ranked), "ranked_2021q4": [{"symbol": s, "avg_daily_quote_volume": round(v)} for s, v in ranked],
        "selected": [s for s in pick if info[s]["months"]],
        "ended_early": {s: info[s]["last"] for s in pick if info[s]["months"] and info[s]["last"] < "2024-12"},
        "missing_months": {s: exp - len(info[s]["months"]) for s in pick if info[s]["months"] and len(info[s]["months"]) < exp},
        "sha256": {s: info[s]["sha256"] for s in pick if info[s]["months"]}}, indent=1))
    print("done")


if __name__ == "__main__":
    main()
