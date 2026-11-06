"""One-shot sealed holdout run (PLAN.md section 3; PROTOCOL.md).

Refuses to run unless the working tree is clean and PROTOCOL.md is committed,
records the commit and data digests, unlocks the sealed window only inside this
process, runs the frozen configurations once and writes reports/HOLDOUT_REPORT.md.
A second run is refused if the report already exists.

    python -m perp.research.holdout_runner
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone

from perp import config
from perp.research.carry import CarryParams, run

RUNS = {
    "C1 (primary): 1.5x, full compounding": CarryParams(gross=1.5, compounding="full"),
    "C1 stress: 2x slippage": CarryParams(gross=1.5, compounding="full", slip_mult=2.0),
    "C3: 1.5x, half of profit withdrawn": CarryParams(gross=1.5, compounding="half"),
}
FIRST, LAST = "2026-08", "2026-11"
END_DAY = "2026-11-04"                        # last decision day; executes 2026-11-05 00:00 UTC
REPORT = config.ROOT / "reports" / "HOLDOUT_REPORT.md"
DIGEST_FILES = ["universe.parquet", "listing_dates.parquet", "minute_plan.parquet",
                "manifests/klines_1m.json", "manifests/markPriceKlines_1m.json", "manifests/klines_1d.json",
                "manifests/fundingRate.json", "manifests/gapfill.json"]


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    if REPORT.exists():
        raise SystemExit("holdout already run; see reports/HOLDOUT_REPORT.md")
    status = subprocess.run(["git", "status", "--porcelain", "--", str(config.ROOT / "src"), str(config.ROOT / "PROTOCOL.md")],
                            capture_output=True, text=True, check=True).stdout.strip()
    if status:
        raise SystemExit(f"uncommitted changes in src/ or PROTOCOL.md:\n{status}")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    digests = {f: sha(config.DATA_DIR / f) for f in DIGEST_FILES if (config.DATA_DIR / f).exists()}
    os.environ[config.HOLDOUT_UNLOCK_ENV] = "1"
    results = {}
    for name, p in RUNS.items():
        p.end_day = END_DAY
        # the sealed window starts 2026-08-15; the engine starts trading there with fresh capital
        res = run(FIRST, LAST, p, verbose=True, start_ms=config.SEALED_FROM_MS)
        results[name] = res
    lines = ["# 封存期一次性测试报告", "",
             f"- 运行时间（UTC）：{datetime.now(timezone.utc).isoformat(timespec='seconds')}",
             f"- 代码提交：`{commit}`", f"- 区间：{config.HOLDOUT_START} → {config.HOLDOUT_END}，初始 {config.INITIAL_EQUITY:,.0f} USDT",
             "- 数据摘要（SHA-256）：", *[f"  - `{k}`: `{v}`" for k, v in digests.items()], ""]
    for name, r in results.items():
        lines += [f"## {name}", "", "```json", json.dumps({k: v for k, v in r.items()}, indent=1, default=str), "```", ""]
    REPORT.write_text("\n".join(lines))
    print(REPORT.read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
