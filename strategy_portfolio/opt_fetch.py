"""下载最终检验用的第二批从未用过的币：candidates.json 排名第 25 名起（跳过第 3 步已用的 24 个），
取 36 个数据完整的币（2024-09 → 2026-10）；有缺月则剔除并顺延（与收益无关）。输出 holdout2/data、holdout2/selected.json"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import nb_fetch as F

TARGET = 36
F.OUT = F.ROOT / "holdout2" / "data"


def main():
    F.OUT.mkdir(parents=True, exist_ok=True)
    used = set(json.loads((F.ROOT / "newbatch" / "selected.json").read_text())["selected"])
    ranked = [x["symbol"] for x in json.loads((F.ROOT / "newbatch" / "candidates.json").read_text())["ranked_by_qvol_2024Q4"]
              if x["symbol"] not in used]
    done, dropped, pos = {}, {}, 0
    while len(done) < TARGET and pos < len(ranked):
        batch = ranked[pos:pos + (TARGET - len(done))]; pos += len(batch)
        with ThreadPoolExecutor(6) as ex:
            for s, info in ex.map(F.one, batch):
                (done if not info["missing_months"] else dropped)[s] = info
    order = [s for s in ranked if s in done][:TARGET]
    (F.ROOT / "holdout2" / "selected.json").write_text(json.dumps(
        {"selected": order, "dropped_missing_months": {s: v["missing_months"] for s, v in dropped.items()},
         "sha256": {s: done[s]["sha256"] for s in order}}, indent=1))
    print("selected", len(order), order); print("dropped", list(dropped))


if __name__ == "__main__":
    main()
