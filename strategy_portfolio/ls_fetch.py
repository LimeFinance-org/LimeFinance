"""下载第五批从未用过的币：candidates.json 中数据完整、尚未用过的全部币（成交额排名第 181 名起），2024-09 → 2026-10。
为节省磁盘只保存需要的列（价格 float64、成交额 float32），合并后删除原始 zip。输出 holdout5/data、holdout5/selected.json"""
from __future__ import annotations

import hashlib
import json
import shutil
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

import nb_fetch as F

F.OUT = F.ROOT / "holdout5" / "data"
COLS = ["open_time", "open", "high", "low", "close", "volume", "quote_volume"]


def one(sym):
    s, info = F.one(sym)
    p = F.OUT / f"{sym}_1m.parquet"
    if not info["missing_months"]:
        df = pd.read_parquet(p, columns=COLS)
        df[["volume", "quote_volume"]] = df[["volume", "quote_volume"]].astype("float32")
        df.to_parquet(p, index=False, compression="zstd")
        info["sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    elif p.exists():
        p.unlink()
    shutil.rmtree(F.OUT / "raw" / sym, ignore_errors=True)
    return s, info


def main():
    F.OUT.mkdir(parents=True, exist_ok=True)
    used = set()
    for d in ("newbatch", "holdout2", "holdout3", "holdout4"):
        used |= set(json.loads((F.ROOT / d / "selected.json").read_text())["selected"])
    ranked = [x["symbol"] for x in json.loads((F.ROOT / "newbatch" / "candidates.json").read_text())["ranked_by_qvol_2024Q4"]
              if x["symbol"] not in used]
    with ThreadPoolExecutor(6) as ex:
        res = dict(ex.map(one, ranked))
    order = [s for s in ranked if not res[s]["missing_months"]]
    (F.ROOT / "holdout5" / "selected.json").write_text(json.dumps(
        {"selected": order, "dropped_missing_months": {s: v["missing_months"] for s, v in res.items() if v["missing_months"]},
         "sha256": {s: res[s]["sha256"] for s in order}}, indent=1))
    print("selected", len(order)); print("dropped", [s for s in res if res[s]["missing_months"]])


if __name__ == "__main__":
    main()
