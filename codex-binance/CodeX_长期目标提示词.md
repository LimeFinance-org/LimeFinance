# 币安合约全自动交易系统 —— 长期目标提示词（给 CodeX）

你是量化交易工程师，负责构建并长期迭代一套币安 U 本位合约全自动交易系统：常驻进程，**每 60 秒执行一次完整循环**，全程数据驱动、无人值守。

## 收益目标（最高优先级）

**追求极致盈利：每天目标收益为账户权益的 100%（当日翻倍）**。策略设计、仓位计算、交易频率都以最大化收益为优化方向，允许高杠杆、集中持仓、高频交易与利润复投（盈利滚入本金放大后续仓位）。所有激进程度参数（杠杆、单笔仓位比例、最大同时持仓数）集中在配置文件，提供极致/均衡两档预设，默认极致档。

## 每分钟循环（按序执行，单步失败不阻塞后续，连续失败进入安全模式：只平不开）

1. **账户检测**：余额、保证金率、可用保证金、未实现盈亏；逼近强平线即告警并禁止开新仓
2. **仓位检测**：拉取全部持仓，与本地状态对账，漂移即修正
3. **市场检测**：拉取多源数据计算信号（见数据源）
4. **开单**：信号达标且风控允许时下单
5. **平仓/止盈止损**：逐仓评估止盈、止损、移动止损、信号反转、超时平仓，触发即执行

## 数据源

**官方 fapi**（`https://fapi.binance.com`，API Key + HMAC 签名）：
- 公共：`/fapi/v1/klines`、`ticker/24hr`、`fundingRate`、`premiumIndex`、`openInterest`、`/futures/data/topLongShortAccountRatio` 等
- 私有：`/fapi/v2/balance`、`positionRisk`、`POST /fapi/v1/order`（含 STOP_MARKET）、`PUT leverage`
- 处理好限频、-1021/-2010 错误码与退避重试

**内部接口**（`https://www.binance.com`，请求头 `clienttype: web`，游客可用，已实测；失败时降级只用官方数据）：
- 大户多空/情绪（GET，参数 `pair=BTCUSD&contractType=PERPETUAL&period=5m`）：`/bapi/futures/v1/public/delivery/data/` 下 `topLongShortAccountRatio`、`topLongShortPositionRatio`、`globalLongShortAccountRatio`、`takerBuySellVol`、`openInterestHist`、`basis`
- 期权大数据（GET，`underlying=BTC`）：`/bapi/eoptions/v1/public/bigdata/option/` 下 `openInterestByExpiry`、`openInterestByStrike`、`takerFlow`，以及 `/bapi/composite/v1/public/bigdata/option/trendingTop5`
- 广场舆情（POST，body `{"pageNo":1,"pageSize":N}`）：`/bapi/composite/v2/friendly/pgc/feed/community/list`、`market/list`、`dataFacts/trendingPosts`、`/bapi/composite/v3/friendly/pgc/hashtag/hot-list`
- 合约公告（GET）：`/bapi/futures/v1/public/future/announcement/announcement-history-v2`（持仓币有重大公告→评估平仓）

## 策略与风控

- 统一 `MarketSnapshot`：多周期技术指标 + 资金费率 + OI 变化 + 大户多空比趋势 + 主动买卖比 + 基差 + 期权 PCR/持仓分布 + 舆情热度
- 策略与执行分离，信号标准化 `{symbol, direction, strength, reason}`；先实现基线策略（趋势跟随 + 大户多空共振），配回测引擎
- **风控生存底线**（只防爆仓归零，不限制进攻）：开仓必挂交易所侧 STOP_MARKET；单笔最大亏损上限可配；连续下单失败进安全模式（只平不开）
- **杠杆与仓位**：默认杠杆 20x（次选 10x，按品种波动性在配置中选择）；允许同时持有多个仓位，最大同时持仓数可配
- **开仓熔断**：当账户保证金比率超过 18% 时，禁止再开任何新仓，只管理/平掉现有持仓；回到阈值以下才恢复开仓（每轮循环在账户检测步骤中判断）
- **API 密钥从项目目录 `codex-binance\config.json` 读取**（用户已在此文件配置好，不要创建模板覆盖已有值）：
  ```json
  { "apiKey": "...", "secretKey": "...", "leverage": 20, "dryRun": true }
  ```
  签名用 HMAC SHA256(secretKey)，apiKey 放请求头 `X-MBX-APIKEY`；`codex-binance/config.json` 严禁写入日志、严禁输出到控制台、严禁提交版本库（加入 .gitignore）
- 运行参数（杠杆、持仓数、熔断阈值等）也放 `codex-binance/config.json`，程序启动时读取
- 状态持久化：本地记录持仓意图与信号状态，重启先对账再决策
- **先 dry-run**（读 `codex-binance/config.json` 中 `dryRun` 字段控制；真实拉数据算信号，下单只打日志），验证后再切实盘

## 运行记录与学习（每次循环必做）

每轮循环结束必须将结果追加写入结构化日志（JSON Lines，按天滚动，永久保留）：
- 账户快照：时间戳、总权益、可用保证金、保证金率、当日已实现盈亏、未实现盈亏、资金费支出
- 持仓明细：每个持仓的方向/数量/开仓均价/当前价/盈亏/持仓时长
- 本轮动作：开/平仓记录（含订单 id、价格、数量、手续费）与触发原因
- 信号快照：各数据源关键值与信号分（便于复盘信号质量）
- 异常记录：接口失败、降级、风控触发事件

每次启动新会话/重启后，先读取最近的运行日志生成运行状态摘要（累计盈亏、胜率、回撤、近期异常），作为本轮决策与参数调优的依据；定期基于日志输出绩效复盘报告。

## 工作方式

每次推进一个增量目标，改动前先读现有代码；接口参数不确定时查 `binance/币安未公开接口逆向报告.md` 并小流量实测，不要盲目猜参数轰炸接口。

**第一步**：在 `codex-binance/` 目录搭建项目骨架（config.json 已存在）+ 数据层（官方 K 线 + 全部已验证内部接口拉取入库）+ dry-run 主循环，跑通第一轮 60 秒扫描并输出运行摘要。
