"""第 3 步：选一批从未用过的新币（只按测试期之前的成交额，不看任何收益）。

规则（预先写死）
1. 全部 USDT-M 永续（名称以 USDT 结尾、不含“_”）；
2. 排除：已用过的 26 个币；指数 / 非单一资产合约（BTCDOM、DEFI、FOOTBALL、BLUEBIRD、USDC 等）；
3. 2024-09 与 2026-10 的月度归档都存在（覆盖预热期与测试期）；
4. 按 2024-10 → 2024-12 日线的日均成交额（quote volume）降序；
5. 取前 NB_TARGET 个；下载 1m 后若有任何缺月则剔除并顺延补足（与收益无关）。
输出 newbatch/candidates.json（完整排名）
"""
from __future__ import annotations

import io
import json
import re
import sys
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_fast_move_ml"))
from fetch_data import _get  # noqa: E402

LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/futures/um/monthly/klines/"
BASE = "https://data.binance.vision/data/futures/um/monthly/klines"
USED = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT",
        "DOTUSDT", "TRXUSDT", "BCHUSDT", "ETCUSDT", "ATOMUSDT", "NEARUSDT", "FILUSDT", "UNIUSDT", "AAVEUSDT", "APTUSDT",
        "ARBUSDT", "OPUSDT", "INJUSDT", "SUIUSDT", "XLMUSDT", "ICPUSDT"]
NON_ASSET = ["BTCDOMUSDT", "DEFIUSDT", "FOOTBALLUSDT", "BLUEBIRDUSDT", "USDCUSDT", "BTCSTUSDT", "ALLUSDT"]
NB_TARGET = 24


def symbols():
    out, marker = [], ""
    while True:
        with urllib.request.urlopen(LIST + (f"&marker={marker}" if marker else ""), timeout=60) as r:
            x = r.read().decode()
        out += re.findall(r"<Prefix>data/futures/um/monthly/klines/([^/<]+)/</Prefix>", x)
        if "<IsTruncated>true" not in x:
            return sorted(set(out))
        marker = re.search(r"<NextMarker>([^<]+)", x).group(1)


def exists(sym, m):
    try:
        return _get(f"{BASE}/{sym}/1d/{sym}-1d-{m}.zip.CHECKSUM", retries=2) is not None
    except Exception:
        return False


def qvol(sym):
    tot, days = 0.0, 0
    for m in ("2024-10", "2024-11", "2024-12"):
        b = _get(f"{BASE}/{sym}/1d/{sym}-1d-{m}.zip", retries=3)
        if b is None:
            return None
        with zipfile.ZipFile(io.BytesIO(b)) as z:
            raw = z.read(z.namelist()[0])
        df = pd.read_csv(io.BytesIO(raw), header=None if raw[:1].isdigit() else 0)
        tot += float(pd.to_numeric(df.iloc[:, 7], errors="coerce").sum()); days += len(df)
    return tot / days if days else None


def check(sym):
    if not (exists(sym, "2024-09") and exists(sym, "2026-10")):
        return sym, None
    return sym, qvol(sym)


def main():
    syms = symbols()
    cand = [s for s in syms if s.endswith("USDT") and "_" not in s and s not in USED and s not in NON_ASSET]
    print("all symbols", len(syms), "| candidates", len(cand), flush=True)
    with ThreadPoolExecutor(16) as ex:
        res = dict(ex.map(check, cand))
    ranked = sorted([(s, v) for s, v in res.items() if v], key=lambda x: -x[1])
    (ROOT / "newbatch").mkdir(exist_ok=True)
    (ROOT / "newbatch" / "candidates.json").write_text(json.dumps(
        {"rule": __doc__, "n_listed": len(syms), "n_candidates": len(cand), "n_full_coverage": len(ranked),
         "ranked_by_qvol_2024Q4": [{"symbol": s, "avg_daily_quote_volume": round(v)} for s, v in ranked]}, indent=1, ensure_ascii=False))
    print("full coverage", len(ranked)); print([s for s, _ in ranked[:40]])


if __name__ == "__main__":
    main()
