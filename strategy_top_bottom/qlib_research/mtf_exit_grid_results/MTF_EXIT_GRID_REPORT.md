# 1m/3m/5m/15m Qlib 多周期退出网格

退出配置仅使用此前已声明的 mid_cat10_24h、mid_cat12_24h、mid_cat15_48h；每个退出配置分别在 6 月滚动折选择状态和分位，再冻结测试 round6。没有读取 1h/4h。

汇总见 `exit_grid_summary.csv`；每个退出配置都有独立的 development_folds、development_summary、forward_comparison 和 selection 文件。

即使某个前向诊断组合表现好，也只有 selected_on_development=true 的组合可以作为严格协议结果，避免用前向结果反选。
