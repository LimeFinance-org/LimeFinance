# 当前目标逐项审计

审计口径：V3及之后严格采用初始1次 + 最多4次补仓，即5次总尝试；只把 validation 冻结后的 OOS 结果作为目标验收依据。

| 要求 | 当前证据 | 状态 |
|---|---|---|
| BTCUSDT/ETHUSDT，仅10m | `data/1m/BTCUSDT_1m.csv`、`ETHUSDT_1m.csv`；V57及之后只使用10m | 已满足 |
| 总尝试不超过5次 | V80/V88/V91 逐战役 OOS 审计中 `attempts_used` 最大为5、`topups_used` 最大为4 | 已满足 |
| 五笔周期成功率100% | V189严格审计：验证全段/后段/旧OOS/近期五连错为8/9/12/5次；V190再测65个30m/60m补仓方向确认候选，V191再测60个低维一致性/回退组合，V192又用严格嵌套战役风险门控复核；V202的81格门槛前沿、V203去回退前沿、V204/V205反向补仓路由、V206门槛策略，以及V207--V211的风险排序/组件分歧/状态动作/反向资产/延迟复核仍没有四段零五连错。V214再测 `cross_return_diff_48` 初始冲突翻转，V215--V216滚动标定及排序、V218--V219 range冲击过滤、V220链上代理方向排序、V221波动范围排序、V222高周期一致性排序、V223高置信度首错反向、V224固定资产偏好排序、V225门槛×末次等待组合、V226低分补仓反向、V228先验分数分位数、V229相对收益首单资产排序、V230相对收益补仓切换、V231第五笔冲突反向、V232困难战役后冷却、V233结算后方向状态也未形成四段零五连错；因此100%仍未满足 | 未满足 |
| 平均每天初始信号不低于40个 | V189验证全段/后段45.63/42.47、旧OOS40.05、近期41.86个/天；V191外层只有15个候选容量达到40/天，但最大五连错仍为12次；容量只是历史样本结果，不等于未来保证 | 已达到容量，未与100%同时满足 |
| 单个信号准确率提示 | V189 `signal_audit_*_v189.csv` 含 `initial_p_correct`、首单结果、路线方向、补仓次数、每笔下注、跨资产切换记录和结果；另有分组汇总 | 已满足 |
| 链上资产不误匹配 | `data_onchain_v143/native_asset_identity_v143.json` 固定 Binance Web3 原生身份：BTC 为 `chainId=CT_0 + BTC`，ETH 为 `chainId=1 + ETH`；V142 的 WETH/WBTC 仅保留为明确标注的 wrapped proxy 诊断 | 已满足（原生与代理分离） |
| 链上数据带来稳健增量 | V113低维链上残差、V114滚动模型、V197/V198代理元模型及V220地址审计后的 WBTC/WETH 方向排序均经过时间外推和留出检查；V220早期选择3根收益，但外层五连错为5/11/12/6，未优于V189的5/9/12/5 | 未证明，当前不并入推荐信号 |

地址口径以 `data_onchain_v143/native_asset_identity_v143.json` 为唯一权威清单：`BTCUSDT` 是 Binance Web3 的原生资产 `chainId=CT_0`、`name=Bitcoin`、`symbol=BTC`、`tokenId=NT_CT_0`，没有 EVM 原生合约地址；`ETHUSDT` 是 Ethereum `chainId=1` 的原生 Ether、`tokenId=NT_1`，只有其目录项使用 `0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE` 这个 native sentinel。该 sentinel 不是 ERC-20 合约，也不能套到 BTC。WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 与 WBTC `0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599` 只作为明确标注的 wrapped proxy，不能混称为 ETH/BTC 原生地址；不能按同名 ticker 的第一条结果匹配。

## 最新独立窗口复核

冻结样本之外又下载了 2026-08-12 18:38--2026-08-18 07:47 UTC 的 BTCUSDT/ETHUSDT 1m 数据（各7989根），保存在 `data_recent/`，不覆盖 `data/1m/`。V189规则在该扩展独立窗口为：

| 指标 | 最新独立窗口 |
|---|---:|
| 初始信号 | 293 |
| 严格完成战役 | 293 |
| 初始信号/天 | 41.8571 |
| 严格完成战役/天 | 41.8571 |
| 下单/天 | 77.0000 |
| 五笔全错 | 5 |
| 五笔内恢复准确率 | 98.2935% |
| 首单准确率 | 54.6075% |

因此“历史OOS达到40/天”不能外推为未来稳定产能；“五笔内100%”在最新窗口仍未满足。V95--V188虽继续尝试训练窗口、失败后状态动作、时段门槛、链上/市场/高周期字段、在线风险和跨资产路线，但没有同时在历史与扩展独立窗口达到零五连错且40/天。V189在V167基础上只允许第3--5笔在分数差保护下跨资产同向切换，最新窗口由V167的5次失败维持为5次，同时容量由41.4286/天提高为41.8571/天。V189仍有验证8/9次、旧OOS12次失败，因此只是当前可复核折中，不是100%保证。V111历史筛选候选把近期失败压到1次，但验证/旧OOS仍分别有13/16次；V126的49个门槛组合四段同时零失败的组合数为0；这些短窗或高复杂度结果均不能当作保证。
V190冻结V189，只将因果30m/60m方向作为第2--5笔的执行方向确认，65个候选中内层选择 `h60_retry2_t0.54`，但留出失败为验证后段/validation_second/旧OOS/近期 `5/8/13/5`，未满足全部零失败硬门槛，实际不升级。V190完整前沿见 `results_v190/cross_horizon_frontier_v190.csv`。

V191冻结V189补仓路线，只扫描4种低维模型一致性门和5档单资产回退分数×3档分差（60个预声明候选），只在 validation_first 最早子段选参。内层选择 `gate_support3__fb0.58__m0.08`，但外层容量为37.30/38.95/35.49/36.71个/天、五连错为5/8/8/5次；所有外层候选中没有同时达到40/天且五连错为零的组合。达到40/天的外层候选最多仍有12次五连错，最安全的 support-4 组合容量约26--29/天，因此不升级，执行仍为V189。完整前沿见 `results_v191/nested_early_frontier_v191.csv` 和 `results_v191/nested_outer_frontier_v191.csv`。

V192 修正战役风险模型的时间切分：validation_first_late 只用更早的 validation_first_early 训练，后续窗口也只用更早窗口训练；在冻结 V189 路线下预声明6个风险分位门。内层选择 `campaign_risk_q0.95`，但外层容量为41.00/39.27/38.00个/天、五连错为13/12/6次，且不优于V189，因此不升级。完整结果见 `results_v192/REPORT_V192.md`、`results_v192/nested_inner_frontier_v192.csv` 和 `results_v192/nested_outer_frontier_v192.csv`。

V193--V195 对新增10m模型作用逐级收窄，以排除“改变太多导致的局部改善”：V193首单低维概率融合在四个外层窗口的五连错为8/9/15/6次，且容量/首单准确率也有窗口恶化；V194只改变同一10m时点内的BTC/ETH排序，失败数为5/9/12/5，与V189相同但没有严格改善；V195只在上一笔结算错误后做补仓排序，最早验证选择alpha=0，等价于V189控制项。三轮均未通过容量、不恶化和严格改善守门，也都没有实现四段零五连错，执行候选继续为V189。结果见 `results_v193/`、`results_v194/`、`results_v195/`。

V196进一步训练“基准信号是否正确”的低维元模型，只改变同一10m槽内已合格BTC/ETH的首单排序；最早留出选择为 `logit_meta_rank_a0.00`，外层 validation_second/old_oos/recent 与V189逐项相同，五连错仍为9/12/5。V197将链上部分严格限定为地址审计的Ethereum WETH/WBTC代理特征，代理缺失逐行回退基线；近期1596行中1458行有代理观测，选择仍是 `alpha=0`，外层仍为9/12/5。V198再用正确的原生ETH+WBTC代理组合复核，内层虽选 `hist_low_native_eth_wbtc_proxy_a0.70`，但近期首单准确率降至53.95%、容量41.57/天且五连错仍5次，未通过外层保护。三轮都不升级，且不能把BTC代理结果解释为原生BTC链上数据。结果见 `results_v196/`、`results_v197/`、`results_v198/`。

V199 的固定统计下置信界排序使后续三段容量为42.16/39.76/40.71个/天、五连错12/12/6，且容量跌破40；V200 的完整233维LightGBM正确性元模型使五连错12/12/5、近期首单准确率52.28%，均不升级。V201先扫描低门槛网格，V202再将V189初始BTC/ETH门槛扩展为0.50--0.66的81格；扩展前沿有21格四段容量达到40/天，但同时四段零五连错的组合数仍为0，最优容量前沿仍为BTC=0.54、ETH=0.52且最坏12次失败。结果见 `results_v199/`、`results_v200/`、`results_v201/`、`results_v202/`。

V203关闭V166高置信度单资产回退后重跑相同81格，容量达标组合为20格、零五连错组合仍为0，0.54/0.52外层五连错仍为5/9/12/5，近期容量降至40.1429/天。V204的固定位置无条件反向和V205的分数上升条件反向均在早期验证选择V189控制项；V206复核V92原有6个初始门槛/时段策略，早期验证选择的策略外层五连错为4/9/13/5，因旧OOS恶化未通过不恶化守门。三轮/一轮均不升级，四段零五连错仍未实现。结果见 `results_v203/`、`results_v204/`、`results_v205/`、`results_v206/`。

V207只重排V189已有合格候选的严格先验战役失败风险，早期验证选择控制项，外层五连错仍为5/9/12/5。V208测试第3次以后子模型分歧时的固定组件方向，但四段实际没有可执行覆盖，等价于控制项。V209把既有V182的1296条有限状态动作原样迁移到V189，早期选择 `previous/current/current/initial`，外层为4/15/15/5，失败数增加。V210选择第3次另一资产反向模型方向，外层为8/9/14/6；V211选择第4次后等待1个10m槽，外层容量降至41.10/41.32/39.49/40.57个/天。V214只在首单发生预声明的 `cross_return_diff_48` 冲突时翻转方向，内层没有超过控制项的增益，四段外层仍为5/9/12/5。以上均未通过外层不恶化、容量和零五错硬门槛，实际仍保留V189。结果见 `results_v207/` 至 `results_v211/`、`results_v214/`。

V144 将候选池中的每个首单按完整五笔路线打标签，再做因果风险筛选；内层低失败配置外层容量降至旧OOS约37.22/天、最新约35.67/天。放宽风险阈值后，容量可恢复，但旧OOS/最新失败没有同时下降。V146 的嵌套补仓反转分类器外层为验证14、旧OOS26、最新7次失败；V147 的两折滚动选择外层为验证10、旧OOS15、最新7次失败。V148 再以 `cross_return_diff_48` 做预声明分位数的初始方向冲突翻转，内层选中 `all / cutoff=-0.01593965 / p_cap=0.68`，但外层为验证11、旧OOS14、最新6次失败，且旧OOS容量39.9730/天。三轮均按预设外层保护回退V93，未把留出窗口倒选的配置升级为推荐。

## 链上数据独立检验

补充的 V215--V219 仍只使用因果的 10m 模型结果或当前已完成柱：滚动置信度标定、同槽排序、单资产 range 冲击和双资产共同 range 冲击均未同时通过容量、外层不恶化和零五错守门。V220 用明确的 Ethereum WBTC/WETH 代理，在质量通过时仅重排同槽两个合格候选；早期验证选择 `onchain_signed_ret3_rank`，但外层五连错为 validation 后段/validation_second/旧OOS/近期 `5/11/12/6`，相比 V189 `5/9/12/5` 变差。V221 将当前完成柱 `tech_range` 的低/高波动排序同时作为预声明方向，早期验证仍选择 `control_v189`；V222 仅把因果30m/60m方向用于10m候选排序，V223 测试高置信度首错后的第二笔反向，V224 测试固定BTC/ETH资产偏好排序，后三者早期验证均选择 `control_v189`。V225 的5×5首单门槛与末次等待组合虽保持四段容量 `42.60/43.11/41.43/42.00` 个/天，但外层五连错为 `5/8/17/5`；V226 的低分补仓反向为 `6/19/18/7`，均劣于V189 `5/9/12/5`。因此不改变地址口径，也不进入执行规则。

V227 单独量化第五笔风险开关，不把提前停止当成准确率改善：V189五笔最大累计暴露为 `50.2578125` 单位；固定只做四笔时最大暴露降为 `21.78125`，但外层五错变为 `17/37/39/16`，恢复准确率约 `96.10%/95.55%/97.42%/94.74%`，所以仅可作为资金风险上限选项，不能作为满足“五笔内100%”的信号优化。

V228--V233 继续遵守严格时间外推和 V189 的一槽一单/结算等待/最多5笔语义：V228 的过去分数分位数门槛在旧OOS降至39.68个/天；V229 的 BTC/ETH 相对收益首单排序早期失败增至4次；V230 的相对收益补仓切换虽把验证后段降至4次，但后续为10/15/6次；V231 的第5笔相对收益冲突反向外层为6/15/15/5；V232 冷却规则把旧OOS容量降至39.05个/天；V233 的首笔错误后初始方向状态规则外层为5/8/14/5。所有候选均未同时满足四段容量≥40、不恶化和五笔全零，实际仍保留 V189。详见 `results_v228/REPORT_V228.md` 至 `results_v233/REPORT_V233.md`。

> 地址更正（2026-08-23）：本审计以 `data_onchain_v143/native_asset_identity_v143.json` 的资产身份记录为准。原生 BTC 的身份是 `chainId=CT_0`、Bitcoin/BTC，且没有 EVM `0x` 合约地址；原生 ETH 是 `chainId=1`、Ether/ETH，`0xEeee…` 只可作为 native catalog sentinel，不是 ERC-20 合约。WETH 与 WBTC 只能作为单独标注的 wrapped proxy，不能写成原生 ETH/BTC。当前公开 `query-token-info` K 线 Skill 的支持链列表未包含 `CT_0`，所以不能为原生 BTC 虚构 `0x` 地址或把 WBTC K 线写成原生 BTC K 线。下方关于 V142 的 WETH/WBTC 文字只描述代理诊断，不代表原生资产映射。

地址口径补充：旧 `data_onchain/` 的 native sentinel 只代表原生 ETH 目录资产，不是合约地址；凡是要求真实 `tokenContractAddress` 的请求，正式使用的 V142 映射是 WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 与 Ethereum WBTC `0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599`，两者均为 `nativeAddressFlag=false` 的 wrapped proxy。

链上下载先通过精确地址核验：ETHUSDT 是 Ethereum chainId `1` 的原生 Ether；目录中的 `0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE` 是 native sentinel，不是合约地址。原生 Bitcoin 主网没有 EVM `0x` 地址，所以不能为 BTCUSDT 填写一个“BTC原生合约地址”。历史链上文件使用的 `0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599` 是 Ethereum WBTC，已在清单中标记为 wrapped proxy，只能作为独立代理诊断，不能冒充原生 BTC。最新精确搜索还会返回 cbBTC、FBTC、LBTC、tBTC 等其它 BTC 相关资产，不能按 ticker 取第一条。官方 `/build` Market API 只在请求字段中要求 `chainId + tokenContractAddress`，没有在文档中定义 native sentinel；当前文件来源仍是公开 Skill feed。V113 的链上反转/价差候选没有通过三段保护；V114 将13个链上字段加入14天滚动模型后，历史验证和旧OOS明显恶化，最终均回退 V93。V113/V114 的完整前沿分别见 `results_v113/onchain_feature_frontier_v113.csv` 和 `results_v114/onchain_model_frontier_v114.csv`，链上10m特征及覆盖率见 `data_onchain/10m/manifest_v113.json`。

地址语义修正后的 V142 独立目录使用 Ethereum WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2`（Wrapped Ether）和 WBTC `0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599`（Wrapped BTC），两者均为真实 ERC-20 合约且 `nativeAddressFlag=false`；原生 ETH sentinel 与旧 CSV 未被混入。V142 仍使用公开 Skill kline feed（没有伪称已接入需要签名的 `/build` Market API），并以冻结的 V93/V114 模型和保护条件重跑：验证选择及最终保留均为 `baseline_v93`，旧 OOS 五连错14次、最新窗口6次，未形成稳健增量。完整结果见 `results_v142/REPORT_V142.md`、`results_v142/onchain_model_frontier_v142.csv` 和 `data_onchain_v142/10m/manifest_v142.json`。

这意味着当前链上数据已经完成“正确映射 + 因果接入 + 独立复核”，但没有提供可稳健替换V93的增量。近期少数低失败组合不能单独作为选择依据。

V143 对 V104 的补仓反转分类器做了低维因果复核：每个候选只在第2/3/4/5笔中的一个固定序位启用，并将模型/阈值只按验证后半段选择，旧OOS与最新窗口仅作事后拒绝。验证选择为 `lgbm / attempt2 / flip0.60 / score0.58`，验证后半段8次五连错，但旧OOS升至15次且容量降至39.9459/天，因此保护失败并保留V93；没有把其它留出窗口表现较好的平局候选倒选为推荐。详见 `results_v143/REPORT_V143.md` 和 `results_v143/retry_single_frontier_v143.csv`。

V149 以精确 `BTCUSDT`/`ETHUSDT` USD-M 合约归档加入5分钟持仓量、多空比和主动买卖量比的5个固定变化特征，并在事件前5分钟做 backward as-of 对齐。容量虽升至验证前/后51.1053/53.1053、旧OOS50.6216、近期43.3333个/天，但五连错变为25/27/37/8次，均劣于V93的10/10/14/6次；外层保护失败，自动保留V93。V150 再做固定90% V93主模型+10%五特征指标子模型的残差混合，近期五连错降至5次，但旧OOS容量降至39.0000/天且失败升至18次，仍不通过保护。2026-08-17指标日归档缺失，未用未来数据补齐。详见 `results_v149/REPORT_V149.md`、`results_v150/REPORT_V150.md`、`results_v149/futures_metrics_frontier_v149.csv` 和 `results_v150/metrics_residual_frontier_v150.csv`。

V156 重新审计跨周期补仓：初始信号冻结为V93的10m规则，30m/60m只在前一笔真实结算后作为下一笔候选，并按真实30m/60m结算时间阻塞后续订单。为控制过拟合，只测了最低门槛、无额外一致性门控的混合上界；验证前/后初始信号仅29.00/26.32个/天，旧OOS25.59个/天、近期30.17个/天，容量硬门槛失败。严格基线在该结算语义下旧OOS仍40.00个/天、14次五连错，近期严格完成战役42.17个/天、6次五连错并有1个边界未完成；因此V156不升级V93。详见 `results_v156/REPORT_V156.md`、`results_v156/cross_horizon_retry_frontier_v156.csv` 和 `sequential_10m_cross_horizon_retry_v156.py`。

V157 对精确 `BTCUSDT`/`ETHUSDT` 的资金费率做固定两特征残差探针：数据来自 Binance USD-M 月度 `fundingRate` 归档及官方 REST 补齐最新独立窗口，事件时间减5分钟 backward as-of，14天 HistGB 子模型固定占10%，V93占90%，没有调权重或门槛。严格10m状态机下，验证前/后初始信号为42.21/38.84个/天，旧OOS37.24个/天，近期41.00个/天；五连错分别13/13/19/8次，均未通过容量及不变差保护，回退V93。详见 `results_v157/REPORT_V157.md`、`results_v157/funding_rate_frontier_v157.csv`、`data_funding_rate_v157/manifest_v157.json`。

V160 构造一个固定的市场共同方向模型：把同一时刻BTCUSDT/ETHUSDT的10m已完成K线特征合成为市场行，用过去14天HistGB预测平均未来收益方向，再以固定20%与V93概率混合；不扫描特征、权重、门槛或状态机。容量四段均达到40/天，但验证前/后、旧OOS、最新窗口五连错分别为12/12/25/8次，高于V93的10/10/14/6次，外层保护失败，回退V93。详见 `results_v160/REPORT_V160.md`、`results_v160/market_common_frontier_v160.csv` 和 `sequential_10m_market_model_v160.py`。

V161 将V160市场模型限制在补仓：初始单完全冻结V93，上一笔结算为错误后才把当前10m补仓概率按80% V93 + 20%市场共同方向混合。扩展前向窗口重跑后，验证前/后仍为45.37/42.37个初始战役/天、10/10次五连错，旧OOS为40.03个/天、14次，扩展近期为270个初始战役、269个严格完成战役、38.57/38.43个/天、5次五连错；V93同期为6次。它满足失败数不劣和近期严格改善，但扩展窗口按保守自然日容量低于40/天，外层保护实际判定为FAIL，执行基线保留V93。V161仍未达到5笔100%，只能作为后续前向验证候选。详见 `results_v161/REPORT_V161.md`、`results_v161/market_retry_frontier_v161.csv`、`results_v161/signal_audit_recent_v161.csv` 和 `sequential_10m_market_retry_v161.py`。

V162 将补仓候选固定为四条很小的资产路线：当前资产、另一资产同方向、另一资产反方向，以及“优先另一资产反方向、无候选时回退当前资产”。严格一槽一单、等待结算、最多5笔不变。反方向路线确实把五连错压到约2--4次，但容量只有约7--14个初始战役/天；带回退的路线保住容量却没有降低旧OOS/最新失败，因此不升级。详见 `results_v162/REPORT_V162.md` 和 `results_v162/hedged_retry_frontier_v162.csv`。

V163 只执行10m合约，但把因果30m/60m概率按固定10%+10%混入首单概率。四段容量虽提高，验证前/后、旧OOS、最新五连错变为14/17/29/7次，均差于V93的10/10/14/6次，拒绝该高周期首单混合。V164进一步冻结V93首单，只在10m上一笔失败后的补仓使用同样的30m/60m混合；旧OOS由14次升至15次，最新仍6次，保护失败并保留V93。30m/60m没有被当成实际执行合约。详见 `results_v163/REPORT_V163.md`、`results_v164/REPORT_V164.md` 和对应前沿 CSV。

V165 将跨资产同向/反向补仓与0.52--0.56的少量门槛组合预先固定，并为切换路线增加明确的当前资产回退。验证双半段仍选择 `current/current/current/current @ 0.54`；替代路线在提高门槛后容量跌破40/天，在较低门槛时旧OOS五连错升至约29次，未出现严格改善。最新窗口容量仍约39/天，外层保留V93。详见 `results_v165/REPORT_V165.md`、`results_v165/retry_route_threshold_frontier_v165.csv`。

V166 固定首单为V93同向共识；只有共识候选不存在时，才允许单资产 `p_correct >= 0.62` 且领先另一资产至少0.08的高置信度回退。它不改变原有战役，也不增加补仓次数；四段容量/失败保护通过，最新窗口补回到40.5714个/天，五连错仍为6次。V167 在V166基础上，只有当前方向补仓在结算后的下一10m槽位无候选时，才使用模型相反方向且 `p_correct >= 0.56` 的单资产回退。该回退在验证前/后、旧OOS都实际触发，四段容量、失败和未完成保护均通过：验证前/后五连错10/10次，旧OOS14次，最新窗口5次；最新容量41.4286个/天，首单准确率54.1379%，模拟恢复资金PnL为33.7109单位。由于零失败仍未实现，V167是当前的风险/容量折中，不是未来100%保证；后续只应新增前向窗口监控，不再按近期结果细调0.56。详见 `results_v166/REPORT_V166.md`、`results_v166/signal_accuracy_buckets_v166.csv`、`results_v167/REPORT_V167.md`、`results_v167/opposite_retry_fallback_frontier_v167.csv` 和 `results_v167/signal_accuracy_summary_v167.csv`。

V56 的旧审计同时包含30m/60m排期假设，不适用于当前“只要10m”的目标，不能作为本目标的验收证据。当前只采用 V57 之后的严格10m单线程口径；在该口径下，40/天与五笔100%尚未同时实现，也不代表未来市场可以数学保证。

V168 只做一个预先声明的低维选边负对照：当 BTC/ETH 都已通过V93同向门控且 `p_correct` 差不超过0.02时，用已完成3根10m K线的相对收益尝试动量或均值回归选边。验证前/后、旧OOS和最新窗口均没有形成严格失败数改善；验证选择仍为冻结的V167，V168外层保护为FAIL，不改变推荐规则。详见 `results_v168/REPORT_V168.md`、`results_v168/pair_tiebreak_frontier_v168.csv`。

V170 只做一个预先声明的因果在线窗口选择器：每个资产使用已结算的最近144个10m样本比较7天与14天模型，至少24个样本且7天方向命中率严格更高时才切换。HistGB/LGBM版本在旧OOS分别出现42/44次五连错，均明显劣于V167，外层保护FAIL，不改变推荐规则。详见 `results_v170/REPORT_V170.md`、`results_v170/online_window_selector_frontier_v170.csv`。

V171 的战役级风险排序模型用更早已完成的V167战役预测“未来五笔全错”，但最新窗口失败由5次升至6次，旧OOS仍14次；V172的短收益动量/均值回归补仓方向也未通过。V173/V174的跨资产路线在全样本探索中曾将旧OOS降至13次、最新降至4次，但V174门槛是在观察外层后才保留，不能作为无过拟合证据。

V175 做嵌套时间留出后选择了BTC跨资产路线，最新窗口五连错升至7次，外层FAIL；V176第五笔反向和V177第五笔元模型均增加验证/旧OOS/最新失败。V178进一步限制为条件式跨资产切换，嵌套选择的另一资产高分条件在旧OOS升至15次五连错，仍未通过外层保护。V179测试两个独立14天模型自身同向及最小置信度门控：保守版本将容量压到40/天以下，简单同向门控也没有严格降低留出失败。V180测试递增补仓置信度门槛；递增方案在留出窗口出现容量下降或失败增加，嵌套选择最终为等价的 `constant_054`，没有严格改善。V181只在上一笔结算亏损后，按14天因果跨资产收益冲突的下尾分位数过滤补仓；嵌套选择为 `q0.10`，验证后半段五连错由5次降至4次，但旧OOS容量降至38.3243/天、五连错升至15次并出现1个未完成战役，外层保护FAIL。因此这些规则全部保留为负对照或探索记录，不改变V167推荐。详见 `results_v171/REPORT_V171.md` 至 `results_v181/REPORT_V181.md`。

V182 固定V167首单与候选回退，只扫描预先声明的6^4=1296条补仓方向状态策略，并用验证前半段嵌套选择。选中的 `previous/current/current/initial` 在验证前半段将五连错由5次降至3次，但验证第二段升至17次、旧OOS升至17次；1296条中只有基线 `current/current/current/current` 同时满足全部留出容量且失败不增加，外层保护FAIL，不改变V167推荐。详见 `results_v182/REPORT_V182.md`、`results_v182/retry_state_policy_frontier_v182.csv`。

V183 从 `kline_6mos` 排除 BTC/ETH 后，按489个USDT永续品种构造无前视横截面 breadth/收益/离散度特征；只使用决策时刻之前已经完成的5m或15m K线，不前向填充缺失品种。该步骤是数据准备，不直接改变信号规则。V184 用已完成15m的60分钟 breadth 测试16个预先声明的首单阈值调整，嵌套选择在后续验证和旧OOS出现容量跌破40/天，外层保护FAIL。

V185 将同一阈值探针改用已完成5m K线的60分钟 breadth；嵌套选出的候选在旧OOS为38.7838个初始战役/天，虽五连错由14降至13，但容量硬约束失败。V186 将5m/15m/30m/60m四个 breadth horizon 与同一16个阈值策略作为64个预先限定候选统一嵌套选择，选中的仍是60m breadth，外层容量仍FAIL，实际保留V167。该组结果不支持把横截面 breadth 纳入执行规则，且没有把短窗口改善解释成未来五笔100%。详见 `results_v184/REPORT_V184.md`、`results_v185/REPORT_V185.md`、`results_v186/REPORT_V186_HORIZONS.md`。

V187 将补仓方向动作扩展为按当前候选 `p_correct` 条件翻转的6^4=1296条低复杂度策略，仍冻结V167首单、候选和单线程状态机。最早验证段选中的 `flip_if_score_lt_0.58/flip_if_score_lt_0.60/current/flip_if_score_lt_0.56` 虽把该段五连错由5次降至2次，但后续验证为8/15次、旧OOS为33次且容量35.9730/天、近期为8次；外层容量与失败保护均FAIL，不改变V167。详见 `results_v187/REPORT_V187.md`、`results_v187/score_conditioned_retry_frontier_v187.csv`。

V188 将四个已经因果拟合的 V62/V179 组件与5种预声明一致性门控组成20个候选，只在最早验证段选择。选择结果为 `baseline75__support3`，该段五连错7次，但validation后半段容量仅38.5789/天，旧OOS仅35.4595/天，近期仅34.4286/天；外层保护FAIL，实际保留 `baseline75__pair`（V167）。这说明模型一致性可提高局部准确率，但在40/天硬容量下不能升级。详见 `results_v188/REPORT_V188.md`、`results_v188/model_consistency_frontier_v188.csv` 和 `probe_v188_model_consistency.py`。

V189 在冻结 V167 首单、候选池、反向回退和5笔状态机的前提下，只研究一个低维的跨资产补仓保护：在至少前两笔已结算错误后（第3--5笔），另一资产必须与模型同方向，且 `p_correct` 不低于普通当前方向候选减去0.06，否则不切换。参数仅用最早验证子段选择；42个预声明候选的四个留出窗口中有17个（含基线）达到容量且失败不增加，选择的 `any_after2_m0.06` 与相邻的0.04候选都通过，0.08在近期窗口失败增加，说明不是单点最优的充分证据，但仍不能视为无过拟合证明。V189完整四段的五连错为8/9/12/5次，容量为45.6316/42.4737/40.0541/41.8571个/天，最大attempts/topups为5/4，机器校验确认单个10m槽位没有重复下单。因此当前可执行研究候选升级为V189；V167保留为回退基线，继续用新增前向窗口监控，仍不能宣称五笔内100%。

当前可复核折中：V80约43.57个首单/天、首单准确率53.47%、17次五连错；V93约40.00个首单/天、首单准确率53.65%、14次五连错；V167为上一版基线；V189在旧OOS为40.0541个/天、12次五连错，最新窗口为41.8571个/天、5次五连错、首单准确率54.6075%。因此当前执行候选为V189，但它只是历史样本中通过容量/不变差守门的候选，不是100%保证。

关键文件：

- [总边界报告](REPORT_BOUNDARY.md)
- [V20跨品种跨周期报告](results_v20/REPORT_V20.md)
- [V20高容量逐信号审计](results_v20/signal_audit_histgb_group_top1_v20.csv)
- [V31 1m跨资产领先滞后报告](results_v31/REPORT_V31.md)
- [V32 结算后方向自适应路由报告](results_v32/REPORT_V32.md)
- [V32最佳策略逐信号审计](results_v32/signal_audit_lgbm_pooled_flip_prev_prediction_v32.csv)
- [V35滚动起始报告](results_v35/REPORT_V35.md)
- [V35最佳策略逐信号审计](results_v35/signal_audit_lgbm_pooled_global_5of6_model_v35.csv)
- [V38一致性加权报告](results_v38/REPORT_V38.md)
- [V39风险排序报告](results_v39/REPORT_V39.md)
- [V40扩大补仓候选池报告](results_v40/REPORT_V40.md)
- [V41模型融合报告](results_v41/REPORT_V41.md)
- [V42分组阈值报告](results_v42/REPORT_V42.md)
- [V43元正确性风险报告](results_v43/REPORT_V43.md)
- [V44多样化补仓报告](results_v44/REPORT_V44.md)
- [V45 LightGBM复杂度报告](results_v45/REPORT_V45.md)
- [V46结算后状态门控报告](results_v46/REPORT_V46.md)
- [V47路线级风险报告](results_v47/REPORT_V47.md)
- [V48趋势冲突翻转报告](results_v48/REPORT_V48.md)
- [V49双趋势联合翻转报告](results_v49/REPORT_V49.md)
- [V50训练窗口报告](results_v50/REPORT_V50.md)
- [V51稀疏过滤报告](results_v51/REPORT_V51.md)
- [V52–V54第五笔/反向候选报告](results_v54/REPORT_V54.md)
- [V55路线形状过滤报告](results_v55/REPORT_V55.md)
- [V56方向条件趋势翻转报告](results_v56/REPORT_V56.md)
- [V56最终逐信号审计](results_v56/signal_audit_selected_v56.csv)
- [V80双验证段稳健融合报告](results_v80/REPORT_V80.md)
- [V80逐战役 OOS 审计](results_v80/signal_audit_selected_v80.csv)
- [V88首单-only趋势保护报告](results_v88/REPORT_V88.md)
- [V91 V88产能细化报告](results_v91/REPORT_V91.md)
- [V91逐战役 OOS 审计](results_v91/signal_audit_selected_v91.csv)
- [V92分资产/时段门槛风险总数前沿](results_v92/REPORT_V92.md)
- [V93分资产/时段门槛质量优先报告](results_v93/REPORT_V93.md)
- [V93逐战役 OOS 审计](results_v93/signal_audit_selected_v93.csv)
- [V93单信号准确率分档](results_v93/signal_accuracy_buckets_v93.csv)
- [V94最新独立窗口审计](results_v94/REPORT_V94.md)
- [V104补仓反转分类器报告](results_v104/REPORT_V104.md)
- [V105时段门槛报告](results_v105/REPORT_V105.md)
- [V106时段门槛×补仓反转组合报告](results_v106/REPORT_V106.md)
- [V106近期观察候选逐战役审计](results_v106/signal_audit_recent_best_v106_recent.csv)
- [V107风险时段局部搜索报告](results_v107/REPORT_V107.md)
- [V108补仓模型集成报告](results_v108/REPORT_V108.md)
- [V109补仓时段阈值报告](results_v109/REPORT_V109.md)
- [V110联合局部复核报告](results_v110/REPORT_V110.md)
- [V111产能补回报告](results_v111/REPORT_V111.md)
- [V111历史筛选候选逐战役审计](results_v111/signal_audit_selected_v111_recent.csv)
- [V112低复杂度路线稳健性报告](results_v112/REPORT_V112.md)
- [V112低复杂度路线前沿](results_v112/robust_policy_frontier_v112.csv)
- [V113链上低维残差报告](results_v113/REPORT_V113.md)
- [V113链上特征前沿](results_v113/onchain_feature_frontier_v113.csv)
- [V114链上滚动模型报告](results_v114/REPORT_V114.md)
- [V114链上模型前沿](results_v114/onchain_model_frontier_v114.csv)
- [V118模型族探针](results_v118/REPORT_V118.md)
- [V119超参数/窗口探针](results_v119/REPORT_V119.md)
- [V120在线方向翻转探针](results_v120/REPORT_V120.md)
- [V121战役风险探针](results_v121/REPORT_V121.md)
- [V122重训频率探针](results_v122/REPORT_V122.md)
- [V123多模型一致性过滤探针](results_v123/REPORT_V123.md)
- [V124一致性容量补回探针](results_v124/REPORT_V124.md)
- [V125扩展训练历史稳健性审计](results_v125/REPORT_V125.md)
- [V125完整前沿](results_v125/long_history_frontier_v125.csv)
- [V125单信号准确率分档](results_v125/signal_accuracy_buckets_v125.csv)
- [V126精度-容量前沿](results_v126/REPORT_V126.md)
- [V126完整前沿](results_v126/precision_capacity_frontier_v126.csv)
- [V127成对排序报告](results_v127/REPORT_V127.md)
- [V127成对排序前沿](results_v127/pair_rank_frontier_v127.csv)
- [V128分资产动态模型报告](results_v128/REPORT_V128.md)
- [V128分资产动态模型前沿](results_v128/symbol_dynamic_frontier_v128.csv)
- [V129初始方向门槛报告](results_v129/REPORT_V129.md)
- [V129初始方向门槛前沿](results_v129/direction_threshold_frontier_v129.csv)
- [V130方向感知补仓报告](results_v130/REPORT_V130.md)
- [V131补仓门控报告](results_v131/REPORT_V131.md)
- [V132补仓短延迟报告](results_v132/REPORT_V132.md)
- [V133滞后命中率门槛报告](results_v133/REPORT_V133.md)
- [V134固定小型时序CNN探针报告](results_v134/REPORT_V134.md)
- [V134时序融合前沿](results_v134/temporal_cnn_frontier_v134.csv)
- [V135补仓序号命中率条件反转报告](results_v135/REPORT_V135.md)
- [V136资产命中率排序校正报告](results_v136/REPORT_V136.md)
- [V137资产×分数档校准报告](results_v137/REPORT_V137.md)
- [V138资产×方向×补仓序号条件反转报告](results_v138/REPORT_V138.md)
- [V139首单资产×方向条件反转报告](results_v139/REPORT_V139.md)
- [V140组件分歧补仓报告](results_v140/REPORT_V140.md)
- [V141无标签新颖度过滤报告](results_v141/REPORT_V141.md)
- [V141无标签新颖度前沿](results_v141/novelty_filter_frontier_v141.csv)
- [V142地址修正后的 WETH/WBTC 链上模型报告](results_v142/REPORT_V142.md)
- [V142地址修正后的链上模型前沿](results_v142/onchain_model_frontier_v142.csv)
- [链上资产与来源清单](data_onchain/manifest.json)
- [V142地址修正后的资产清单](data_onchain_v142/manifest_v142.json)
- [V144因果路线风险筛选报告](results_v144/REPORT_V144.md)
- [V144路线风险前沿](results_v144/route_selective_frontier_v144.csv)
- [V146嵌套补仓反转报告](results_v146/REPORT_V146.md)
- [V147两折滚动补仓反转报告](results_v147/REPORT_V147.md)
- [V148初始方向冲突保护报告](results_v148/REPORT_V148.md)
- [V148初始方向冲突前沿](results_v148/initial_conflict_frontier_v148.csv)
- [V143单补仓序位因果分类器报告](results_v143/REPORT_V143.md)
- [V143单补仓序位前沿](results_v143/retry_single_frontier_v143.csv)
- [V149 Binance Futures 5分钟指标增量报告](results_v149/REPORT_V149.md)
- [V149 Binance Futures 指标前沿](results_v149/futures_metrics_frontier_v149.csv)
- [V149单信号准确率分桶](results_v149/single_signal_calibration_v149.csv)
- [V149 Binance Futures 指标清单](data_futures_metrics/manifest.json)
- [V150 Futures指标固定10%残差混合报告](results_v150/REPORT_V150.md)
- [V150 Futures指标残差前沿](results_v150/metrics_residual_frontier_v150.csv)
- [V156严格跨周期补仓审计报告](results_v156/REPORT_V156.md)
- [V156跨周期补仓前沿](results_v156/cross_horizon_retry_frontier_v156.csv)
- [V157资金费率残差探针报告](results_v157/REPORT_V157.md)
- [V157资金费率前沿](results_v157/funding_rate_frontier_v157.csv)
- [V157资金费率数据清单](data_funding_rate_v157/manifest_v157.json)
- [V160市场共同方向残差探针报告](results_v160/REPORT_V160.md)
- [V160市场共同方向前沿](results_v160/market_common_frontier_v160.csv)
- [V161市场共同方向补仓消融报告](results_v161/REPORT_V161.md)
- [V161市场共同方向补仓前沿](results_v161/market_retry_frontier_v161.csv)
- [V166高置信度单资产容量修复报告](results_v166/REPORT_V166.md)
- [V166单信号准确率分档](results_v166/signal_accuracy_buckets_v166.csv)
- [V167高置信度反向补仓回退报告](results_v167/REPORT_V167.md)
- [V167反向补仓前沿](results_v167/opposite_retry_fallback_frontier_v167.csv)
- [V167单信号准确率汇总](results_v167/signal_accuracy_summary_v167.csv)
- [V168相对强弱选边负对照报告](results_v168/REPORT_V168.md)
- [V168相对强弱选边前沿](results_v168/pair_tiebreak_frontier_v168.csv)
- [V170因果在线窗口选择器负对照报告](results_v170/REPORT_V170.md)
- [V170因果在线窗口选择器前沿](results_v170/online_window_selector_frontier_v170.csv)
- [V175嵌套跨资产留出报告](results_v175/REPORT_V175.md)
- [V176第五笔最终反向探针](results_v176/REPORT_V176.md)
- [V177第五笔元模型探针](results_v177/REPORT_V177.md)
- [V178条件式跨资产补仓报告](results_v178/REPORT_V178.md)
- [V179模型自身同向门控报告](results_v179/REPORT_V179.md)
- [V180递增置信度补仓报告](results_v180/REPORT_V180.md)
- [V181跨资产冲突下尾补仓报告](results_v181/REPORT_V181.md)
- [V182补仓方向状态策略报告](results_v182/REPORT_V182.md)
- [V183横截面市场特征生成脚本](build_market_breadth_v183.py)
- [V183 15m横截面特征](results_v183/market_features_10m_v183.csv)
- [V184 15m breadth 阈值探针](results_v184/REPORT_V184.md)
- [V185 5m/60m breadth 阈值探针](results_v185/REPORT_V185.md)
- [V186四个 breadth horizon 嵌套审计](results_v186/REPORT_V186_HORIZONS.md)
- [V188多模型一致性嵌套审计](results_v188/REPORT_V188.md)
- [V189跨资产分数差保护报告](results_v189/REPORT_V189.md)
- [V189稳定性审计](results_v189/STABILITY_AUDIT_V189.md)
- [V189留出前沿](results_v189/holdout_frontier_v189.csv)
- [V189完整窗口比较](results_v189/full_window_comparison_v189.csv)
- [V189逐战役信号审计](results_v189/signal_audit_recent_v189.csv)
- [V189单信号概率分档](results_v189/signal_accuracy_summary_v189.csv)
- [V193--V195低维10m模型隔离审计](results_v193/REPORT_V193.md)
- [V194同槽资产排序审计](results_v194/REPORT_V194.md)
- [V195结算后补仓排序审计](results_v195/REPORT_V195.md)
- [V207严格先验战役风险排序报告](results_v207/REPORT_V207.md)
- [V208子模型分歧补仓报告](results_v208/REPORT_V208.md)
- [V209有限状态动作迁移报告](results_v209/REPORT_V209.md)
- [V210跨资产反向方向补仓报告](results_v210/REPORT_V210.md)
- [V211两次失败后等待报告](results_v211/REPORT_V211.md)
- [V214初始冲突翻转报告](results_v214/REPORT_V214.md)
- [V215滚动置信度标定报告](results_v215/REPORT_V215.md)
- [V216滚动置信度同槽排序报告](results_v216/REPORT_V216.md)
- [V218波动冲击过滤报告](results_v218/REPORT_V218.md)
- [V219双资产共同冲击报告](results_v219/REPORT_V219.md)
- [V220链上方向支持度排序报告](results_v220/REPORT_V220.md)
- [V220单信号准确率分档](results_v220/signal_accuracy_buckets_v220.csv)
- [V221同槽波动范围排序报告](results_v221/REPORT_V221.md)
- [V222高周期方向一致性排序报告](results_v222/REPORT_V222.md)
- [V223高置信度首错反向报告](results_v223/REPORT_V223.md)
- [V224固定资产偏好排序报告](results_v224/REPORT_V224.md)
- [V225门槛×末次等待组合报告](results_v225/REPORT_V225.md)
- [V226低分补仓反向报告](results_v226/REPORT_V226.md)
- [V227第五笔风险开关审计](results_v227/REPORT_V227.md)
- [V28低失败率回归报告](results_v28/REPORT_V28.md)

## V234--V236 追加审计

- V234 独立因果方向分流：早期选择 `hist_low_after_two_losses_c0.50`，外层容量/五错为 `42.40/4`、`42.42/11`、`39.84/16`、`41.86/6`，拒绝。
- V235 独立因果首笔资产排序：首笔方向和资格冻结，两种模型最早验证首笔准确率均低于控制项，选择 `control_v189`，拒绝。
- V236 对 V189 的42个预声明候选做完整稳定性复跑：外层容量达标候选31个，四段零五错候选0个；最优仍为 `any_after2_m0.06`，外层容量最低40.0541/天、五错5/9/12/5。

因此目前没有可证据支持的 V189 替代规则；BTC/ETH 原生资产与 WETH/WBTC wrapped proxy 的地址语义按 `data_onchain_v143/native_asset_identity_v143.json` 执行。

## V238 追加审计

V238 只执行10m，使用 V156 严格因果30m/60m方向作为首单确认；V189 的候选资格、补仓路线、单槽等待结算和5笔上限均冻结。9个预声明候选在最早验证段选择 `both_agree_t058`，但四个留出窗口五连错为5/9/12/6，未通过零五错和不劣守门，实际仍保留 `any_after2_m0.06`。完整性校验通过：最多5次总尝试、最多4次补仓、路由时间严格按10分钟递进且每槽最多一单。

V239 只执行10m，冻结 V189 路线，并用严格先前已结算的同资产/同 `ret_24` 状态命中率测试在线方向覆盖。12个预声明自适应候选加控制项中，早期验证选择 `control_v189`；留出窗口仍为5/9/12/5，容量为42.40/42.47/40.05/41.86个初始战役/天，外层保护失败，实际不升级。该探针未使用当前行或同槽另一资产标签，也没有把 WBTC/WETH 代理误当作原生 BTC/ETH。

V240 重新执行链上排序并修正资产身份：BTCUSDT=Ethereum WBTC 代理、ETHUSDT=Ethereum 原生 ETH；原生 BTC 仍没有可伪造的 EVM `0x` 地址。早期验证选择 `control_v189`，链上候选未通过外层保护，实际不升级。结果见 `results_v240/REPORT_V240.md`。

V241 重新测试一个不删信号的严格因果历史状态风险排序：状态为资产、模型方向、资产内模型方向翻转标记和 `p_correct>=0.58` 档位，至少12个此前完成战役后才使用 Laplace 失败率。早期验证选择 `control_v189`，外层保护失败，实际不升级。结果见 `results_v241/REPORT_V241.md`。

V242 对 V209 的固定六动作四序位类做全量 1296 条外推审计。54条组合在四个外推窗口都满足初始信号日均≥40，但容量与四段五连错全零的交集为0；最早验证选出的 `previous/current/current/initial` 外推为4/15/15/5次失败，基线为5/9/12/5，故不升级。最大总尝试5、最大补仓4的完整性约束通过。详见 `results_v242/REPORT_V242.md`、`results_v242/outer_policy_frontier_v242.csv`。

V243/V244 的未来标签上界诊断没有改变执行规则：沿用现有模型方向时，连标签感知的资产选择也不能在四段外推中消除所有五连错；直接读取正确方向的 oracle 才能零错，但不可部署。因此不能把上界结果当作策略准确率。

V245 的有限方向/资产范围翻转复核选择了 `cross48_eth_only_cut-0.007_cap0.60`，但四段外推为6/10/12/5次失败，旧OOS容量39.6216/天，未通过容量与不劣守门，实际不升级。完整性仍为最多5次总尝试、最多4次补仓、单槽一单、等待结算。

地址校验补充：`binance_web3_onchain.py` 现在默认只向合约 K 线请求发送真实 WETH/WBTC 地址；原生 ETH sentinel 和原生 BTC `CT_0/NT_CT_0` 只保留在身份审计，不作为 ERC-20 合约地址。真实合约代理清单见 `data_onchain_v142/manifest_v142.json`。

## V246/V249 追加审计

V246 对“取消首单同向共识、提高分资产门槛”做了预声明 8×8 小网格。最早验证选择 BTC/ETH=0.54/0.54，但 validation_second 为39.95/天、old OOS 为35.84/天、recent 五连错6次；四段外推同时满足日均40的组合数为0，拒绝升级。

V249 对严格因果30m/60m方向覆盖10m首单做小候选审计。最早验证选择 `h60_override_t058`，但 old OOS 初始信号39.89/天，recent 五连错7次且恢复资金结果为负；外层容量、不劣与零五错守门失败，仍保留 V189。辅助周期只作信息，不执行30m/60m合约。结果见 `results_v246/REPORT_V246.md`、`results_v249/REPORT_V249.md`。

## V250 专家切换追加审计

V250 只在两个既有因果滚动模型专家之间切换：14天 HistGB/LGBM 融合与60天 HistGB/LGBM 融合；选择统计只使用严格先前已结算样本，并固定资产/全局、7/14天窗口和16/32个样本强先验的小前沿。最早验证选择 `asset_roll14d_prior16`，但四个外推窗口为：validation_first_late 41.30/天、9次失败；validation_second 38.58/天、20次；old OOS 40.57/天、18次；recent 41.86/天、5次。对照 V189 为42.40/5、42.47/9、40.05/12、41.86/5；容量和五错不劣守门均失败，因此不升级。结果见 `results_v250/REPORT_V250.md`、`results_v250/causal_expert_frontier_v250.csv`。

## 统一风险解释

V189 的完整四段审计共 3,448 个初始战役，首笔准确率约 54.55%（Wilson 95% 区间约 52.89%--56.21%），其中 34 个战役在五笔内仍全部错误，经验五连错率约 0.986%，恢复率约 99.014%。若仅作独立同分布近似，按每天 40 个初始战役计算，至少遇到一次五连错的概率约为单日 32.7%、连续7日 93.8%、连续30日接近100%；真实市场存在状态聚集，因此这不是精确预测，但足以说明“日均40+、当前历史范围内五笔零错、长期100%”不能同时作为已验证承诺。
