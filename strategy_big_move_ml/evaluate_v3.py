"""v3 复看：把 dev 上冻结的对比配置在 2025-01 → 2026-10 上各跑一次。

该区间已作为 v1 的 OOS 被看过：结果【不是独立验证】，【不能】据此在配置之间挑选。
过滤阈值使用 frozen_selection.json 中的 final_thresholds（time ≤ 2024-12-31 的分位数）。
输出 artifacts/v3/REVIEW_2025_2026.md、artifacts/v3/review_2025_2026.json
"""
from __future__ import annotations

import hashlib
import json

import lightgbm as lgb
import pandas as pd

import config_v3 as C
from regime import chop_scores
from train import per_symbol, predict_all
from train_v3 import run_cfg

KEYS = ("filter", "ind", "scope", "drop", "k", "pause", "th_entry")


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def desc(r):
    if r["filter"] == "none":
        f = "无过滤"
    elif r["filter"] == "streak":
        f = f"连续{r['k']}次止损暂停{r['pause']}h"
    else:
        f = f"{r['ind']}({'BTC' if r['scope'] == 'btc' else '本币'}) 过滤最震荡{int(r['drop'] * 100)}%"
    return f"{f}，开仓阈值 {r['th_entry']}"


def main():
    frozen = json.loads((C.ARTIFACT_DIR_V3 / "frozen_selection.json").read_text())
    for name, h in frozen["code_sha256"].items():
        if sha(C.ROOT / name) != h:
            raise SystemExit(f"代码与冻结摘要不一致：{name}")
    for k, h in frozen["model_sha256"].items():
        if sha(C.ARTIFACT_DIR / "models" / f"{k}.txt") != h:
            raise SystemExit(f"模型与冻结摘要不一致：{k}")
    thr = {tuple(k.split("|")[:2]) + (float(k.split("|")[2]),): v for k, v in frozen["final_thresholds"].items()}
    data = pd.read_pickle(C.DATA_DIR / "dataset.pkl")
    data = pd.concat([data, chop_scores(data)], axis=1)
    btc_chop = data.loc[data.symbol == "BTCUSDT", ["open_time"] + C.REGIME_INDICATORS]
    models = {k: lgb.Booster(model_file=str(C.ARTIFACT_DIR / "models" / f"{k}.txt"))
              for k in ("entry", "exit_long", "exit_short")}
    for m in models.values():
        m.best_iteration = 0
    test = data[(data.time >= C.TEST_START) & (data.time <= C.TEST_END)]
    sd = per_symbol(test, predict_all(models, test, frozen["feature_columns"]))

    res, seen = {}, set()
    for key, row in frozen["comparison_dev"].items():
        cfg = {k: row.get(k) for k in KEYS}
        sig = json.dumps(cfg, sort_keys=True)
        if sig in seen:
            continue
        seen.add(sig)
        trades, s = run_cfg(sd, btc_chop, cfg, thr, C.TEST_START, C.TEST_END)
        srt = sorted((t.net for t in trades), reverse=True)
        s["portfolio_net_excl_top10_pct"] = round((sum(srt) - sum(srt[:10])) / 4 * 100, 2)
        res[key] = {"desc": desc(row), "cfg": cfg, "dev_median_score": row["median_score"],
                    "dev_fold_maxdd_pct": row["fold_maxdd_pct"], "review": s}

    cols = [("trades", "交易数"), ("win_rate", "胜率"), ("portfolio_net_return_pct", "净收益 %"),
            ("portfolio_max_drawdown_pct", "最大回撤 %"), ("return_over_maxdd", "收益/回撤"),
            ("profit_factor", "PF"), ("portfolio_net_excl_top10_pct", "去掉最好10笔 %")]
    lines = ["# v3 复看：入场过滤（震荡不开仓），2025-01 → 2026-10", "",
             "> **这不是独立验证。** 该区间已作为 v1 的 OOS 看过，不能据此在配置之间挑选。",
             f"> dev 结论：{frozen['dev_conclusion']}。稳健性：{frozen['robustness_dev']['verdict']}", "",
             "| 对比项 | 配置 | dev 得分 | " + " | ".join(c[1] for c in cols) + " |",
             "|---|---|---|" + "---|" * len(cols)]
    for k, r in res.items():
        lines.append(f"| {k} | {r['desc']} | {r['dev_median_score']} | "
                     + " | ".join(str(r["review"].get(c)) for c, _ in cols) + " |")
    lines += ["", "回撤为占初始资金的百分点（不复利，逐 K 线盯市）；成本含手续费、滑点与资金费。", ""]
    (C.ARTIFACT_DIR_V3 / "review_2025_2026.json").write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    (C.ARTIFACT_DIR_V3 / "REVIEW_2025_2026.md").write_text("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
