# LimeFinance — 币安美股 TradFi 与主流加密永续合约多专家量化系统

本仓库聚焦于 **币安合约（Binance USDⓈ-M Futures）全市场 216 只美股 TradFi 永续合约每日零泄漏动态高流动性筛选池（`≥ 2,000 万美元/日` 纽交所/纳指现货锚定正股）+ 主流加密永续合约（`BTCUSDT`、`ETHUSDT`、`HYPEUSDT`）** 的短波段多仓位量化建模、严格防泄漏滚动盲测与实盘双源数据适配。

---

## 1. 核心架构与风控准则

- **多专家因果融合（Multi-Specialist Causal Ensemble）**：结合高频微观盘口/持仓量信号、多周期波段结构与跨市场宏观板块强弱，通过极值反转与顺势突破互补捕捉短波段机会。
- **物理隔离与成本底线**：全槽位统一采用 **`20x` 逐仓（`ISOLATED`）** 物理隔离单点黑天鹅风险，动态 ATR 硬止损结合三段式吊灯移动止盈（单笔持仓上限 **`6.0 小时`**），回测全程硬性扣除双边 **`0.15%`** 交易摩擦成本并开启逐笔动态复利。
- **零未来泄漏与抗过拟合验证**：严格执行 **`6.5 小时` 物理隔离带（Purged Walk-Forward Embargo）**、多周期 K 线收盘因果对齐与 **`t+1` 下一根 5m K 线开盘撮合**；所有专家折叠段准入权重 100% 由进入测试期之前的独立校准集自动决定，并通过逐月拆分与全阈值 `±5%` 扰动高原压力测试。

---

## 2. 实盘数据源映射

系统内所有特征均严格对应实盘实时可拉取的公开接口：
- **币安合约原生接口（`https://fapi.binance.com`）**：`GET /fapi/v1/klines`（`1m` / `5m` / `15m` 量价与主动吃单流）、`GET /fapi/v1/depth`（实时挂单墙失衡与盘口厚度冲击）、`GET /fapi/v1/premiumIndexKlines`、`GET /fapi/v1/fundingRate`，以及 `GET /futures/data/{openInterestHist,topLongShortPositionRatio,globalLongShortAccountRatio,takerlongshortRatio}`（`period=5m`）。
- **外部小时级宏观与跨市场板块异步轮询（`Yahoo Finance 60m`）**：整点收盘后异步同步宏观风向标（`^VIX`、`^NDX`、`^GSPC`、`SMH`、`IGV`、`IWM`、`^TNX`）与美股各板块龙头，支持断网缓存降级保护。

---

## 3. 仓库目录主索引

- **量化版本归档（`V1/`、`V2/`、`V3/`、`V4/`、`V5/`、`V6/`、`V7/`、`V8/` …）**：按迭代顺序独立归档（**编号越大代表在同口径严苛盲测下综合表现越优的最新主版本**）。每个版本目录均自包含完整源码、专属策略与实测说明文档 `README.md` 以及 `outputs/` 逐笔中文交割单、白底高清复利全景图与净值报表。
- **[`币安合约API文档/`](./币安合约API文档)**：币安官方合约接口完整参考文档。
- **[`TradingView/`](./TradingView)**：保留的 TradingView 指标与脚本资料库。
- **[`web3-fomo/`](./web3-fomo)** & **[`工具集/`](./工具集)**：保留的辅助工具与历史参考项目。
