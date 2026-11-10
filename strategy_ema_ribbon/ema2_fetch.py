"""下载 v2 最终检验用的两组“未看过”数据（data.binance.vision，SHA256 校验）。
- 时间留出：原 12 个币 2019-12 → 2021-12 的 1m K 线（12 月用于指标预热）
- 币种留出：14 个新币 2024-09 → 2026-10 的 1m K 线（2024-09–12 用于预热），有缺月的币整体排除（不看收益）
输出 data/hold_time/{SYM}_1m.parquet、data/hold_coin/{SYM}_1m.parquet、对应 *_funding.csv、manifest.json
"""
from __future__ import annotations

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

import ema_config as E

sys.path.insert(0, str(E.ROOT.parent / "strategy_fast_move_ml"))
from fetch_data import BASE, KLINE_COLS, fetch_zip, months, read_zip_csv  # noqa: E402

NEW_COINS = ["BCHUSDT", "ETCUSDT", "ATOMUSDT", "NEARUSDT", "FILUSDT", "UNIUSDT", "AAVEUSDT",
             "APTUSDT", "ARBUSDT", "OPUSDT", "INJUSDT", "SUIUSDT", "XLMUSDT", "ICPUSDT"]
JOBS = [("hold_time", E.SYMBOLS, "2019-12", "2021-12"), ("hold_coin", NEW_COINS, "2024-09", "2026-10")]


def one(args):
    group, sym, m0, m1 = args
    out_dir = E.DATA_DIR / group; cache = E.DATA_DIR / "raw" / sym
    out_dir.mkdir(parents=True, exist_ok=True); cache.mkdir(parents=True, exist_ok=True)
    kl, fr, miss = [], [], []
    for m in months(m0, m1):
        b = fetch_zip(f"{BASE}/klines/{sym}/1m/{sym}-1m-{m}.zip", cache)
        (kl.append(read_zip_csv(b, KLINE_COLS)) if b is not None else miss.append(m))
        fb = fetch_zip(f"{BASE}/fundingRate/{sym}/{sym}-fundingRate-{m}.zip", cache)
        if fb is not None:
            fr.append(read_zip_csv(fb, None))
    if not kl:
        return group, sym, {"missing_months": miss, "rows": 0}
    df = pd.concat(kl, ignore_index=True).drop(columns=["ignore"]).astype({"open_time": "int64"})
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in ("open", "high", "low", "close", "volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        df[c] = df[c].astype("float64")
    p = out_dir / f"{sym}_1m.parquet"; df.to_parquet(p, index=False)
    if fr:
        f = pd.concat(fr, ignore_index=True); f.columns = [str(c) for c in f.columns]
        tcol = "calc_time" if "calc_time" in f.columns else f.columns[0]
        rcol = "last_funding_rate" if "last_funding_rate" in f.columns else f.columns[-1]
        f[[tcol, rcol]].rename(columns={tcol: "time", rcol: "rate"}).drop_duplicates("time").sort_values("time") \
            .to_csv(out_dir / f"{sym}_funding.csv", index=False)
    info = {"rows": len(df), "first": str(pd.to_datetime(int(df.open_time.iloc[0]), unit="ms")),
            "last": str(pd.to_datetime(int(df.open_time.iloc[-1]), unit="ms")), "missing_months": miss,
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
    print(group, sym, {k: v for k, v in info.items() if k != "sha256"}, flush=True)
    return group, sym, info


def main():
    tasks = [(g, s, a, b) for g, syms, a, b in JOBS for s in syms]
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(one, tasks))
    man = {}
    for g, s, info in res:
        man.setdefault(g, {})[s] = info
    (E.DATA_DIR / "holdout_manifest.json").write_text(json.dumps(man, indent=2))


if __name__ == "__main__":
    main()
