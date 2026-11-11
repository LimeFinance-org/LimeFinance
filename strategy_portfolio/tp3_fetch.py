"""下载第四批从未用过的币（成交额排名第 121–180 名，2024-09 → 2026-10），留作“止盈 ≥ 3%”方案的一次性检验。
输出 holdout4/data、holdout4/selected.json"""
from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor

import nb_fetch as F

TARGET = 60
F.OUT = F.ROOT / "holdout4" / "data"


def main():
    F.OUT.mkdir(parents=True, exist_ok=True)
    used = set()
    for d in ("newbatch", "holdout2", "holdout3"):
        used |= set(json.loads((F.ROOT / d / "selected.json").read_text())["selected"])
    ranked = [x["symbol"] for x in json.loads((F.ROOT / "newbatch" / "candidates.json").read_text())["ranked_by_qvol_2024Q4"]
              if x["symbol"] not in used]
    done, dropped, pos = {}, {}, 0
    while len(done) < TARGET and pos < len(ranked):
        batch = ranked[pos:pos + (TARGET - len(done))]; pos += len(batch)
        with ThreadPoolExecutor(6) as ex:
            for s, info in ex.map(F.one, batch):
                (done if not info["missing_months"] else dropped)[s] = info
                shutil.rmtree(F.OUT / "raw" / s, ignore_errors=True)
    order = [s for s in ranked if s in done][:TARGET]
    (F.ROOT / "holdout4" / "selected.json").write_text(json.dumps(
        {"selected": order, "dropped_missing_months": {s: v["missing_months"] for s, v in dropped.items()},
         "sha256": {s: done[s]["sha256"] for s in order}}, indent=1))
    print("selected", len(order), order); print("dropped", list(dropped))


if __name__ == "__main__":
    main()
