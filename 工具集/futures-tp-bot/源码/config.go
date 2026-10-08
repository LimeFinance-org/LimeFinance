package main

import (
	"bytes"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strings"
)

// 手开网格每档的最小百分比间距。网格档数按“总区间 ÷ 档数”限制，
// 这里只做配置约束，不参与手续费或成交后回补价格计算。
const manualGridMinSpacingPct = 0.3

const (
	manualGridReplenishNone  = "none"  // 成交后不回补，一次性减仓
	manualGridReplenishSame  = "same"  // 原价回补，循环网格
	manualGridReplenishStep  = "step"  // 下移/上移一格回补，赚取价差
	manualGridReplenishHedge = "hedge" // 双向下移一格回补（赚取价差）：多空两侧独立减仓/回补
)

// trimBOM 去掉 UTF-8 BOM（PowerShell 等工具写入的文件可能带，Go json 解析会失败）
func trimBOM(data []byte) []byte {
	return bytes.TrimPrefix(data, []byte{0xEF, 0xBB, 0xBF})
}

// Config 应用配置（config.json，与 exe 同目录）
type Config struct {
	APIKey                  string  `json:"apiKey"`
	APISecret               string  `json:"apiSecret"`
	Testnet                 bool    `json:"testnet"`
	Activation              float64 `json:"activationPercent"`       // [来回开平仓] 止盈激活幅度 %，默认 3
	Callback                float64 `json:"callbackPercent"`         // [来回开平仓] 追踪回撤比例 %，默认 0.5
	PollMs                  int     `json:"pollMs"`                  // 最新价检测间隔毫秒，默认 200（每秒5次）
	AutoReentry             bool    `json:"autoReentry"`             // 止盈后等待回调自动重开
	PnlLogSecs              int     `json:"pnlLogSeconds"`           // 持仓盈亏日志输出间隔秒
	ProtectionMode          string  `json:"protectionMode"`          // trailing / grid；hedge 仅兼容旧版顶层配置
	ManualGridRangePct      float64 `json:"manualGridRangePercent"`  // 手开网格总止盈区间
	ManualGridLevels        int     `json:"manualGridLevels"`        // 手开网格减仓档数
	ManualGridReplenish     bool    `json:"manualGridReplenish"`     // 兼容旧配置：网格成交后是否回补
	ManualGridReplenishMode string  `json:"manualGridReplenishMode"` // none / same / step / hedge
	ManualGridProfitExpand  bool    `json:"manualGridProfitExpand"`  // 双向下移一格回补：盈利后自动在网格外侧扩展多空限价单
	TSActivate              float64 `json:"tsActivatePercent"`       // 兼容旧版实时移动止盈配置（当前统一使用 Activation）
	TSCallback              float64 `json:"tsCallbackPercent"`       // 兼容旧版实时移动止盈配置（当前统一使用 Callback）
	TSStopLoss              float64 `json:"tsStopLossPercent"`       // 合并持仓保护的止损%，默认10

	// [实时移动止盈] BTC/ETH 可覆盖参数（默认值仍保持原行为）
	BTCETHActivate float64  `json:"btcEthActivatePercent"`
	BTCETHCallback float64  `json:"btcEthCallbackPercent"`
	BTCETHStopLoss float64  `json:"btcEthStopLossPercent"`
	TSFixedSymbols []string `json:"tsFixedSymbols"`

	// [针推送] K线异动反转监控
	TgBotToken            string  `json:"tgBotToken"`                // Telegram Bot Token（留空则只记日志不推送）
	TgChatID              int64   `json:"tgChatId"`                  // Telegram chat id
	TgThreadID            int64   `json:"tgThreadId"`                // Telegram 话题 id（0=不指定）
	NeedleAlertPct        float64 `json:"needleAlertPercent"`        // 异动阈值%，默认 10
	NeedleBTCETHAlertPct  float64 `json:"needleBtcEthAlertPercent"`  // BTC/ETH 专用异动阈值%，默认1
	NeedleBTCETHWindowMin int     `json:"needleBtcEthWindowMinutes"` // BTC/ETH 专用异动时间范围，默认3分钟
	NeedleVolRatio        float64 `json:"needleVolumeRatio"`         // 触发K线放量倍数，默认 2.2
	NeedleRetraceRatio    float64 `json:"needleRetraceRatio"`        // 最小回撤占异动比例，默认 0.75
	NeedleScanSecs        int     `json:"needleScanSeconds"`         // 扫描间隔秒，默认 60
	NeedleMinVol          float64 `json:"needleMin24hVolumeUsdt"`    // 24h交易额门槛 USDT，默认 9000万
	NeedleTrendBreakout   bool    `json:"needleTrendBreakout"`       // 启用趋势突破附加策略（仅空头）

	// [针推送] 策略细节参数，默认值来自原策略常量
	NeedleKlineLimit         int     `json:"needleKlineLimit"`
	NeedleImpulseLookback    int     `json:"needleImpulseLookback"`
	NeedleMinWickRatio       float64 `json:"needleMinWickRatio"`
	NeedleMaxClosePosition   float64 `json:"needleMaxClosePosition"`
	NeedleConfirmationBars   int     `json:"needleConfirmationBars"`
	NeedleMaxCandidateBars   int     `json:"needleMaxCandidateBars"`
	NeedleBreakInvalidPct    float64 `json:"needleBreakInvalidPercent"`
	NeedleCooldownSecs       int     `json:"needleCooldownSeconds"`
	NeedleMaxWorkers         int     `json:"needleMaxWorkers"`
	NeedleBacktestTargetPct  float64 `json:"needleBacktestTargetPercent"`
	NeedleHorizonMinutes     int     `json:"needleHorizonMinutes"`
	NeedleTrendKlineLimit    int     `json:"needleTrendKlineLimit"`
	NeedleTrendEmaFast       int     `json:"needleTrendEmaFast"`
	NeedleTrendEmaSlow       int     `json:"needleTrendEmaSlow"`
	NeedleTrendSlopeLookback int     `json:"needleTrendSlopeLookback"`
	NeedleTBLookback         int     `json:"needleTrendBreakoutLookback"`
	NeedleTBPct              float64 `json:"needleTrendBreakoutPercent"`
	NeedleTBVolWindow        int     `json:"needleTrendBreakoutVolumeWindow"`
	NeedleTBMinVolRatio      float64 `json:"needleTrendBreakoutMinVolumeRatio"`
	NeedleTBMinAtrPct        float64 `json:"needleTrendBreakoutMinAtrPercent"`
	NeedleTBMaxExtension     float64 `json:"needleTrendBreakoutMaxExtensionPercent"`
	NeedleTBCooldownSecs     int     `json:"needleTrendBreakoutCooldownSeconds"`

	// [单币网格] 有界双向网格。默认只允许仿真，实盘必须在 GUI 中显式切换。
	GridSymbol                       string    `json:"gridSymbol"`
	GridLive                         bool      `json:"gridLive"`
	GridAddMode                      string    `json:"gridAddMode"`                       // auto / rebalance / reversal / trend
	GridOrderMode                    string    `json:"gridOrderMode"`                     // quantity / quote
	GridOrderValue                   float64   `json:"gridOrderValue"`                    // 数量或 USDT 金额
	GridPreferredFills               int       `json:"gridPreferredFills"`                // 在此多空合计单数检查是否净盈利，默认6
	GridMaxFills                     int       `json:"gridMaxFills"`                      // 多空合计绝对单数上限，含初始多空；上限10，默认10
	GridRequireProfitByPreferred     bool      `json:"gridRequireProfitByPreferredFills"` // 达到检查单数未转正时停止继续补仓
	GridSpacingPct                   float64   `json:"gridSpacingPercent"`                // 每层间隔
	GridPairTargetPct                float64   `json:"gridPairTargetPercent"`             // 双边合计目标（按初始名义价值）
	GridMaxLossPct                   float64   `json:"gridMaxLossPercent"`                // 双边合计最大亏损（按初始名义价值）
	GridUnprofitableExitMode         string    `json:"gridUnprofitableExitMode"`          // protect / wait_profit；亏损或超时后的处理
	GridMaxSideRatio                 float64   `json:"gridMaxSideRatio"`                  // 任一侧相对另一侧的最大仓量比
	GridRebalanceFraction            float64   `json:"gridRebalanceFraction"`             // 双向再平衡每步调整量，占基础单量的比例
	GridCycleTimeoutMin              int       `json:"gridCycleTimeoutMinutes"`
	GridInitialFillTimeoutSecs       int       `json:"gridInitialFillTimeoutSeconds"` // 初始多空同时挂单后等待完整配对成交的最长秒数
	GridCooldownSecs                 int       `json:"gridCooldownSeconds"`
	GridLossCooldownSecs             int       `json:"gridLossCooldownSeconds"`           // 止损/超时后冷却，避免在同一单边行情中立即重开
	GridLossRearmRequired            bool      `json:"gridLossRearmRequired"`             // 风险退出后需先观察到入场条件失效，再允许新周期
	GridLossRearmBars                int       `json:"gridLossRearmBars"`                 // 入场条件连续失效多少根1m K线后才重新武装
	GridEntryLookbackMin             int       `json:"gridEntryLookbackMinutes"`          // 入场前检查的 1m 趋势窗口
	GridEntryMinMovePct              float64   `json:"gridEntryMinMovePercent"`           // 趋势型入场的最小窗口涨跌
	GridEntryMaxMovePct              float64   `json:"gridEntryMaxMovePercent"`           // 窗口内绝对涨跌超过则不新开周期
	GridEntryEfficiency              float64   `json:"gridEntryEfficiencyMin"`            // 趋势最小/回撤最大方向效率 [0,1]
	GridEntryMinPathPct              float64   `json:"gridEntryMinPathPercent"`           // 入场前窗口累计波动下限，过滤手续费无法覆盖的死盘
	GridEntryMaxPathPct              float64   `json:"gridEntryMaxPathPercent"`           // 入场前窗口累计波动上限，过滤异常扩张行情
	GridEntryEdgeMinPct              float64   `json:"gridEntryEdgeMinPercent"`           // 当前价距前窗口高低边缘的最小占比，0 关闭
	GridEntryEdgeMaxPct              float64   `json:"gridEntryEdgeMaxPercent"`           // 当前价距前窗口高低边缘的最大占比，0 关闭
	GridEntryMinTurns                int       `json:"gridEntryMinTurns"`                 // 入场窗口至少发生的方向反转次数，0 关闭
	GridOpenFeePct                   float64   `json:"gridOpenFeePercent"`                // 开仓手续费估算
	GridCloseFeePct                  float64   `json:"gridCloseFeePercent"`               // 平仓手续费估算
	GridEconomicMinEdgePct           float64   `json:"gridEconomicMinEdgePercent"`        // 理论闭环扣费后的最低净边际
	GridSlippagePct                  float64   `json:"gridSlippagePercent"`               // 兼容旧配置，网格现按限价成交固定为 0
	GridDataDir                      string    `json:"gridDataDir"`                       // 1m CSV 根目录，可为空用相对默认路径
	GridSpacingCandidates            []float64 `json:"gridSpacingCandidates"`             // 回测候选间隔
	GridTargetCandidates             []float64 `json:"gridTargetCandidates"`              // 回测候选目标
	GridOrderMultipliers             []float64 `json:"gridOrderMultipliers"`              // 固定金额模式的候选倍率
	GridReversalMaxCandidates        []float64 `json:"gridReversalMaxCandidates"`         // 回撤型入场最大窗口涨跌候选
	GridReversalMinCandidates        []float64 `json:"gridReversalMinCandidates"`         // 回撤型入场最小窗口涨跌候选
	GridReversalEfficiencyCandidates []float64 `json:"gridReversalEfficiencyCandidates"`  // 回撤型入场最大方向效率候选
	GridRebalanceFractionCandidates  []float64 `json:"gridRebalanceFractionCandidates"`   // 双向再平衡每步比例候选
	GridTrendMinCandidates           []float64 `json:"gridTrendMinCandidates"`            // 趋势型入场最小窗口涨跌候选
	GridTrendMaxCandidates           []float64 `json:"gridTrendMaxCandidates"`            // 趋势型入场最大窗口涨跌候选
	GridTrendEfficiencyCandidates    []float64 `json:"gridTrendEfficiencyCandidates"`     // 趋势型方向效率候选
	GridEntryMinPathCandidates       []float64 `json:"gridEntryMinPathCandidates"`        // 入场前累计波动下限候选
	GridEntryMaxPathCandidates       []float64 `json:"gridEntryMaxPathCandidates"`        // 入场前累计波动上限候选，0 关闭
	GridEntryEdgeMinCandidates       []float64 `json:"gridEntryEdgeMinCandidates"`        // 入场前价格边缘最小占比候选，0 关闭
	GridEntryEdgeCandidates          []float64 `json:"gridEntryEdgeCandidates"`           // 入场前价格边缘占比候选，0 关闭
	GridEntryMinTurnCandidates       []int     `json:"gridEntryMinTurnCandidates"`        // 入场窗口方向反转次数候选，0 关闭
	GridBacktestKeep                 int       `json:"gridBacktestKeep"`                  // 训练集后进入验证集的候选数
	GridBacktestMaxRebalancesPerBar  int       `json:"gridBacktestMaxRebalancesPerBar"`   // 1m回测每根K线最多完成的再平衡配对数
	GridWalkForwardWindows           int       `json:"gridWalkForwardWindows"`            // 前80%数据的连续向前验证窗口数
	GridWalkForwardMinPositive       int       `json:"gridWalkForwardMinPositive"`        // 至少为正的窗口数
	GridWalkForwardMinCycles         int       `json:"gridWalkForwardMinCyclesPerWindow"` // 每个向前窗口的最少周期样本
	GridSafetyMinWinRatePct          float64   `json:"gridSafetyMinWinRatePercent"`       // 实盘检查通过率门槛
	GridSafetyMinChecks              int       `json:"gridSafetyMinChecks"`               // 实盘盈利检查最少样本数
	GridSafetyRequirePositiveRounds  bool      `json:"gridSafetyRequirePositiveRounds"`   // 实盘是否要求历史每一轮都净盈利
	GridPositionCheckSecs            int       `json:"gridPositionCheckSeconds"`          // 实盘持仓对账间隔
}

func DefaultConfig() *Config {
	return &Config{
		Activation:         3,
		Callback:           0.5,
		PollMs:             200,
		AutoReentry:        true,
		PnlLogSecs:         30,
		ProtectionMode:     "grid",
		ManualGridRangePct: 5,
		ManualGridLevels:   10,
		// 新安装默认使用双向下移一格回补；已有配置仍按用户保存的模式加载，
		// 不会在升级时擅自改写为双向模式。
		ManualGridReplenish:              true,
		ManualGridReplenishMode:          manualGridReplenishHedge,
		ManualGridProfitExpand:           false,
		TSActivate:                       3,
		TSCallback:                       1,
		TSStopLoss:                       10,
		BTCETHActivate:                   0.5,
		BTCETHCallback:                   0.1,
		BTCETHStopLoss:                   1,
		TSFixedSymbols:                   []string{"BTCUSDT", "ETHUSDT"},
		NeedleAlertPct:                   10,
		NeedleBTCETHAlertPct:             1,
		NeedleBTCETHWindowMin:            3,
		NeedleVolRatio:                   2.2,
		NeedleRetraceRatio:               0.75,
		NeedleScanSecs:                   60,
		NeedleMinVol:                     90000000,
		NeedleTrendBreakout:              true,
		NeedleKlineLimit:                 65,
		NeedleImpulseLookback:            10,
		NeedleMinWickRatio:               0.35,
		NeedleMaxClosePosition:           0.65,
		NeedleConfirmationBars:           2,
		NeedleMaxCandidateBars:           30,
		NeedleBreakInvalidPct:            0.30,
		NeedleCooldownSecs:               600,
		NeedleMaxWorkers:                 20,
		NeedleBacktestTargetPct:          5,
		NeedleHorizonMinutes:             240,
		NeedleTrendKlineLimit:            30,
		NeedleTrendEmaFast:               9,
		NeedleTrendEmaSlow:               21,
		NeedleTrendSlopeLookback:         3,
		NeedleTBLookback:                 60,
		NeedleTBPct:                      1,
		NeedleTBVolWindow:                20,
		NeedleTBMinVolRatio:              6,
		NeedleTBMinAtrPct:                2,
		NeedleTBMaxExtension:             8,
		NeedleTBCooldownSecs:             3600,
		GridSymbol:                       "LSKUSDT",
		GridAddMode:                      "auto",
		GridOrderMode:                    "quote",
		GridOrderValue:                   20,
		GridPreferredFills:               6,
		GridMaxFills:                     10,
		GridRequireProfitByPreferred:     true,
		GridSpacingPct:                   1.50,
		GridPairTargetPct:                0.12,
		GridMaxLossPct:                   1.20,
		GridUnprofitableExitMode:         "protect",
		GridMaxSideRatio:                 6,
		GridRebalanceFraction:            0.50,
		GridCycleTimeoutMin:              30,
		GridInitialFillTimeoutSecs:       15,
		GridCooldownSecs:                 10,
		GridLossCooldownSecs:             600,
		GridLossRearmRequired:            true,
		GridLossRearmBars:                10,
		GridEntryLookbackMin:             10,
		GridEntryMinMovePct:              0,
		GridEntryMaxMovePct:              0.80,
		GridEntryEfficiency:              0,
		GridEntryMinPathPct:              1.2,
		GridEntryMaxPathPct:              0,
		GridEntryEdgeMinPct:              0,
		GridEntryEdgeMaxPct:              0,
		GridEntryMinTurns:                0,
		GridOpenFeePct:                   0.10,
		GridCloseFeePct:                  0.10,
		GridEconomicMinEdgePct:           0.05,
		GridSlippagePct:                  0,
		GridDataDir:                      "..\\..\\kline_6mos",
		GridSpacingCandidates:            []float64{0.35, 0.50, 0.80, 1.20, 1.50, 2.00},
		GridTargetCandidates:             []float64{0.08, 0.12, 0.18},
		GridOrderMultipliers:             []float64{0.5, 1, 2},
		GridReversalMaxCandidates:        []float64{0.4, 0.8, 1.2},
		GridReversalMinCandidates:        []float64{0, 0.4, 0.8, 1.2},
		GridReversalEfficiencyCandidates: []float64{0.3, 0.5, 0.7},
		// 覆盖“小步多次”和“大步少次”两类有限方案；最终仍需
		// 通过未见测试、向前窗口和每轮净盈利安全门，不能只看训练分数。
		GridRebalanceFractionCandidates: []float64{0.25, 0.35, 0.50, 0.65, 0.70},
		GridTrendMinCandidates:          []float64{1, 1.5, 2},
		GridTrendMaxCandidates:          []float64{10},
		GridTrendEfficiencyCandidates:   []float64{0.6, 0.8},
		GridEntryMinPathCandidates:      []float64{0.8, 1.2, 2.0},
		GridEntryMaxPathCandidates:      []float64{0, 4, 6},
		GridEntryEdgeMinCandidates:      []float64{0},
		// 双向再平衡优先在过去区间边缘附近入场；0 保留无边缘过滤基准，
		// 其余候选用有限集合控制多重试验，最终仍必须通过未见测试和每轮净盈利门。
		GridEntryEdgeCandidates:         []float64{0, 10, 20},
		GridEntryMinTurnCandidates:      []int{0},
		GridBacktestKeep:                32,
		GridBacktestMaxRebalancesPerBar: 1,
		GridWalkForwardWindows:          4,
		GridWalkForwardMinPositive:      3,
		GridWalkForwardMinCycles:        3,
		GridSafetyMinWinRatePct:         80,
		GridSafetyMinChecks:             20,
		GridSafetyRequirePositiveRounds: true,
		GridPositionCheckSecs:           2,
	}
}

// exeDir 取 exe 所在目录（用于存放 config.json / state.json）
func exeDir() string {
	if p, err := os.Executable(); err == nil {
		return filepath.Dir(p)
	}
	d, _ := os.Getwd()
	return d
}

// LoadConfig 读取配置，不存在则生成默认配置文件
func LoadConfig() *Config {
	cfg := DefaultConfig()
	path := filepath.Join(exeDir(), "config.json")
	if data, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(trimBOM(data), cfg)
	}
	// 兜底校验
	normalizeConfig(cfg)
	if _, err := os.Stat(path); os.IsNotExist(err) {
		// 首次运行自动生成可编辑配置；不会再把凭据写入源码默认值。
		_ = SaveConfig(cfg)
	}
	return cfg
}

// normalizeConfig 校验并归一化所有用户可配置参数。
// GUI 保存和启动加载共用，避免写入非法参数。
func normalizeConfig(cfg *Config) {
	if cfg.Activation <= 0 || cfg.Activation > 10 {
		cfg.Activation = 3
	}
	if cfg.Callback <= 0 || cfg.Callback > 5 {
		cfg.Callback = 0.5
	}
	// 币安合约追踪止盈回调率必须为 0.1 的倍数，限制在 0.1~5
	cb := float64(int(cfg.Callback*10+0.5)) / 10
	if cb < 0.1 {
		cb = 0.1
	}
	if cb > 5 {
		cb = 5
	}
	cfg.Callback = cb
	// 轮询频率不再开放给界面配置，统一固定为默认 200ms。
	cfg.PollMs = 200
	if cfg.PnlLogSecs < 5 {
		cfg.PnlLogSecs = 30
	}
	if cfg.ProtectionMode != "trailing" && cfg.ProtectionMode != "grid" && cfg.ProtectionMode != "hedge" {
		cfg.ProtectionMode = "grid"
	}
	if cfg.ManualGridRangePct <= 0 || cfg.ManualGridRangePct > 100 {
		cfg.ManualGridRangePct = 5
	}
	if cfg.ManualGridRangePct < manualGridMinSpacingPct {
		cfg.ManualGridRangePct = manualGridMinSpacingPct
	}
	if cfg.ManualGridLevels < 1 || cfg.ManualGridLevels > 50 {
		cfg.ManualGridLevels = 10
	}
	if maxLevels := maxManualGridLevels(cfg.ManualGridRangePct); cfg.ManualGridLevels > maxLevels {
		cfg.ManualGridLevels = maxLevels
	}
	cfg.ManualGridReplenishMode = manualGridReplenishMode(cfg)
	cfg.ManualGridReplenish = cfg.ManualGridReplenishMode != manualGridReplenishNone
	// [实时移动止盈] 参数校验
	if cfg.TSActivate <= 0 || cfg.TSActivate > 20 {
		cfg.TSActivate = 3
	}
	if cfg.TSCallback <= 0 || cfg.TSCallback > 5 {
		cfg.TSCallback = 1
	}
	tcb := float64(int(cfg.TSCallback*10+0.5)) / 10
	if tcb < 0.1 {
		tcb = 0.1
	}
	if tcb > 5 {
		tcb = 5
	}
	cfg.TSCallback = tcb
	if cfg.TSStopLoss < 0 || cfg.TSStopLoss > 50 {
		cfg.TSStopLoss = 10
	}
	if cfg.BTCETHActivate <= 0 || cfg.BTCETHActivate > 20 {
		cfg.BTCETHActivate = 0.5
	}
	if cfg.BTCETHCallback <= 0 || cfg.BTCETHCallback > 5 {
		cfg.BTCETHCallback = 0.1
	}
	cfg.BTCETHCallback = clampCallback(cfg.BTCETHCallback)
	if cfg.BTCETHStopLoss < 0 || cfg.BTCETHStopLoss > 50 {
		cfg.BTCETHStopLoss = 1
	}
	// [针推送] 参数校验
	if cfg.NeedleAlertPct <= 0 || cfg.NeedleAlertPct > 50 {
		cfg.NeedleAlertPct = 10
	}
	if cfg.NeedleBTCETHAlertPct <= 0 || cfg.NeedleBTCETHAlertPct > 50 {
		// 旧版配置没有该字段时，使用 BTC/ETH 专用默认值1%。
		cfg.NeedleBTCETHAlertPct = 1
	}
	if cfg.NeedleVolRatio <= 0 || cfg.NeedleVolRatio > 20 {
		cfg.NeedleVolRatio = 2.2
	}
	if cfg.NeedleRetraceRatio <= 0 || cfg.NeedleRetraceRatio > 1 {
		cfg.NeedleRetraceRatio = 0.75
	}
	if cfg.NeedleScanSecs < 10 || cfg.NeedleScanSecs > 600 {
		cfg.NeedleScanSecs = 60
	}
	if cfg.NeedleMinVol < 0 {
		cfg.NeedleMinVol = 90000000
	}
	if cfg.NeedleKlineLimit < 20 || cfg.NeedleKlineLimit > 500 {
		cfg.NeedleKlineLimit = 65
	}
	if cfg.NeedleBTCETHWindowMin < 1 || cfg.NeedleBTCETHWindowMin >= cfg.NeedleKlineLimit-1 {
		cfg.NeedleBTCETHWindowMin = 3
	}
	if cfg.NeedleImpulseLookback < 3 || cfg.NeedleImpulseLookback >= cfg.NeedleKlineLimit-1 {
		cfg.NeedleImpulseLookback = 10
	}
	if cfg.NeedleMinWickRatio <= 0 || cfg.NeedleMinWickRatio >= 1 {
		cfg.NeedleMinWickRatio = 0.35
	}
	if cfg.NeedleMaxClosePosition <= 0 || cfg.NeedleMaxClosePosition >= 1 {
		cfg.NeedleMaxClosePosition = 0.65
	}
	if cfg.NeedleConfirmationBars < 1 || cfg.NeedleConfirmationBars > 10 {
		cfg.NeedleConfirmationBars = 2
	}
	if cfg.NeedleMaxCandidateBars < cfg.NeedleConfirmationBars || cfg.NeedleMaxCandidateBars > 500 {
		cfg.NeedleMaxCandidateBars = 30
	}
	if cfg.NeedleBreakInvalidPct <= 0 || cfg.NeedleBreakInvalidPct > 20 {
		cfg.NeedleBreakInvalidPct = 0.30
	}
	if cfg.NeedleCooldownSecs < 0 || cfg.NeedleCooldownSecs > 86400 {
		cfg.NeedleCooldownSecs = 600
	}
	if cfg.NeedleMaxWorkers < 1 || cfg.NeedleMaxWorkers > 100 {
		cfg.NeedleMaxWorkers = 20
	}
	if cfg.NeedleBacktestTargetPct <= 0 || cfg.NeedleBacktestTargetPct > 100 {
		cfg.NeedleBacktestTargetPct = 5
	}
	if cfg.NeedleHorizonMinutes < 1 || cfg.NeedleHorizonMinutes > 7*24*60 {
		cfg.NeedleHorizonMinutes = 240
	}
	if cfg.NeedleTrendEmaFast < 2 || cfg.NeedleTrendEmaFast > cfg.NeedleTrendEmaSlow {
		cfg.NeedleTrendEmaFast = 9
	}
	if cfg.NeedleTrendEmaSlow < cfg.NeedleTrendEmaFast || cfg.NeedleTrendEmaSlow > 200 {
		cfg.NeedleTrendEmaSlow = 21
	}
	if cfg.NeedleTrendKlineLimit < cfg.NeedleTrendEmaSlow+cfg.NeedleTrendSlopeLookback || cfg.NeedleTrendKlineLimit > 500 {
		cfg.NeedleTrendKlineLimit = 30
	}
	if cfg.NeedleTrendSlopeLookback < 1 || cfg.NeedleTrendSlopeLookback >= cfg.NeedleTrendKlineLimit {
		cfg.NeedleTrendSlopeLookback = 3
	}
	if cfg.NeedleTBLookback < 5 || cfg.NeedleTBLookback >= cfg.NeedleKlineLimit-1 {
		cfg.NeedleTBLookback = 60
	}
	if cfg.NeedleTBPct <= 0 || cfg.NeedleTBPct > 50 {
		cfg.NeedleTBPct = 1
	}
	if cfg.NeedleTBVolWindow < 3 || cfg.NeedleTBVolWindow >= cfg.NeedleKlineLimit-1 {
		cfg.NeedleTBVolWindow = 20
	}
	if cfg.NeedleTBMinVolRatio <= 0 || cfg.NeedleTBMinVolRatio > 100 {
		cfg.NeedleTBMinVolRatio = 6
	}
	if cfg.NeedleTBMinAtrPct <= 0 || cfg.NeedleTBMinAtrPct > 100 {
		cfg.NeedleTBMinAtrPct = 2
	}
	if cfg.NeedleTBMaxExtension <= 0 || cfg.NeedleTBMaxExtension > 100 {
		cfg.NeedleTBMaxExtension = 8
	}
	if cfg.NeedleTBCooldownSecs < 0 || cfg.NeedleTBCooldownSecs > 7*24*3600 {
		cfg.NeedleTBCooldownSecs = 3600
	}
	// [单币网格] 多空合计检查单数必须由程序兜底，避免配置误填后无限补仓。
	cfg.GridSymbol = strings.ToUpper(strings.TrimSpace(cfg.GridSymbol))
	if cfg.GridAddMode != "auto" && cfg.GridAddMode != "rebalance" && cfg.GridAddMode != "reversal" && cfg.GridAddMode != "trend" {
		cfg.GridAddMode = "auto"
	}
	if cfg.GridOrderMode != "quantity" && cfg.GridOrderMode != "quote" {
		cfg.GridOrderMode = "quote"
	}
	if cfg.GridOrderValue <= 0 || cfg.GridOrderValue > 1000000 {
		cfg.GridOrderValue = 20
	}
	if cfg.GridMaxFills < 2 || cfg.GridMaxFills > 10 {
		cfg.GridMaxFills = 10
	}
	if cfg.GridMaxFills%2 != 0 {
		cfg.GridMaxFills--
	}
	if cfg.GridPreferredFills < 2 || cfg.GridPreferredFills > cfg.GridMaxFills {
		cfg.GridPreferredFills = 6
		if cfg.GridPreferredFills > cfg.GridMaxFills {
			cfg.GridPreferredFills = cfg.GridMaxFills
		}
	}
	// 用户要求网格间隔略大于 0.3%，拒绝过密配置，避免手续费和噪声吞噬收益。
	if cfg.GridSpacingPct < 0.30 || cfg.GridSpacingPct > 10 {
		cfg.GridSpacingPct = 1.50
	}
	if cfg.GridPairTargetPct <= 0 || cfg.GridPairTargetPct > 20 {
		cfg.GridPairTargetPct = 0.12
	}
	if cfg.GridMaxLossPct <= 0 || cfg.GridMaxLossPct > 50 {
		cfg.GridMaxLossPct = 1.20
	}
	cfg.GridUnprofitableExitMode = gridUnprofitableExitMode(cfg.GridUnprofitableExitMode)
	if cfg.GridMaxSideRatio < 1 || cfg.GridMaxSideRatio > 100 {
		cfg.GridMaxSideRatio = 6
	}
	if cfg.GridRebalanceFraction <= 0 || cfg.GridRebalanceFraction > 1 {
		cfg.GridRebalanceFraction = 0.50
	}
	if cfg.GridCycleTimeoutMin < 1 || cfg.GridCycleTimeoutMin > 24*60 {
		cfg.GridCycleTimeoutMin = 30
	}
	if cfg.GridInitialFillTimeoutSecs < 2 || cfg.GridInitialFillTimeoutSecs > 300 {
		cfg.GridInitialFillTimeoutSecs = 15
	}
	if cfg.GridCooldownSecs < 0 || cfg.GridCooldownSecs > 3600 {
		cfg.GridCooldownSecs = 10
	}
	if cfg.GridLossCooldownSecs < 0 || cfg.GridLossCooldownSecs > 24*3600 {
		cfg.GridLossCooldownSecs = 600
	}
	if cfg.GridLossRearmBars < 1 || cfg.GridLossRearmBars > 240 {
		cfg.GridLossRearmBars = 10
	}
	if cfg.GridEntryLookbackMin < 2 || cfg.GridEntryLookbackMin > 240 {
		cfg.GridEntryLookbackMin = 10
	}
	if cfg.GridEntryMinMovePct < 0 || cfg.GridEntryMinMovePct > 20 {
		cfg.GridEntryMinMovePct = 0
	}
	if cfg.GridEntryMaxMovePct <= 0 || cfg.GridEntryMaxMovePct > 20 {
		cfg.GridEntryMaxMovePct = 0.80
	}
	if cfg.GridEntryEfficiency < 0 || cfg.GridEntryEfficiency > 1 {
		cfg.GridEntryEfficiency = 0
	}
	if cfg.GridEntryMinPathPct < 0 || cfg.GridEntryMinPathPct > 50 {
		cfg.GridEntryMinPathPct = 1.2
	}
	if cfg.GridEntryMaxPathPct < 0 || cfg.GridEntryMaxPathPct > 100 {
		cfg.GridEntryMaxPathPct = 0
	}
	if cfg.GridEntryEdgeMinPct < 0 || cfg.GridEntryEdgeMinPct > 50 {
		cfg.GridEntryEdgeMinPct = 0
	}
	if cfg.GridEntryEdgeMaxPct < 0 || cfg.GridEntryEdgeMaxPct > 50 {
		cfg.GridEntryEdgeMaxPct = 0
	}
	if cfg.GridEntryMinTurns < 0 || cfg.GridEntryMinTurns > 100 {
		cfg.GridEntryMinTurns = 0
	}
	if cfg.GridOpenFeePct < 0 || cfg.GridOpenFeePct > 2 {
		cfg.GridOpenFeePct = 0.10
	}
	if cfg.GridCloseFeePct < 0 || cfg.GridCloseFeePct > 2 {
		cfg.GridCloseFeePct = 0.10
	}
	if cfg.GridEconomicMinEdgePct < 0 || cfg.GridEconomicMinEdgePct > 5 {
		cfg.GridEconomicMinEdgePct = 0.05
	}
	// 网格成交模型使用限价单，不再把滑点写入回测或实盘计算。
	cfg.GridSlippagePct = 0
	cfg.GridSpacingCandidates = normalizeGridCandidates(cfg.GridSpacingCandidates, []float64{0.35, 0.50, 0.80, 1.20, 1.50, 2.00}, 0.30, 10)
	cfg.GridTargetCandidates = normalizeGridCandidates(cfg.GridTargetCandidates, []float64{0.08, 0.12, 0.18}, 0.01, 20)
	cfg.GridOrderMultipliers = normalizeGridCandidates(cfg.GridOrderMultipliers, []float64{0.5, 1, 2}, 0.01, 10)
	cfg.GridReversalMaxCandidates = normalizeGridCandidates(cfg.GridReversalMaxCandidates, []float64{0.4, 0.8, 1.2}, 0.01, 20)
	cfg.GridReversalMinCandidates = normalizeGridCandidates(cfg.GridReversalMinCandidates, []float64{0, 0.4, 0.8, 1.2}, 0, 20)
	cfg.GridReversalEfficiencyCandidates = normalizeGridCandidates(cfg.GridReversalEfficiencyCandidates, []float64{0.3, 0.5, 0.7}, 0.01, 1)
	cfg.GridRebalanceFractionCandidates = normalizeGridCandidates(cfg.GridRebalanceFractionCandidates, []float64{0.25, 0.35, 0.50, 0.65, 0.70}, 0.01, 1)
	cfg.GridTrendMinCandidates = normalizeGridCandidates(cfg.GridTrendMinCandidates, []float64{1, 1.5, 2}, 0, 20)
	cfg.GridTrendMaxCandidates = normalizeGridCandidates(cfg.GridTrendMaxCandidates, []float64{10}, 0.01, 50)
	cfg.GridTrendEfficiencyCandidates = normalizeGridCandidates(cfg.GridTrendEfficiencyCandidates, []float64{0.6, 0.8}, 0, 1)
	cfg.GridEntryMinPathCandidates = normalizeGridCandidates(cfg.GridEntryMinPathCandidates, []float64{0.8, 1.2, 2.0}, 0, 50)
	cfg.GridEntryMaxPathCandidates = normalizeGridCandidates(cfg.GridEntryMaxPathCandidates, []float64{0, 4, 6}, 0, 100)
	cfg.GridEntryEdgeMinCandidates = normalizeGridCandidates(cfg.GridEntryEdgeMinCandidates, []float64{0}, 0, 50)
	cfg.GridEntryEdgeCandidates = normalizeGridCandidates(cfg.GridEntryEdgeCandidates, []float64{0, 10, 20}, 0, 50)
	cfg.GridEntryMinTurnCandidates = normalizeGridIntCandidates(cfg.GridEntryMinTurnCandidates, []int{0}, 0, 100)
	if cfg.GridBacktestKeep < 1 || cfg.GridBacktestKeep > 64 {
		cfg.GridBacktestKeep = 32
	}
	if cfg.GridBacktestMaxRebalancesPerBar < 1 || cfg.GridBacktestMaxRebalancesPerBar > 4 {
		cfg.GridBacktestMaxRebalancesPerBar = 1
	}
	if cfg.GridWalkForwardWindows < 2 || cfg.GridWalkForwardWindows > 8 {
		cfg.GridWalkForwardWindows = 4
	}
	if cfg.GridWalkForwardMinPositive < 1 || cfg.GridWalkForwardMinPositive > cfg.GridWalkForwardWindows {
		cfg.GridWalkForwardMinPositive = 3
		if cfg.GridWalkForwardMinPositive > cfg.GridWalkForwardWindows {
			cfg.GridWalkForwardMinPositive = cfg.GridWalkForwardWindows
		}
	}
	if cfg.GridWalkForwardMinCycles < 1 || cfg.GridWalkForwardMinCycles > 100 {
		cfg.GridWalkForwardMinCycles = 3
	}
	if cfg.GridSafetyMinWinRatePct <= 0 || cfg.GridSafetyMinWinRatePct > 100 {
		cfg.GridSafetyMinWinRatePct = 80
	}
	if cfg.GridSafetyMinChecks < 5 || cfg.GridSafetyMinChecks > 10000 {
		cfg.GridSafetyMinChecks = 20
	}
	if cfg.GridPositionCheckSecs < 1 || cfg.GridPositionCheckSecs > 60 {
		cfg.GridPositionCheckSecs = 2
	}
}

func maxManualGridLevels(rangePct float64) int {
	maxLevels := int(math.Floor(rangePct/manualGridMinSpacingPct + 1e-9))
	if maxLevels < 1 {
		maxLevels = 1
	}
	if maxLevels > 50 {
		maxLevels = 50
	}
	return maxLevels
}

// manualGridReplenishMode 统一新旧配置：旧版只有 bool，true 等价于原价循环回补。
func manualGridReplenishMode(cfg *Config) string {
	mode := strings.ToLower(strings.TrimSpace(cfg.ManualGridReplenishMode))
	switch mode {
	case manualGridReplenishNone, "off", "disabled":
		return manualGridReplenishNone
	case manualGridReplenishSame, "cycle", "loop", "same_price":
		return manualGridReplenishSame
	case manualGridReplenishStep, "offset", "spread", "next":
		return manualGridReplenishStep
	case manualGridReplenishHedge, "bidirectional", "double", "dual":
		return manualGridReplenishHedge
	case "":
		// 兼容旧版把“双向下移一格回补（赚取价差）”存为顶层 protectionMode=hedge 的配置。
		if strings.EqualFold(strings.TrimSpace(cfg.ProtectionMode), "hedge") {
			return manualGridReplenishHedge
		}
		if cfg.ManualGridReplenish {
			return manualGridReplenishSame
		}
		return manualGridReplenishNone
	default:
		if cfg.ManualGridReplenish {
			return manualGridReplenishSame
		}
		return manualGridReplenishNone
	}
}

func manualGridReplenishName(cfg *Config) string {
	switch manualGridReplenishMode(cfg) {
	case manualGridReplenishSame:
		return "同价回补（循环网格）"
	case manualGridReplenishStep:
		return "下移一格回补（赚取价差）"
	case manualGridReplenishHedge:
		return "双向下移一格回补（赚取价差）"
	default:
		return "不回补（一次性减仓）"
	}
}

// gridUnprofitableExitMode 把“只等净盈利”做成显式可选模式。默认仍是
// protect：止损/超时保护性平仓；wait_profit 只冻结新增敞口并等待本轮
// 净值转正，若数据结束仍未转正必须记为未完成，不能当成盈利周期。
func gridUnprofitableExitMode(mode string) string {
	switch strings.ToLower(strings.TrimSpace(mode)) {
	case "wait_profit", "hold", "profit_only":
		return "wait_profit"
	default:
		return "protect"
	}
}

func normalizeGridCandidates(values, fallback []float64, min, max float64) []float64 {
	out := make([]float64, 0, len(values))
	for _, value := range values {
		if value < min || value > max {
			continue
		}
		duplicate := false
		for _, existing := range out {
			if math.Abs(existing-value) < 1e-9 {
				duplicate = true
				break
			}
		}
		if !duplicate {
			out = append(out, value)
		}
	}
	if len(out) == 0 {
		return append([]float64(nil), fallback...)
	}
	return out
}

func normalizeGridIntCandidates(values, fallback []int, min, max int) []int {
	out := make([]int, 0, len(values))
	for _, value := range values {
		if value < min || value > max {
			continue
		}
		duplicate := false
		for _, existing := range out {
			if existing == value {
				duplicate = true
				break
			}
		}
		if !duplicate {
			out = append(out, value)
		}
	}
	if len(out) == 0 {
		return append([]int(nil), fallback...)
	}
	return out
}

func clampCallback(v float64) float64 {
	v = float64(int(v*10+0.5)) / 10
	if v < 0.1 {
		return 0.1
	}
	if v > 5 {
		return 5
	}
	return v
}

// SaveConfig 保存配置到 config.json
func SaveConfig(cfg *Config) error {
	data, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return err
	}
	path := filepath.Join(exeDir(), "config.json")
	if err := os.WriteFile(path, data, 0600); err != nil {
		return err
	}
	_ = os.Chmod(path, 0600)
	return nil
}

// ---------------- 运行状态持久化（程序重启后续接循环） ----------------

// SymSaved 单币种持久化状态
type SymSaved struct {
	Enabled                        bool                 `json:"enabled"`
	ManualOff                      bool                 `json:"manualOff"`
	AutoRearm                      bool                 `json:"autoRearm"`      // 移动止盈被手动撤销后，空仓再开可自动恢复
	Side                           int                  `json:"side"`           // 1=多 -1=空 0=未知
	Qty                            string               `json:"qty"`            // 上次仓位数量（重开用）
	Entry                          float64              `json:"entry"`          // 当前持仓均价（恢复展示/补单用）
	Act                            float64              `json:"act"`            // 当前止盈激活价
	LastEntry                      float64              `json:"lastEntry"`      // 上次开仓均价
	Reentry                        float64              `json:"reentry"`        // 重开触发价（止盈成交价回撤激活%）
	ReentryOrderID                 int64                `json:"reentryOrderId"` // 止盈后的重开限价单
	FillPrice                      float64              `json:"fillPrice"`      // 上次止盈成交价
	Phase                          int                  `json:"phase"`
	TPOrderID                      int64                `json:"tpOrderId"`
	ExtTPOrderID                   int64                `json:"extTpOrderId"`
	ExtTPFilled                    bool                 `json:"extTpFilled"`
	ExtTPCanceled                  bool                 `json:"extTpCanceled"`
	GridEntry                      float64              `json:"gridEntry"`
	GridQty                        float64              `json:"gridQty"`
	GridExpectedQty                float64              `json:"gridExpectedQty,omitempty"`
	GridExpectedQtySet             bool                 `json:"gridExpectedQtySet,omitempty"`
	GridPositionSyncPendingAt      int64                `json:"gridPositionSyncPendingAt,omitempty"`
	GridRebasePending              bool                 `json:"gridRebasePending,omitempty"`
	GridRebasePendingSinceMS       int64                `json:"gridRebasePendingSinceMs,omitempty"`
	GridProgramCancelSettleUntilMS int64                `json:"gridProgramCancelSettleUntilMs,omitempty"`
	GridProgramCancelOrders        []ManualGridOrderRef `json:"gridProgramCancelOrders,omitempty"`
	GridRangePct                   float64              `json:"gridRangePercent"`
	GridLevelCount                 int                  `json:"gridLevelCount"`
	GridReplenishMode              string               `json:"gridReplenishMode"`
	GridLevels                     []GridLevelSaved     `json:"gridLevels"`
	HedgeChild                     bool                 `json:"hedgeChild"`
	HedgeLeaderKey                 string               `json:"hedgeLeaderKey"`
	Hedge                          *ManualHedgeState    `json:"hedge"`
}

type GridLevelSaved struct {
	Price                 float64 `json:"price"`
	Qty                   float64 `json:"qty"`
	OrderID               int64   `json:"orderId"`
	ClientOrderID         string  `json:"clientOrderId"`
	Filled                bool    `json:"filled"`
	Role                  string  `json:"role"`
	ExpectedQty           float64 `json:"expectedQty"`
	ClosePrice            float64 `json:"closePrice"`
	ReplenishPrice        float64 `json:"replenishPrice"`
	DynamicStep           float64 `json:"dynamicStep,omitempty"`
	AppliedQty            float64 `json:"appliedQty,omitempty"`
	ProgramCancelPending  bool    `json:"programCancelPending,omitempty"`
	PositionSyncPending   bool    `json:"positionSyncPending,omitempty"`
	PositionSyncPendingAt int64   `json:"positionSyncPendingAt,omitempty"`
}

// SavedState state.json 结构
type SavedState struct {
	Symbols map[string]*SymSaved `json:"symbols"`
}

func statePath(testnet bool) string {
	name := "state.json"
	if testnet {
		name = "state.testnet.json"
	}
	return filepath.Join(exeDir(), name)
}

func LoadSavedState(testnet bool) *SavedState {
	load := func(path string) (*SavedState, bool) {
		data, err := os.ReadFile(path)
		if err != nil {
			return nil, false
		}
		candidate := &SavedState{}
		if err := json.Unmarshal(trimBOM(data), candidate); err != nil {
			return nil, false
		}
		return candidate, true
	}
	path := statePath(testnet)
	st, ok := load(path)
	if !ok {
		// Windows 上替换已有文件需要短暂使用备份名；主文件若在断电时损坏，
		// 自动读取上一份完整状态，避免带着交易所旧单从空状态重新挂单。
		st, ok = load(path + ".bak")
	}
	if !ok || st == nil {
		st = &SavedState{Symbols: map[string]*SymSaved{}}
	}
	if st.Symbols == nil {
		st.Symbols = map[string]*SymSaved{}
	}
	return st
}

func SaveSavedState(testnet bool, st *SavedState) error {
	data, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	path := statePath(testnet)
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, filepath.Base(path)+".tmp-*")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	cleanup := func() {
		_ = tmp.Close()
		_ = os.Remove(tmpPath)
	}
	if err := tmp.Chmod(0600); err != nil {
		cleanup()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		cleanup()
		return err
	}
	if err := tmp.Sync(); err != nil {
		cleanup()
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	// Unix 可直接原子替换；Windows 若目标已存在则先保留一份可恢复备份。
	if err := os.Rename(tmpPath, path); err == nil {
		_ = os.Chmod(path, 0600)
		_ = os.Remove(path + ".bak")
		return nil
	}
	backup := path + ".bak"
	_ = os.Remove(backup)
	if err := os.Rename(path, backup); err != nil && !os.IsNotExist(err) {
		_ = os.Remove(tmpPath)
		return err
	}
	if err := os.Rename(tmpPath, path); err != nil {
		_ = os.Rename(backup, path)
		_ = os.Remove(tmpPath)
		return err
	}
	_ = os.Chmod(path, 0600)
	_ = os.Remove(backup)
	return nil
}
