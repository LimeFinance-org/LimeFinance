# Qlib 事件级研究

这里把 Qlib 用作事件级特征/标签处理和 LightGBM 排序器。币安合约的成交规则仍由 `strategy_top_bottom` 原有模拟器执行：下一根 3 分钟 K 线开盘成交、手续费/滑点、同币同向不重叠、止损优先、跳空处理和完整持仓窗口。

Qlib 默认的股票组合回测没有直接用于本项目，因为它不能自动表达这些合约执行约束。

## 运行

在仓库根目录执行：

```powershell
.\.venv_qlib\Scripts\python.exe strategy_top_bottom\qlib_research\qlib_event_ranker.py
.\.venv_qlib\Scripts\python.exe strategy_top_bottom\qlib_research\qlib_tail_guard.py
.\.venv_qlib\Scripts\python.exe strategy_top_bottom\qlib_research\mtf_qlib_state.py
.\.venv_qlib\Scripts\python.exe strategy_top_bottom\qlib_research\mtf_qlib_exit_grid.py
```

## 数据协议

- 训练/选择：`kline_pretest_2026_06`；
- 冻结前向：`kline_rolling_round6_day1`；
- 固定结构：`same_reclaim_w60`；
- 固定状态：`range_or_aligned`；
- 固定退出：`mid_cat15_48h`；
- 每个开发折留出 480 根 3 分钟 K 线 purge；前向标签不参与选择。

结果写在 `results/` 和 `tail_guard_results/`：

- `QLIB_RESEARCH_REPORT.md`：Qlib LightGBM 与 Ridge 对照；
- `QLIB_TAIL_GUARD_REPORT.md`：尾部惩罚实验；
- `development_summary.csv`：只用 6 月滚动折的选择依据；
- `forward_comparison.csv`：冻结前向结果；
- `qlib_selection.json`、`qlib_tail_guard_selection.json`：机器可读汇总。
- `mtf_results/`：只使用 1m、3m、5m、15m 的多周期状态实验。
- `mtf_exit_grid_results/`：多周期状态实验在既定退出配置上的冻结比较。

所有脚本都是研究代码，结果未达到实盘授权条件时不会下单。
