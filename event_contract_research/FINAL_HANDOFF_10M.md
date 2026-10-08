# BTCUSDT / ETHUSDT 仅10分钟事件合约研究交付

## 执行口径

- 只允许 BTCUSDT、ETHUSDT 的 10m 周期。
- 每个 10m 时间点全局最多下一单；必须等上一单结果出来后，才能决定下一笔。
- 一次战役最多 5 笔：初始 1 笔 + 最多 4 次补仓；任意一笔正确即结束战役。
- 没有可用候选时等待，不把等待伪造成亏损。
- OOS 末尾未完成战役单独标记，不计入已完成战役准确率。

## 防过拟合验收规则

- 最新独立窗口只允许做最终审计，不能参与门槛、模型、补仓动作或时段规则的选择。
- 任何候选必须先在时间顺序的 validation 前后两段冻结，再通过旧OOS；三段容量都低于40/天或任一段出现五连错时，不得宣称达标。
- 扫描得到的“近期最低失败”组合只作探索记录；如果旧OOS失败数明显恶化，直接判为过拟合，不进入推荐规则。
- 后续新增数据只能作为全新留出集，不能回填参数。单信号准确率同时报告样本量和分档结果，不把模型 `p_correct` 当成保证。

## 数据与验证

数据来自 `data/1m/BTCUSDT_1m.csv`、`data/1m/ETHUSDT_1m.csv`，覆盖约6个月。时间切分为：

- validation：2026-06-01 至 2026-07-07，约37天；
- OOS：2026-07-07 至 2026-08-12，约37天。

模型和阈值只按 validation 选择；OOS 只作审计。滚动模型完整结果见 `results_v62/sequential_10m_rolling_feasibility_v62.csv`。

## 结论

当前数据下，仍无法同时稳定满足“5笔内100%正确”和“平均每天至少40个初始信号”。固定的V167规则在最新扩展窗口达到290个完整战役、41.4286个/天、5次五连错；旧OOS达到40.0541个/天、14次五连错。它相对V93恢复了近期容量并少1次近期五连错，但验证和旧OOS仍有非零失败，因此不能宣称100%或数学保证。

按 validation 冻结、且容量达到约40个初始战役/天的策略：

- 14天 expanding HistGB；同向共识门槛；初始 `p_correct >= 0.54`，补仓 `p_correct >= 0.52`；
- validation：41.62 个初始战役/天，20 次五笔失败；
- OOS：34.35 个初始战役/天、61.03 笔下单/天，22 次五笔失败，五笔内准确率 98.2691%；
- 平均每个已完成战役约 1.78 笔，单笔首单实际准确率约 55.07%。

这说明 40/天容量下仍存在连续同方向错误，不能宣称100%或保证盈利。

## 继续优化结果

V64 又加入了当前已知的最近方向、连续涨跌长度、历史方向比例、BTC/ETH 同步方向和去极值组合模型；这些特征没有使用未来标签，并按相同的单线程5笔状态机重放。验证集选择出的策略为约40.68个初始战役/天，OOS约36.32个/天、22次五笔失败，仍未优于V62的严格验证选择策略。

还测试了分资产阈值、模型一致性门控、中位数/多数投票、条件反转和因果动态门槛；它们没有在“约40个初始信号/天”条件下同时降低OOS失败。V64完整结果见 `results_v64/sequential_10m_aug_feasibility_v64.csv`，逐战役审计见 `results_v64/signal_audit_selected_v64.csv`。

V65进行了时间多折验收：把 validation 再切成前半段 development 和后半段 holdout，只用前半段选策略。即使前半段达到约40个/天，后半段仍出现4--16次五笔失败，OOS仍出现14--29次失败；因此不存在可以由单一 validation 区间证明的100%策略。V65结果见 `results_v65/sequential_10m_multifold_selected_v65.csv` 和 `results_v65/REPORT_V65.md`。

还利用 `kline_6mos` 的其他合约构造了横截面 breadth、波动和主动买入特征；OOS约44.35个初始战役/天时仍有27次五笔失败，约42.14个/天时仍有32次失败。首单错误后强制切换 BTC/ETH 的 V66 路由也未形成改善：个别策略的失败数下降伴随信号量跌破40/天，静态高容量策略反而由16次升至23次失败。V66结果见 `results_v66/REPORT_V66.md`。

为继续针对“5次内不要全错”优化，又做了四组严格因果实验：

- V67 在线专家聚合只用已经结算的历史结果动态调整模型权重；验证集达到约40个/天的策略，OOS约42.78个/天但仍26次五笔失败。
- V68 BTC/ETH 配对 Meta 模型按同一时刻另一资产的模型状态重新选候选；验证集冻结的基础策略 OOS约39.24个/天、15次失败，非零 Meta 权重没有改善。
- V70 有限状态补仓方向搜索（每一笔只依赖当前候选、首笔方向或上一笔已结算方向）；验证前半段选择后，OOS仍约34–39个/天、22–27次失败。
- V71 多模型一致性门控、V72 战役风险排序、V73 五连错后的因果冷却均未在约40个/天时实现零失败。V73 的一个未冻结 OOS 参考为约39.03个/天、14次失败；冷却会减少信号，不能把它视为已满足40/天。

新增结果分别见 `results_v67/REPORT_V67.md`、`results_v68/REPORT_V68.md`、`results_v70/REPORT_V70.md`、`results_v71/REPORT_V71.md`、`results_v72/REPORT_V72.md`、`results_v73/REPORT_V73.md`；各目录中的 `signal_audit_selected_*.csv` 保留逐战役审计，所有策略均限制为最多5笔、最多4次补仓。

后续针对“连续5笔全错”的实验结果如下：

- V74/V75 用最近已结算标签做状态风险过滤、排序和融合，不能在约40个/天下稳定降低 OOS 五连错；V76 直接用最近状态改方向，验证选择回到零融合权重，OOS仍22次失败。
- V77 扫描滚动 HistGB、滚动 LGBM 和静态模型的概率融合；单验证段选择仍回到 V62 基线。V78 每14天动态重训序列增强模型，验证选择后 OOS约37.86个/天、30次失败；V79 把上一笔实际结果用于继续/反向/延迟反转，验证选择仍回到当前模型方向。
- V80 做双验证段稳健选择，要求 validation 前后两段都达到约40个初始信号/天。选中策略为滚动 HistGB 75% + 滚动 LGBM 25%、同向门控、初始 `p_correct >= 0.52`、补仓 `p_correct >= 0.54`：validation 前/后半段分别约48.32/45.21个/天、12/11次五笔失败；OOS约43.57个/天、78.05笔下单/天、17次五笔失败、五笔内准确率98.9454%、首笔准确率53.4739%、平均每战役1.79笔。最多5笔/最多4次补仓约束均满足，但仍不是100%。
- V81 在 V80 上用验证前半段训练战役风险模型、后半段选择过滤/排序强度；验证选择为不启用风险过滤，OOS仍17次失败，说明当前样本下没有额外稳健收益。

继续围绕“5次内不要全错”做的 V82--V91 结果：

- V82 测试 BTC/ETH 分歧时的高置信度混合门控，稳健选择后 OOS约35.54个初始战役/天、24次失败；没有容量改善。
- V83 用模型正确性/方向 Meta 模型重排信号，OOS约52.03个/天但32次失败；高容量不等于低五连错。
- V84/V85 测试上一笔错误后的反向、以及仅在模型方向未切换时条件反向；稳健选择都回到当前模型方向，OOS仍约43.57个/天、17次失败。
- V86 用 validation 起点之前的历史 V80 风格融合训练战役风险模型；稳健选择不启用风险排序，OOS仍17次失败，历史风险模型没有迁移出额外收益。
- V87 用短期动量、EMA、RSI、z-score 做自身趋势冲突反向；一个未通过双验证稳健筛选的 OOS 参考为约41.54个/天、14次失败，但 validation 前/后分别15/15次失败，不能采用为验证策略。
- V88/V91 将趋势反向限制为首单，并通过双验证筛选；风险优先策略 OOS约40.19个初始战役/天、16次五连错、首单准确率52.45%，validation前/后10/9次失败。它只比 V80 少1次 OOS五连错，却降低首单准确率、战役数量和累计模拟收益，因此是风险优先折中，不是100%策略。
- V90 测试冲突时跳过首单而不反向，OOS约42.05个/天、17次失败；没有净改善。V91 进一步确认初始门槛提高到0.54后 OOS产能跌到约32.30个/天，不能在当前样本中同时换取40/天和更高准确率。
- V92/V93 将 V80 概率融合固定为基础模型，只搜索低维的 BTC/ETH 分资产初始门槛与 UTC 四小时门槛调整，并要求 validation 前后两段均达到40/天。V92按验证两段失败总数优先选择，OOS约40.08个/天、16次失败；V93按“最坏验证段失败数优先、再提升首单准确率”的用户优先级选择，具体为同向共识门控、初始 BTC/ETH 门槛0.54/0.52、UTC 04:00--08:00 ETH门槛0.54、UTC 12:00--16:00 BTC门槛0.51、补仓两资产门槛0.54。V93 OOS为1480个完整战役、40.00个初始战役/天、71.24笔下单/天、14次五连错、五笔内准确率99.0541%、首单准确率53.6486%、平均1.781笔。V93仍有明确的14个全错战役，不能当作100%保证；日均刚好贴着40/天边界，实际每日数量仍会波动。

因此当前可复核的 Pareto 取舍是：V80 保留约3.57个/天的容量余量；V93把容量压到40/天边界，同时相对 V80 少3次 OOS 五连错且首单准确率略高；V88/V91是另一条首单质量更低、失败少1次的折中。三者都远未达到五笔内100%。任何五笔全错战役的最大累计损失仍为50.2578125单位，不能因 OOS 失败率约1%就忽略尾部暴露。

因此，如果需要容量余量，使用 V80；如果接受日均信号刚好贴着40、优先减少五连错并保持较高首单质量，可审计 V93；V93仍不能保证零失败。OOS偶然零失败前沿不能当作保证。

如果优先提升单笔准确率，V64的增强LGBM池化模型、双资产同向门控、初始约 `0.55`、补仓约 `0.54`，OOS约31.73个初始战役/天、首笔准确率约54.51%、五笔失败11次；它仍不是100%，且容量低于40/天。

作为风险优先的 OOS 参考前沿，静态多模型平均、同向共识、初始 `0.56`、补仓 `0.58` 在本次 OOS 样本中为 0 次五笔失败，但只有约 9.73 个初始战役/天、16.84 笔下单/天；它在 validation 有9次五笔失败，因此不能当作已验证的100%策略。

## 最新独立窗口复核与继续优化

为避免只在截至 2026-08-12 的冻结样本内调参，另从 Binance USD-M Futures 官方 REST 接口下载了不覆盖冻结文件的独立扩展：2026-08-12 18:38 至 2026-08-18 07:47 UTC，BTCUSDT/ETHUSDT 各7989根1m K线。V167基线产生290个初始战役，41.4286个初始战役/天、77.0000笔下单/天，5次五笔全错，恢复准确率98.2759%，首单准确率54.1379%，模拟恢复资金PnL为33.7109单位；V189产生293个初始战役，41.8571个/天、77.0000笔下单/天，5次五笔全错，恢复准确率98.2935%，首单准确率54.6075%，模拟恢复资金PnL为36.7109单位。这个新窗口仍不是未来保证，V189仍需继续留出监控。

继续优化的结果也没有形成可替换规则：

- V95 近期训练窗口扫描中，expanding HistGB可把全窗口五连错降到1次，但只有27.17个初始战役/天；达到40/天的近期组合仍有6--10次五连错。
- V96 有限状态方向动作扫描中，历史验证选出的动作在近期为5次失败但只有39.00个/天，旧OOS升到22次失败；近期达到40/天的若干动作最多可降到3次失败，却在历史验证/旧OOS严重恶化。
- V97 只在高置信度且方向连续时反转，近期达到约40.17/天时可见3次失败，但旧OOS为15次、验证失败29次，判定为近期过拟合。
- V98 训练“上一笔已错后的下一笔”条件模型；历史验证选择的 HistGB/0.50规则近期为40.50个/天、5次失败，但旧OOS为35次失败；未采用。
- V99 加入 `kline_6mos` 的横截面 breadth/波动特征，历史验证和旧OOS没有形成稳定改善；V100 的状态感知补仓分类器、V101 的整战役五连错风险模型也没有在容量约40/天时消除近期五连错。
- V102--V103 扩大初始门槛×补仓动作的联合前沿并做多折筛选，低失败组合仍主要是验证样本局部最优；V104 的因果“是否反转”分类器把近期失败从V93的6次降到5次，近期约40.1667个/天，但旧OOS仍15次失败。
- V105 扫描 BTC/ETH × UTC四小时初始门槛日程；验证选择在近期仍为6次失败。V106 把时段门槛与V104补仓反转配置组合，在本轮前沿中观察到一条近期40.5个/天、4次五连错、恢复准确率98.3539%的组合；但该组合旧OOS只有38.2432个/天，不能同时宣称满足40/天和100%。
- V107 将风险时段门槛局部扩展到0.74；近期≥40/天时最低仍为4次失败，降到1次时产能约27/天。
- V108 集成HistGB/LGBM/Logistic补仓反转概率；近期观察到42.1667/天、2次失败，但旧OOS为24次失败，判定为过拟合。V109再做补仓UTC时段阈值，历史筛选候选近期为4次失败；近期观察前沿最低1次，但旧OOS为20次失败。
- V110/V111 联合提高BTC 08--12 UTC初始门槛并从其他时段补回产能。更新盲测后，V111在验证、旧OOS、近期三段都达到40/天的41个组合中，最低仍为1次五连错；历史筛选候选为验证40.7895/天、旧OOS40.0270/天、近期41.0000/天、近期1次失败、恢复准确率99.5935%。近期出现的0失败组合全部在至少一个历史容量段跌破40/天。

因此当前可优先研究V111历史筛选候选，但不能宣称已经满足“五次内100%”；V93仍可作为较早的质量基线。V111仍有历史验证13次、旧OOS16次五连错，只是最新短窗口表现为1次，不能把短窗口结果外推为保证。在最新窗口尚未同时达到零五连错与40/天之前，不应扩大第五笔仓位；若必须把单次五连错最大损失降下来，只能按比例缩小首笔单位，或接受“每次命中都净赚”条件被放宽。V95--V111的完整前沿和逐战役审计保存在对应结果目录。

V112将V93初始规则冻结，只预先定义4个补仓门槛和12条低复杂度因果路线，并仅用validation前后两段选路。选出的仍是当前模型方向、补仓门槛0.54；旧OOS为40.0000个/天、14次五笔全错。25个三段容量均达到40/天的低复杂度候选中，没有一条在验证前段、验证后段和旧OOS同时零失败；这轮结果支持停止继续扩大路线搜索，避免把路线数量本身变成过拟合来源。完整前沿见`results_v112/robust_policy_frontier_v112.csv`。

因此当前可优先研究V111历史筛选候选，但不能宣称已经满足“五次内100%”；V93仍可作为较早的质量基线。V111仍有历史验证13次、旧OOS16次五连错，只是最新短窗口表现为1次，不能把短窗口结果外推为保证。在最新窗口尚未同时达到零五连错与40/天之前，不应扩大第五笔仓位；若必须把单次五连错最大损失降下来，只能按比例缩小首笔单位，或接受“每次命中都净赚”条件被放宽。V95--V112的完整前沿和逐战役审计保存在对应结果目录。

## 链上数据增量检验

当前公开 `query-token-info` K 线 Skill 支持 Ethereum `1`、BSC `56`、Base `8453` 和 Solana `CT_501`，不含 `CT_0`；因此 `CT_0/NT_CT_0` 只作为原生 BTC 身份，不应伪造一个 BTC 原生 `0x` 地址或把 WBTC K 线写成原生 BTC K 线。

> 地址更正（2026-08-23）：原生资产身份以 `data_onchain_v143/native_asset_identity_v143.json` 为准。BTCUSDT=`chainId CT_0 + Bitcoin/BTC + nativeAddressFlag=true`，没有 EVM `0x` 原生合约地址；ETHUSDT=`chainId 1 + Ether/ETH + nativeAddressFlag=true`，其 `0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE` 只是 native catalog sentinel，不是 ERC-20 合约。WETH 与 WBTC 只能作为单独标注的 wrapped proxy，不能写成原生 ETH/BTC。下方 V142 结果仅是代理诊断。

地址口径补充：旧公开 Skill 数据可出现原生 ETH 的 native sentinel，但它不是 ERC-20 合约；凡是要求真实 `tokenContractAddress` 的链上请求，当前正式映射使用 WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 和 Ethereum WBTC `0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599`。BTC 主网本身没有 EVM `0x` 合约地址，WBTC 只能作为明确标注的代理。

为避免同名币误匹配，链上资产先按 Binance Web3 的精确 chainId、地址、名称、symbol 和 native flag 核验：ETHUSDT 使用 Ethereum chainId `1` 的原生 Ether；`0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE` 是资产目录的 native sentinel，不是 ERC-20 合约。原生 BTC 主网没有 EVM `0x` 合约地址；`0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599` 是 Ethereum WBTC，只能标记为代理，不能称为 BTC 原生地址。官方 `/build` Market API 文档要求 `chainId + tokenContractAddress`，但没有定义原生币 sentinel；当前历史文件仍来自公开 Skill feed。已有 WBTC 文件及 V113/V114 结果均按代理诊断保留，不作为 BTC 原生链上证据。

如果接入方严格要求 `tokenContractAddress` 必须是真实合约，V142 已在独立目录按此口径重建：ETHUSDT 使用 WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2`，BTCUSDT 使用 WBTC `0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599`；两者均明确标为 wrapped proxy，旧的原生 ETH sentinel 数据不混入。V142 使用同一冻结模型/阈值/状态机重跑，验证和保护均保留 V93，旧 OOS 五连错14次、最新窗口6次，因此链上地址修正没有提供可稳健替换基线的增量。详见 `results_v142/REPORT_V142.md` 和 `data_onchain_v142/manifest_v142.json`。

V143 将 V104 的补仓反转分类器限制为每个候选只在一个固定补仓序位启用，并严格按验证后半段选参；最佳验证候选为 `lgbm/attempt2/flip0.60/score0.58`（验证后半段8次失败），但旧 OOS 15次且容量39.9459/天，留出保护失败，实际仍回退 V93。这个结果不支持继续扩大补仓分类器参数网格。

V144 以每个候选首单的完整五笔路线为标签，尝试因果路线风险筛选；内层低失败配置在旧 OOS/最新窗口不能保持40/天，放宽阈值又失去失败改善。V146 的嵌套补仓反转选择外层为验证14、旧OOS26、最新7次失败；V147 的两折滚动选择外层为验证10、旧OOS15、最新7次失败。两轮均回退 V93。

V148 再以 `cross_return_diff_48` 的内层验证分位数做初始方向冲突翻转；冻结选择为 `all / cutoff=-0.01593965 / p_cap=0.68`，外层为验证11、旧OOS14、最新6次五连错，旧OOS容量39.9730/天，仍按保护规则回退 V93。详见 `results_v148/REPORT_V148.md`。

V149 在不改变 V93 门槛、同向门控、补仓方向和5笔状态机的前提下，加入精确 BTCUSDT/ETHUSDT USD-M Futures 5分钟归档中的持仓量、多空比、主动买卖量比变化；每个事件只使用前5分钟以前的最近快照。验证前/后、旧OOS、近期容量分别为51.1053/53.1053/50.6216/43.3333个初始信号/天，但五连错分别为25/27/37/8次，明显劣于V93的10/10/14/6次，外层保护失败，自动回退 V93。2026-08-17没有对应指标日归档，缺失值只按训练期中位数处理，没有未来填充。详见 `results_v149/REPORT_V149.md`、`results_v149/futures_metrics_frontier_v149.csv` 和 `data_futures_metrics/manifest.json`。

V150 将同一组5个指标限制为独立14天HistGB子模型，并固定只占最终概率10%（V93主模型占90%），不调权重、不调门槛。近期窗口五连错降到5次，但旧OOS容量降至39.0000个/天且五连错升至18次，仍按三段保护回退 V93；不能把短窗改善当成稳健增量。详见 `results_v150/REPORT_V150.md` 和 `results_v150/metrics_residual_frontier_v150.csv`。

V156 重新审计30m/60m作为补仓候选的可能性：初始单冻结V93的10m规则，只有上一笔实际结算后才允许下一笔，30m/60m开仓后按其完整持仓时间阻塞后续订单。为避免过拟合，只保留最低门槛、无额外一致性门控的混合上界作为容量压力测试；验证前/后仅29.00/26.32个初始信号/天，旧OOS25.59/天、近期30.17/天，硬容量失败。严格基线旧OOS仍40.00/天、14次五连错，V156不升级V93。详见 `results_v156/REPORT_V156.md`、`results_v156/cross_horizon_retry_frontier_v156.csv` 和 `sequential_10m_cross_horizon_retry_v156.py`。

V157 对 exact `BTCUSDT`/`ETHUSDT` 资金费率做固定两特征、10%残差混合，严格前5分钟 as-of 对齐，仍只使用10m订单和真实结算后的下一笔。验证前/后初始信号42.21/38.84个/天、旧OOS37.24个/天、近期41.00个/天；五连错13/13/19/8次，容量和不变差保护均未通过，回退V93。详见 `results_v157/REPORT_V157.md`、`results_v157/funding_rate_frontier_v157.csv` 和 `data_funding_rate_v157/manifest_v157.json`。

V160 将同一时刻BTCUSDT/ETHUSDT的已完成10m特征聚合成市场共同方向行，以过去14天HistGB预测共同方向，并固定以20%混入V93概率。四段容量均达到40/天，但验证前/后、旧OOS、近期五连错为12/12/25/8次，高于V93的10/10/14/6次，外层保护失败，回退V93。V161把这个市场模型限制到结算后的补仓：初始单完全冻结V93，扩展近期窗口五连错降到5次（V93为6次），但近期容量为38.57/天，外层保护实际FAIL，仍不升级V93。详见 `results_v160/REPORT_V160.md`、`results_v160/market_common_frontier_v160.csv`、`results_v161/REPORT_V161.md` 和 `sequential_10m_market_retry_v161.py`。

V162 对补仓资产路线做了四条预先固定的低维消融：当前资产、另一资产同向、另一资产反向，以及优先另一资产反向但无候选时回退当前资产。反向路线的失败数下降伴随容量降至约7--14个/天；回退路线没有带来稳健改善，仍保留V93。V163 把因果30m/60m概率按固定10%+10%混入首单；V164只在10m首笔失败后混入补仓。V163四段五连错为14/17/29/7，V164旧OOS为15次、近期6次，均未通过不变差/容量保护。两轮都没有执行30m/60m订单。详见 `results_v162/REPORT_V162.md`、`results_v163/REPORT_V163.md`、`results_v164/REPORT_V164.md`。

V165 将跨资产同向/反向补仓、带当前资产回退的路线和0.52--0.56补仓门槛做成预先固定小前沿。验证双半段选择仍为 `current/current/current/current @ 0.54`；容量、不变差和严格改善三项外层条件没有同时满足，实际保留V93。较低门槛会把旧OOS五连错推高，较高门槛会减少信号；最新窗口V93仍约39个初始战役/天。详见 `results_v165/REPORT_V165.md` 和 `results_v165/retry_route_threshold_frontier_v165.csv`。

V166 固定V93同向共识首单；若共识候选不存在，仅允许 `p_correct >= 0.62` 且领先另一资产至少0.08的单资产高置信度回退。它不改变已有战役、不改变补仓上限，最新窗口容量补回到40.5714个/天，五连错仍为6次；四段容量与失败不变差保护通过。

V167 在V166上继续只加一个固定补仓回退：上一笔结算错误后先找V93当前方向候选，只有当前方向没有候选时，才使用模型相反方向且 `p_correct >= 0.56` 的单资产10m候选。验证前/后、旧OOS均实际触发过该回退；四段容量和失败/未完成保护通过。严格统计为：验证前/后45.4211/42.3684个初始战役/天、10/10次五连错；旧OOS40.0541个/天、14次；最新窗口41.4286个/天、5次，首单准确率54.1379%，恢复资金PnL 33.7109单位。V167暂作为当前可复核折中；它仍不是五笔100%策略，后续应只用新增时间窗口做监控，避免继续针对近期窗口调参。详见 `results_v166/REPORT_V166.md`、`results_v167/REPORT_V167.md`、`results_v167/opposite_retry_fallback_frontier_v167.csv` 和 `results_v167/signal_accuracy_summary_v167.csv`。

V168 只测试预先固定的3根10m相对收益选边：两资产均通过V93同向门控且分数差不超过0.02时，分别尝试动量和均值回归。两段验证没有减少五连错，旧OOS仍14次、最新仍5次；外层保护FAIL，继续保留V167。详见 `results_v168/REPORT_V168.md` 和 `results_v168/pair_tiebreak_frontier_v168.csv`。

V170 只测试一个预先固定的因果在线窗口选择器：每个资产用已结算的最近144个10m样本比较7天与14天模型，至少24个样本且7天方向命中率严格更高时才切换。该规则没有通过保护：HistGB/LGBM版本的旧OOS五连错分别升至42/44次，故继续保留V167。详见 `results_v170/REPORT_V170.md` 和 `results_v170/online_window_selector_frontier_v170.csv`。

V171 将目标改成战役级风险：用更早已完成的V167战役训练“未来五笔全错”风险模型，并在已有首单候选之间排序。它没有通过保护，最新窗口五连错由5次升到6次，旧OOS仍14次；未替换V167。

V172--V174 继续测试低复杂度跨资产补仓。V172 的短收益动量/均值回归方向明显恶化；V173 的跨资产路线中，`current_then_alternate_eth` 在全样本外层曾达到旧OOS13次、最新4次，但旧OOS容量仅39.973/天。V174把单资产回退门槛降到0.60后在同一全样本保护表中暂时通过，但该门槛和路线是在观察外层结果后才显出优势，不能作为无过拟合结论。

V175 对V173/V174候选做嵌套时间验证：只用最早验证子段选择路线和门槛，后续验证、旧OOS及最新窗口留出；选择出的BTC跨资产路线在最新窗口五连错升至7次，外层保护FAIL。V176 的第五笔固定反向、V177 的第五笔元模型也分别恶化失败数，均不替换V167。V178继续把跨资产切换限制为“当前与另一资产同向候选同时存在，且分数满足预先声明条件”，嵌套选择为另一资产分数至少0.60；但留出旧OOS五连错升至15次，外层保护FAIL，仍保留V167。V179的模型自身同向/最小置信度门控没有严格留出改善：最小置信度变体容量低于40/天，简单同向门控仍保留五连错且旧OOS容量不足。V180的递增补仓门槛也未通过：提高第3--5笔门槛导致留出容量下降或五连错增加，最终仅与V167等价的 `constant_054` 被嵌套选择，未形成增量。V181只在上一笔结算亏损后，用14天因果跨资产收益冲突下尾过滤补仓；嵌套选择为 `q0.10`，验证后半段五连错由5次降到4次，但旧OOS容量降至38.3243/天、五连错升至15次并出现1个未完成战役，外层保护FAIL。详见 `results_v171/REPORT_V171.md`、`results_v172/REPORT_V172.md`、`results_v173/REPORT_V173.md`、`results_v174/REPORT_V174.md`、`results_v175/REPORT_V175.md`、`results_v176/REPORT_V176.md`、`results_v177/REPORT_V177.md`、`results_v178/REPORT_V178.md`、`results_v179/REPORT_V179.md`、`results_v180/REPORT_V180.md` 和 `results_v181/REPORT_V181.md`。

V182 固定V167首单、首单回退、反向补仓回退和单线程状态机，只扫描预先声明的6^4=1296条补仓方向状态策略，并用验证前半段嵌套选择。选中的 `previous/current/current/initial` 在验证前半段将五连错由5次降至3次，但验证第二段升至17次、旧OOS升至17次；全部候选中只有基线 `current/current/current/current` 同时满足所有留出窗口容量不低于40/天且失败不增加，外层保护FAIL，继续保留V167。详见 `results_v182/REPORT_V182.md`、`results_v182/retry_state_policy_frontier_v182.csv`。

V183 用 `kline_6mos` 中排除 BTC/ETH 的489个USDT永续品种构造无前视横截面市场特征，只读取决策时刻前已经完成的5m/15m K线，不前向填充缺失品种。V184 在冻结V167执行层的前提下测试15m数据的60分钟 breadth 阈值调整；V185改用5m数据的60分钟 breadth，嵌套候选在旧OOS虽从14次降到13次五连错，但容量降至38.7838/天，均未通过外层保护。V186 将5m/15m/30m/60m四个 breadth horizon 与同一16个低维阈值策略组成64个预先限定候选，统一只在最早验证子段选择；选中60m breadth后旧OOS仍38.7838/天，实际回退V167。横截面 breadth 暂不进入执行规则。详见 `results_v184/REPORT_V184.md`、`results_v185/REPORT_V185.md`、`results_v186/REPORT_V186_HORIZONS.md`。

V187 继续测试补仓方向而不动首单：预先限定6^4=1296条“当前候选分数低于阈值才翻转”的策略，并只用validation_first_early选参。选中策略在该段五连错为2次，但validation后半段/validation_second/旧OOS/近期分别为8/15/33/8次，旧OOS容量35.9730/天；外层保护FAIL，继续保留V167。详见 `results_v187/REPORT_V187.md` 和 `results_v187/score_conditioned_retry_frontier_v187.csv`。

V188 将四个已经因果拟合的 V62/V179 组件与5种预声明一致性门控组成20个候选，只在最早验证段选参。选中 `baseline75__support3` 在该段五连错7次，但validation后半段/旧OOS/近期容量只有38.5789/35.4595/34.4286个/天；外层保护FAIL，实际保留 `baseline75__pair`（V167）。一致性门控不进入执行规则。详见 `results_v188/REPORT_V188.md`、`results_v188/model_consistency_frontier_v188.csv` 和 `probe_v188_model_consistency.py`。

V189 在冻结 V167 首单、候选池、反向回退、结算等待和5笔总尝试状态机的前提下，只研究一个低维跨资产补仓保护：只有在前两笔已经结算错误后，才允许第3--5笔考虑另一资产；另一资产必须与模型同方向，且其 `p_correct` 至少达到普通当前方向候选分数减去0.06，否则继续 V167。该候选只用最早验证子段选参，并对validation后段、validation_second、旧OOS和近期窗口做留出审计。四段容量为45.6316/42.4737/40.0541/41.8571个初始战役/天，五连错为8/9/12/5次，首单准确率为57.67%/52.48%/53.85%/54.61%，五笔内恢复准确率为99.08%/98.88%/99.19%/98.29%；最大attempts/topups为5/4。42个预声明候选中17个（含基线）四段容量达标且失败不增加，0.04相邻 margin 也通过而0.08在近期失败增加，说明不是单一参数点的充分证据，但仍不能消除未来过拟合风险。V189 是当前最新研究候选，V167 保留为回退基线；两者都不能宣称五笔内100%。详见 `results_v189/REPORT_V189.md`、`results_v189/STABILITY_AUDIT_V189.md`、`results_v189/holdout_frontier_v189.csv` 和 `audit_v189_stability.py`。

V190 冻结 V189 的首单、跨资产路由、结算等待和5笔状态机，只把 V156 已因果拟合的30m/60m方向作为第2--5笔的执行方向确认，预声明65个候选并只用 validation_first 前半段选参。内层选择 `h60_retry2_t0.54`；外层失败为 validation后段/validation_second/旧OOS/近期 `5/8/13/5`，V189为 `5/9/12/5`。它虽在一个窗口减少失败且容量仍达40/天，但没有全部留出窗口零五连错，且不满足对V189全程不变差，因此未升级，执行仍为V189。机器校验为最大5次总尝试、4次补仓、10m时间单调、单槽一单均通过。详见 `results_v190/REPORT_V190.md`、`results_v190/cross_horizon_frontier_v190.csv`、`results_v190/run_metadata_v190.json`。

V191 冻结 V189 的补仓路线，只测试4种因果模型一致性门、5档单资产回退最低分数和3档回退分差，共60个低维预声明候选；只在 validation_first 最早子段选择，后续窗口全部作为外层诊断。内层选择 `gate_support3__fb0.58__m0.08`，但外层容量为37.30/38.95/35.49/36.71个/天、五连错为5/8/8/5次；所有预声明候选没有一个同时满足外层容量≥40/天和五连错=0，达到40/天的候选外层最大仍为12次五连错。support-4 可把外层最大失败压到7次左右，但容量约26--29/天，不能作为目标策略。因此 V191 不晋级，实际执行候选仍为 V189。详见 `results_v191/REPORT_V191.md`、`results_v191/nested_early_frontier_v191.csv`、`results_v191/nested_outer_frontier_v191.csv`。

V192 修正战役风险门控的时间切分：validation_first_late 的模型只用 validation_first_early 训练，validation_second、old OOS 和 recent 也只用更早窗口训练；V189首单、any_after2/margin=0.06补仓路线、结算等待和5笔总尝试全部冻结。6个预声明风险分位门中内层选择 `campaign_risk_q0.95`，但外层容量为 validation_second/old OOS/recent 的41.00/39.27/38.00个/天，五连错为13/12/6次，且首单准确率降至51.41%/53.27%/50.00%，未通过保护，实际仍保留V189。详见 `results_v192/REPORT_V192.md`、`results_v192/nested_inner_frontier_v192.csv`、`results_v192/nested_outer_frontier_v192.csv`。

V193--V195 又对10m模型增量做了三层隔离检验。V193把一个低维因果logit/HistGB模型以小权重融合首单，最早验证选择 `logit_a0.10`，但外层 validation 后段/validation_second/旧OOS/近期容量为41.90/41.74/40.35/40.57个/天，五连错为8/9/15/6次，未通过。V194完全冻结方向和资格门槛，只用低维模型在同一10m时点给BTC/ETH候选排序，外层五连错5/9/12/5，与V189持平但没有严格改善。V195进一步只在上一笔结算错误后给补仓候选排序，最早验证选择alpha=0控制项，非零权重没有稳定增益。三轮都没有通过外层守门，不能升级，当前执行候选仍为V189。详见 `results_v193/REPORT_V193.md`、`results_v194/REPORT_V194.md`、`results_v195/REPORT_V195.md`。

V196把新增模型再收窄为“基准信号正确性”元模型，只改变同一10m槽内已合格BTC/ETH的首单排序；严格时间外推选择为 `logit_meta_rank_a0.00`，后续 validation_second/old_oos/recent 与V189完全相同，五连错为9/12/5，因此不升级。V197把链上增量限定为地址审计后的 Ethereum WETH/WBTC 代理特征，代理数据缺失逐行回退V189；近期1596行中1458行有代理观测，嵌套选择仍为 `alpha=0`，外层仍为9/12/5，也不升级。V198改用正确的原生ETH+WBTC代理组合，内层选到 `hist_low_native_eth_wbtc_proxy_a0.70`，但近期首单准确率降至53.95%、容量41.57/天，五连错仍5次，未升级。V197/V198不能被描述为原生BTC链上数据：原生 BTC 的 Web3 catalog 身份是 `CT_0/NT_CT_0`，原生 ETH 是 `chainId=1/NT_1`；WETH/WBTC只作显式代理。详见 `results_v196/REPORT_V196.md`、`results_v197/REPORT_V197.md`、`results_v198/REPORT_V198.md`。

V199 的固定Wilson下置信界排序没有改善：validation_second/old_oos/recent容量为42.16/39.76/40.71个/天，五连错12/12/6。V200 用完整233维因果特征训练固定LightGBM正确性元模型，外层五连错12/12/5，近期首单准确率52.28%，仍劣于V189。V201/V202 对V189 BTC/ETH初始门槛做0.50--0.66的81格边界扫描；其中21格满足全部窗口容量≥40/天，但没有任何一格四段零五连错，门槛前沿最优仍为V189原门槛、最坏12次失败。以上均不升级，当前执行候选仍为V189；这组结果进一步证明现有数据下不能同时声称“40/天”和“五笔100%”。详见 `results_v199/REPORT_V199.md`、`results_v200/REPORT_V200.md`、`results_v201/REPORT_V201.md`、`results_v202/REPORT_V202.md`。

V203关闭V166单资产回退后，81格中仅20格保留四段容量≥40/天，0格四段零五连错；0.54/0.52的外层失败仍为5/9/12/5，近期容量降为40.1429/天。V204固定补仓位置无条件反向、V205固定位置加分数上升条件反向，早期验证均选V189控制项；V206在V189下复核V92原有6个初始门槛/时段策略，早期选择的候选外层失败为4/9/13/5并恶化旧OOS。均未升级，当前候选仍为V189，不能声称五笔100%。详见 `results_v203/REPORT_V203.md`、`results_v204/REPORT_V204.md`、`results_v205/REPORT_V205.md`、`results_v206/REPORT_V206.md`。

V207--V211继续在V189上做严格先验负对照：风险排序没有改变控制项；第3次以后组件分歧没有实际覆盖；1296条有限状态动作迁移的外层失败为4/15/15/5；第3次另一资产反向为8/9/14/6；第4次后等待1个10m槽虽近期为4次失败，但旧OOS容量为39.4865/天。V214再把 `cross_return_diff_48` 的预声明方向冲突用于首单翻转，内层仍选控制项，四段外层仍为5/9/12/5。六轮都没有得到四段零五连错且容量≥40/天的候选，实际仍保留V189。详见 `results_v207/REPORT_V207.md` 至 `results_v211/REPORT_V211.md` 及 `results_v214/REPORT_V214.md`。
V215--V216测试严格因果滚动置信度标定及同槽排序，V218--V219测试单资产/双资产共同range冲击；V220再以地址审计后的 Ethereum WBTC/WETH 代理，在同槽两个合格候选间按1/3/6根已完成链上收益的方向支持度排序。V220早期验证选 `onchain_signed_ret3_rank`，但外层容量/五连错为42.20/5、42.47/11、40.08/12、41.57/6，V189为42.40/5、42.47/9、40.05/12、41.86/5，因 validation_second 与近期恶化而不升级。V221把当前完成柱 `tech_range` 的低/高波动同槽排序同时作为预声明对照，早期验证仍选择 `control_v189`。V222把因果30m/60m方向仅作为10m候选排序信息，早期验证仍选择 `control_v189`。V223测试首笔失败且初始置信度达到0.58/0.60/0.62时第二笔反向，V224测试固定BTC/ETH资产偏好排序；早期验证均选择控制项。V225把5×5首单门槛与“第四次错误后等待一槽”组合，外层容量/五错为42.60/5、43.11/8、41.43/17、42.00/5；V226把低分补仓反向，外层五错为6/19/18/7，均劣于V189，实际仍保留V189。V227单独量化第五笔风险开关：固定四笔把最大累计暴露从50.2578125降到21.78125单位，但外层五错为17/37/39/16，只作为风险预算选项，不改变信号规则。V228--V233继续用嵌套时间外推测试先验分位数门槛、相对收益首单/补仓排序、第5笔冲突反向、困难战役后冷却和结算后方向状态；V228旧OOS容量降至39.68/天，V230后续外层失败为10/15/6，V231为6/15/15/5，V232旧OOS容量39.05/天，V233为5/8/14/5，均未同时满足容量≥40、失败不增加和零五错，实际仍保留V189。详见 `results_v215/REPORT_V215.md` 至 `results_v233/REPORT_V233.md`。

地址更正（以 V143 清单为准）：`BTCUSDT` 的 Binance Web3 原生身份是 `chainId=CT_0`、`name=Bitcoin`、`symbol=BTC`、`tokenId=NT_CT_0`，没有 EVM `0x` 原生合约地址；`ETHUSDT` 是 Ethereum `chainId=1` 的原生 Ether、`tokenId=NT_1`。返回的 `0xeeee...eeee` 是 native asset catalog sentinel，不是 ERC-20 合约。WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 和 WBTC `0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599` 仅是明确标注的 wrapped proxy，不能当作 BTC/ETH 原生地址；链上请求不能只按 ticker 取第一条同名币。

V113 用 1m DEX K线聚合已完成10m柱，保留覆盖率和最近观测时间，不前向填充链上成交量或成交笔数；测试少量链上收益/价差残差，仍冻结V93门槛和5笔状态机。19个预先声明候选中，验证两段共同筛选结果为 `baseline_v93`，旧OOS仍14次五笔全错，最新窗口仍6次，未通过增量保护。

V114 把13个行级链上字段加入原14天滚动HistGB/LGBM模型，并用历史全量训练、最新扩展只作审计。链上模型混合候选在旧OOS出现39--48次五笔全错（基线14次），验证完整段为36--43次（基线20次）；个别近期短窗口少失败，但历史段明显恶化，全部回退V93。完整前沿见 `results_v113/onchain_feature_frontier_v113.csv`、`results_v114/onchain_model_frontier_v114.csv`；资产清单见 `data_onchain/manifest.json`。

这次结果不支持把当前链上字段加入实盘信号。它说明链上数据在本样本中更适合作为独立监控/后续留出研究输入，而不是未经验证的方向翻转器；V167仍沿用V93的核心首单/补仓逻辑，链上数据没有进入执行规则。V167是当前的容量/风险折中，且仍不能宣称五笔内100%。

后续为控制过拟合又做了四类低复杂度探针：V116用最近已结算样本的因果Brier损失动态调整HistGB/LGBM权重，留出保护后仍保留固定75/25基线；V117将模型特征压缩到预先声明的61列，validation虽然选到纯LGBM方向，但旧OOS出现38--43次五笔全错，明显劣于V93的14次，未采用；V118--V121测试小型模型族、预设超参数、在线方向翻转和整战役风险排序，均没有同时降低旧OOS与近期五连错；V122测试3天一次重训，7天窗口旧OOS为36次失败、14天窗口为38次失败；V123的多数一致过滤旧OOS容量降至38.0541/天；V124把门槛补回到40/天以上后旧OOS五连错增加到16--19次，均回退固定V93。V116--V124结果分别见 `results_v116/REPORT_V116.md`、`results_v117/REPORT_V117.md`、`results_v118/REPORT_V118.md`、`results_v119/REPORT_V119.md`、`results_v120/REPORT_V120.md`、`results_v121/REPORT_V121.md`、`results_v122/REPORT_V122.md`、`results_v123/REPORT_V123.md`、`results_v124/REPORT_V124.md`。

V125 进一步补入冻结六个月之前的365天BTCUSDT/ETHUSDT 1m历史，只预先声明90/180/365天HistGB窗口、180天75/25 HistGB/LGBM融合，并保持V93执行规则。验证段选中180天融合，但旧OOS为42.2162个/天、31次五连错，最新窗口为31.6667个/天、3次五连错；去掉BTC/ETH同向门控后旧OOS五连错升至33次，最新仍仅38.3333个/天。由于不能同时通过旧OOS与最新窗口的容量/失败守门，V125不替换V93。完整前沿和单信号分档见 `results_v125/REPORT_V125.md`、`results_v125/long_history_frontier_v125.csv`、`results_v125/signal_accuracy_buckets_v125.csv`。

V126 固定V93模型，只预先抬高初始门槛0--0.12、补仓门槛0--0.12，形成49个精度-容量组合。四段（验证前半、验证后半、旧OOS、最新独立窗口）同时零五连错的组合为0个；零失败且四段均达到40/天的组合也为0个。提高门槛会减少信号，但当前样本没有证明存在同时满足两个硬约束的安全区。完整前沿见 `results_v126/REPORT_V126.md`、`results_v126/precision_capacity_frontier_v126.csv`。

V127 测试按同一10m时点对BTC/ETH候选做成对LightGBM排序；只改变已满足V93门槛和同向门控后的资产选择顺序，其他执行语义全部冻结。因果走步结果为旧OOS 39.8378个/天、15次五连错，最新窗口42.1667个/天、7次五连错，均劣于V93的14次和6次，因此不采用。完整结果见 `results_v127/REPORT_V127.md`、`results_v127/pair_rank_frontier_v127.csv`。

V128 测试14天滚动池化训练与分资产训练。验证选择的分资产LGBM旧OOS为44.7027个/天、37次五连错，最新为36.1667个/天、4次；分资产75/25融合旧OOS为44.7027个/天、35次，最新为39.5个/天、7次。最新窗口的局部改善伴随历史失败恶化或容量跌破40/天，均不替换V93。完整结果见 `results_v128/REPORT_V128.md`、`results_v128/symbol_dynamic_frontier_v128.csv`。

V129 预先声明8条初始 UP/DOWN 门槛增量，冻结V93模型、同向门控、分资产/UTC门槛、补仓路径和5笔状态机。validation选择未改变的 `v129_baseline_v93`；方向调整候选要么使validation一段低于40/天，要么使旧OOS/最新独立窗口的失败或容量保护恶化，因此不替换V93。完整结果见 `results_v129/REPORT_V129.md`、`results_v129/direction_threshold_frontier_v129.csv`。

V130--V132继续只改执行层：V130要求方向感知补仓先选择目标方向候选，V131允许仅在补仓阶段取消同向门控，V132在首笔错误后等待1--2个10m槽位。V130/V131在达到容量时没有通过历史与近期保护，V132的validation容量降至最高约38.05/天。V133再用滞后模型命中率调节初始门槛，validation选中的变体旧OOS仅38.65/天且15次五连错，保护失败。V134改用固定小型时序CNN并做少量预先声明的概率融合，validation选择V93，时序融合在验证容量、旧OOS或最新窗口上没有稳定增量，仍保留V93。完整结果见 `results_v130/` 至 `results_v134/`。

V135--V140继续做低复杂度、因果且预先限定的补充探针：V135为补仓序号基础命中率反转，V136为资产命中率排序校正，V137为资产×宽分数档校准，V138为资产×基础方向×补仓序号反转，V139为首单方向反转，V140为HistGB/LGBM分歧时的补仓组件路由。所有候选均保持10m、一槽一单、等待结算、最多5笔；没有候选同时通过验证双半段、旧OOS、最新窗口的容量与五连错保护。V138最新窗口的5次失败不能替代验证选择，V139旧OOS容量约38.57/天且19次失败，V140旧OOS仍14次、最新仍6次；实际推荐仍为V93。结果见 `results_v135/REPORT_V135.md`、`results_v136/REPORT_V136.md`、`results_v137/REPORT_V137.md`、`results_v138/REPORT_V138.md`、`results_v139/REPORT_V139.md`、`results_v140/REPORT_V140.md`。

V141继续只做无标签、低复杂度的首单风险过滤：固定四个宽泛状态特征，用每个资产过去窗口的10%/90%分位数标记同时越界的极端状态；不使用失败标签拟合阈值，补仓和五笔状态机完全冻结。验证选择 `novelty_ge3_w288`，但旧OOS仍14次五连错、最新窗口仍6次，旧OOS容量约39.62/天，未通过保护，实际仍回退V93。完整前沿和逐战役审计见 `results_v141/REPORT_V141.md`、`results_v141/novelty_filter_frontier_v141.csv`、`results_v141/signal_audit_old_oos_v141.csv`。

## 补仓资金暴露

80%赔率、首笔 1 单位、每次补仓覆盖此前累计亏损并净赚 1 单位时，五笔下注为：

`1, 2.5, 5.625, 12.65625, 28.4765625`

五笔全错的单个战役最大累计损失为 `50.2578125` 单位；第五笔单独占最大暴露约56.67%。

## 文件

- `sequential_10m_rolling_optimizer_v62.py`：14天因果滚动模型与严格状态机；
- `results_v62/signal_audit_selected_v62.csv`：validation 冻结容量策略的逐战役 OOS 审计；
- `results_v62/sequential_10m_rolling_feasibility_v62.csv`：模型、门槛、容量与五笔失败前沿；
- `results_v62/REPORT_V62.md`：完整表格报告。
- `sequential_10m_aug_optimizer_v64.py`：显式序列状态特征的因果模型实验；
- `results_v64/sequential_10m_aug_feasibility_v64.csv`：V64容量、单笔和五笔失败前沿；
- `results_v64/REPORT_V64.md`：V64完整表格报告。
- `sequential_10m_multifold_v65.py`：验证前后半段与OOS的时间多折严格审计；
- `results_v65/sequential_10m_multifold_selected_v65.csv`：多折选择与审计结果；
- `results_v65/REPORT_V65.md`：V65报告；
- `sequential_10m_alternate_asset_v66.py`：错误后强制切换 BTC/ETH 的路由实验；
- `results_v66/REPORT_V66.md`：V66路由结果。
- `sequential_10m_empirical_risk_v74.py`、`sequential_10m_empirical_rank_v75.py`、`sequential_10m_state_direction_v76.py`、`sequential_10m_model_blend_v77.py`、`sequential_10m_dynamic_aug_v78.py`、`sequential_10m_actual_route_v79.py`、`sequential_10m_robust_blend_v80.py`、`sequential_10m_blend_risk_v81.py`：V74--V81严格因果实验脚本；对应结果目录中的 `REPORT_V*.md`、前沿 CSV 和逐战役审计为可复核证据。
- `sequential_10m_hybrid_gate_v82.py`、`sequential_10m_meta_direction_v83.py`、`sequential_10m_retry_flip_v84.py`、`sequential_10m_conditional_flip_v85.py`、`sequential_10m_historical_blend_risk_v86.py`、`sequential_10m_trend_guard_v87.py`、`sequential_10m_trend_guard_v88.py`、`sequential_10m_trend_filter_v90.py`、`sequential_10m_v88_capacity_tune_v91.py`：V82--V91的混合、风险、趋势和首单-only实验；对应结果目录保留双验证统计、OOS前沿与逐战役审计。
- `sequential_10m_symbol_time_v92.py`、`sequential_10m_symbol_time_v93.py`：V92/V93分资产与UTC时段初始门槛前沿；V93逐战役审计在 `results_v93/signal_audit_selected_v93.csv`，单信号概率分档在 `results_v93/signal_accuracy_buckets_v93.csv`。
- `download_recent_btc_eth.py`：不覆盖冻结样本的最新1m独立扩展下载器；扩展清单在 `data_recent/manifest_recent.json`。
- `download_long_btc_eth.py`：下载冻结样本之前365天的BTCUSDT/ETHUSDT前置训练历史；清单在 `data_long/manifest_long.json`，不覆盖任何留出集。
- `sequential_10m_recent_audit_v94.py`：最新窗口严格10m状态机审计；结果在 `results_v94/`。
- `sequential_10m_recent_window_scan_v95.py`、`sequential_10m_retry_state_scan_v96.py`、`sequential_10m_score_conditioned_retry_v97.py`、`sequential_10m_retry_model_v98.py`：近期窗口、因果失败状态、置信度条件反转及条件补仓模型实验；结果在 `results_v95/` 至 `results_v98/`。
- `sequential_10m_market_breadth_meta_v99.py`、`sequential_10m_retry_state_model_v100.py`、`sequential_10m_campaign_risk_v101.py`、`sequential_10m_initial_level_retry_frontier_v102.py`、`sequential_10m_crossfold_selection_v103.py`：横截面、状态、整战役风险、联合门槛和多折筛选实验；结果在 `results_v99/` 至 `results_v103/`。
- `sequential_10m_flip_classifier_v104.py`、`sequential_10m_timeblock_threshold_v105.py`、`sequential_10m_schedule_flip_combo_v106.py`：补仓反转分类器、UTC四小时门槛和组合前沿；V106逐战役审计为 `results_v106/signal_audit_recent_best_v106_recent.csv`，完整前沿为 `results_v106/schedule_flip_frontier_v106.csv`。
- `sequential_10m_local_risk_block_v107.py`、`sequential_10m_flip_ensemble_v108.py`、`sequential_10m_retry_timeblock_v109.py`、`sequential_10m_joint_local_v110.py`、`sequential_10m_capacity_replenish_v111.py`：风险时段局部搜索、补仓模型集成、补仓时段阈值和产能补回实验；当前研究候选前沿在 `results_v111/capacity_replenish_frontier_v111.csv`，逐战役审计在 `results_v111/signal_audit_selected_v111_recent.csv`。
- `sequential_10m_robust_policy_v112.py`：冻结V93初始规则后的低复杂度路线双验证段负对照；结果在 `results_v112/REPORT_V112.md` 和 `results_v112/robust_policy_frontier_v112.csv`。
- `sequential_10m_model_family_v118.py`、`sequential_10m_hyperparam_probe_v119.py`、`sequential_10m_online_sign_flip_v120.py`、`sequential_10m_fullrisk_probe_v121.py`、`sequential_10m_retrain_cadence_v122.py`：V118--V122的模型族、预设超参数、在线翻转、战役风险和重训频率探针；对应报告和逐战役审计保存在 `results_v118/` 至 `results_v122/`，均未替换V93。
- `sequential_10m_consensus_filter_v123.py`、`sequential_10m_consensus_capacity_v124.py`：V123--V124的多模型初始一致性和容量补回探针；对应报告和逐战役审计保存在 `results_v123/`、`results_v124/`，均未替换V93。
- `sequential_10m_long_history_v125.py`：V125扩展训练历史及同向门控消融；对应前沿和审计保存在 `results_v125/`，未替换V93。
- `sequential_10m_precision_frontier_v126.py`：V126初始/补仓门槛精度-容量前沿；对应报告和前沿保存在 `results_v126/`，未替换V93。
- `sequential_10m_pair_rank_v127.py`：V127同一10m时间点BTC/ETH成对排序探针；对应报告、预测和逐战役审计保存在 `results_v127/`，未替换V93。
- `sequential_10m_symbol_dynamic_v128.py`：V128池化/分资产动态训练对照；对应报告、前沿和逐战役审计保存在 `results_v128/`，未替换V93。
- `sequential_10m_direction_threshold_v129.py`：V129初始方向门槛探针；对应报告、前沿和逐战役审计保存在 `results_v129/`，未替换V93。
- `sequential_10m_direction_aware_retry_v130.py`：V130方向感知补仓候选探针；对应结果保存在 `results_v130/`，未替换V93。
- `sequential_10m_retry_gate_probe_v131.py`：V131补仓门控探针；对应结果保存在 `results_v131/`，未替换V93。
- `sequential_10m_retry_delay_v132.py`：V132补仓短延迟探针；对应结果保存在 `results_v132/`，未替换V93。
- `sequential_10m_adaptive_threshold_v133.py`：V133滞后命中率自适应初始门槛探针；对应结果保存在 `results_v133/`，未替换V93。
- `sequential_10m_temporal_cnn_v134.py`：V134固定小型时序CNN及预先声明融合前沿；对应结果保存在 `results_v134/`，未替换V93。
- `sequential_10m_attempt_rate_flip_v135.py`、`sequential_10m_asset_rate_rank_v136.py`、`sequential_10m_score_calibration_v137.py`：V135--V137的滞后命中率、资产排序和宽分数档校准探针；对应结果保存在 `results_v135/` 至 `results_v137/`，均未替换V93。
- `sequential_10m_conditional_symdir_flip_v138.py`、`sequential_10m_initial_symdir_flip_v139.py`、`sequential_10m_component_retry_v140.py`：V138--V140的资产/方向条件补仓、首单方向及组件分歧补仓探针；对应结果保存在 `results_v138/` 至 `results_v140/`，均未替换V93。
- `sequential_10m_novelty_filter_v141.py`：V141无标签滚动新颖度首单过滤；结果保存在 `results_v141/`，未替换V93。
- `sequential_10m_route_selective_v144.py`：V144因果路线级五连错风险筛选；结果保存在 `results_v144/`，未替换V93。
- `sequential_10m_flip_nested_v146.py`、`sequential_10m_flip_rolling_v147.py`：V146/V147嵌套与两折滚动补仓反转选择；结果保存在 `results_v146/`、`results_v147/`，均未替换V93。
- `sequential_10m_initial_conflict_v148.py`：V148初始方向冲突保护；结果保存在 `results_v148/`，未替换V93。
- `binance_futures_metrics.py`：按精确 USD-M 合约符号下载 Binance 5分钟持仓量/多空比归档；清单在 `data_futures_metrics/manifest.json`。
- `sequential_10m_futures_metrics_v149.py`：V149低维、5分钟前向对齐的 Futures 指标增量探针；结果保存在 `results_v149/`，未替换V93。
- `sequential_10m_metrics_residual_v150.py`：V150固定10% Futures指标残差混合探针；结果保存在 `results_v150/`，未替换V93。
- `sequential_10m_cross_horizon_retry_v156.py`：V156严格结算阻塞语义下的30m/60m跨周期补仓审计；结果保存在 `results_v156/`，未替换V93。
- `binance_funding_rate_v157.py`、`sequential_10m_funding_rate_v157.py`：V157 exact symbol资金费率下载及固定10%残差探针；结果保存在 `data_funding_rate_v157/`、`results_v157/`，未替换V93。
- `sequential_10m_market_model_v160.py`：V160固定20%市场共同方向残差探针；结果保存在 `results_v160/`，未替换V93。
- `sequential_10m_market_retry_v161.py`：V161仅在上一笔10m结算错误后混入20%市场共同方向的补仓探针；结果保存在 `results_v161/`，扩展近期窗口少1次五连错但容量保护失败，未替换V93。
- `sequential_10m_capacity_replenish_v166.py`：V166固定高置信度单资产首单回退；结果保存在 `results_v166/`。
- `sequential_10m_opposite_retry_fallback_v167.py`：V167固定当前方向无候选时的高置信度反向补仓回退；结果保存在 `results_v167/`，仍需新增窗口监控，不能视为100%保证。
- `sequential_10m_pair_tiebreak_v168.py`：V168固定3根10m相对收益选边负对照；外层保护失败，结果保存在 `results_v168/`，不替换V167。
- `probe_v170_online_window_selector.py`：V170因果在线7天/14天窗口选择器负对照；旧OOS失败数明显增加，结果保存在 `results_v170/`，不替换V167。
- `probe_v171_campaign_risk_rank_v167.py`、`probe_v172_retry_diversity.py`：V171战役风险排序与V172短收益补仓方向探针，均未替换V167。
- `probe_v173_asset_diversity_retry.py`、`probe_v174_route_capacity.py`、`probe_v175_nested_asset_route.py`：V173/V174跨资产探索及V175嵌套留出审计；V174全样本结果不作为推荐，V175保护失败。
- `probe_v176_final_attempt_hedge.py`、`probe_v177_fifth_attempt_meta.py`：第五笔反向与第五笔方向元模型探针，均未替换V167。
- `probe_v178_conditional_asset_retry.py`：V178嵌套验证的条件式跨资产补仓探针；留出保护失败，结果保存在 `results_v178/`，不替换V167。
- `probe_v179_model_agreement_gate.py`：V179模型自身同向/最小置信度门控负对照；外层保护失败，结果保存在 `results_v179/`，不替换V167。
- `probe_v180_attempt_escalating_retry.py`：V180递增补仓置信度门槛负对照；外层保护失败，结果保存在 `results_v180/`，不替换V167。
- `probe_v181_retry_cross_conflict_gate.py`：V181上一笔亏损后的跨资产收益冲突下尾补仓门控；旧OOS容量/失败保护不通过，结果保存在 `results_v181/`，不替换V167。
- `probe_v182_retry_state_policy.py`：V182预先声明的6^4条补仓方向状态策略嵌套留出扫描；基线是唯一同时满足留出容量与失败不增加的策略，结果保存在 `results_v182/`，不替换V167。
- `build_market_breadth_v183.py`：从`kline_6mos`生成无前视5m/15m横截面 breadth 特征；输出在`results_v183/`。
- `probe_v184_market_regime_threshold.py`、`probe_v185_market_regime_5m.py`、`probe_v186_market_breadth_horizons.py`、`audit_v186_market_breadth_horizon_selection.py`：市场 breadth 阈值及多 horizon 嵌套审计，结果在`results_v184/`至`results_v186/`，均未替换V167。
- `probe_v187_score_conditioned_retry.py`：V187补仓分数条件翻转的1296条嵌套审计，结果在`results_v187/`，未替换V167。
- `probe_v188_model_consistency.py`：V188四个因果模型组件×5种一致性门控的20项嵌套审计，外层FAIL，未替换V167。
- `probe_v189_asset_switch_margin.py`、`audit_v189_stability.py`：V189预声明42个低维跨资产分数差候选；选择 `any_after2_m0.06`，四个留出窗口容量/失败保护通过，稳定性审计和逐战役结果在 `results_v189/`，但仍有五笔全错，不能当作100%保证。
- `results_v189/signal_accuracy_summary_v189.csv`：按窗口、BTC/ETH 和固定 `p_correct` 档位汇总首单样本数、命中数、首单准确率与平均概率；仅作事后提示，不参与 V189 参数选择。
- `probe_v190_cross_horizon_confirm.py`：V190冻结V189并审计65个30m/60m补仓方向确认候选；全部留出窗口零五连错硬门槛未通过，实际保留V189。结果在 `results_v190/`。
- `probe_v191_consistency_fallback.py`：V191冻结V189并审计60个低维一致性/回退候选；外层没有容量≥40/天且五连错为零的候选，实际保留V189。结果在 `results_v191/`。
- `probe_v192_campaign_risk_gate.py`：V192严格嵌套复核战役风险门控；外层未同时满足容量/不恶化/零五连错，实际保留V189。结果在 `results_v192/`。
- `probe_v193_low_dim_blend.py`、`probe_v194_raw_rank.py`、`probe_v195_retry_raw_rank.py`：V193--V195按首单融合、同槽资产排序、结算后补仓排序逐层隔离低维10m模型；均未通过外层守门，实际保留V189。结果在 `results_v193/`、`results_v194/`、`results_v195/`。
- `probe_v196_meta_correct_rank.py`、`probe_v197_proxy_onchain_meta_rank.py`：V196测试基准信号正确性排序，V197测试地址审计后的WETH/WBTC代理元模型排序；两轮均选择零增量并保留V189，结果在 `results_v196/`、`results_v197/`。
- `probe_v198_native_eth_wbtc_meta_rank.py`：V198用原生ETH+明确WBTC代理重跑链上元模型；内层局部改善未通过近期外层保护，实际仍保留V189，结果在 `results_v198/`。
- `probe_v199_causal_lcb_rank.py`、`probe_v200_full_meta_rank.py`：V199统计下置信界排序、V200完整特征正确性元模型，均未通过外层守门，实际保留V189。
- `probe_v201_v189_threshold_frontier.py`：V201扫描81个初始门槛组合；13格容量达标但零五错组合为0，完整边界在 `results_v201/threshold_frontier_v201.csv`。
- `probe_v202_expanded_threshold_frontier.py`：V202持久化0.50--0.66扩展81格前沿；21格容量达标但零五错组合为0，结果在 `results_v202/expanded_threshold_frontier_v202.csv`。
- `probe_v203_no_fallback_threshold_frontier.py`：V203关闭V166高置信度回退重跑81格门槛前沿；20格容量达标但零五错组合为0，结果在 `results_v203/no_fallback_threshold_frontier_v203.csv`。
- `probe_v204_retry_direction_flip.py`、`probe_v205_conditional_flip.py`：V204/V205测试固定位置反向与分数条件反向补仓，均未通过外层守门，结果在 `results_v204/`、`results_v205/`。
- `probe_v206_policy_frontier_v189.py`：V206在V189路由下复核V92原有6个初始门槛/时段策略，外层不满足不恶化守门，结果在 `results_v206/`。
- `probe_v207_causal_campaign_risk_rank_v189.py`：V207严格先验战役风险排序负对照，结果在 `results_v207/`。
- `probe_v208_component_disagreement_v189.py`：V208子模型分歧补仓方向负对照，结果在 `results_v208/`。
- `probe_v209_state_policy_v189.py`：V209将有限状态动作类迁移到V189，结果在 `results_v209/`。
- `probe_v210_opposite_asset_v189.py`：V210另一资产反向方向补仓负对照，结果在 `results_v210/`。
- `probe_v211_delay_after_two_losses_v189.py`：V211两次失败后等待负对照，结果在 `results_v211/`。
- `probe_v214_initial_cross_conflict_flip_v189.py`：V214初始 `cross_return_diff_48` 冲突翻转负对照，结果在 `results_v214/`。
- `probe_v215_rolling_score_calibration_v189.py`、`probe_v216_rolling_rank_v189.py`：V215/V216严格因果滚动置信度标定及同槽排序，未通过外层守门，结果在 `results_v215/`、`results_v216/`。
- `probe_v218_range_shock_filter_v189.py`、`probe_v219_pair_range_shock_v189.py`：V218/V219单资产与双资产共同波动冲击过滤，未通过容量/外层守门，结果在 `results_v218/`、`results_v219/`。
- `probe_v220_onchain_direction_rank_v189.py`：V220只用地址审计后的 Ethereum WBTC/WETH 代理在同槽候选间做方向支持度排序；质量不足回退V189，外层未通过，结果在 `results_v220/`。
- `probe_v221_range_rank_v189.py`：V221在同槽候选间同时测试低/高当前柱波动范围排序，早期验证选择V189控制项，未进入执行规则，结果在 `results_v221/`。
- `probe_v222_higher_horizon_rank_v189.py`：V222只把因果30m/60m方向用于10m同槽候选排序，早期验证选择V189控制项，未进入执行规则，结果在 `results_v222/`。
- `probe_v223_high_confidence_first_loss_flip_v189.py`：V223只在高置信度首笔结算错误后测试第二笔反向，早期验证选择V189控制项，未进入执行规则，结果在 `results_v223/`。
- `probe_v224_asset_preference_rank_v189.py`：V224测试固定BTC/ETH资产偏好排序，早期验证选择V189控制项，未进入执行规则，结果在 `results_v224/`。
- `probe_v225_threshold_delay_v189.py`：V225测试5×5首单门槛与末次补仓等待组合，未通过外层保护，结果在 `results_v225/`。
- `probe_v226_score_conditioned_retry_v189.py`：V226测试低分补仓反向，外层恶化，结果在 `results_v226/`。
- `probe_v227_fifth_attempt_risk_cap_v189.py`：V227量化第五笔风险开关的准确率—最大暴露折中，结果在 `results_v227/`。
- `probe_v228_prior_score_quantile_v189.py`：V228测试严格先验分数分位数门槛，未通过外层保护，结果在 `results_v228/`。
- `probe_v229_cross_return_asset_rank_v189.py`、`probe_v230_retry_cross_return_switch_v189.py`：V229/V230测试BTC/ETH相对收益的首单排序与补仓切换，未通过外层保护，结果在 `results_v229/`、`results_v230/`。
- `probe_v231_fifth_cross_conflict_flip_v189.py`：V231只在第5笔测试相对收益冲突反向，未通过外层保护，结果在 `results_v231/`。
- `probe_v232_cooldown_after_long_campaign_v189.py`、`probe_v233_settled_direction_state_v189.py`：V232困难战役后冷却、V233结算后方向状态探针均未通过容量/外层保护，结果在 `results_v232/`、`results_v233/`。
- `binance_web3_onchain.py`：核验公开 Skill feed 的精确链/资产元数据并下载旧原生 Ether/WBTC代理数据；清单在 `data_onchain/manifest.json`。
- `binance_web3_onchain_v142.py`：按真实 ERC-20 合约下载并核验 WETH/WBTC 地址修正版数据；清单在 `data_onchain_v142/manifest_v142.json`，不覆盖旧数据。
- `data_onchain_v143/native_asset_identity_v143.json`：记录 Binance Web3 精确搜索得到的原生 BTC/ETH 身份；V142 的 WETH/WBTC 仅作 wrapped-proxy 诊断。
- `onchain_features_v113.py`：构造无前视10m链上特征、覆盖率、最近观测时间及链上-Binance价差。
- `sequential_10m_onchain_probe_v113.py`、`sequential_10m_onchain_model_v114.py`：链上低维残差和滚动模型增量检验；结果在 `results_v113/`、`results_v114/`，均未替换V93。

在当前 6 个月、仅10m、单线程和最多5笔的约束下，继续复杂化模型不能把未验证的零失败结果当成真实保证；若必须坚持100%，需要接受更低的信号量或增加历史样本后重新验证。

## V234--V236 最后一次低复杂度外推复核

V234 将 V189 的资产选择、门槛和补仓路线全部冻结，只在首笔或前两笔已经结算错误后，用独立的14天滚动低维 Logit/HistGB 模型改执行方向。早期验证选择 `hist_low_after_two_losses_c0.50`，但外层容量/五错为 `42.40/4`、`42.42/11`、`39.84/16`、`41.86/6`（validation后段、validation_second、old OOS、recent），容量跌破40且旧OOS失败增加，拒绝采用。

V235 进一步不改方向，只在 V189 已同时准入 BTCUSDT/ETHUSDT 时，按独立因果模型的 `p_correct` 重新选择首笔资产。两种模型在最早验证段的首笔准确率都低于控制项，选择控制项，未形成增量。

V236 固化复跑 V189 预声明的42个资产切换/分差候选，外层四段中有31个容量达到40/天，但四段零五错候选数为0；外层前沿仍为 `any_after2_m0.06`，容量最低40.0541/天、五错为5/9/12/5、合计31次。该结果不是“没有找到某个参数点”，而是对当前候选族的可复核边界：继续在同一42项族内挑选会增加过拟合风险。

因此当前仍只保留 V189 作为研究/审计基线，不宣称五笔内100%。地址口径不变：原生 BTC 为 `CT_0/NT_CT_0`，无 EVM `0x` 合约；原生 ETH 为 Ethereum `1/NT_1`；WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 和 WBTC `0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599` 仅是 wrapped proxy。可复跑产物见 `probe_v234_independent_retry_direction_v189.py`、`probe_v235_independent_initial_asset_rank_v189.py`、`audit_v236_v189_frontier_stability.py` 及 `results_v234/`--`results_v236/`。

V238又测试了一个小型跨周期首单确认族：严格因果30m/60m只改变10m首单方向，补仓仍按 V189。早期验证选择 `both_agree_t058`，但外层四段五连错为5/9/12/6，未达到零五错，且 recent 比 V189 多1次，拒绝升级。结果见 `probe_v238_initial_horizon_confirmation_v189.py`、`results_v238/REPORT_V238.md`。地址清单已明确：BTC 原生无 EVM `0x` 地址；ETH `0xEeee…` 不是 ERC-20；WETH/WBTC 只作代理。

V239又测试了一个低复杂度的在线状态自适应方向：以当前已知 `ret_24` 的正负和模型方向构造 aligned/conflict 状态，只用更早同资产同状态的已结算模型命中率决定是否反向；V189 的资产、门槛、补仓路由、单槽等待和最多5次总尝试全部冻结。12个预声明自适应候选加控制项在最早验证段选择控制项，外层保持 V189 的5/9/12/5次五笔全错，未通过不劣/严格改善守门。结果见 `probe_v239_adaptive_trend_state_v189.py`、`results_v239/REPORT_V239.md`。

地址语义最终覆盖说明（2026-08-23）：若上文旧段落把 `0xeeee...` 读成 BTC 地址，应以本条为准并视为错误。`0xEeee…` 只用于 Ethereum 原生 ETH 的目录 sentinel；原生 BTC 不填写任何 EVM `0x` 地址。需要真实 `tokenContractAddress` 时，`0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 是 WETH、`0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599` 是 WBTC，二者均为代理，不是原生 ETH/BTC。

V240 已按上述身份纠正重跑链上排序：BTC 只用 WBTC 代理数据，ETH 用原生 ETH 数据；早期验证选择控制项，外层保护失败，未替换 V189。V241 的历史战役状态风险排序同样在早期验证选择控制项，未替换 V189。当前交付边界仍是：日均初始战役约40.05--42.47，首单准确率约52.48%--59.67%，五笔内恢复率约98.29%--99.19%，但四段仍有5/9/12/5次五连错，不能宣称五笔周期100%。

V242 将 V209 已预先声明的 6^4=1296 个补仓方向动作组合全部跑过四个外推窗口，外推最优只作描述性审计，避免用外推标签挑规则。54条组合满足四段初始信号日均≥40，但容量合格且四段五连错全零的组合为0；最早验证选出的 `previous/current/current/initial` 外推失败4/15/15/5，劣于 V189 基线5/9/12/5。完整性复核为最多5次总尝试、最多4次补仓，实际执行继续保留 V189。详见 `probe_v242_finite_policy_outer_audit_v189.py`、`results_v242/REPORT_V242.md`、`results_v242/policy_frontier_v242.csv`。

V243/V244 的未来标签上界审计表明：即使标签感知地选择BTC/ETH候选，沿用现有模型方向仍不能消除外推窗口中的五连错；只有直接读取正确方向的不可部署 oracle 才为零错。V245 进一步复核了 `cross_return_diff_48` 的有限方向/资产范围，选择的 ETH-only 翻转在外推容量和失败守门上均不通过。因此最终执行基线仍是 V189 `any_after2/margin=0.06`，不能宣称五笔内100%。

地址修正：需要真实 `tokenContractAddress` 时使用 WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2`、WBTC `0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599`（Ethereum chainId=1）；`0xEeee…` 只是原生 ETH 目录 sentinel，原生 BTC 没有 EVM `0x` 合约。WETH/WBTC 只作 wrapped proxy，不能冒充原生资产。

V246/V249 后续边界：取消首单同向共识的阈值网格在全部外推窗口没有任何日均40可行点；30m/60m单方向覆盖10m首单的内层最优为 `h60_override_t058`，但 old OOS 容量跌破40/天、近期五连错增加到7次且资金结果转负。两轮均不替换 V189；当前仍按 `any_after2`、margin=0.06、初始+最多4次补仓=5次总尝试执行和审计。

V250 专家切换追加审计：严格因果地在14天与60天 HistGB/LGBM融合之间按历史命中率选择，最早验证选择 `asset_roll14d_prior16`；但外推四段容量/五连错为41.30/9、38.58/20、40.57/18、41.86/5，对照 V189 为42.40/5、42.47/9、40.05/12、41.86/5，外层保护失败。分资产训练与连续收益回归的快速对照也未改善，当前交接仍只保留 V189，不宣称未来五笔内100%。

风险边界：四段完整审计共3,448个初始战役，34个五笔全错，经验五连错率约0.986%，首笔准确率约54.55%（Wilson 95%约52.89%--56.21%）。在每天40个初始信号的独立近似下，单日至少一次五连错约32.7%，连续7日约93.8%；真实数据有相关性，数值仅用于说明风险量级，不是保证。若必须把五笔全错概率压到接近零，必须降低信号量/提高首单门槛或增加独立历史样本，不能靠继续在当前六个月数据上挑参数来宣称100%。
