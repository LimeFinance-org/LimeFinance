package main

import (
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const maxUILogs = 400

// gridSafetyCheck 使用“多空合计不超过第6单”的样本；早于第6单盈利平仓也会计入。
// 只有没有任何6单内样本时，才回退到绝对上限样本。
func gridSafetyCheck(m GridBacktestMetrics) (int, float64, string) {
	if m.PreferredChecks > 0 {
		return m.PreferredChecks, m.PreferredWinRatePct, "第6单"
	}
	if m.ProfitChecks > 0 {
		return m.ProfitChecks, m.ProfitCheckWinRatePct, "第10单"
	}
	return 0, 0, "合计检查"
}

// gridSafetyGate 要求第6单检查有样本且达到门槛；如果确实走到第10单，
// 第10单也必须达到门槛，避免“第6单亏损、第10单才回正”被误放行。
// 数据尾部仍未主动平仓的周期不属于完整证据，必须先拒绝。
func gridSafetyGate(m GridBacktestMetrics, preferred, hard int, minRate float64, minChecks int) (bool, string) {
	if m.UnresolvedCycles > 0 {
		return false, fmt.Sprintf("存在%d个数据结束时未完成周期", m.UnresolvedCycles)
	}
	if m.PreferredChecks < minChecks {
		return false, fmt.Sprintf("第%d单内样本仅%d，少于最少%d个", preferred, m.PreferredChecks, minChecks)
	}
	if m.PreferredWinRatePct < minRate {
		return false, fmt.Sprintf("第%d单盈利检查通过率仅 %.1f%%", preferred, m.PreferredWinRatePct)
	}
	if m.ProfitChecks > 0 && m.ProfitCheckWinRatePct < minRate {
		return false, fmt.Sprintf("第%d单盈利检查通过率仅 %.1f%%", hard, m.ProfitCheckWinRatePct)
	}
	if m.ProfitChecks > 0 && m.ProfitChecks < minChecks {
		return false, fmt.Sprintf("第%d单样本仅%d，少于最少%d个", hard, m.ProfitChecks, minChecks)
	}
	return true, ""
}

// gridRoundProfitGate 是更严格的实盘门槛：每个已经结束的周期都必须在
// 扣除开仓、平仓手续费后为正。累计净收益为正但夹杂亏损周期时，也会被拒绝。
// 数据结束仍未完成的周期同样不能通过。
func gridRoundProfitGate(m GridBacktestMetrics) (bool, string) {
	if m.UnresolvedCycles > 0 {
		return false, fmt.Sprintf("存在%d个数据结束时未完成周期", m.UnresolvedCycles)
	}
	if m.Cycles <= 0 {
		return false, "没有有效周期样本"
	}
	if m.LosingCycles > 0 {
		return false, fmt.Sprintf("存在%d/%d个非净盈利周期，最差 %.4f USDT", m.LosingCycles, m.Cycles, m.WorstCycleNetUSDT)
	}
	return true, ""
}

// App 本地 GUI 聚合器：三引擎启停、状态快照、日志缓冲。
type App struct {
	mu  sync.Mutex
	cfg *Config

	rt     *Engine
	rtOn   bool
	rtGen  uint64
	rtDone chan struct{}
	rtRows []*RowDisplay
	// 策略停止时仍允许 GUI 只读展示当前持仓；缓存/加载状态避免每次 State 都并发请求。
	rtViewAt              time.Time
	rtViewLoading         bool
	rtPassivePnl          map[string]PassivePositionPnl
	rtPassivePnlAt        time.Time
	rtPassivePnlSignature map[string]string

	ts     *TSEngine
	tsOn   bool
	tsGen  uint64
	tsRows []*TSRowDisplay

	nd     *NeedleEngine
	ndOn   bool
	ndGen  uint64
	ndRows []*NeedleRowDisplay

	grid     *GridEngine
	gridOn   bool
	gridGen  uint64
	gridRows []*GridRowDisplay
	gridBT   *GridBacktestResult

	logMu sync.Mutex
	logs  []string
}

func NewApp(cfg *Config) *App {
	return &App{cfg: cfg}
}

// appLogWriter 接管标准库/依赖库的日志，使 WebView2 初始化等底层错误
// 也能进入同一个按日期保存的运行日志文件。
type appLogWriter struct {
	app *App
}

func (w appLogWriter) Write(p []byte) (int, error) {
	msg := strings.TrimSpace(string(p))
	if msg != "" && w.app != nil {
		w.app.logf("[系统] %s", msg)
	}
	return len(p), nil
}

// appendRuntimeLog 将运行日志按日期追加到 exe 同目录的 logs 文件夹。
// 每次打开并追加后立即关闭，避免程序异常退出时丢失缓冲，也便于跨午夜自动切换文件。
func appendRuntimeLog(line string, now time.Time) error {
	dir := filepath.Join(exeDir(), "logs")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	path := filepath.Join(dir, fmt.Sprintf("app-%s.log", now.Format("2006-01-02")))
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, writeErr := f.WriteString(line + "\n")
	closeErr := f.Close()
	if writeErr != nil {
		return writeErr
	}
	return closeErr
}

// logf 统一日志入口（控制台 + 日期日志文件 + 环形缓冲）
// 注意：用独立 logMu，允许在持有 a.mu 时调用（StartXxx 里嵌套调用不死锁）
func (a *App) logf(format string, args ...interface{}) {
	now := time.Now()
	line := fmt.Sprintf("[%s] %s", now.Format("01-02 15:04:05"), fmt.Sprintf(format, args...))
	fmt.Println(line)
	a.logMu.Lock()
	defer a.logMu.Unlock()
	a.logs = append(a.logs, line)
	if len(a.logs) > maxUILogs {
		a.logs = a.logs[len(a.logs)-maxUILogs:]
	}
	// 日志写入失败不递归调用 logf，避免磁盘/权限问题造成日志死循环。
	_ = appendRuntimeLog(line, now)
}

// engineLogSink 引擎日志回调（签名 func(string)）
func (a *App) engineLogSink(msg string) {
	a.logf("%s", msg)
}

// ---------------- 引擎启停 ----------------

func (a *App) StartRT() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.rtOn {
		return nil
	}
	if a.cfg.APIKey == "" || a.cfg.APISecret == "" {
		return fmt.Errorf("API Key/Secret 未配置，请在 config.json 填写")
	}
	cli := NewClient(a.cfg.APIKey, a.cfg.APISecret, a.cfg.Testnet)
	eng := NewEngine(cli, a.cfg, a.engineLogSink, a.rtSink)
	eng.LoadState()
	a.rt = eng
	a.rtOn = true
	a.rtGen++
	gen := a.rtGen
	done := make(chan struct{})
	a.rtDone = done
	modeName := "移动止盈 + 止损"
	if a.cfg.ProtectionMode == "grid" {
		modeName = fmt.Sprintf("网格减仓/%s（%.2f%%/%d档）", manualGridReplenishName(a.cfg), a.cfg.ManualGridRangePct, a.cfg.ManualGridLevels)
	} else if a.cfg.ProtectionMode == "hedge" {
		modeName = fmt.Sprintf("双向下移一格回补（赚取价差）（%.2f%%/%d档）", a.cfg.ManualGridRangePct, a.cfg.ManualGridLevels)
	}
	a.logf("[GUI] 合并持仓保护引擎已启动（%s%s）", modeName, map[bool]string{true: " + 自动重开", false: ""}[a.cfg.AutoReentry && a.cfg.ProtectionMode == "trailing"])
	go func() {
		eng.Run()
		a.mu.Lock()
		if a.rt == eng && a.rtGen == gen {
			a.rtOn = false
			a.rt = nil
			a.rtDone = nil
		}
		a.mu.Unlock()
		close(done)
	}()
	return nil
}

func (a *App) StopRT() {
	a.mu.Lock()
	eng := a.rt
	done := a.rtDone
	mode := a.cfg.ProtectionMode
	if eng != nil {
		eng.Stop()
	}
	a.mu.Unlock()

	// Stop 只发停止信号还不够：网格模式需要等撤单确认完成，
	// 否则用户马上重新启动时可能同时存在新旧两个保护引擎。
	if done != nil {
		<-done
	}

	a.mu.Lock()
	if a.rt == eng {
		a.rt = nil
		a.rtOn = false
		a.rtDone = nil
		a.rtViewAt = time.Time{}
	}
	a.mu.Unlock()
	if mode == "grid" || mode == "hedge" {
		a.logf("[GUI] 合并持仓保护引擎已停止（已撤销本程序网格挂单，保留现有仓位）")
	} else {
		a.logf("[GUI] 合并持仓保护引擎已停止（交易所条件单保留）")
	}
}

func (a *App) StartTS() error {
	// 兼容旧版 GUI/调用方：实时移动止盈已经并入来回开平仓引擎，
	// 这里不再启动第二个持仓扫描器，避免重复挂止盈/止损单。
	return a.StartRT()
}

func (a *App) StopTS() {
	// 兼容旧版 GUI/调用方：停止实时移动止盈即停止合并后的持仓保护引擎。
	a.StopRT()
}

func (a *App) StartND() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.ndOn {
		return nil
	}
	cli := NewClient(a.cfg.APIKey, a.cfg.APISecret, a.cfg.Testnet) // 公开接口无需Key
	eng := NewNeedleEngine(cli, a.cfg, a.engineLogSink, a.ndSink)
	a.nd = eng
	a.ndOn = true
	a.ndGen++
	gen := a.ndGen
	a.logf("[GUI] 针推送引擎已启动")
	go func() {
		eng.Run()
		a.mu.Lock()
		if a.nd == eng && a.ndGen == gen {
			a.ndOn = false
		}
		a.mu.Unlock()
	}()
	return nil
}

func (a *App) StopND() {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.nd != nil {
		a.nd.Stop()
	}
	a.nd = nil
	a.ndOn = false
	a.logf("[GUI] 针推送引擎已停止")
}

func (a *App) StartGrid() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.gridOn {
		return nil
	}
	if a.cfg.GridLive && (a.cfg.APIKey == "" || a.cfg.APISecret == "") {
		return fmt.Errorf("API Key/Secret 未配置，请在 config.json 填写")
	}
	if strings.TrimSpace(a.cfg.GridSymbol) == "" {
		return fmt.Errorf("请先设置单币网格交易对")
	}
	if a.cfg.GridLive {
		if a.gridBT == nil || !strings.EqualFold(a.gridBT.Symbol, a.cfg.GridSymbol) {
			return fmt.Errorf("实盘前必须先对当前币种完成本地向前回测")
		}
		if a.gridBT.BacktestSignature == "" || a.gridBT.BacktestSignature != gridBacktestSignature(a.cfg) {
			return fmt.Errorf("网格配置已改变，请按当前配置重新回测后再启动")
		}
		if a.gridBT.Test.NetPct <= 0 {
			return fmt.Errorf("未见测试集净收益为 %.2f%%，为避免把不稳健参数带入实盘，当前拒绝启动", a.gridBT.Test.NetPct)
		}
		if a.gridBT.Validation.NetPct <= 0 {
			return fmt.Errorf("验证集净收益为 %.2f%%，参数没有通过向前验证，当前拒绝启动", a.gridBT.Validation.NetPct)
		}
		if a.gridBT.Train.NetPct <= 0 {
			return fmt.Errorf("训练集净收益为 %.2f%%，参数没有通过基础训练，当前拒绝启动", a.gridBT.Train.NetPct)
		}
		if a.gridBT.WalkForwardWindows != a.cfg.GridWalkForwardWindows || a.gridBT.WalkForwardMinPositive != a.cfg.GridWalkForwardMinPositive || a.gridBT.WalkForwardMinCycles != a.cfg.GridWalkForwardMinCycles {
			return fmt.Errorf("向前验证配置已改变，请重新回测后再启动")
		}
		if a.gridBT.WalkForwardPositive < a.cfg.GridWalkForwardMinPositive {
			return fmt.Errorf("连续向前窗口仅通过%d/%d，未达到%d个安全门槛，当前拒绝启动", a.gridBT.WalkForwardPositive, a.gridBT.WalkForwardWindows, a.cfg.GridWalkForwardMinPositive)
		}
		if a.gridBT.WalkForwardWindows < a.cfg.GridWalkForwardWindows || a.gridBT.WalkForwardObservedMinCycles < a.cfg.GridWalkForwardMinCycles {
			return fmt.Errorf("连续向前窗口周期样本不足，最少%d个、要求每窗口%d个，当前拒绝启动", a.gridBT.WalkForwardObservedMinCycles, a.cfg.GridWalkForwardMinCycles)
		}
		if ok, reason := gridSafetyGate(a.gridBT.Train, a.cfg.GridPreferredFills, a.cfg.GridMaxFills, a.cfg.GridSafetyMinWinRatePct, a.cfg.GridSafetyMinChecks); !ok {
			return fmt.Errorf("训练集%s，当前拒绝启动", reason)
		}
		if ok, reason := gridSafetyGate(a.gridBT.Validation, a.cfg.GridPreferredFills, a.cfg.GridMaxFills, a.cfg.GridSafetyMinWinRatePct, a.cfg.GridSafetyMinChecks); !ok {
			return fmt.Errorf("验证集%s，当前拒绝启动", reason)
		}
		if ok, reason := gridSafetyGate(a.gridBT.Test, a.cfg.GridPreferredFills, a.cfg.GridMaxFills, a.cfg.GridSafetyMinWinRatePct, a.cfg.GridSafetyMinChecks); !ok {
			return fmt.Errorf("测试集%s，未达到 %.1f%% 安全门槛，当前拒绝启动", reason, a.cfg.GridSafetyMinWinRatePct)
		}
		if a.cfg.GridSafetyRequirePositiveRounds {
			if ok, reason := gridRoundProfitGate(a.gridBT.Train); !ok {
				return fmt.Errorf("训练集%s，当前拒绝启动", reason)
			}
			if ok, reason := gridRoundProfitGate(a.gridBT.Validation); !ok {
				return fmt.Errorf("验证集%s，当前拒绝启动", reason)
			}
			if ok, reason := gridRoundProfitGate(a.gridBT.Test); !ok {
				return fmt.Errorf("测试集%s，当前拒绝启动", reason)
			}
			if !a.gridBT.WalkForwardRoundProfitSafe {
				return fmt.Errorf("连续向前窗口存在非净盈利周期，当前拒绝启动")
			}
		}
		if gridRuntimeMode(a.cfg.GridAddMode) == "rebalance" && !gridRebalanceEconomicallyViableWithMargin(a.cfg.GridSpacingPct, a.cfg.GridRebalanceFraction, a.cfg.GridOpenFeePct, a.cfg.GridCloseFeePct, a.cfg.GridEconomicMinEdgePct) {
			return fmt.Errorf("当前间隔 %.4f%%、每步比例 %.4f 扣除开/平仓手续费后的理论净边际不足 %.4f%%，实盘拒绝启动", a.cfg.GridSpacingPct, a.cfg.GridRebalanceFraction, a.cfg.GridEconomicMinEdgePct)
		}
		if gridRuntimeMode(a.cfg.GridAddMode) != gridRuntimeMode(a.gridBT.SelectedAddMode) || a.cfg.GridPreferredFills != a.gridBT.PreferredFills || a.cfg.GridMaxFills != a.gridBT.ProfitCheckFills || math.Abs(a.cfg.GridEntryMinMovePct-a.gridBT.SelectedEntryMin) > 1e-9 || math.Abs(a.cfg.GridEntryMaxMovePct-a.gridBT.SelectedEntryMax) > 1e-9 || math.Abs(a.cfg.GridEntryEfficiency-a.gridBT.SelectedEntryEff) > 1e-9 || math.Abs(a.cfg.GridEntryMinPathPct-a.gridBT.SelectedEntryMinPath) > 1e-9 || math.Abs(a.cfg.GridEntryMaxPathPct-a.gridBT.SelectedEntryMaxPath) > 1e-9 || math.Abs(a.cfg.GridEntryEdgeMinPct-a.gridBT.SelectedEntryEdgeMin) > 1e-9 || math.Abs(a.cfg.GridEntryEdgeMaxPct-a.gridBT.SelectedEntryEdge) > 1e-9 || a.cfg.GridEntryMinTurns != a.gridBT.SelectedEntryMinTurns || math.Abs(a.cfg.GridSpacingPct-a.gridBT.SelectedSpacingPct) > 1e-9 || math.Abs(a.cfg.GridPairTargetPct-a.gridBT.SelectedTargetPct) > 1e-9 || a.cfg.GridOrderMode != a.gridBT.SelectedOrderMode || math.Abs(a.cfg.GridOrderValue-a.gridBT.SelectedOrderValue) > 1e-9 || math.Abs(a.cfg.GridRebalanceFraction-a.gridBT.SelectedRebalanceFraction) > 1e-9 {
			return fmt.Errorf("实盘参数已改变，请用当前参数重新回测或应用推荐；推荐%s模式、%.2f%%间隔、%.2f%%目标、每单 %.4f", map[string]string{"trend": "趋势", "reversal": "回撤", "rebalance": "双向再平衡"}[a.gridBT.SelectedAddMode], a.gridBT.SelectedSpacingPct, a.gridBT.SelectedTargetPct, a.gridBT.SelectedOrderValue)
		}
	}
	cli := NewClient(a.cfg.APIKey, a.cfg.APISecret, a.cfg.Testnet)
	eng := NewGridEngine(cli, a.cfg, func(format string, args ...interface{}) { a.logf(format, args...) }, a.gridSink)
	a.grid = eng
	a.gridOn = true
	a.gridGen++
	gen := a.gridGen
	a.logf("[GUI] 单币网格引擎已启动（%s）", map[bool]string{true: "实盘", false: "仿真"}[a.cfg.GridLive])
	go func() {
		eng.Run()
		a.mu.Lock()
		if a.grid == eng && a.gridGen == gen {
			a.gridOn = false
		}
		a.mu.Unlock()
	}()
	return nil
}

func (a *App) StopGrid() {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.grid != nil {
		a.grid.Stop()
	}
	a.grid = nil
	a.gridOn = false
	a.logf("[GUI] 单币网格引擎已停止（不会自动接管或平掉已有仓位）")
}

type GridBacktestInput struct {
	Symbol  string `json:"symbol"`
	DataDir string `json:"dataDir"`
}

func (a *App) RunGridBacktest(in GridBacktestInput) (*GridBacktestResult, error) {
	a.mu.Lock()
	cfg := *a.cfg
	a.mu.Unlock()
	if strings.TrimSpace(in.Symbol) != "" {
		cfg.GridSymbol = strings.ToUpper(strings.TrimSpace(in.Symbol))
	}
	if strings.TrimSpace(in.DataDir) != "" {
		cfg.GridDataDir = strings.TrimSpace(in.DataDir)
	}
	res, err := RunGridBacktest(&cfg)
	if err != nil {
		return nil, err
	}
	a.mu.Lock()
	a.gridBT = res
	a.mu.Unlock()
	a.logf("[GUI] 单币网格向前回测完成：%s，测试集净收益 %.2f%%，最大回撤 %.2f%%", res.Symbol, res.Test.NetPct, res.Test.MaxDrawdownPct)
	return res, nil
}

// RTToggle 来回开平仓页：切换币种监控开关
func (a *App) RTToggle(symbol string, enabled bool) error {
	a.mu.Lock()
	eng := a.rt
	a.mu.Unlock()
	if eng == nil {
		return fmt.Errorf("引擎未启动")
	}
	return eng.SetEnabled(symbol, enabled)
}

// ---------------- 引擎数据 sink ----------------

func (a *App) rtSink(rows []*RowDisplay) {
	a.mu.Lock()
	a.rtRows = rows
	a.mu.Unlock()
}

func (a *App) tsSink(rows []*TSRowDisplay) {
	a.mu.Lock()
	a.tsRows = rows
	a.mu.Unlock()
}

func (a *App) ndSink(rows []*NeedleRowDisplay) {
	a.mu.Lock()
	a.ndRows = rows
	a.mu.Unlock()
}

func (a *App) gridSink(rows []*GridRowDisplay) {
	a.mu.Lock()
	a.gridRows = rows
	a.mu.Unlock()
}

// ---------------- 状态快照 ----------------

// PublicCfg GUI 可见/可改的基础参数；API 凭据仍只从 config.json 读取。
type PublicCfg struct {
	Activation                   float64 `json:"activationPercent"`
	Callback                     float64 `json:"callbackPercent"`
	PollMs                       int     `json:"pollMs"`
	AutoReentry                  bool    `json:"autoReentry"`
	ProtectionMode               string  `json:"protectionMode"`
	ManualGridRangePct           float64 `json:"manualGridRangePercent"`
	ManualGridLevels             int     `json:"manualGridLevels"`
	ManualGridReplenish          bool    `json:"manualGridReplenish"`
	ManualGridReplenishMode      string  `json:"manualGridReplenishMode"`
	ManualGridProfitExpand       bool    `json:"manualGridProfitExpand"`
	TSActivate                   float64 `json:"tsActivatePercent"`
	TSCallback                   float64 `json:"tsCallbackPercent"`
	TSStopLoss                   float64 `json:"tsStopLossPercent"`
	NeedleAlertPct               float64 `json:"needleAlertPercent"`
	NeedleBTCETHAlertPct         float64 `json:"needleBtcEthAlertPercent"`
	NeedleBTCETHWindowMin        int     `json:"needleBtcEthWindowMinutes"`
	NeedleVolRatio               float64 `json:"needleVolumeRatio"`
	NeedleRetraceRatio           float64 `json:"needleRetraceRatio"`
	NeedleScanSecs               int     `json:"needleScanSeconds"`
	NeedleTrendBreakout          bool    `json:"needleTrendBreakout"`
	GridSymbol                   string  `json:"gridSymbol"`
	GridLive                     bool    `json:"gridLive"`
	GridAddMode                  string  `json:"gridAddMode"`
	GridOrderMode                string  `json:"gridOrderMode"`
	GridOrderValue               float64 `json:"gridOrderValue"`
	GridPreferredFills           int     `json:"gridPreferredFills"`
	GridMaxFills                 int     `json:"gridMaxFills"`
	GridRequireProfitByPreferred bool    `json:"gridRequireProfitByPreferredFills"`
	GridSpacingPct               float64 `json:"gridSpacingPercent"`
	GridPairTargetPct            float64 `json:"gridPairTargetPercent"`
	GridMaxLossPct               float64 `json:"gridMaxLossPercent"`
	GridUnprofitableExitMode     string  `json:"gridUnprofitableExitMode"`
	GridMaxSideRatio             float64 `json:"gridMaxSideRatio"`
	GridRebalanceFraction        float64 `json:"gridRebalanceFraction"`
	GridCycleTimeoutMin          int     `json:"gridCycleTimeoutMinutes"`
	GridInitialFillTimeoutSecs   int     `json:"gridInitialFillTimeoutSeconds"`
	GridCooldownSecs             int     `json:"gridCooldownSeconds"`
	GridEntryLookbackMin         int     `json:"gridEntryLookbackMinutes"`
	GridEntryMinMovePct          float64 `json:"gridEntryMinMovePercent"`
	GridEntryMaxMovePct          float64 `json:"gridEntryMaxMovePercent"`
	GridEntryEfficiency          float64 `json:"gridEntryEfficiencyMin"`
	GridEntryMinPath             float64 `json:"gridEntryMinPathPercent"`
	GridEntryMaxPath             float64 `json:"gridEntryMaxPathPercent"`
	GridEntryEdgeMin             float64 `json:"gridEntryEdgeMinPercent"`
	GridEntryEdgeMax             float64 `json:"gridEntryEdgeMaxPercent"`
	GridEntryMinTurns            int     `json:"gridEntryMinTurns"`
	GridOpenFeePct               float64 `json:"gridOpenFeePercent"`
	GridCloseFeePct              float64 `json:"gridCloseFeePercent"`
	GridEconomicMinEdge          float64 `json:"gridEconomicMinEdgePercent"`
	GridDataDir                  string  `json:"gridDataDir"`
}

// CredentialsInput GUI 设置 API/Telegram 凭据；只写入本地 config.json，不回显到状态接口或日志。
type CredentialsInput struct {
	APIKey     string `json:"apiKey"`
	APISecret  string `json:"apiSecret"`
	TgBotToken string `json:"tgBotToken"`
	TgChatID   int64  `json:"tgChatId"`
	TgThreadID int64  `json:"tgThreadId"`
}

// TelegramCredentials GUI 显示已保存的 Telegram 配置；用户明确打开凭据弹窗时才读取。
type TelegramCredentials struct {
	BotToken string `json:"botToken"`
	ChatID   int64  `json:"chatId"`
	ThreadID int64  `json:"threadId"`
}

func (a *App) GetTelegramCredentials() TelegramCredentials {
	a.mu.Lock()
	defer a.mu.Unlock()
	return TelegramCredentials{
		BotToken: a.cfg.TgBotToken,
		ChatID:   a.cfg.TgChatID,
		ThreadID: a.cfg.TgThreadID,
	}
}

func (a *App) SetCredentials(p CredentialsInput) error {
	key := strings.TrimSpace(p.APIKey)
	secret := strings.TrimSpace(p.APISecret)
	a.mu.Lock()
	next := *a.cfg
	if key != "" {
		next.APIKey = key
	}
	if secret != "" {
		next.APISecret = secret
	}
	if next.APIKey == "" || next.APISecret == "" {
		a.mu.Unlock()
		return fmt.Errorf("API Key 和 API Secret 不能为空")
	}
	tgToken := strings.TrimSpace(p.TgBotToken)
	if tgToken != "" {
		if p.TgChatID == 0 {
			a.mu.Unlock()
			return fmt.Errorf("填写 Telegram Bot Token 时，Chat ID 不能为空")
		}
		next.TgBotToken = tgToken
		next.TgChatID = p.TgChatID
		next.TgThreadID = p.TgThreadID
	} else if p.TgChatID != 0 || p.TgThreadID != 0 {
		if next.TgBotToken == "" {
			a.mu.Unlock()
			return fmt.Errorf("请先填写 Telegram Bot Token")
		}
		if p.TgChatID != 0 {
			next.TgChatID = p.TgChatID
		}
		next.TgThreadID = p.TgThreadID
	}
	if err := SaveConfig(&next); err != nil {
		a.mu.Unlock()
		return err
	}
	a.cfg = &next
	a.rtViewAt = time.Time{}
	a.mu.Unlock()
	a.logf("[GUI] API 凭据已保存到本地配置（运行中的策略将在下次启动时使用新凭据）")
	return nil
}

func (a *App) publicCfgLocked() PublicCfg {
	return PublicCfg{
		Activation:                   a.cfg.Activation,
		Callback:                     a.cfg.Callback,
		PollMs:                       a.cfg.PollMs,
		AutoReentry:                  a.cfg.AutoReentry,
		ProtectionMode:               a.cfg.ProtectionMode,
		ManualGridRangePct:           a.cfg.ManualGridRangePct,
		ManualGridLevels:             a.cfg.ManualGridLevels,
		ManualGridReplenish:          a.cfg.ManualGridReplenish,
		ManualGridReplenishMode:      a.cfg.ManualGridReplenishMode,
		ManualGridProfitExpand:       a.cfg.ManualGridProfitExpand,
		TSActivate:                   a.cfg.TSActivate,
		TSCallback:                   a.cfg.TSCallback,
		TSStopLoss:                   a.cfg.TSStopLoss,
		NeedleAlertPct:               a.cfg.NeedleAlertPct,
		NeedleBTCETHAlertPct:         a.cfg.NeedleBTCETHAlertPct,
		NeedleBTCETHWindowMin:        a.cfg.NeedleBTCETHWindowMin,
		NeedleVolRatio:               a.cfg.NeedleVolRatio,
		NeedleRetraceRatio:           a.cfg.NeedleRetraceRatio,
		NeedleScanSecs:               a.cfg.NeedleScanSecs,
		NeedleTrendBreakout:          a.cfg.NeedleTrendBreakout,
		GridSymbol:                   a.cfg.GridSymbol,
		GridLive:                     a.cfg.GridLive,
		GridAddMode:                  a.cfg.GridAddMode,
		GridOrderMode:                a.cfg.GridOrderMode,
		GridOrderValue:               a.cfg.GridOrderValue,
		GridPreferredFills:           a.cfg.GridPreferredFills,
		GridMaxFills:                 a.cfg.GridMaxFills,
		GridRequireProfitByPreferred: a.cfg.GridRequireProfitByPreferred,
		GridSpacingPct:               a.cfg.GridSpacingPct,
		GridPairTargetPct:            a.cfg.GridPairTargetPct,
		GridMaxLossPct:               a.cfg.GridMaxLossPct,
		GridUnprofitableExitMode:     a.cfg.GridUnprofitableExitMode,
		GridMaxSideRatio:             a.cfg.GridMaxSideRatio,
		GridRebalanceFraction:        a.cfg.GridRebalanceFraction,
		GridCycleTimeoutMin:          a.cfg.GridCycleTimeoutMin,
		GridInitialFillTimeoutSecs:   a.cfg.GridInitialFillTimeoutSecs,
		GridCooldownSecs:             a.cfg.GridCooldownSecs,
		GridEntryLookbackMin:         a.cfg.GridEntryLookbackMin,
		GridEntryMinMovePct:          a.cfg.GridEntryMinMovePct,
		GridEntryMaxMovePct:          a.cfg.GridEntryMaxMovePct,
		GridEntryEfficiency:          a.cfg.GridEntryEfficiency,
		GridEntryMinPath:             a.cfg.GridEntryMinPathPct,
		GridEntryMaxPath:             a.cfg.GridEntryMaxPathPct,
		GridEntryEdgeMin:             a.cfg.GridEntryEdgeMinPct,
		GridEntryEdgeMax:             a.cfg.GridEntryEdgeMaxPct,
		GridEntryMinTurns:            a.cfg.GridEntryMinTurns,
		GridOpenFeePct:               a.cfg.GridOpenFeePct,
		GridCloseFeePct:              a.cfg.GridCloseFeePct,
		GridEconomicMinEdge:          a.cfg.GridEconomicMinEdgePct,
		GridDataDir:                  a.cfg.GridDataDir,
	}
}

// StateResp GUI 状态快照
type StateResp struct {
	Testnet   bool   `json:"testnet"`
	KeySet    bool   `json:"keySet"`
	TgSet     bool   `json:"tgSet"`
	BuildTime string `json:"buildTime"`
	RT        struct {
		Running bool          `json:"running"`
		Rows    []*RowDisplay `json:"rows"`
	} `json:"rt"`
	TS struct {
		Running bool            `json:"running"`
		Rows    []*TSRowDisplay `json:"rows"`
	} `json:"ts"`
	ND struct {
		Running bool                `json:"running"`
		Rows    []*NeedleRowDisplay `json:"rows"`
	} `json:"nd"`
	Grid struct {
		Running  bool                `json:"running"`
		Live     bool                `json:"live"`
		Rows     []*GridRowDisplay   `json:"rows"`
		Backtest *GridBacktestResult `json:"backtest"`
	} `json:"grid"`
	Logs []string  `json:"logs"`
	Cfg  PublicCfg `json:"cfg"`
}

// refreshPassiveRTPositions 在合并持仓保护策略未启动时，给 GUI 提供只读仓位快照。
// 策略运行期间由 Engine 自己刷新，避免两个组件同时接管同一份策略状态。
func (a *App) refreshPassiveRTPositions() {
	a.mu.Lock()
	if a.cfg == nil || a.rtOn || a.cfg.APIKey == "" || a.cfg.APISecret == "" || a.rtViewLoading || (!a.rtViewAt.IsZero() && time.Since(a.rtViewAt) < time.Second) {
		a.mu.Unlock()
		return
	}
	cfg := *a.cfg
	a.rtViewLoading = true
	a.mu.Unlock()

	go func() {
		cli := NewClient(cfg.APIKey, cfg.APISecret, cfg.Testnet)
		arr, err := cli.PositionRiskAll()
		var pnls map[string]PassivePositionPnl
		var pnlSignature map[string]string
		if err == nil {
			pnlSignature = passivePositionSignatures(arr)
			a.mu.Lock()
			needPnl := a.rtPassivePnl == nil || a.rtPassivePnlAt.IsZero() || time.Since(a.rtPassivePnlAt) >= 10*time.Second || !samePassivePositionSignatures(a.rtPassivePnlSignature, pnlSignature)
			a.mu.Unlock()
			if needPnl {
				pnls = readPassivePositionPnls(cli, arr, time.Now())
			}
		}

		a.mu.Lock()
		a.rtViewLoading = false
		a.rtViewAt = time.Now()
		if err == nil && !a.rtOn {
			if pnls != nil {
				a.rtPassivePnl = pnls
				a.rtPassivePnlAt = time.Now()
				a.rtPassivePnlSignature = pnlSignature
			}
			a.rtRows = buildPassivePositionRowsWithPnl(arr, a.rtPassivePnl)
		}
		a.mu.Unlock()
	}()
}

func (a *App) State() StateResp {
	a.refreshPassiveRTPositions()
	a.mu.Lock()
	var r StateResp
	r.Testnet = a.cfg.Testnet
	r.KeySet = a.cfg.APIKey != "" && a.cfg.APISecret != ""
	r.TgSet = a.cfg.TgBotToken != ""
	r.BuildTime = buildTime
	r.RT.Running = a.rtOn
	r.RT.Rows = a.rtRows
	r.TS.Running = a.tsOn
	r.TS.Rows = a.tsRows
	r.ND.Running = a.ndOn
	r.ND.Rows = a.ndRows
	r.Grid.Running = a.gridOn
	r.Grid.Live = a.cfg.GridLive
	r.Grid.Rows = a.gridRows
	r.Grid.Backtest = a.gridBT
	r.Cfg = a.publicCfgLocked()
	a.mu.Unlock()
	a.logMu.Lock()
	r.Logs = append([]string(nil), a.logs...)
	a.logMu.Unlock()
	return r
}

// ApplyCfg 保存 GUI 提交的基础参数；敏感字段保持 config.json 原值。
func (a *App) ApplyCfg(p PublicCfg) error {
	a.mu.Lock()
	// 复制配置再替换指针：已经运行的引擎继续使用不可变旧配置，避免数据竞争；
	// 新参数从下次启动引擎开始生效。
	next := *a.cfg
	next.Activation = p.Activation
	next.Callback = p.Callback
	next.PollMs = p.PollMs
	next.AutoReentry = p.AutoReentry
	next.ProtectionMode = p.ProtectionMode
	next.ManualGridRangePct = p.ManualGridRangePct
	next.ManualGridLevels = p.ManualGridLevels
	next.ManualGridReplenish = p.ManualGridReplenish
	next.ManualGridProfitExpand = p.ManualGridProfitExpand
	if strings.TrimSpace(p.ManualGridReplenishMode) != "" {
		next.ManualGridReplenishMode = p.ManualGridReplenishMode
	} else {
		// 兼容旧版 GUI：只提交 bool 时，按旧规则解释为原价循环回补。
		next.ManualGridReplenishMode = ""
	}
	// 合并后的 GUI 不再编辑旧的实时移动止盈激活/回调字段，保留它们
	// 以兼容旧配置；止损字段仍作为统一持仓保护参数保存。
	if p.TSActivate > 0 {
		next.TSActivate = p.TSActivate
	}
	if p.TSCallback > 0 {
		next.TSCallback = p.TSCallback
	}
	// 0 是有意关闭止损，不能用 >0 判断，否则 GUI 保存 0 时会继续沿用旧值。
	next.TSStopLoss = p.TSStopLoss
	next.NeedleAlertPct = p.NeedleAlertPct
	next.NeedleBTCETHAlertPct = p.NeedleBTCETHAlertPct
	next.NeedleBTCETHWindowMin = p.NeedleBTCETHWindowMin
	next.NeedleVolRatio = p.NeedleVolRatio
	next.NeedleRetraceRatio = p.NeedleRetraceRatio
	next.NeedleScanSecs = p.NeedleScanSecs
	next.NeedleTrendBreakout = p.NeedleTrendBreakout
	next.GridSymbol = p.GridSymbol
	next.GridLive = p.GridLive
	next.GridAddMode = p.GridAddMode
	next.GridOrderMode = p.GridOrderMode
	next.GridOrderValue = p.GridOrderValue
	next.GridPreferredFills = p.GridPreferredFills
	next.GridMaxFills = p.GridMaxFills
	next.GridRequireProfitByPreferred = p.GridRequireProfitByPreferred
	next.GridSpacingPct = p.GridSpacingPct
	next.GridPairTargetPct = p.GridPairTargetPct
	next.GridMaxLossPct = p.GridMaxLossPct
	next.GridUnprofitableExitMode = p.GridUnprofitableExitMode
	next.GridMaxSideRatio = p.GridMaxSideRatio
	next.GridRebalanceFraction = p.GridRebalanceFraction
	next.GridCycleTimeoutMin = p.GridCycleTimeoutMin
	next.GridInitialFillTimeoutSecs = p.GridInitialFillTimeoutSecs
	next.GridCooldownSecs = p.GridCooldownSecs
	next.GridEntryLookbackMin = p.GridEntryLookbackMin
	next.GridEntryMinMovePct = p.GridEntryMinMovePct
	next.GridEntryMaxMovePct = p.GridEntryMaxMovePct
	next.GridEntryEfficiency = p.GridEntryEfficiency
	next.GridEntryMinPathPct = p.GridEntryMinPath
	next.GridEntryMaxPathPct = p.GridEntryMaxPath
	next.GridEntryEdgeMinPct = p.GridEntryEdgeMin
	next.GridEntryEdgeMaxPct = p.GridEntryEdgeMax
	next.GridEntryMinTurns = p.GridEntryMinTurns
	next.GridOpenFeePct = p.GridOpenFeePct
	next.GridCloseFeePct = p.GridCloseFeePct
	next.GridEconomicMinEdgePct = p.GridEconomicMinEdge
	next.GridDataDir = p.GridDataDir
	normalizeConfig(&next)
	if a.rtOn && !strings.EqualFold(next.ProtectionMode, a.cfg.ProtectionMode) {
		a.mu.Unlock()
		return fmt.Errorf("持仓保护正在运行，不能切换减仓模式；请先停止当前模式")
	}
	if err := SaveConfig(&next); err != nil {
		a.mu.Unlock()
		return err
	}
	a.cfg = &next
	a.mu.Unlock()
	a.logf("[GUI] 参数已保存：减仓模式=%s，回补方式=%s，区间=%.2f%%，档数=%d，轮询=%dms（运行中的策略需停止后重新启动才能使用新参数）", next.ProtectionMode, manualGridReplenishName(&next), next.ManualGridRangePct, next.ManualGridLevels, next.PollMs)
	return nil
}
