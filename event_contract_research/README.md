# BTC/ETH 事件合约研究

运行入口：

```powershell
python .\event_contract_research\download_btc_eth.py
python .\event_contract_research\run_research.py
python .\event_contract_research\optimize_v2.py
python .\event_contract_research\optimize_v3.py
```

当前严格目标的最终交付摘要见 `FINAL_HANDOFF_10M.md`；逐项验收见 `TARGET_AUDIT.md`，边界与全部版本对照见 `REPORT_BOUNDARY.md`。

数据采用 `kline_6mos/metadata.json` 的冻结窗口（2026-02-12 18:38 UTC 至 2026-08-12 18:38 UTC）。由于原 `kline_6mos` 按设计排除了 BTC/ETH，`download_btc_eth.py` 在同一窗口补充了 BTCUSDT/ETHUSDT 1m 官方 Binance Futures K 线到 `data/1m/`，不会修改原始目录。

最新独立复核数据由 `download_recent_btc_eth.py` 下载到 `data_recent/1m/`，当前清单为 2026-08-12 18:38 至 2026-08-18 07:47 UTC、两资产各7989根1m K线；该目录不覆盖冻结样本，只用于近期泛化审计。

为检验更长训练历史是否只是降低方差，`download_long_btc_eth.py` 另外下载了冻结六个月样本之前的365天数据到 `data_long/1m/`，BTCUSDT/ETHUSDT 各525600根1m K线；该目录只作为训练前置历史，不改变 validation、旧OOS或最新独立窗口。

本轮按 Binance Web3 的链/地址元数据而不是 ticker 接入链上数据，但必须区分“原生币目录标识”和“合约地址”：`ETHUSDT` 是 Ethereum chainId `1` 的原生 Ether，目录搜索返回 `0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE` 并标记 `nativeAddressFlag=true`；它不是 ERC-20 合约。原生 Bitcoin 主网没有 EVM `0x` 合约地址；`0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599` 是 Ethereum 上的 WBTC ERC-20，只能作为 BTC 的 wrapped proxy，不能写成 BTC 原生地址。官方签名 Market API 的文档要求 `chainId + tokenContractAddress`，但没有定义原生币占位符，因此当前文件来源仍明确标为公开 Skill feed，不宣称已接入官方 `/build` Market API。历史 `data_onchain/` 中的 BTC 文件只能作为明确标注的 WBTC 代理诊断，不能作为 BTC 原生链上证据。1m DEX K线保存在 `data_onchain/1m/`，资产身份和风险字段在 `data_onchain/manifest.json`；10m因果聚合与覆盖率/最近观测时间字段由 `onchain_features_v113.py` 生成。

针对“地址必须是真实合约”的口径，V142 在隔离目录 `data_onchain_v142/` 重新下载并核验：ETHUSDT 使用 Ethereum WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2`，BTCUSDT 使用 Ethereum WBTC `0x2260Fac5E5542a773Aa44fBCfeDf7C193bc2C599`；二者名称、symbol、chainId 和 `nativeAddressFlag=false` 均由精确地址搜索核验。两者都是 ETH/BTC 的 wrapped proxy，不等同于原生币。V142 地址修正后的10m链上特征模型没有通过旧 OOS/最新窗口保护，未替换 V93；报告在 `results_v142/REPORT_V142.md`。

V143 将原生资产与 wrapped proxy 分离为唯一地址清单：BTCUSDT=`chainId=CT_0`、Bitcoin、BTC、`tokenId=NT_CT_0`，没有 EVM 原生合约地址；ETHUSDT=`chainId=1`、Ether、ETH、`tokenId=NT_1`，其 `0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE` 只是 native catalog sentinel，不是 ERC-20 合约。不能把这个 sentinel 套到原生 BTC，也不能把 WBTC/WETH 当成原生币；V143清单见 `data_onchain_v143/native_asset_identity_v143.json`。WBTC/WETH 只保留为代理诊断，禁止按 ticker 的第一条同名结果接入。

V143 继续做低维、因果的补仓分类器复核：每个配置只在一个固定补仓序位启用，并且只按验证后半段选参；验证选择的 `lgbm/attempt2/flip0.60/score0.58` 虽把验证后半段失败降到8次，但旧 OOS 变为15次、容量为39.9459/天，保护失败，仍回退 V93。没有用最新窗口反向挑选候选。

V144 将路线级五连错风险扩展到小候选池并采用内层验证选择；外层容量不足或失败次数不稳，回退 V93。V146/V147 分别用嵌套时间切分和两折滚动切分复核补仓反转分类器，外层均未通过；V148 进一步检验 `cross_return_diff_48` 的初始方向冲突保护，外层仍为验证11、旧OOS14、最新6次五连错且旧OOS不足40/天，因此也回退 V93，未把局部改善当成推荐。V149 再加入精确 BTCUSDT/ETHUSDT USD-M 5分钟持仓量、多空比和主动买卖量比变化，严格前5分钟 as-of 对齐；容量上升但五连错恶化为验证25/27、旧OOS37、最新8次，保护失败。V150 固定90%主模型+10%指标子模型，近期虽降到5次但旧OOS容量跌至39/天且失败升至18次，仍回退 V93。V156 进一步把30m/60m只作为真实结算后的补仓候选，严格阻塞后续订单；最低门槛的混合上界验证仅29.00/26.32个初始信号/天，容量失败，仍回退 V93。V157 对 exact `BTCUSDT`/`ETHUSDT` 资金费率做固定两特征、10%残差混合，严格10m结算审计下验证后段降至38.84/天、旧OOS37.24/天，且五连错为13/19、近期8次，保护失败，仍回退 V93。
V160 又测试固定20%市场共同方向模型混合，四段容量虽达40/天，但验证前/后、旧OOS/近期五连错为12/12/25/8次，均劣于V93，仍回退 V93。V161 将同一市场模型只用于上一笔已结算错误后的补仓，初始信号完全冻结V93；扩展到 2026-08-18 07:15 UTC 后，近期五连错为5次、V93为6次，但保守自然日容量为38.57/天，外层保护判定不升级，实际执行基线仍为V93。V161只作为历史对照，继续做全新前向验证。

V189 在冻结 V167 的首单和5笔状态机后，只在前两笔已结算错误时让第3--5笔考虑另一资产同方向候选；候选分数低于普通当前方向超过0.06就不切换。42个预声明候选仅用最早验证子段选参，四个留出段有17个（含基线）容量达标且失败不增加；选择的 `any_after2_m0.06` 在验证全段/后段/旧OOS/近期为45.6316/42.4737/40.0541/41.8571个初始战役/天，五连错8/9/12/5次，最大5次总尝试。0.04相邻候选也通过而0.08近期恶化，说明仍需前向监控；V189仍不是五笔100%保证。详见 `results_v189/STABILITY_AUDIT_V189.md`。

V190 冻结 V189 的首单和跨资产路由，只把 V156 的因果30m/60m方向作为第2--5笔的预声明执行方向确认，测试65个低维候选并用 validation_first 前半段选参。内层选择为 `h60_retry2_t0.54`，但留出窗口失败为5/8/13/5，而V189为5/9/12/5；虽然容量仍达40/天，既没有全部留出窗口零五连错，也没有对V189全程不变差，因此实际保留V189。详见 `results_v190/REPORT_V190.md`、`results_v190/cross_horizon_frontier_v190.csv` 和 `probe_v190_cross_horizon_confirm.py`。

V191 冻结 V189 补仓路线，只扫描4种模型一致性门×5档回退分数×3档分差的60个低维候选。最早验证子段选择的 `gate_support3__fb0.58__m0.08` 在外层容量降至37.30/38.95/35.49/36.71个/天；所有候选没有一个同时满足外层容量≥40/天和五连错=0，support-4虽更安全但容量仅约26--29/天，因此不替换V189。详见 `results_v191/REPORT_V191.md`、`results_v191/nested_early_frontier_v191.csv`、`results_v191/nested_outer_frontier_v191.csv` 和 `probe_v191_consistency_fallback.py`。

V192 修正战役风险门控的时间切分：选择段为 validation_first_late，风险模型只用更早的 validation_first_early 训练；validation_second、old OOS、recent 同样只用更早窗口训练。冻结V189路线后预声明6个风险分位门，内层选择 `campaign_risk_q0.95`，但外层容量为41.00/39.27/38.00个/天、五连错为13/12/6次，未通过容量/不恶化/零失败保护，实际仍保留V189。详见 `results_v192/REPORT_V192.md`、`results_v192/nested_inner_frontier_v192.csv`、`results_v192/nested_outer_frontier_v192.csv` 和 `probe_v192_campaign_risk_gate.py`。

V193--V195 继续只使用10m因果输入，并严格冻结V189的单全局订单、结算等待和最多5次总尝试：V193把低维logit/HistGB概率以小权重融合到首单，外层出现8/9/15/6次五连错，劣于V189的5/9/12/5；V194只让低维模型在同一10m时点排序BTC/ETH候选，外层失败数与V189持平但没有严格改善；V195进一步只在结算后排序补仓候选，最早验证选择alpha=0控制项，非零权重没有稳定增益。三轮均未通过外层守门，实际执行候选仍为V189。详见 `results_v193/REPORT_V193.md`、`results_v194/REPORT_V194.md`、`results_v195/REPORT_V195.md` 及对应 `nested_*` 文件。

V196 将目标改为“冻结V189首单是否正确”的元模型，只在同一10m时点的已合格BTC/ETH候选之间排序；严格按更早窗口训练，最早留出选择为 `logit_meta_rank_a0.00`，后续三段与V189逐项相同，外层五连错仍为9/12/5，未升级。V197又把地址审计后的Ethereum WETH/WBTC代理特征作为同一元模型输入，并在代理数据缺失时逐行回退V189；选择仍为 `alpha=0`，外层仍为9/12/5，未升级。V198改用正确的原生ETH+WBTC代理组合，内层选择 `hist_low_native_eth_wbtc_proxy_a0.70`，但近期首单准确率降至53.95%、容量降至41.57/天且五连错仍5次，因此仍不升级。详见 `results_v196/REPORT_V196.md`、`results_v197/REPORT_V197.md`、`results_v198/REPORT_V198.md` 和对应 `nested_*` 文件。

V199 用固定分档的Wilson单侧90%正确率下置信界做无模型排序，外层容量降至42.16/39.76/40.71个/天且失败为12/12/6，未升级。V200 使用完整233维已完成10m特征训练固定LightGBM正确性元模型，外层失败为12/12/5、近期首单准确率52.28%，未升级。V201固定V189补仓路由扫描低门槛网格，V202将BTC/ETH初始门槛扩展到0.50--0.66共81格；扩展网格中21格四段容量≥40/天，但四段五连错为0的组合数仍为0，容量前沿最优仍为BTC=0.54、ETH=0.52、最坏12次失败。详见 `results_v199/REPORT_V199.md`、`results_v200/REPORT_V200.md`、`results_v201/REPORT_V201.md`、`results_v202/REPORT_V202.md`。

V203在同一81格门槛前沿中关闭V166高置信度单资产回退；容量达标组合降为20格，零五连错组合仍为0，选择的0.54/0.52外层五连错仍为5/9/12/5，近期容量降至40.1429/天，因此不替换V189。V204测试固定补仓位置的无条件反向执行，V205测试“当前补仓分数相对初始/上一笔继续上升才反向”的小路由集；两轮早期验证均选V189控制项，均未提供外层零五连错增量。V206在V189下重新评估V92原有6个初始门槛/时段策略，早期验证虽选到另一策略，但外层失败为4/9/13/5且相对V189不满足不恶化守门，仍不升级。详见 `results_v203/REPORT_V203.md`、`results_v204/REPORT_V204.md`、`results_v205/REPORT_V205.md`、`results_v206/REPORT_V206.md`。

V207把严格先验的战役失败风险排序加入V189，但只重排已有合格候选、不改变容量；早期验证选择控制项，外层仍为5/9/12/5。V208测试“第3次以后且HistGB/LGBM分歧时按单组件方向执行”，早期验证没有实际覆盖，仍为控制项。V209将V182已有的1296条 previous/initial/flip 状态动作类迁移到V189，选择 `previous/current/current/initial`，但外层失败为4/15/15/5，超过V189。V210测试另一资产的反向模型方向，选择第3次反向候选，外层为8/9/14/6；V211测试连续错2次后的1个10m槽等待，选择第4次后等待，但外层容量跌破40/天。V207--V211均不升级V189，且没有任何四段零五连错结果。V214进一步只在首单对 `cross_return_diff_48` 出现预声明方向冲突时翻转，嵌套选择仍为控制项，外层仍为5/9/12/5，也不升级。详见 `results_v207/REPORT_V207.md`、`results_v208/REPORT_V208.md`、`results_v209/REPORT_V209.md`、`results_v210/REPORT_V210.md`、`results_v211/REPORT_V211.md`、`results_v214/REPORT_V214.md`。
V215--V216检验过去已结算结果对 `p_correct` 的滚动标定：V215直接标定会使早期容量降至约40以下并由控制项胜出，V216只把标定用于同槽BTC/ETH排序，选择 `roll3d_asset_prior16`，但外层容量为41.90/42.16/39.81/42.00个/天、五连错为5/11/12/6，仍不通过。V217只做失败状态审计，发现成交量、收盘位置方向跨窗口不稳定，没有抽成规则。V218的单资产range冲击过滤及V219的双资产共同range冲击过滤分别把容量压到约37--40/天，均未通过。V220继续用地址审计后的 Ethereum WBTC/WETH 代理，只在两个普通合格候选之间按已完成链上收益的方向支持度排序；早期验证选3根收益，但外层五连错为5/11/12/6，劣于V189的5/9/12/5。V221把失败状态中较高的当前柱波动范围改成同槽低/高波动排序，早期验证仍选 `control_v189`。V222只把因果30m/60m方向作为10m候选排序信息，早期验证同样选择 `control_v189`。V223测试首笔失败且初始置信度较高时第二笔反向，早期验证仍选控制项。V224测试固定BTC/ETH资产偏好排序，早期验证仍选 `control_v189`。V225把5×5首单门槛与“第四次错误后等待一槽”组合，外层五错为5/8/17/5；V226把低分补仓反向，外层五错为6/19/18/7，均未通过，执行规则仍不变。V227进一步量化第五笔风险开关：固定四笔可把最大累计暴露从50.2578125降到21.78125单位，但外层五错为17/37/39/16，只能作为风险预算选项。V228--V233继续测试严格因果的先验分位数门槛、BTC/ETH相对收益首单/补仓排序、第5笔冲突反向、困难战役后冷却和结算后方向状态；分别因容量下降或后续窗口失败增加而拒绝，仍不替换V189。以上均不进入执行规则。详见 `results_v215/REPORT_V215.md`、`results_v216/REPORT_V216.md`、`results_v218/REPORT_V218.md`、`results_v219/REPORT_V219.md`、`results_v220/REPORT_V220.md`、`results_v221/REPORT_V221.md`、`results_v222/REPORT_V222.md`、`results_v223/REPORT_V223.md`、`results_v224/REPORT_V224.md`、`results_v225/REPORT_V225.md`、`results_v226/REPORT_V226.md`、`results_v227/REPORT_V227.md`、`results_v228/REPORT_V228.md`、`results_v229/REPORT_V229.md`、`results_v230/REPORT_V230.md`、`results_v231/REPORT_V231.md`、`results_v232/REPORT_V232.md`、`results_v233/REPORT_V233.md`。

Binance 当前公开 `query-token-info` Skill 的 K 线支持链列表是 Ethereum `1`、BSC `56`、Base `8453` 和 Solana `CT_501`，K 线请求要求明确的 `chainId + contractAddress`；因此 `CT_0/NT_CT_0` 只作为原生 BTC 身份清单，不应伪造一个 BTC 原生 `0x` 地址去调用该 K 线接口。ETH 原生资产使用 `chainId=1/NT_1`；WETH 与 WBTC 仍只作为明确标注的代理。

回测在完整的 10m/30m/60m K 线收盘时发出信号，预测下一根同周期 K 线收盘方向。特征只使用信号时刻以前的 K 线；训练集在时间切分处按预测周期 purge，确保目标结果已经可知后才进入训练。最终结果保存在 `results/`：

- `REPORT.md`：中文结论和口径说明。
- `signals_oos.csv`：逐个样本外信号，包括方向、`p_correct`、概率档位、第一笔结果、补仓次数和 PnL。
- `complete_campaigns_oos.csv`：有完整 6 次结算窗口的信号，用于补仓命中率和补仓 PnL 汇总。
- `oos_summary.csv`、`oos_summary_by_group.csv`：总览和分组统计。
- `oos_daily.csv`：每日信号数量、第一笔准确率和 PnL。
- `oos_probability_bucket.csv`：按模型概率档位核验单信号准确率。
- `recovery_stake_schedule.csv`：若要覆盖前面亏损并额外盈利 1 单位，理论补仓金额序列。

二次优化结果保存在 `results_v2/`：

- `REPORT_V2.md`：V1 基线、候选模型和最终 OOS 对比。
- `model_comparison.csv`：pooled/group 模型、概率阈值策略和单活动战役容量比较。
- `signals_oos_v2.csv`：最终模型逐信号结果；`p_correct` 是模型对方向正确的估计概率，`validation_bucket_accuracy` 是同标的/周期/概率档位在 validation 中的经验准确率。
- `complete_campaigns_oos_v2.csv`、`oos_summary_by_group_v2.csv`、`oos_daily_v2.csv`、`oos_probability_bucket_v2.csv`：补仓战役、逐组、逐日和概率档位审计。

如果把“最多5次”理解为总共最多5次尝试，应运行 `optimize_v3.py`。V3 按初始下注1次 + 最多4次补仓执行，并额外输出 `results_v3/attempt_limit_comparison_v3.csv`、`results_v3/recovery_stake_schedule_v3.csv`，用于检查第5次仍错误时的最大累计暴露。

注意：早期 `run_research.py`/V1/V2 报告中的“初始+5次补仓=6次”是旧基线口径；当前目标验收只采用 V3 及之后的严格5次总尝试口径。

V4/V5/V6/V7/V8/V9/V10/V11/V12/V13/V14/V15/V16/V17/V18/V19/V20 用于失败状态门控、五笔全错风险分类、扩展阈值可行性、跨模型、模型集成、直接五笔窗口预测、动态补仓换方向、嵌套风险、成交结构、跨资产、在线滚动更新、1m内部路径、多周期上下文、时段阈值、全局候选调度和跨品种跨周期路由搜索。V31继续加入1m级BTC/ETH领先滞后特征，V32测试亏损结算后的跟随、反向和交替方向路由。V80以后继续对严格10m模型融合、风险门控、趋势门控及BTC/ETH分资产/UTC时段门槛做双验证段筛选；V93旧OOS约40.00个初始战役/天、14次五笔全错，扩展近期窗口约38.57个/天、6次五笔全错；V161在扩展近期窗口将失败降至5次，但容量保护未通过，仍不是100%保证。综合边界见 `REPORT_BOUNDARY.md`，逐项验收见 `TARGET_AUDIT.md`；这些实验没有找到同时满足五笔100%和日均40的无前视 OOS 策略。

V94--V114继续用最新独立窗口复核并优化失败状态：V94固定V93规则在最新254个完整战役中出现6次五笔全错、完成战役约42.3333/天；V95扫描近期训练窗口，V96扫描有限状态动作，V97扫描高置信度条件反转，V98训练上一笔已错后的下一笔条件模型；V99--V103继续测试横截面、状态、整战役风险、联合门槛和多折筛选；V104--V111测试补仓反转分类器、模型集成、UTC时段门槛及产能补回；V112把V93规则冻结后，只用预先定义的低复杂度路线做双验证段稳健性负对照；V113测试少量链上方向/价差残差，V114测试把少量链上字段加入14天滚动HistGB/LGBM。V111历史筛选候选在验证/旧OOS/近期均达到约40/天，近期1次五连错，但验证/旧OOS仍有13/16次；V112三段容量均达40/天的路线候选中没有三段同时零失败者；V113/V114均回退V93，没有证明链上数据带来稳健增量。V118--V124又测试少量模型族、预设超参数、在线翻转、战役风险、重训频率、多模型一致性和容量补回，均因旧OOS或最新窗口保护失败而回退V93。V125再加入冻结样本之前的365天BTC/ETH历史，180天HistGB/LGBM融合在validation较好，但旧OOS五连错升至31次、最新容量降至31.6667/天；去掉同向门控后旧OOS五连错升至33次、最新仍只有38.3333/天，也回退V93。V126固定V93模型，只预先抬高初始/补仓门槛做49个精度-容量组合，四段同时零五连错的组合为0个，零失败且四段均达到40/天的组合也为0个。V127再测试按同一10m时点对BTC/ETH候选做成对LightGBM排序，旧OOS五连错15次、容量39.8378/天，最新窗口7次失败，劣于V93，也回退V93。V128测试14天滚动的BTC/ETH分资产训练，最佳分资产LGBM旧OOS37次失败、最新容量36.1667/天；75/25分资产融合旧OOS35次、最新39.5/天，同样回退V93。没有任何版本同时实现零五连错且40/天。因此这些结果只作审计，不能把短窗口的低失败结果当作未来保证。结果分别在 `results_v94/` 至 `results_v128/`。

V17/V18/V19/V20/V21/V22/V23/V24/V26/V27/V28/V29/V30/V31/V32/V34/V35/V36/V37/V38/V39/V40/V41/V42/V43/V44/V45/V46/V47/V48/V49/V50/V51/V52/V53/V54/V55/V56 的结果分别保存在对应的 `results_vXX/` 目录。其中 V20 的 `signal_audit_*_v20.csv`、V32 的 `signal_audit_*_v32.csv`、V35 的 `signal_audit_*_v35.csv` 和 V56 的 `signal_audit_selected_v56.csv` 逐个记录 OOS 初始信号的 `p_correct`、首次结果、路由周期、补仓次数、实际混合赔率和最坏累计暴露；V22 的风险元模型、V28 的收益强度模型、V29/V30 的状态过滤以及 V31 的1m跨资产特征也分别保留了阈值及 OOS 统计。V35/V38 的滚动起始版本曾是容量与恢复率最佳；V56 在其上加入只对初始 UP 或 BTCUSDT 60m 生效的方向条件趋势冲突翻转，validation 冻结后 OOS 初始信号约40.27/天、1475个完整 OOS 周期0个全错，恢复准确率100.000%。V39–V47测试风险、状态、模型复杂度、路线级风险和补仓候选池，V48–V51测试因果趋势翻转、联合条件、近期窗口和稀疏过滤，V52–V55测试第五笔反转/反向候选和路线形状；V56 是当前严格回测交付策略。V48同一搜索中的最佳OOS诊断曾为1个失败；V56 的方向条件规则已经在 validation 选择后冻结并单独审计。

V35–V42 另有一个重要市场前提：假设30m/60m事件合约可以每10分钟新开。如果实际产品只在固定30m/60m边界开盘，滚动版本的信号容量不能直接用于实盘，必须按真实上架时间重新回测。

当前严格口径的“最多5次”按初始下注1次 + 最多4次补仓 = 5次总尝试实现；任意一次正确计作“5次内命中”。该指标与真实正收益分开统计，等额下注 PnL 仅作无手续费、无滑点的风险对照。V20 若切换周期，会按每一笔实际合约赔率计算补仓金额。

信号日均数按独立初始信号统计，允许同一标的/周期出现重叠战役；报告同时给出强制单一活动战役时的信号容量审计。

链上增量检验的可复核文件：`binance_web3_onchain.py`、`onchain_features_v113.py`、`sequential_10m_onchain_probe_v113.py`、`sequential_10m_onchain_model_v114.py`；结果分别在 `results_v113/` 和 `results_v114/`。两轮均要求验证后段、旧 OOS 和最新独立窗口不变差，最终保留 V93 基线。Futures指标增量的 `binance_futures_metrics.py`、`sequential_10m_futures_metrics_v149.py`、`sequential_10m_metrics_residual_v150.py` 及 `results_v149/`、`results_v150/` 也按同一保护口径运行，但未替换 V93。资金费率探针由 `binance_funding_rate_v157.py` 和 `sequential_10m_funding_rate_v157.py` 生成，数据与结果在 `data_funding_rate_v157/`、`results_v157/`，按 exact symbol 和前5分钟 as-of 对齐，未替换 V93。跨周期补仓的 `sequential_10m_cross_horizon_retry_v156.py` 及 `results_v156/` 采用真实结算阻塞语义，最低门槛混合候选容量仍低于40/天，未替换 V93。V160 的市场共同方向探针由 `sequential_10m_market_model_v160.py` 生成，结果在 `results_v160/`，容量虽达标但五连错保护失败，未替换 V93。V161 的补仓-only 复核由 `sequential_10m_market_retry_v161.py` 生成，结果在 `results_v161/`；扩展前向窗口少1次五连错，但保守容量保护失败，未替换 V93。

V129 预先声明8条初始 UP/DOWN 门槛增量，只针对失败审计中观察到的方向差异做低维探针；validation 选择未改变的 V93 基线，方向门槛候选要么验证容量跌破40/天，要么旧OOS/最新窗口保护恶化，因此不替换 V93。结果见 `results_v129/REPORT_V129.md` 和 `results_v129/direction_threshold_frontier_v129.csv`。

V130--V132继续冻结V93初始信号，分别检验方向感知补仓候选、补仓无门控和首笔错误后的1--2个10m槽位短延迟；方向候选在容量约束下没有稳定改善，无门控使旧OOS失败增加，短延迟使validation容量低于40/天，全部回退V93。V133测试滞后命中率低时抬高初始门槛，validation虽选择一个自适应变体，但旧OOS容量降至38.65/天且失败增加到15次，保护失败，也回退V93。结果分别见 `results_v130/`、`results_v131/`、`results_v132/`、`results_v133/`。

V134改走固定小型时序模型：只用当前及过去11根已完成10m柱的23个预先声明特征，14天滚动训练一个小型1D CNN，并只测试预先声明的时序概率融合权重。validation选择精确的V93基线；时序融合在验证容量、旧OOS或最新窗口保护上均未形成稳定增量，实际仍回退V93。结果见 `results_v134/REPORT_V134.md` 和 `results_v134/temporal_cnn_frontier_v134.csv`。

V135--V140继续保持严格的验证双半段、旧OOS和最新独立窗口保护：V135测试按补仓序号的滞后基础命中率反转，V136测试按资产滞后命中率校正候选排序，V137测试资产×宽分数档的贝叶斯校准排序，V138测试资产×基础方向×补仓序号的条件反转，V139测试同一条件只作用于首单，V140测试HistGB/LGBM分歧时的补仓组件方向。六轮验证选择均未形成可稳健替换V93的候选；V138虽在最新短窗口观察到5次失败，但验证后半段为13次且未被选择，不能按最新窗口反向挑选。V139初始方向反转使旧OOS容量降至约38.57/天并增至19次失败；V140两类组件路由在旧OOS仍为14次、最新仍为6次。完整结果见 `results_v135/` 至 `results_v140/`，推荐仍为V93，不能宣称五笔内100%。

V141继续冻结V93的模型、门槛、同向门控、补仓方向和最多5笔状态机，只增加无标签滚动新颖度过滤；固定四个宽泛状态特征，并用资产自身过去窗口的10%/90%分位数判断是否跳过首单。验证选择的 `novelty_ge3_w288` 在旧OOS仍为14次五连错，最新独立窗口仍为6次，且旧OOS容量降至约39.62/天，因此保护失败并回退V93。该轮没有按失败样本反推阈值，完整结果见 `results_v141/REPORT_V141.md` 和 `results_v141/novelty_filter_frontier_v141.csv`。

V234--V236 的最新结论：独立因果模型改补仓方向会使旧OOS容量降至39.84/天并将失败升至16次；独立模型重排首笔资产在最早验证段低于控制项；V189的42项预声明候选完整稳定性复跑中，外层四段零五错候选数为0，当前仍保留 `any_after2_m0.06` 作为审计基线。详见 `results_v234/`、`results_v235/`、`results_v236/`。

V238 继续冻结 V189 的10m首单资格、资产路由和补仓状态机，只把严格因果的30m/60m预测作为10m首单方向确认器；9个预声明候选中早期验证选择 `both_agree_t058`，但留出窗口仍为5/9/12/6次五连错，且没有同时满足不劣、严格改善和零五错，故不升级。执行完整性校验为单槽一单、等待结算、最多5笔/4次补仓均通过。地址身份清单同步修正为：原生 BTC 无 EVM `0x` 合约地址；ETH 的 `0xEeee…` 只是目录 sentinel；WETH/WBTC 仅为代理。

V239继续冻结V189的首单、`any_after2/margin=0.06`补仓、单槽一单、等待结算和5次总尝试，只加入一个严格因果的状态自适应方向覆盖：按当前模型方向是否与已知 `ret_24` 方向一致分组，用同资产同状态的先前已结算命中率决定是否反向。预声明窗口为72/144根、最小36个历史样本和0.48/0.50门槛；最早验证选择控制项，未改变外层基线，四段基线五笔全错仍为5/9/12/5。该结果说明这类在线反向也没有稳定增量，未升级执行规则；代码和结果见 `probe_v239_adaptive_trend_state_v189.py`、`results_v239/REPORT_V239.md`。

V240 纠正链上资产映射后重跑低维排序：BTCUSDT 只使用明确标注的 Ethereum WBTC 代理，ETHUSDT 使用 Ethereum 原生 ETH；没有把 WETH 当作 ETHUSDT，也没有伪造原生 BTC 的 EVM 地址。早期验证选择控制项，链上排序没有通过外层保护，实际仍保留 V189；结果见 `probe_v240_identity_corrected_onchain_rank_v189.py`、`results_v240/REPORT_V240.md`。

V241 测试严格因果的历史战役状态风险排序：只在同槽已有两个 V189 合格候选时，根据此前已结算战役的状态条件五连错率排序资产，不删信号、不改变方向、不增加尝试。早期验证仍选择控制项，未通过外层保护，实际仍保留 V189；结果见 `probe_v241_online_state_risk_rank_v189.py`、`results_v241/REPORT_V241.md`。

V242 完整审计 V209 预先声明的 6^4=1296 个补仓方向动作组合，并把外推结果仅作为描述性上限，不用于选参。四个外推窗口中有54个组合保持初始信号日均至少40个，但容量合格且四段五连错全零的组合为0个；最早验证选出的 `previous/current/current/initial` 外推失败反而为4/15/15/5，劣于 V189 基线5/9/12/5。因此不升级执行规则，继续保留 V189；结果见 `probe_v242_finite_policy_outer_audit_v189.py`、`results_v242/REPORT_V242.md`。

V243/V244 做了未来标签诊断上界：仍保留单槽一单、等待结算和最多5次总尝试，但允许诊断选择器读取未来标签。若只允许沿用现有模型方向，最强资产选择上界在四个外推窗口仍有2/5/9/3和3/5/10/2次五连错；只有直接知道正确方向的不可部署上界才为零错。这说明剩余缺口主要在方向预测，不是继续细调BTC/ETH资产排序即可消除。结果见 `probe_v243_oracle_candidate_upper_bound_v189.py`、`probe_v244_relaxed_direction_upper_bound_v189.py` 和 `results_v243/`、`results_v244/`。

V245 只复核 `cross_return_diff_48` 初始翻转的有限方向/资产范围，早期验证选择 `eth_only`，但外推容量降至39.62/天且失败不劣守门失败，继续保留 V189。没有把该局部规则升级为执行规则；结果见 `probe_v245_initial_cross_scope_flip_v189.py`、`results_v245/REPORT_V245.md`。

地址下载器已修正：需要真实 `tokenContractAddress` 时默认使用 Ethereum WETH `0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2` 和 WBTC `0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599`；`0xEeee…` 只作为原生 ETH 目录 sentinel，原生 BTC 没有 EVM `0x` 地址。WETH/WBTC 数据只能标为 wrapped proxy，不能写成原生 ETH/BTC。

V246 只移除首单同向共识并抬高 BTC/ETH 分资产 `p_correct` 门槛；最早验证选择 0.54/0.54，但旧 OOS 容量降至35.84/天、近期五连错升至6次，所有预声明阈值组合都无法在四个外推窗口同时保持日均40，拒绝升级。V249 测试严格因果30m/60m单方向覆盖10m首单；最早验证选择60m/0.58，但旧OOS容量39.89/天、近期五连错7次且近期资金结果为负，外层保护失败，仍冻结 V189。详见 `results_v246/REPORT_V246.md`、`results_v249/REPORT_V249.md`。

V250 又做了严格因果的“14天/60天滚动专家切换”：只用当前时点之前已结算的同资产或全局命中率，在两个既有模型融合之间选择，不改变10m单槽一单、结算等待和5次总尝试。最早验证选择 `asset_roll14d_prior16`，但外层容量/五连错为 41.30/9、38.58/20、40.57/18、41.86/5，明显劣于 V189 的 42.40/5、42.47/9、40.05/12、41.86/5；外层保护失败，实际仍保留 V189。详见 `results_v250/REPORT_V250.md`。
