"""第 2 项检验的新数据：2022-01 → 2024-06 期间上线的 USDT 永续（这些币在 2022–24 的行情从未被使用）。
选币：英文名、非指数类；首个月度 1m 归档在 2022-01 → 2024-06 之间；按上线时间先后取前 100 个（与收益无关）。
下载从上线月到 2024-12（下架则到下架为止）。输出 t24/data、t24/selected.json"""
from __future__ import annotations

import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import t22_fetch as F
from nb_select import NON_ASSET, symbols

F.OUT = F.ROOT / "t24" / "data"
LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?prefix=data/futures/um/monthly/klines/{s}/1m/"
N = 100


def first_month(sym):
    try:
        with urllib.request.urlopen(LIST.format(s=sym), timeout=60) as r:
            x = r.read().decode()
        ms = sorted(set(re.findall(rf"{sym}-1m-(\d{{4}}-\d{{2}})\.zip<", x)))
        return sym, (ms[0] if ms else None)
    except Exception:
        return sym, None


def main():
    F.OUT.mkdir(parents=True, exist_ok=True)
    syms = [s for s in symbols() if s.isascii() and s.endswith("USDT") and "_" not in s and s not in NON_ASSET]
    with ThreadPoolExecutor(16) as ex:
        fm = dict(ex.map(first_month, syms))
    cand = sorted([(m, s) for s, m in fm.items() if m and "2022-01" <= m <= "2024-06"])
    pick = [s for _, s in cand[:N]]
    print("listed 2022-01..2024-06:", len(cand), "| picked", len(pick), flush=True)
    def safe(x):                                    # 已下载的跳过；代理临时拒绝（403 限流）时等待后重试
        import hashlib, time
        p = F.OUT / f"{x}_1m.parquet"
        if p.exists():
            import pandas as pd
            ot = pd.read_parquet(p, columns=["open_time"]).open_time
            ms = sorted(pd.to_datetime(ot, unit="ms").dt.strftime("%Y-%m").unique())
            return x, {"months": ms, "first": ms[0], "last": ms[-1], "rows": len(ot), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        for k in range(6):
            try:
                return F.one(x, fm[x])
            except Exception as e:
                print("retry", x, k, str(e)[:80], flush=True); time.sleep(60)
        raise RuntimeError(f"下载失败 {x}")
    with ThreadPoolExecutor(3) as ex:
        res = dict(ex.map(safe, pick))
    (F.ROOT / "t24" / "selected.json").write_text(json.dumps({
        "rule": __doc__, "n_listed_2022_01_to_2024_06": len(cand), "first_month": {s: fm[s] for s in pick},
        "selected": [s for s in pick if res[s].get("months")], "sha256": {s: res[s]["sha256"] for s in pick if res[s].get("months")},
        "last_month": {s: res[s].get("last") for s in pick}}, indent=1))
    print("done")


if __name__ == "__main__":
    main()
