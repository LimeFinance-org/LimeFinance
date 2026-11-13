"""第 2 项一次性检验：在 2022-01 → 2024-06 期间上线的 100 个币（2022–24 行情从未使用）上，检验 dev 定下的过滤与补仓规则。
阈值固定为 dev 值（data/dev_rules.json 的 thresholds），不在新数据上调整。
取舍规则（预先登记）：
- 各过滤（qv / btc / ls）：单独加到原方案（熔断）后，组合 年化÷回撤 ≥ 原方案 → 保留；
- 补仓：补的那一份平均 R > 0，且加到原方案后 年化÷回撤 ≥ 原方案 → 保留；
- 完整版（三个过滤 + 补仓）通过条件：年化÷回撤 ≥ 原方案、每次开仓平均 R ≥ 原方案、年化 > 0、最大回撤 ≤ 25%。
python wf_holdout.py --freeze 冻结；已有报告时拒绝重跑（--rerun 仅复现）。"""
from __future__ import annotations

import argparse
import hashlib
import json

import pandas as pd

import wf_data as W
import wf_metrics as WM
import wf_rules as R

ROOT = W.ROOT
T24 = W.PF / "t24"
CODE = ["wf_data.py", "wf_metrics.py", "wf_rules.py", "wf_holdout.py"]
START, END = "2022-01-08", "2024-12-31 23:59"


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    sel = json.loads((T24 / "selected.json").read_text())
    if a.freeze:
        (ROOT / "data" / "..").resolve()
        (ROOT / "frozen.json").write_text(json.dumps({"thresholds": R.Q, "symbols": sel["selected"], "data_sha256": sel["sha256"],
                                                      "code_sha256": {c: sha(ROOT / c) for c in CODE},
                                                      "dev_fills_sha256": sha(ROOT / "data" / "dev_fills.parquet")}, indent=2, ensure_ascii=False))
        print("frozen"); return
    out = ROOT / "holdout_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads((ROOT / "frozen.json").read_text())
    if {c: sha(ROOT / c) for c in CODE} != fr["code_sha256"] or sha(ROOT / "data" / "dev_fills.parquet") != fr["dev_fills_sha256"]:
        raise SystemExit("代码或 dev 数据与冻结摘要不一致")
    if {s: sha(T24 / "data" / f"{s}_1m.parquet") for s in fr["symbols"]} != fr["data_sha256"]:
        raise SystemExit("检验数据与冻结摘要不一致")
    t = W.build([(s, "t24", START, END) for s in fr["symbols"]], out="t24_fills.parquet")
    t = WM.attach(t); t["period"] = "2022-24"
    t.to_parquet(ROOT / "data" / "t24_fills.parquet", index=False)
    V = {"原方案（熔断）": {}, "过滤 qv": {"filters": ("qv",)}, "过滤 btc": {"filters": ("btc",)}, "过滤 ls": {"filters": ("ls",)},
         "过滤 qv+btc+ls": {"filters": ("qv", "btc", "ls")}, "补仓": {"add": True}, "过滤 qv+btc+ls + 补仓（完整版）": {"filters": ("qv", "btc", "ls"), "add": True}}
    res = {k: R.evaluate(t, "2022-24", **kw) for k, kw in V.items()}
    base = res["原方案（熔断）"]
    adds = R.apply(t[t.period == "2022-24"], add=True); add_units = adds[adds.is_add]
    keep = {f: bool((res[f"过滤 {f}"]["ret_over_dd"] or -9) >= (base["ret_over_dd"] or -9)) for f in ("qv", "btc", "ls")}
    keep["补仓"] = bool(len(add_units) and add_units.R.mean() > 0 and (res["补仓"]["ret_over_dd"] or -9) >= (base["ret_over_dd"] or -9))
    full = res["过滤 qv+btc+ls + 补仓（完整版）"]
    gates = {"年化÷回撤 ≥ 原方案": (full["ret_over_dd"] or -9) >= (base["ret_over_dd"] or -9), "每次开仓平均 R ≥ 原方案": full["R_per_entry"] >= base["R_per_entry"],
             "年化 > 0": full["cagr_pct"] > 0, "最大回撤 ≤ 25%": full["max_dd_pct"] <= 25}
    rep = {"symbols": len(fr["symbols"]), "fills": int(len(t)), "results": res, "add_unit_avg_R": round(float(add_units.R.mean()), 4) if len(add_units) else None,
           "keep": keep, "full_gates": {k: bool(v) for k, v in gates.items()}, "full_passed": bool(all(gates.values()))}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    for k, r in res.items():
        print(f"{k:26s} 开仓 {r['base_trades']} 补 {r['adds']} 每次开仓 {r['R_per_entry']}R 总 {r['sum_R']}R 年化 {r['cagr_pct']}% 回撤 {r['max_dd_pct']}% 年化÷回撤 {r['ret_over_dd']}")
    print("补仓那一份平均 R:", rep["add_unit_avg_R"]); print("保留:", keep); print("完整版门槛:", rep["full_gates"], "→", "通过" if rep["full_passed"] else "未通过")


if __name__ == "__main__":
    main()
