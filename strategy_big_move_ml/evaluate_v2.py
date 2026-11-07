"""v2 复看：把 dev 上冻结的对比配置在 2025-01 → 2026-10 上各跑一次。

注意：这段区间已经作为 v1 的 OOS 被看过，所以这里的结果【不是独立验证】，
也【不能】据此在这些配置之间挑选——挑选必须以 dev 结论为准，独立验证需要 2026-11 之后的新数据。

配置清单来自 artifacts/v2/frozen_selection.json 的 comparison_dev（运行前已提交）。
输出 artifacts/v2/REVIEW_2025_2026.md、artifacts/v2/review_2025_2026.json
"""
from __future__ import annotations

import hashlib
import json

import lightgbm as lgb
import pandas as pd

import config_v2 as C
from train import per_symbol, predict_all
from train_v2 import run_cfg

NAMES = {
    "v1_frozen": "v1（固定 1/4 仓位，无移动止损）",
    "only_risk_sizing": "只加全风险定额",
    "only_risk_capped": "只加“只缩不放”仓位",
    "only_trailing": "只加移动止损",
    "trailing_plus_sizing": "移动止损 + 风险仓位",
}


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    frozen = json.loads((C.ARTIFACT_DIR_V2 / "frozen_selection.json").read_text())
    for name, h in frozen["code_sha256"].items():
        if sha(C.ROOT / name) != h:
            raise SystemExit(f"代码与冻结摘要不一致：{name}")
    for k, h in frozen["model_sha256"].items():
        if sha(C.ARTIFACT_DIR / "models" / f"{k}.txt") != h:
            raise SystemExit(f"模型与冻结摘要不一致：{k}")
    data = pd.read_pickle(C.DATA_DIR / "dataset.pkl")
    feats = frozen["feature_columns"]
    models = {k: lgb.Booster(model_file=str(C.ARTIFACT_DIR / "models" / f"{k}.txt"))
              for k in ("entry", "exit_long", "exit_short")}
    for m in models.values():
        m.best_iteration = 0
    test = data[(data.time >= C.TEST_START) & (data.time <= C.TEST_END)]
    sd = per_symbol(test, predict_all(models, test, feats))

    res = {}
    for key, title in NAMES.items():
        row = frozen["comparison_dev"][key]
        cfg = {k: row[k] for k in ("th_entry", "th_exit", "trail", "act", "sizing")}
        _, s = run_cfg(sd, cfg, C.TEST_START, C.TEST_END)
        res[key] = {"title": title, "cfg": cfg, "dev_median_score": row["median_score"],
                    "dev_fold_maxdd_pct": row["fold_maxdd_pct"], "review": s}

    cols = [("trades", "交易数"), ("win_rate", "胜率"), ("portfolio_net_return_pct", "净收益 %"),
            ("portfolio_max_drawdown_pct", "最大回撤 %"), ("return_over_maxdd", "收益/回撤"),
            ("profit_factor", "PF"), ("net_excl_top10_pct", "去掉最好10笔 %"),
            ("max_consecutive_losses", "最长连亏"), ("avg_weight", "平均仓位"), ("max_gross_exposure", "峰值总敞口")]
    lines = ["# v2 复看：移动止损 + 风险定额仓位（2025-01 → 2026-10）", "",
             "> **这不是独立验证。** 该区间已作为 v1 的 OOS 看过；下表只用于了解这些改动在已知行情上的表现，",
             "> 不能据此在配置之间挑选。dev 结论：" + frozen["dev_conclusion"] + "。", "",
             "| 配置 | 参数 | dev 得分 | " + " | ".join(c[1] for c in cols) + " |",
             "|---|---|---|" + "---|" * len(cols)]
    for r in res.values():
        c = r["cfg"]
        par = f"开{c['th_entry']}/平{c['th_exit']}/" + (f"移损{c['trail']}×ATR" if c["trail"] else "无移损") + f"/{c['sizing']}"
        lines.append(f"| {r['title']} | {par} | {r['dev_median_score']} | "
                     + " | ".join(str(r["review"].get(k)) for k, _ in cols) + " |")
    lines += ["", "回撤为占初始资金的百分点（不复利，逐 K 线盯市）；成本含手续费、滑点与资金费。", ""]
    (C.ARTIFACT_DIR_V2 / "review_2025_2026.json").write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    (C.ARTIFACT_DIR_V2 / "REVIEW_2025_2026.md").write_text("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
