"""按 candidates.json 的排名下载 1m K 线与资金费率（2024-09 → 2026-10，SHA256 校验）；
有任何缺月的币剔除并顺延，直到凑满 NB_TARGET 个。输出 newbatch/data/{SYM}_1m.parquet、newbatch/selected.json"""
from __future__ import annotations

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_fast_move_ml"))
from fetch_data import BASE, KLINE_COLS, fetch_zip, months, read_zip_csv  # noqa: E402
from nb_select import NB_TARGET  # noqa: E402

OUT = ROOT / "newbatch" / "data"


def one(sym):
    cache = OUT / "raw" / sym; cache.mkdir(parents=True, exist_ok=True)
    kl, fr, miss = [], [], []
    for m in months("2024-09", "2026-10"):
        b = fetch_zip(f"{BASE}/klines/{sym}/1m/{sym}-1m-{m}.zip", cache)
        (kl.append(read_zip_csv(b, KLINE_COLS)) if b is not None else miss.append(m))
        fb = fetch_zip(f"{BASE}/fundingRate/{sym}/{sym}-fundingRate-{m}.zip", cache)
        if fb is not None:
            fr.append(read_zip_csv(fb, None))
    if miss:
        return sym, {"missing_months": miss}
    df = pd.concat(kl, ignore_index=True).drop(columns=["ignore"]).astype({"open_time": "int64"})
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in ("open", "high", "low", "close", "volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        df[c] = df[c].astype("float64")
    p = OUT / f"{sym}_1m.parquet"; df.to_parquet(p, index=False)
    if fr:
        f = pd.concat(fr, ignore_index=True); f.columns = [str(c) for c in f.columns]
        tcol = "calc_time" if "calc_time" in f.columns else f.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in f.columns else f.columns[-1]
        f[[tcol, rcol]].rename(columns={tcol: "time", rcol: "rate"}).drop_duplicates("time").sort_values("time") \
            .to_csv(OUT / f"{sym}_funding.csv", index=False)
    print(sym, len(df), flush=True)
    return sym, {"missing_months": [], "rows": len(df), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    ranked = [x["symbol"] for x in json.loads((ROOT / "newbatch" / "candidates.json").read_text())["ranked_by_qvol_2024Q4"]]
    done, dropped, pos = {}, {}, 0
    while len(done) < NB_TARGET and pos < len(ranked):
        batch = ranked[pos:pos + (NB_TARGET - len(done))]; pos += len(batch)
        with ThreadPoolExecutor(6) as ex:
            for s, info in ex.map(one, batch):
                (done if not info["missing_months"] else dropped)[s] = info
    order = [s for s in ranked if s in done][:NB_TARGET]
    (ROOT / "newbatch" / "selected.json").write_text(json.dumps(
        {"selected": order, "dropped_missing_months": {s: v["missing_months"] for s, v in dropped.items()},
         "sha256": {s: done[s]["sha256"] for s in order}}, indent=1))
    print("selected", len(order), order); print("dropped", list(dropped))


if __name__ == "__main__":
    main()
