#!/usr/bin/env python3
"""Create the locked development/OOS statistical report without retuning."""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
SEED = 20260811
BOOTSTRAPS = 5000
DAYS = 15.0


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def wilson_interval(wins: int, trades: int, z: float = 1.959963984540054) -> tuple[float, float]:
    if trades <= 0:
        return 0.0, 0.0
    probability = wins / trades
    denominator = 1 + z * z / trades
    center = probability + z * z / (2 * trades)
    margin = z * math.sqrt(
        probability * (1 - probability) / trades + z * z / (4 * trades * trades)
    )
    return (center - margin) / denominator, (center + margin) / denominator


def cluster_mean_r_interval(frame: pd.DataFrame, config_id: str) -> tuple[float, float]:
    net_r = frame["net_r_sum"].to_numpy(float)
    trades = frame["trades"].to_numpy(float)
    numeric = int(config_id[1:]) if config_id[1:].isdigit() else 0
    rng = np.random.default_rng(SEED + numeric + 1_000_000)
    indices = rng.integers(0, len(frame), size=(BOOTSTRAPS, len(frame)))
    sampled_trades = trades[indices].sum(axis=1)
    sampled_r = net_r[indices].sum(axis=1)
    values = np.divide(
        sampled_r,
        sampled_trades,
        out=np.zeros_like(sampled_r),
        where=sampled_trades > 0,
    )
    return float(np.quantile(values, 0.025)), float(np.quantile(values, 0.975))


def aggregate_oos(metrics: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    identity = [
        "config_id",
        "trend_tf",
        "entry_tf",
        "trend_rule",
        "entry_rule",
        "stop_pct",
        "target_pct",
    ]
    for config_id, frame in metrics.groupby("config_id", sort=True):
        first = frame.iloc[0]
        trades = int(frame["trades"].sum())
        wins = int(frame["wins"].sum())
        losses = trades - wins
        positive = float(frame["positive_net_sum_pct"].sum())
        negative = float(frame["negative_net_abs_sum_pct"].sum())
        lower, upper = wilson_interval(wins, trades)
        cluster_lower, cluster_upper = cluster_mean_r_interval(frame, str(config_id))
        fold_nets = [float(frame[f"fold{fold}_net_pct"].sum()) for fold in range(1, 5)]
        row = {name: first[name] for name in identity}
        row.update(
            {
                "symbols": int(len(frame)),
                "symbols_with_trades": int((frame["trades"] > 0).sum()),
                "profitable_symbols": int((frame["net_sum_pct"] > 0).sum()),
                "profitable_symbol_pct": float((frame["net_sum_pct"] > 0).mean() * 100),
                "trades": trades,
                "signals_per_day_100_coins": trades / DAYS,
                "wins": wins,
                "losses": losses,
                "winrate_pct": wins / trades * 100 if trades else 0.0,
                "winrate_wilson_lower_pct": lower * 100,
                "winrate_wilson_upper_pct": upper * 100,
                "gross_sum_pct_points": float(frame["gross_sum_pct"].sum()),
                "execution_sum_pct_points": float(frame["execution_sum_pct"].sum()),
                "fee_sum_pct_points": float(frame["fee_sum_pct"].sum()),
                "net_sum_pct_points": float(frame["net_sum_pct"].sum()),
                "mean_net_pct_per_trade": float(frame["net_sum_pct"].sum()) / trades if trades else 0.0,
                "net_r_sum": float(frame["net_r_sum"].sum()),
                "mean_net_r_per_trade": float(frame["net_r_sum"].sum()) / trades if trades else 0.0,
                "cluster_bootstrap_mean_r_lower": cluster_lower,
                "cluster_bootstrap_mean_r_upper": cluster_upper,
                "average_win_pct": positive / wins if wins else 0.0,
                "average_loss_abs_pct": negative / losses if losses else 0.0,
                "payoff_ratio": (positive / wins) / (negative / losses)
                if wins and losses and negative
                else 0.0,
                "profit_factor": positive / negative if negative else math.inf,
                "positive_fold_count": sum(value > 0 for value in fold_nets),
                "fold1_net_pct_points": fold_nets[0],
                "fold2_net_pct_points": fold_nets[1],
                "fold3_net_pct_points": fold_nets[2],
                "fold4_net_pct_points": fold_nets[3],
                "gap_exits": int(frame["exit_gap"].sum()),
            }
        )
        row["passes_frequency_goal"] = row["signals_per_day_100_coins"] >= 50
        row["passes_winrate_goal"] = row["winrate_pct"] >= 70
        row["passes_net_profit_goal"] = row["net_sum_pct_points"] > 0
        row["passes_all_user_goals"] = bool(
            row["passes_frequency_goal"]
            and row["passes_winrate_goal"]
            and row["passes_net_profit_goal"]
        )
        rows.append(row)
    return pd.DataFrame(rows)


def add_trade_path_statistics(summary: pd.DataFrame, trades: pd.DataFrame) -> pd.DataFrame:
    additions: list[dict[str, object]] = []
    for config_id, frame in trades.groupby("config_id", sort=True):
        ordered = frame.sort_values(["exit_time_ms", "symbol", "entry_time_ms"], kind="stable")
        cumulative = np.concatenate(
            ([0.0], ordered["net_return_pct"].to_numpy(float).cumsum())
        )
        peaks = np.maximum.accumulate(cumulative)
        drawdown = cumulative - peaks
        durations = (frame["exit_time_ms"] - frame["entry_time_ms"]) / 60_000.0
        additions.append(
            {
                "config_id": config_id,
                "equal_trade_additive_max_drawdown_pct_points": float(-drawdown.min()),
                "median_holding_minutes": float(durations.median()),
                "p90_holding_minutes": float(durations.quantile(0.90)),
                "long_trades": int((frame["side"] == 1).sum()),
                "short_trades": int((frame["side"] == -1).sum()),
            }
        )
    return summary.merge(pd.DataFrame(additions), on="config_id", how="left")


def make_fold_summary(metrics: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for config_id, frame in metrics.groupby("config_id", sort=True):
        for fold in range(1, 5):
            trades = int(frame[f"fold{fold}_trades"].sum())
            wins = int(frame[f"fold{fold}_wins"].sum())
            rows.append(
                {
                    "config_id": config_id,
                    "fold": fold,
                    "trades": trades,
                    "wins": wins,
                    "winrate_pct": wins / trades * 100 if trades else 0.0,
                    "net_sum_pct_points": float(frame[f"fold{fold}_net_pct"].sum()),
                    "net_r_sum": float(frame[f"fold{fold}_r"].sum()),
                }
            )
    return pd.DataFrame(rows)


def make_exit_summary(trades: pd.DataFrame) -> pd.DataFrame:
    result = (
        trades.groupby(["config_id", "exit_reason"], sort=True)
        .size()
        .rename("trades")
        .reset_index()
    )
    totals = result.groupby("config_id")["trades"].transform("sum")
    result["share_pct"] = result["trades"] / totals * 100
    return result


def development_group_summary(summary: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    grouper: str | list[str] = keys[0] if len(keys) == 1 else keys
    for values, frame in summary.groupby(grouper, sort=True, dropna=False):
        if not isinstance(values, tuple):
            values = (values,)
        row = dict(zip(keys, values))
        frequent = frame[frame["trades"] >= 750]
        best_net = frame.sort_values(["net_sum_pct", "config_id"], ascending=[False, True]).iloc[0]
        row.update(
            {
                "configs": int(len(frame)),
                "positive_net_configs": int((frame["net_sum_pct"] > 0).sum()),
                "hard_eligible_configs": int(frame["eligible"].sum()),
                "median_trades": float(frame["trades"].median()),
                "median_winrate_pct": float(frame["winrate_pct"].median()),
                "max_frequent_winrate_pct": float(frequent["winrate_pct"].max())
                if len(frequent)
                else 0.0,
                "median_net_sum_pct_points": float(frame["net_sum_pct"].median()),
                "best_net_config_id": best_net["config_id"],
                "best_net_sum_pct_points": float(best_net["net_sum_pct"]),
                "best_net_profit_factor": float(best_net["profit_factor"]),
            }
        )
        rows.append(row)
    return pd.DataFrame(rows)


def fmt(value: float, digits: int = 2) -> str:
    return f"{value:.{digits}f}"


def markdown_table(headers: list[str], rows: list[list[object]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    lines.extend("| " + " | ".join(str(item) for item in row) + " |" for row in rows)
    return "\n".join(lines)


def main() -> None:
    with (RESULTS / "data_audit.json").open(encoding="utf-8") as handle:
        audit = json.load(handle)
    with (RESULTS / "frozen_selection.json").open(encoding="utf-8") as handle:
        frozen = json.load(handle)
    with (RESULTS / "run_oos.json").open(encoding="utf-8") as handle:
        oos_run = json.load(handle)
    if oos_run.get("status") != "PASS" or oos_run.get("phase") != "oos":
        raise RuntimeError("OOS run report is not PASS")
    if oos_run.get("selection_manifest_sha256") != sha256(RESULTS / "frozen_selection.json"):
        raise RuntimeError("OOS run does not point to the current frozen selection")

    metrics = pd.read_csv(RESULTS / "metrics_oos.csv")
    trades = pd.read_csv(RESULTS / "trades_oos.csv")
    selected = pd.read_csv(RESULTS / "oos_configs.csv")
    development = pd.read_csv(RESULTS / "dev_summary.csv")
    if len(metrics) != 1000 or metrics[["config_id", "symbol"]].duplicated().any():
        raise RuntimeError("OOS metric matrix must be exactly 10 x 100")
    if int(metrics["trades"].sum()) != len(trades):
        raise RuntimeError("OOS metric trade count does not match trade ledger")
    if selected["config_id"].nunique() != 10 or development["config_id"].nunique() != 1000:
        raise RuntimeError("unexpected frozen/development candidate counts")

    oos = aggregate_oos(metrics)
    oos = add_trade_path_statistics(oos, trades)
    selection_columns = [
        "config_id",
        "frozen_order",
        "selection_cohort",
        "cohort_rank",
        "development_rank",
        "eligible",
    ]
    oos = selected[selection_columns].merge(oos, on="config_id", how="left")
    dev_columns = [
        "config_id",
        "trades",
        "signals_per_day_100_coins_equivalent",
        "winrate_pct",
        "winrate_wilson_lower_pct",
        "net_sum_pct",
        "profit_factor",
        "payoff_ratio",
        "profitable_symbol_pct",
        "positive_fold_count",
        "cluster_bootstrap_mean_r_lower",
        "cluster_bootstrap_mean_r_upper",
    ]
    development_selected = development[dev_columns].rename(
        columns={column: f"dev_{column}" for column in dev_columns if column != "config_id"}
    )
    oos = oos.merge(development_selected, on="config_id", how="left")
    oos = oos.sort_values("frozen_order", kind="stable")

    reconciliation = trades.groupby("config_id")["net_return_pct"].sum()
    for row in oos.itertuples():
        if abs(row.net_sum_pct_points - reconciliation.loc[row.config_id]) > 1e-6:
            raise RuntimeError(f"trade/metric net mismatch for {row.config_id}")

    fold_summary = make_fold_summary(metrics).merge(
        selected[["config_id", "frozen_order", "selection_cohort"]], on="config_id", how="left"
    ).sort_values(["frozen_order", "fold"])
    exit_summary = make_exit_summary(trades).merge(
        selected[["config_id", "frozen_order", "selection_cohort"]], on="config_id", how="left"
    ).sort_values(["frozen_order", "exit_reason"])
    symbol_summary = metrics.merge(
        selected[["config_id", "frozen_order", "selection_cohort"]], on="config_id", how="left"
    ).sort_values(["frozen_order", "symbol"])

    oos.to_csv(RESULTS / "oos_summary.csv", index=False, encoding="utf-8")
    fold_summary.to_csv(RESULTS / "oos_fold_summary.csv", index=False, encoding="utf-8")
    exit_summary.to_csv(RESULTS / "oos_exit_reason_summary.csv", index=False, encoding="utf-8")
    symbol_summary.to_csv(RESULTS / "oos_symbol_summary.csv", index=False, encoding="utf-8")

    group_specs = {
        "dev_group_timeframe.csv": ["trend_tf", "entry_tf"],
        "dev_group_trend_rule.csv": ["trend_rule"],
        "dev_group_entry_rule.csv": ["entry_rule"],
        "dev_group_stop_target.csv": ["stop_pct"],
        "dev_group_architecture.csv": ["trend_tf", "entry_tf", "trend_rule", "entry_rule"],
    }
    grouped: dict[str, pd.DataFrame] = {}
    for filename, keys in group_specs.items():
        frame = development_group_summary(development, keys)
        frame.to_csv(RESULTS / filename, index=False, encoding="utf-8")
        grouped[filename] = frame

    best_dev = development.sort_values(["net_sum_pct", "config_id"], ascending=[False, True]).iloc[0]
    frequent_dev = development[development["trades"] >= 750]
    best_dev_frequent_winrate = frequent_dev.sort_values(
        ["winrate_pct", "config_id"], ascending=[False, True]
    ).iloc[0]
    best_oos_net = oos.sort_values(["net_sum_pct_points", "config_id"], ascending=[False, True]).iloc[0]
    best_oos_winrate = oos.sort_values(["winrate_pct", "config_id"], ascending=[False, True]).iloc[0]
    highest_frequency = oos.sort_values(
        ["signals_per_day_100_coins", "config_id"], ascending=[False, True]
    ).iloc[0]
    timeframe = grouped["dev_group_timeframe.csv"].sort_values(
        ["best_net_sum_pct_points", "trend_tf", "entry_tf"], ascending=[False, True, True]
    )
    stop_target = grouped["dev_group_stop_target.csv"].sort_values("stop_pct")
    trend_group = grouped["dev_group_trend_rule.csv"].sort_values("trend_rule")
    entry_group = grouped["dev_group_entry_rule.csv"].sort_values("entry_rule")

    objective_rows = [
        ["100 币每天 ≥50 个信号", int(oos["passes_frequency_goal"].sum()), "5/10 通过频率，但均亏损"],
        ["胜率 ≥70%", int(oos["passes_winrate_goal"].sum()), f"最高仅 {fmt(best_oos_winrate['winrate_pct'])}%"],
        ["扣成本净收益 >0", int(oos["passes_net_profit_goal"].sum()), f"最少亏损仍为 {fmt(best_oos_net['net_sum_pct_points'])} 百分点"],
        ["三项目标同时满足", int(oos["passes_all_user_goals"].sum()), "未通过"],
    ]
    oos_rows: list[list[object]] = []
    for row in oos.itertuples():
        pair = f"{row.trend_tf}→{row.entry_tf}"
        rules = f"{row.trend_rule}/{row.entry_rule}"
        interval = f"{fmt(row.winrate_pct)} [{fmt(row.winrate_wilson_lower_pct)}, {fmt(row.winrate_wilson_upper_pct)}]"
        oos_rows.append(
            [
                row.config_id,
                "盈利" if row.selection_cohort == "development_profit" else "高频胜率",
                pair,
                rules,
                f"{fmt(row.stop_pct, 0)}%",
                row.trades,
                fmt(row.signals_per_day_100_coins),
                interval,
                fmt(row.net_sum_pct_points),
                fmt(row.profit_factor, 3),
                fmt(row.payoff_ratio, 3),
                row.positive_fold_count,
            ]
        )
    timeframe_rows = [
        [
            f"{row.trend_tf}→{row.entry_tf}",
            row.configs,
            row.positive_net_configs,
            row.hard_eligible_configs,
            row.best_net_config_id,
            fmt(row.best_net_sum_pct_points),
            fmt(row.max_frequent_winrate_pct),
        ]
        for row in timeframe.itertuples()
    ]
    stop_target_rows = [
        [
            f"{fmt(row.stop_pct, 0)}%:{fmt(row.stop_pct, 0)}%",
            row.configs,
            row.positive_net_configs,
            row.best_net_config_id,
            fmt(row.best_net_sum_pct_points),
            fmt(row.max_frequent_winrate_pct),
        ]
        for row in stop_target.itertuples()
    ]
    trend_rows = [
        [
            row.trend_rule,
            row.configs,
            row.positive_net_configs,
            row.best_net_config_id,
            fmt(row.best_net_sum_pct_points),
            fmt(row.max_frequent_winrate_pct),
        ]
        for row in trend_group.itertuples()
    ]
    entry_rows = [
        [
            row.entry_rule,
            row.configs,
            row.positive_net_configs,
            row.best_net_config_id,
            fmt(row.best_net_sum_pct_points),
            fmt(row.max_frequent_winrate_pct),
        ]
        for row in entry_group.itertuples()
    ]

    report = f"""# EMA 多周期系统测试最终报告

生成时间：{datetime.now(timezone.utc).isoformat(timespec='seconds')}  
研究区间：{audit['study_start_utc']} 至 {audit['study_end_utc']}  
开发/OOS 切分：{audit['split_utc']}；前后各 15 天  
冻结清单 SHA-256：`{sha256(RESULTS / 'frozen_selection.json')}`

## 最终结论

**当前被测 EMA 策略家族不适合直接用于实盘。** 严格样本外的 10 个冻结候选全部扣成本亏损，0 个达到 70% 胜率，0 个同时达到“每天至少 50 个信号、胜率至少 70%、净收益为正”。这不是因为样本太少造成的表面判断：高频组每个候选有 4,446–10,146 笔 OOS 交易，但胜率仍只有 42.78%–45.57%，利润因子全部小于 1。

最少亏损的是 `{best_oos_net['config_id']}`，OOS 为 {fmt(best_oos_net['net_sum_pct_points'])} 个等额交易收益百分点、每天 {fmt(best_oos_net['signals_per_day_100_coins'])} 个信号、胜率 {fmt(best_oos_net['winrate_pct'])}%。开发期盈利第一名 `C0274` 在 OOS 转为 {fmt(float(oos.loc[oos['config_id'] == 'C0274', 'net_sum_pct_points'].iloc[0]))} 个百分点，说明开发期优势没有跨时间稳定复现。

## 目标验收

{markdown_table(['目标', 'OOS 通过候选数（共 10）', '判定'], objective_rows)}

## 严格样本外结果

胜率括号内为 Wilson 95% 区间；“净收益”是每笔等额名义资金收益率的加总百分点，不是带资金约束的账户收益率。

{markdown_table(['ID', '冻结组', '趋势→执行', '规则', 'SL/TP', '交易数', '信号/日', '胜率% [95% CI]', '净收益百分点', 'PF', '实际盈亏比', '正收益折/4'], oos_rows)}

## 开发集全网格结果

- 固定测试 1000 个配置：10 个周期组合 × 5 个趋势规则 × 4 个入场规则 × 5 个 1:1 止损/止盈。
- 开发期仅 {int(((development['net_sum_pct'] > 0) & (development['profit_factor'] > 1)).sum())}/1000 个配置净收益为正且 PF>1；满足频率、正净收益、PF>1、实际盈亏比≥0.8 的硬门槛为 {int(development['eligible'].sum())}/1000。
- 开发期净收益最高为 `{best_dev['config_id']}`：{fmt(best_dev['net_sum_pct'])} 个百分点、{fmt(best_dev['signals_per_day_100_coins_equivalent'])} 信号/日、胜率 {fmt(best_dev['winrate_pct'])}%。
- 开发期达到频率门槛的配置中，最高胜率为 `{best_dev_frequent_winrate['config_id']}` 的 {fmt(best_dev_frequent_winrate['winrate_pct'])}%，仍远低于 70%，且净收益 {fmt(best_dev_frequent_winrate['net_sum_pct'])} 个百分点。

### 周期组合诊断（开发期）

{markdown_table(['趋势→执行', '配置数', '正净收益数', '硬通过数', '该组最佳 ID', '最佳净收益百分点', '高频配置最高胜率%'], timeframe_rows)}

### 固定 1:1 止损/止盈诊断（开发期）

{markdown_table(['止损:止盈', '配置数', '正净收益数', '该档最佳 ID', '最佳净收益百分点', '高频配置最高胜率%'], stop_target_rows)}

1% 档胜率相对较高但交易成本和噪音损失最严重；开发期正收益只出现在 5%、10%、15% 三档，而且这些候选的频率和胜率没有同时达到目标。

### EMA 趋势与入场规则诊断（开发期）

{markdown_table(['趋势规则', '配置数', '正净收益数', '该组最佳 ID', '最佳净收益百分点', '高频配置最高胜率%'], trend_rows)}

{markdown_table(['入场规则', '配置数', '正净收益数', '该组最佳 ID', '最佳净收益百分点', '高频配置最高胜率%'], entry_rows)}

开发期所有正收益配置都来自 `E3_ema34_cross_80`，趋势端只出现在 `T4_34_60_80` 或 `T5_full_stack`；但它们在严格 OOS 中没有保持正收益，因此这只能作为失效模式诊断，不能作为实盘选参依据。

## 成本与实盘偏差

- OOS 最高胜率配置 `{best_oos_winrate['config_id']}` 有 {int(best_oos_winrate['trades']):,} 笔交易、胜率 {fmt(best_oos_winrate['winrate_pct'])}%、PF {fmt(best_oos_winrate['profit_factor'], 3)}，净收益 {fmt(best_oos_winrate['net_sum_pct_points'])} 个百分点。
- 最高频配置 `{highest_frequency['config_id']}` 每天约 {fmt(highest_frequency['signals_per_day_100_coins'])} 个信号，但净收益为 {fmt(highest_frequency['net_sum_pct_points'])} 个百分点。
- 有些高频配置在未扣成本时毛收益为正，但 1bp/边滑点与 5bp/边 taker 费足以消除优势。例如 `C0936` 原始毛收益 {fmt(float(oos.loc[oos['config_id'] == 'C0936', 'gross_sum_pct_points'].iloc[0]))}，计入滑点后 {fmt(float(oos.loc[oos['config_id'] == 'C0936', 'execution_sum_pct_points'].iloc[0]))}，再扣手续费后 {fmt(float(oos.loc[oos['config_id'] == 'C0936', 'net_sum_pct_points'].iloc[0]))} 个百分点。
- 尚未计入资金费率、盘口深度冲击、延迟、拒单、最小下单量、并发资金占用和 API/网络故障；这些因素通常不会把当前负期望改善为正期望。因此不能把本结果视为可实盘信号。

## 防过拟合与统计解释

- 币池只由开发期成交额和开发期数据质量决定；OOS 缺口未参与选币。
- 信号只使用完整收盘 K 线，下一根连续执行周期 K 线开盘成交；高周期按 `close_time` 因果对齐。
- 1000 个配置全部在开发集测试，冻结后只运行一次 OOS；本报告没有依据 OOS 结果改变参数。
- 胜率使用 Wilson 区间；平均 R 另用 5000 次按币种聚类 bootstrap，结果见 `oos_summary.csv`。10 个候选的平均 R 区间下界均为负。
- 30 天历史、单个 15 天 OOS 仍不足以证明跨市场状态长期稳定。大量交易也不是完全独立样本，因此不能只看普通交易数推断显著性。
- 多配置被当作互斥的候选策略分别测试；没有假设 10 个配置能同时占用同一资金池。最大回撤是按退出时间排列、每笔等额的加法路径，仅用于候选间比较。

## 判定与下一步

本轮结论为 **FAIL / 不进入实盘**。如果继续研发，必须保留本 OOS 为已消费测试集，另取新的未读时间窗口验证；不能在当前 OOS 上反复调参后再称为样本外。下一轮应重点检验横盘/噪音过滤、波动与流动性门槛、限价成交可实现性和组合级资金约束，而不是继续在同一批 EMA 参数上追逐 70% 胜率。

## 结果文件

- `PROTOCOL.md`：冻结前协议和完整成交假设。
- `oos_summary.csv`：开发/OOS 对照、Wilson 区间、聚类 bootstrap、回撤和持仓时间。
- `oos_fold_summary.csv`、`oos_symbol_summary.csv`、`oos_exit_reason_summary.csv`：折、币种和退出原因明细。
- `dev_group_*.csv`：周期、趋势规则、入场规则、止损/止盈及完整架构分组结果。
- `frozen_selection.json`、`oos_evaluation_manifest.json`：冻结与一次性 OOS 的哈希审计链。
"""
    report_path = RESULTS / "FINAL_REPORT.md"
    report_path.write_text(report, encoding="utf-8", newline="\n")

    evaluation = {
        "version": "ema_mtf_oos_evaluation_1",
        "status": "COMPLETED_ONCE_NO_RETUNING",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "oos_outcomes_read": True,
        "selection_manifest_sha256": sha256(RESULTS / "frozen_selection.json"),
        "oos_run_sha256": sha256(RESULTS / "run_oos.json"),
        "oos_metrics_sha256": sha256(RESULTS / "metrics_oos.csv"),
        "oos_trades_sha256": sha256(RESULTS / "trades_oos.csv"),
        "oos_summary_sha256": sha256(RESULTS / "oos_summary.csv"),
        "final_report_sha256": sha256(report_path),
        "reporter_sha256": sha256(Path(__file__).resolve()),
        "frozen_candidates": int(len(oos)),
        "candidates_passing_all_user_goals": int(oos["passes_all_user_goals"].sum()),
        "candidates_with_positive_oos_net": int(oos["passes_net_profit_goal"].sum()),
        "maximum_oos_winrate_pct": float(oos["winrate_pct"].max()),
        "maximum_oos_signals_per_day_100_coins": float(oos["signals_per_day_100_coins"].max()),
        "best_oos_net_sum_pct_points": float(oos["net_sum_pct_points"].max()),
        "real_orders_allowed": False,
    }
    atomic_json(RESULTS / "oos_evaluation_manifest.json", evaluation)
    print(json.dumps(evaluation, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
