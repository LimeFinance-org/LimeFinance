package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// 币种状态机所处阶段
const (
	PhaseWaitPos         = iota // 已启用、等待持仓出现（以手动开仓确定方向）
	PhaseTP                     // 持仓中，止盈单已挂/待挂
	PhaseReentryWait            // 止盈后空仓，等待价格回调至上次开仓价
	PhaseGridReentryWait        // 网格减仓后暂时空仓，等待网格回补成交
)

// SymState 单币种运行状态
type SymState struct {
	Symbol                         string
	StateKey                       string // 单向模式=Symbol；对冲模式=Symbol|LONG/SHORT
	Enabled                        bool
	ManualOff                      bool // 用户手动关闭当前持仓周期；空仓后新的手动开仓可自动恢复
	AutoRearm                      bool // 因手动撤销移动止盈而关闭；空仓后允许下次新仓自动恢复
	Phase                          int
	Side                           int       // 1=多 -1=空 0=未知
	QtyStr                         string    // 当前基准数量（重开时使用，与上次仓位一致）
	Entry                          float64   // 当前持仓均价（止盈激活价基准）
	LastEntry                      float64   // 上次开仓均价（回调重开参考价）
	Act                            float64   // 当前止盈激活价
	Peak                           float64   // 追踪期间极值（展示用）
	Trailing                       bool      // 是否已进入追踪阶段（展示用）
	TPOrder                        int64     // 我们的止盈单ID
	TPPlacedAt                     time.Time // 止盈单最近一次挂单成功时间（校验存在性的守卫）
	SLOrder                        int64     // 合并持仓保护引擎维护的止损 Algo 单ID
	SLPlacedAt                     time.Time // 止损单最近一次挂单成功时间
	ExtTP                          string    // 外部已有止盈单描述
	ExtTPOrder                     int64     // 外部止盈单ID（用于平仓后确认最终状态）
	ExtTPFilled                    bool      // 外部止盈已成交，等待交易所持仓快照归零
	ExtTPCanceled                  bool      // 外部止盈被撤销，若随后空仓则结束本轮
	Note                           string    // 备注（最近事件/错误）
	RetryAt                        time.Time // 下次允许尝试下单的时间
	FillPrice                      float64   // 最近一次止盈成交价
	Reentry                        float64   // 重开触发价（=上次止盈成交价回撤激活%；多单≤触发、空单≥触发）
	ReentryOrder                   int64     // 止盈后的重开限价单ID
	GridEntry                      float64   // 手开网格建立时的持仓均价
	GridQty                        float64   // 手开网格建立时的持仓数量
	GridExpectedQty                float64   // 计入程序网格减仓/回补成交后的预期持仓数量
	GridExpectedQtySet             bool      // 区分尚未初始化与网格减仓后持仓为 0
	GridPositionSyncPendingAt      int64     // 最近一次观察到程序网格成交，等待持仓接口同步
	GridRebasePending              bool      // 手动加仓后，正在撤旧网格并等待订单终态，再按新仓位重建
	GridRebasePendingSinceMS       int64
	GridProgramCancelSettleUntilMS int64                // 撤单竞态中若发现成交，等待持仓快照追上后才重建
	GridProgramCancelOrders        []ManualGridOrderRef // 保留程序主动撤单的订单身份，覆盖交易所终态异步窗口
	GridRangePct                   float64              // 手开网格建立时的总止盈区间
	GridLevelCount                 int                  // 手开网格建立时的配置档数（有效档数可能因精度少于此值）
	GridReplenishMode              string               // 本轮网格使用的回补模式
	GridLevels                     []ManualGridLevel
	GridMismatchSince              int64             `json:"gridMismatchSince,omitempty"` // 减仓挂单与持仓短暂不同步的开始时间
	HedgeChild                     bool              // 双向下移一格回补（赚取价差）创建的反向子状态，不独立执行策略
	HedgeLeaderKey                 string            // 反向子状态对应的主状态键
	Hedge                          *ManualHedgeState // 双向下移一格回补（赚取价差）本轮组合状态（仅主状态使用）
}

type ManualGridOrderRef struct {
	OrderID         int64  `json:"orderId"`
	ClientOrderID   string `json:"clientOrderId"`
	LastAttemptAtMS int64  `json:"lastAttemptAtMs,omitempty"`
}

// ManualGridLevel 是手开网格的一档订单。
// Role=close 表示减仓，Role=open 表示等待回补；关闭回补时，Filled=true 后不再重复挂回该档。
type ManualGridLevel struct {
	Price                 float64
	ClosePrice            float64 // 该档恢复减仓时的价格
	ReplenishPrice        float64 // 减仓后等待回补的价格
	DynamicStep           float64 `json:"dynamicStep,omitempty"` // 动态循环的固定有向间隔：多仓正、空仓负
	Qty                   float64
	OrderID               int64
	ClientOrderID         string
	AppliedQty            float64 // 双向独立网格已按持仓记账的成交数量
	Filled                bool
	Role                  string
	ExpectedQty           float64
	Expansion             bool  // 盈利扩网产生的外侧开仓档；提交前需再次校验与当前价的位置
	ProgramCancelPending  bool  `json:"programCancelPending,omitempty"`  // 程序主动撤单，终态回报不应视为人工撤单
	PositionSyncPending   bool  `json:"positionSyncPending,omitempty"`   // 回补已成交，等待持仓快照同步后再挂回减仓单
	PositionSyncPendingAt int64 `json:"positionSyncPendingAt,omitempty"` // 上述等待开始时间（Unix ms）
	RetryAfterMS          int64 `json:"retryAfterMs,omitempty"`          // EXPIRED/REJECTED 后仅延迟重挂该档
	TerminalRetryCount    int   `json:"terminalRetryCount,omitempty"`    // 连续交易所终态次数，用于指数退避
}

const (
	// 币安限制的是账户维度 10 秒内的新订单数。手开网格一次可能有很多档，
	// 这里主动留出余量给用户手动下单、其他策略和撤单后的重建，避免把 20 档
	// 一次性打满后进入 -1015，再被状态竞态误判为整组网格失效。
	manualGridSubmitWindow = 10 * time.Second
	manualGridSubmitLimit  = 12
)

// Engine 策略引擎
type Engine struct {
	mu     sync.Mutex
	cli    *Client
	cfg    *Config
	filts  map[string]*SymbolFilters
	hedge  bool // 对冲(双向持仓)模式
	syms   map[string]*SymState
	posMap map[string]*PositionRisk
	// positionPresence 只记录本次进程已经观察到的方向仓位是否存在。
	// 这样可以区分“用户停止后仍在持仓”与“空仓后新开的手动仓”：前者
	// 必须尊重手动关闭，后者应自动重新纳入监控。
	positionPresence map[string]bool
	posConflict      map[string]bool // 对冲模式同币种多空并存时暂停自动操作
	ordMap           map[string][]Order
	prices           map[string]float64
	stopCh           chan struct{}
	stopOnce         sync.Once
	logF             func(string)
	rowsF            func([]*RowDisplay)
	lastPnl          time.Time
	lastPos          time.Time
	lastOrders       time.Time
	// 双向网格一次可能预挂20张限价单。记录本进程已提交的时间，避免
	// 因手动调整仓位后立即重建而撞上币安 20 单 / 10 秒的新单限制。
	manualHedgeSubmitTimes []time.Time
	// 普通“下移一格回补”网格使用独立的限速队列；它与双向模式一样，
	// 不能在同一个 10 秒窗口内连续提交整组新订单。
	manualGridSubmitTimes []time.Time
	lastSavedStateJSON    string
	lastStateSaveError    string
	// 仅供“策略未启动”的只读持仓表展示；正常策略运行时始终使用其自身
	// 已持久化的盈亏窗口，不能混用这份7天只读历史快照。
	passivePnlByStateKey map[string]PassivePositionPnl
}

func NewEngine(cli *Client, cfg *Config, logF func(string), rowsF func([]*RowDisplay)) *Engine {
	return &Engine{
		cli:              cli,
		cfg:              cfg,
		syms:             map[string]*SymState{},
		posMap:           map[string]*PositionRisk{},
		positionPresence: map[string]bool{},
		posConflict:      map[string]bool{},
		ordMap:           map[string][]Order{},
		prices:           map[string]float64{},
		stopCh:           make(chan struct{}),
		logF:             logF,
		rowsF:            rowsF,
	}
}

// reserveManualGridSubmitSlot 为普通手开网格预留一个新订单名额。
// stepManualGrid/stepManualGridReentryWait 都在持有 Engine.mu 时调用，因此
// 这里不再重复加锁；返回的 wait 是下一次允许提交前还需等待的时间。
func (e *Engine) reserveManualGridSubmitSlot() (bool, time.Duration) {
	now := time.Now()
	cutoff := now.Add(-manualGridSubmitWindow)
	kept := e.manualGridSubmitTimes[:0]
	for _, submittedAt := range e.manualGridSubmitTimes {
		if submittedAt.After(cutoff) {
			kept = append(kept, submittedAt)
		}
	}
	e.manualGridSubmitTimes = kept
	if len(e.manualGridSubmitTimes) >= manualGridSubmitLimit {
		wait := manualGridSubmitWindow - now.Sub(e.manualGridSubmitTimes[0])
		if wait < 100*time.Millisecond {
			wait = 100 * time.Millisecond
		}
		return false, wait
	}
	e.manualGridSubmitTimes = append(e.manualGridSubmitTimes, now)
	return true, 0
}

// SetEnabled 由 UI 调用（UI线程），切换某币种监控开关
func (e *Engine) SetEnabled(symbol string, enabled bool) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	targets := e.statesForKeyLocked(symbol)
	changed := false
	for _, st := range targets {
		if st.Enabled == enabled {
			continue
		}
		changed = true
		if !e.setEnabledLocked(st, enabled) {
			return fmt.Errorf("%s 程序网格撤销失败，策略仍保持运行，请查看日志后重试", st.Symbol)
		}
	}
	if !changed {
		return nil
	}
	e.saveStateLocked()
	return nil
}

func (e *Engine) setEnabledLocked(st *SymState, enabled bool) bool {
	if st == nil {
		return true
	}
	if !enabled && (st.Hedge != nil || st.HedgeChild) {
		if !e.stopManualHedgeStrategyLocked(st, "用户停止双向下移一格回补") {
			return false
		}
	}
	st.Enabled = enabled
	st.ManualOff = !enabled
	st.AutoRearm = false
	displayKey := e.stateKey(st)
	if enabled {
		// 每次开启都从头开始：以当前手动仓位确定方向/基准
		st.Phase = PhaseWaitPos
		st.Side = 0
		st.QtyStr = ""
		st.Entry = 0
		st.LastEntry = 0
		st.Act = 0
		st.Peak = 0
		st.Trailing = false
		st.TPOrder = 0
		st.SLOrder = 0
		st.SLPlacedAt = time.Time{}
		st.ExtTP = ""
		st.ExtTPOrder = 0
		st.ExtTPFilled = false
		st.ExtTPCanceled = false
		st.Note = ""
		st.Reentry = 0
		st.FillPrice = 0
		e.resetManualGridState(st)
		e.logf("启用监控 %s（等待以当前/新开仓位确定方向）", displayKey)
	} else {
		if e.isManualGridMode() && (len(st.GridLevels) > 0 || st.GridEntry > 0) {
			if e.cancelManualGridOrders(st, e.ordMap[st.Symbol]) {
				e.resetManualGridState(st)
			}
		}
		if e.isManualHedgeMode() || st.Hedge != nil || st.HedgeChild {
			e.logf("停用监控 %s（已撤销双向下移一格回补挂单，保留现有多空仓）", displayKey)
		} else if e.isManualGridMode() {
			e.logf("停用监控 %s（已撤销本程序手开网格挂单）", displayKey)
		} else {
			e.logf("停用监控 %s（已有挂单保留在交易所）", displayKey)
		}
	}
	return true
}

func (e *Engine) statesForKeyLocked(key string) []*SymState {
	if st, ok := e.syms[key]; ok {
		return []*SymState{st}
	}
	if _, _, ok := splitStateKey(key); ok {
		return []*SymState{e.symKey(key)}
	}
	var targets []*SymState
	for _, st := range e.syms {
		if strings.EqualFold(st.Symbol, key) {
			targets = append(targets, st)
		}
	}
	if len(targets) > 0 {
		return targets
	}
	return []*SymState{e.sym(key)}
}

// EnabledSymbols 返回已启用币种（用于全部启用/禁用后的展示刷新）
func (e *Engine) IsEnabled(symbol string) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	if st, ok := e.syms[symbol]; ok {
		return st.Enabled
	}
	for _, st := range e.syms {
		if strings.EqualFold(st.Symbol, symbol) && st.Enabled {
			return true
		}
	}
	return false
}

// Stop 停止引擎
func (e *Engine) Stop() {
	e.stopOnce.Do(func() { close(e.stopCh) })
}

func (e *Engine) sym(symbol string) *SymState {
	if st, ok := e.syms[symbol]; ok {
		return st
	}
	st := &SymState{Symbol: symbol, StateKey: symbol}
	e.syms[symbol] = st
	return st
}

func (e *Engine) symKey(key string) *SymState {
	if st, ok := e.syms[key]; ok {
		if st.StateKey == "" {
			st.StateKey = key
		}
		return st
	}
	symbol, side, ok := splitStateKey(key)
	if !ok {
		return e.sym(key)
	}
	st := &SymState{Symbol: symbol, StateKey: key, Side: side}
	e.syms[key] = st
	return st
}

func sideFromPosition(p *PositionRisk) int {
	if p == nil {
		return 0
	}
	switch strings.ToUpper(strings.TrimSpace(p.PositionSide)) {
	case "LONG":
		return 1
	case "SHORT":
		return -1
	default:
		return sign(p.Amt())
	}
}

func sideKey(symbol string, side int) string {
	if side == 1 {
		return symbol + "|LONG"
	}
	if side == -1 {
		return symbol + "|SHORT"
	}
	return symbol
}

func splitStateKey(key string) (string, int, bool) {
	idx := strings.LastIndex(key, "|")
	if idx <= 0 || idx >= len(key)-1 {
		return key, 0, false
	}
	symbol := key[:idx]
	switch strings.ToUpper(strings.TrimSpace(key[idx+1:])) {
	case "LONG":
		return symbol, 1, true
	case "SHORT":
		return symbol, -1, true
	default:
		return key, 0, false
	}
}

func (e *Engine) positionKey(p *PositionRisk) string {
	if p == nil {
		return ""
	}
	side := sideFromPosition(p)
	if e.hedge && side != 0 {
		return sideKey(p.Symbol, side)
	}
	return p.Symbol
}

func (e *Engine) stateKey(st *SymState) string {
	if st == nil {
		return ""
	}
	if st.StateKey != "" {
		return st.StateKey
	}
	if e.hedge && st.Side != 0 {
		return sideKey(st.Symbol, st.Side)
	}
	return st.Symbol
}

// stateForPositionLocked 返回与持仓方向对应的独立状态，并兼容旧版
// state.json 中按 Symbol 保存的单状态记录。
func (e *Engine) stateForPositionLocked(p *PositionRisk) *SymState {
	key := e.positionKey(p)
	if st, ok := e.syms[key]; ok {
		if st.StateKey == "" {
			st.StateKey = key
		}
		return st
	}
	if e.hedge {
		side := sideFromPosition(p)
		if old, ok := e.syms[p.Symbol]; ok && (old.StateKey == "" || old.StateKey == p.Symbol || old.StateKey == key) && (old.Side == 0 || old.Side == side) {
			delete(e.syms, p.Symbol)
			old.StateKey = key
			e.syms[key] = old
			return old
		}
	}
	return e.symKey(key)
}

func (e *Engine) positionForStateLocked(st *SymState) *PositionRisk {
	key := e.stateKey(st)
	if pos, ok := e.posMap[key]; ok {
		return pos
	}
	// 兼容状态迁移或单向账户返回的 BOTH 持仓。
	if st != nil && (!e.hedge || key == st.Symbol) {
		return e.posMap[st.Symbol]
	}
	return nil
}

func (e *Engine) hasPositionForStateLocked(st *SymState) bool {
	return e.positionForStateLocked(st) != nil
}

func (e *Engine) logf(format string, a ...interface{}) {
	if e.logF != nil {
		e.logF(fmt.Sprintf(format, a...))
	}
}

// Run 引擎主循环（独立 goroutine）
func (e *Engine) Run() {
	e.logf("初始化：连接 %s ...", e.cli.base)
	var err error
	e.filts, err = e.cli.ExchangeFilters()
	if err != nil {
		e.logf("获取交易规则失败: %v", err)
		e.filts = map[string]*SymbolFilters{}
	} else {
		e.logf("已加载 %d 个交易对精度规则", len(e.filts))
	}
	e.hedge, err = e.cli.DualSidePosition()
	if err != nil {
		e.logf("查询持仓模式失败: %v（按单向持仓处理）", err)
		e.hedge = false
	} else if e.hedge {
		e.logf("账户为对冲(双向持仓)模式")
	} else {
		e.logf("账户为单向持仓模式")
	}

	e.refreshAll()

	ticker := time.NewTicker(time.Duration(e.cfg.PollMs) * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-e.stopCh:
			if e.isManualGridMode() {
				// 停止时必须确认所有手开网格单已经撤掉；网络/API
				// 临时失败时保留引擎并重试，不能带着孤儿回补单退出。
				for !e.cancelAllManualGridOrders() {
					time.Sleep(5 * time.Second)
				}
			}
			return
		case <-ticker.C:
		}
		// 每秒检测5次最新价
		if err := e.refreshPrices(); err != nil {
			continue
		}
		// 每秒刷新一次持仓与挂单
		if time.Since(e.lastPos) >= time.Second {
			e.refreshPositions()
			e.refreshOrders()
			e.lastPos = time.Now()
		}
		e.step()
		e.pushRows()
		e.maybeLogPnl()
	}
}

func (e *Engine) cancelAllManualGridOrders() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	allOK := true
	for _, st := range e.syms {
		if st.Hedge != nil || st.HedgeChild {
			if !st.HedgeChild && st.Hedge != nil {
				if !e.stopManualHedgeStrategyLocked(st, "引擎停止，撤销双向下移一格回补挂单并保留仓位") {
					allOK = false
				}
			}
			continue
		}
		if len(st.GridLevels) == 0 && st.GridEntry <= 0 {
			continue
		}
		if e.cancelManualGridOrders(st, e.ordMap[st.Symbol]) {
			e.resetManualGridState(st)
		} else {
			allOK = false
		}
	}
	if allOK {
		e.saveStateLocked()
	}
	return allOK
}

// refreshAll 启动时立即刷新一次价格/持仓/挂单
func (e *Engine) refreshAll() {
	_ = e.refreshPrices()
	e.refreshPositions()
	e.refreshOrders()
}

// refreshPrices 拉取全市场最新价
func (e *Engine) refreshPrices() error {
	prices, err := e.cli.AllPrices()
	if err != nil {
		return err
	}
	e.mu.Lock()
	e.prices = prices
	e.mu.Unlock()
	return nil
}

// refreshPositions 刷新持仓快照
func (e *Engine) refreshPositions() {
	arr, err := e.cli.PositionRiskAll()
	if err != nil {
		e.logf("获取持仓失败: %v", err)
		return
	}
	m := map[string]*PositionRisk{}
	for i := range arr {
		p := arr[i]
		amt := p.Amt()
		if amt == 0 {
			continue
		}
		key := e.positionKey(&p)
		if old, ok := m[key]; ok && math.Abs(old.Amt()) >= math.Abs(amt) {
			continue
		}
		m[key] = &arr[i]
	}
	e.mu.Lock()
	e.posMap = m
	if e.positionPresence == nil {
		e.positionPresence = map[string]bool{}
	}
	newPositions := make(map[string]bool, len(m))
	// 先把本次快照中已经消失的方向标记为空仓。下一次该方向重新出现
	// 时，才能识别为新的手动开仓并解除上一轮的手动关闭标记。
	for key := range e.positionPresence {
		if _, ok := m[key]; !ok {
			e.positionPresence[key] = false
		}
	}
	for key := range m {
		wasPresent, observed := e.positionPresence[key]
		newPositions[key] = observed && !wasPresent
		e.positionPresence[key] = true
	}
	// 多空两边使用独立状态，不再因为同币种同时持仓而暂停任何一边。
	e.posConflict = map[string]bool{}
	autoEnabled := make([]string, 0)
	rearmed := false
	// 先把旧版按币种保存的状态迁移到对冲方向键，避免重启后丢失原有网格/订单引用。
	for _, p := range m {
		_ = e.stateForPositionLocked(p)
	}
	childrenChanged := e.syncManualHedgeChildrenLocked()
	// 自动关闭的状态只对当前持仓生效。确认已经空仓后，解除标记；
	// 位置边沿检测会在下一次新的手动开仓时解除手动关闭并自动接管。
	for _, st := range e.syms {
		if !e.hasPositionForStateLocked(st) && st.AutoRearm {
			st.AutoRearm = false
			st.ManualOff = false
			st.Note = ""
			rearmed = true
		}
	}
	// 为所有出现的持仓创建状态（未启用也显示）
	for key, p := range m {
		st := e.stateForPositionLocked(p)
		if st.HedgeChild {
			continue
		}
		if newPositions[key] {
			// 空仓后重新出现的仓位属于新的手动开仓。只在这个明确的
			// “由无到有”边沿解除手动关闭，现有持仓不会被反复重启。
			st.ManualOff = false
			st.AutoRearm = false
		}
		// 旧版本在初始反向仓因保证金/风控被拒后会把状态保存为
		// ManualOff=true。该状态不是用户手动停止，仍有持仓时应自动
		// 恢复，避免用户必须再点一次开关；新的失败路径不会再写入这个
		// 永久关闭状态。
		if st.ManualOff && strings.Contains(st.Note, "已停止该币双向策略") {
			st.ManualOff = false
			st.Enabled = false
			st.AutoRearm = false
			st.Note = "检测到仍有手动持仓，已自动恢复双向策略监控"
		}
		if !st.Enabled && !st.ManualOff {
			st.AutoRearm = false
			st.Enabled = true
			st.Phase = PhaseWaitPos
			st.Side = 0
			st.QtyStr = ""
			st.Entry = 0
			st.LastEntry = 0
			st.Act = 0
			st.Peak = 0
			st.Trailing = false
			st.TPOrder = 0
			st.TPPlacedAt = time.Time{}
			st.SLOrder = 0
			st.SLPlacedAt = time.Time{}
			st.ExtTP = ""
			st.ExtTPOrder = 0
			st.ExtTPFilled = false
			st.ExtTPCanceled = false
			st.Note = ""
			st.Reentry = 0
			st.FillPrice = 0
			autoEnabled = append(autoEnabled, key)
		}
	}
	if len(autoEnabled) > 0 || rearmed || childrenChanged {
		e.saveStateLocked()
	}
	e.mu.Unlock()
	for _, key := range autoEnabled {
		e.logf("[%s] 检测到持仓，已自动开启来回开平仓监控（可在监控列手动关闭）", key)
	}
}

// refreshOrders 拉取已启用币种的挂单
func (e *Engine) refreshOrders() {
	var syms []string
	e.mu.Lock()
	seen := map[string]bool{}
	for _, st := range e.syms {
		if st.Enabled && !seen[st.Symbol] {
			seen[st.Symbol] = true
			syms = append(syms, st.Symbol)
		}
	}
	e.mu.Unlock()
	m := map[string][]Order{}
	for _, sym := range syms {
		orders, err := e.cli.OpenOrders(sym)
		if err != nil {
			e.logf("查询 %s 挂单失败: %v", sym, err)
			continue
		}
		algoOrders, err := e.cli.OpenAlgoOrders(sym)
		if err != nil {
			e.logf("查询 %s Algo 条件单失败: %v", sym, err)
			continue
		}
		// 将当前未触发 Algo 单转换为统一订单模型，供状态机复用原有
		// 的方向、数量、激活价和外部止盈识别逻辑。
		for i := range algoOrders {
			if o := algoOrderAsOrder(&algoOrders[i]); o != nil {
				orders = append(orders, *o)
			}
		}
		m[sym] = orders
	}
	e.mu.Lock()
	e.ordMap = m
	e.mu.Unlock()
}

// step 状态机推进（每个价格节拍执行一次）
func (e *Engine) step() {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, st := range e.syms {
		if !st.Enabled {
			continue
		}
		pos := e.positionForStateLocked(st)
		price := e.prices[st.Symbol]
		e.stepSym(st, pos, e.ordMap[st.Symbol], price)
	}
}

func (e *Engine) stepSym(st *SymState, pos *PositionRisk, orders []Order, price float64) {
	// 双向下移一格回补（赚取价差）拥有独立的多空配对状态；即使配置已经切回其他模式，
	// 已建立的组合也先按原状态安全收口，不能让普通网格状态机接管其中一条腿。
	if st.HedgeChild || e.isManualHedgeMode() || st.Hedge != nil {
		e.stepManualHedge(st, pos, orders, price)
		return
	}
	switch st.Phase {
	case PhaseWaitPos:
		// 等待手动开仓确定方向
		if pos != nil && pos.Amt() != 0 {
			e.adopt(st, pos)
			e.logf("[%s] 检测到%s仓位: 均价 %s, 数量 %s —— 以此为基准",
				st.Symbol, sideName(st.Side), FmtPrice(st.Entry, e.filts[st.Symbol]), st.QtyStr)
		}

	case PhaseGridReentryWait:
		if pos != nil && pos.Amt() != 0 {
			if !e.isManualGridMode() {
				// 配置已切换到移动止盈：不要把旧网格状态带入新模式。
				if orders == nil || !e.cancelManualGridOrders(st, orders) {
					return
				}
				e.resetManualGridState(st)
				e.adopt(st, pos)
				return
			}
			// 回补等待期间也用网格累计成交维护的预期数量识别手动加仓；
			// 不再拿本轮最初 QtyStr 比较，以免减仓后的小额加仓被漏掉。
			added, known := e.manualGridPositionAdded(st, pos, orders)
			if known && added {
				if !e.cancelOurProtection(st) {
					return
				}
				newQty := FmtQty(newQtyFloat(pos), e.filts[st.Symbol])
				newEntry := FmtPrice(pos.Entry(), e.filts[st.Symbol])
				st.GridRebasePending = true
				st.GridRebasePendingSinceMS = time.Now().UnixMilli()
				st.Phase = PhaseTP
				if !e.cancelManualGridOrders(st, orders) {
					e.saveStateLocked()
					return
				}
				st.Note = fmt.Sprintf("检测到回补等待期间手动加仓，正在安全撤销旧单；随后按新均价 %s、数量 %s 重建网格", newEntry, newQty)
				e.saveStateLocked()
				e.logf("[%s] 回补等待期间检测到手动加仓 → 等待旧网格订单终态后，按新均价 %s、新数量 %s 重建", st.Symbol, newEntry, newQty)
				return
			}
			// 回补成交后可能先于持仓接口返回；一旦这里已经观察到非零仓位，
			// 清掉“等待持仓同步”标记，下一步即可正常挂回原减仓档。
			for i := range st.GridLevels {
				clearManualGridPositionSyncPending(&st.GridLevels[i])
			}
			st.Phase = PhaseTP
			st.Note = "网格回补已成交，等待持仓状态确认"
			if orders != nil {
				e.stepManualGrid(st, pos, orders, price)
			}
			return
		}
		if e.isManualGridMode() {
			e.stepManualGridReentryWait(st, orders)
			return
		}
		// 新模式不是网格且当前已经空仓，清理旧网格状态，等待新的手动开仓。
		if orders == nil || !e.cancelManualGridOrders(st, orders) {
			return
		}
		e.resetManualGridState(st)
		st.Phase = PhaseWaitPos
		st.Note = "网格策略已切换，等待新的手动持仓"
		e.saveStateLocked()

	case PhaseTP:
		if !st.GridRebasePending && (len(st.GridProgramCancelOrders) > 0 || st.GridProgramCancelSettleUntilMS > 0) {
			if !e.reconcileManualGridProgramCancels(st, orders) {
				return
			}
		}
		if st.GridRebasePending {
			if !e.reconcileManualGridProgramCancels(st, orders) {
				return
			}
			st.GridRebasePending = false
			st.GridRebasePendingSinceMS = 0
			e.resetManualGridState(st)
			if pos != nil && pos.Amt() != 0 {
				newQty := FmtQty(newQtyFloat(pos), e.filts[st.Symbol])
				newEntry := FmtPrice(pos.Entry(), e.filts[st.Symbol])
				e.adopt(st, pos)
				st.Note = fmt.Sprintf("已按当前持仓均价 %s、数量 %s 重建网格基准", newEntry, newQty)
				e.saveStateLocked()
				e.logf("[%s] 旧网格撤单和成交同步已确认，按最新仓位均价 %s、数量 %s 重建", st.Symbol, newEntry, newQty)
				return
			}
		}
		if pos == nil || pos.Amt() == 0 {
			if e.isManualGridMode() && (st.ExtTPOrder != 0 || st.ExtTPCanceled) {
				// 网格运行期间允许用户额外挂条件止盈。条件单成交后，
				// 这是一次正常的外部止盈结束，不应被旧网格单的撤销状态
				// 误判成“用户手动撤单并停止策略”。
				if e.handleManualGridExternalPositionGone(st, orders) {
					return
				}
			}
			if e.isManualGridMode() && manualGridReplenishMode(e.cfg) != manualGridReplenishNone {
				st.Phase = PhaseGridReentryWait
				e.stepManualGridReentryWait(st, orders)
				return
			}
			// 仓位已了结：止盈成交 或 手动平仓
			e.onPositionGone(st, orders)
			return
		}
		newSide := sideFromPosition(pos)
		newQty := FmtQty(math.Abs(pos.Amt()), e.filts[st.Symbol])
		entryDrift := 0.0
		if st.Entry > 0 {
			entryDrift = math.Abs(pos.Entry()-st.Entry) / st.Entry
		}
		// 移动止盈模式下数量/均价变化都要重挂单；网格模式不以最初数量作
		// 比较，而是按已确认的网格减仓/回补累计成交维护当前预期数量。
		positionChanged := newSide != st.Side
		if e.isManualGridMode() {
			added, known := e.manualGridPositionAdded(st, pos, orders)
			positionChanged = positionChanged || (known && added)
		} else {
			positionChanged = positionChanged || entryDrift > 0.0002 || newQty != st.QtyStr
		}
		if positionChanged {
			if st.TPOrder != 0 && orders != nil && !hasOrderID(orders, st.TPOrder) {
				if o, err := e.getManagedTPOrder(st.Symbol, st.TPOrder); err == nil && o.Status == "CANCELED" {
					e.disableRoundtrip(st, "移动止盈已撤销，已自动关闭该仓位的来回开平仓")
					return
				}
			}
			if st.TPOrder != 0 && time.Now().Before(st.RetryAt) {
				return
			}
			if newSide != st.Side {
				e.logf("[%s] 检测到方向变化 → %s，重挂止盈", st.Symbol, sideName(newSide))
			} else {
				e.logf("[%s] 检测到手动加/减仓 → 新均价 %s 新数量 %s，以此为基准重挂止盈",
					st.Symbol, FmtPrice(pos.Entry(), e.filts[st.Symbol]), newQty)
			}
			if e.isManualGridMode() {
				if !e.cancelOurProtection(st) {
					return
				}
				st.GridRebasePending = true
				st.GridRebasePendingSinceMS = time.Now().UnixMilli()
				if !e.cancelManualGridOrders(st, orders) {
					e.saveStateLocked()
					return
				}
				st.Note = fmt.Sprintf("检测到手动加仓/方向变化，正在撤销旧网格订单；将按新均价 %s、数量 %s 重建", FmtPrice(pos.Entry(), e.filts[st.Symbol]), newQty)
				e.saveStateLocked()
				e.logf("[%s] 检测到手动加仓/方向变化 → 等待旧网格订单终态和成交同步后重建", st.Symbol)
				return
			} else if !e.cancelOurProtection(st) {
				return
			}
			e.adopt(st, pos)
			return
		}
		// 兼容旧版/异常状态文件：补齐当前持仓基准，但保留已存在的订单引用。
		if st.Entry <= 0 || st.Act <= 0 {
			st.Side = newSide
			st.QtyStr = newQty
			st.Entry = pos.Entry()
			if st.LastEntry <= 0 {
				st.LastEntry = st.Entry
			}
			st.Act = e.calcActivation(st.Symbol, st.Entry, st.Side)
			e.saveStateLocked()
		}
		if e.isManualGridMode() {
			if orders != nil {
				e.stepManualGrid(st, pos, orders, price)
			}
			return
		}
		if len(st.GridLevels) > 0 || st.GridEntry > 0 {
			if orders == nil || !e.cancelManualGridOrders(st, orders) {
				return
			}
			e.resetManualGridState(st)
			return
		}
		// 挂单查询失败（orders==nil）时跳过本拍的挂单维护，
		// 防止把"查不到"误判成"单被撤了"而重复挂单
		if orders != nil {
			// 每拍重算外部止盈单状态（外部单被撤后及时补挂我们的）
			st.ExtTP = ""
			st.ExtTPOrder = 0
			st.ExtTPFilled = false
			st.ExtTPCanceled = false
			if ext := findExistingTP(orders, st.Side, price, e.hedge); ext != nil {
				st.ExtTP = describeOrder(ext)
				st.ExtTPOrder = ext.OrderID
				// 用户在程序已经挂出移动止盈后，又通过手机补挂了条件止盈：
				// 外部条件单应作为当前唯一的止盈保护，不能让两套平仓单同时
				// 工作。撤掉本程序的移动止盈并保留外部单；外部单成交后，
				// onPositionGone 会按“外部止盈已成交”继续后续策略，而不是
				// 把它误判成用户手动平仓并关闭整个币种。
				if st.TPOrder != 0 && st.TPOrder != ext.OrderID {
					ownTPID := st.TPOrder
					if !e.cancelOurTP(st) {
						return
					}
					st.ExtTP = describeOrder(ext)
					st.ExtTPOrder = ext.OrderID
					e.saveStateLocked()
					e.logf("[%s] 检测到外部条件止盈 %s，已撤销本程序移动止盈 #%d，继续由外部止盈保护", st.Symbol, st.ExtTP, ownTPID)
				}
			}
			// 校验我们的止盈单仍挂在交易所（被手动撤销/程序关闭期间撤掉 → 重挂）
			// TPPlacedAt 守卫：刚下的单可能还没出现在上一秒的挂单快照里，3秒内不校验
			if st.TPOrder != 0 && time.Since(st.TPPlacedAt) > 3*time.Second {
				found := false
				invalidOpen := false
				for i := range orders {
					if orders[i].OrderID == st.TPOrder {
						if e.isOwnTP(st, orders[i]) {
							found = true
						} else {
							invalidOpen = true
						}
						break
					}
				}
				if invalidOpen {
					e.logf("[%s] 止盈单 #%d参数已过期，准备撤销后重挂", st.Symbol, st.TPOrder)
					st.TPOrder = 0
					st.TPPlacedAt = time.Time{}
				} else if !found {
					e.logf("[%s] 止盈单 #%d 已不在有效挂单中，先确认最终状态", st.Symbol, st.TPOrder)
					verified := true
					if o, err := e.getManagedTPOrder(st.Symbol, st.TPOrder); err != nil {
						if isOrderNotFound(err) {
							// 订单已不再存在时按手动撤销处理，避免保留
							// 僵尸订单号反复查询/重试。
							e.disableRoundtrip(st, "移动止盈已不存在，已自动关闭该仓位的来回开平仓")
							return
						}
						st.Note = "止盈单状态未知，暂停重挂"
						st.RetryAt = time.Now().Add(5 * time.Second)
						verified = false
					} else if o.Status == "CANCELED" {
						e.disableRoundtrip(st, "移动止盈已撤销，已自动关闭该仓位的来回开平仓")
						return
					} else if !isTerminalOrderStatus(o.Status) {
						st.Note = fmt.Sprintf("止盈单状态 %s，暂停重挂", o.Status)
						st.RetryAt = time.Now().Add(5 * time.Second)
						verified = false
					} else if o.Status == "FILLED" {
						// 持仓快照可能比订单状态慢一拍，止盈已成交时不要
						// 在旧持仓快照上再次挂单。
						st.Note = "止盈已成交，等待持仓状态刷新"
						st.RetryAt = time.Now().Add(5 * time.Second)
						verified = false
					}
					if verified {
						st.TPOrder = 0
						st.TPPlacedAt = time.Time{}
					}
				}
			}
			// 合并持仓保护：同一仓位只维护一套移动止盈和止损。
			if st.TPOrder == 0 && st.ExtTP == "" && !time.Now().Before(st.RetryAt) {
				e.tryPlaceTP(st, orders, price)
			}
			if e.reconcileSL(st, orders) && st.SLOrder == 0 && !time.Now().Before(st.RetryAt) {
				e.tryPlaceSL(st, orders)
			}
		}
		// 更新追踪展示
		e.updateTrailingDisplay(st, price)

	case PhaseReentryWait:
		// 旧移动止盈状态不能在切换为网格后继续触发整仓重开。
		// 先撤销旧重开单，再以现有持仓接管；空仓则等待新的手动持仓。
		if e.isManualGridMode() {
			if orders == nil {
				st.Note = "旧重开单状态未知，等待挂单刷新后切换网格"
				return
			}
			if time.Now().Before(st.RetryAt) {
				return
			}
			orderID := st.ReentryOrder
			if orderID == 0 {
				if o := e.findOwnReentryOrder(st, orders); o != nil {
					orderID = o.OrderID
				}
			}
			if orderID != 0 {
				if e.cli == nil {
					st.Note = "缺少交易客户端，旧重开单尚未清理"
					return
				}
				if err := e.cli.CancelOrder(st.Symbol, orderID); err != nil && !isOrderNotFound(err) {
					st.Note = "旧重开单撤销失败，暂停网格接管"
					st.RetryAt = time.Now().Add(5 * time.Second)
					return
				}
				e.logf("[%s] 已切换网格模式，撤销旧移动止盈重开单#%d并保留仓位", st.Symbol, orderID)
			}
			st.ReentryOrder = 0
			st.Reentry = 0
			st.RetryAt = time.Time{}
			if pos != nil && pos.Amt() != 0 {
				e.adopt(st, pos)
			} else {
				e.onManualGridPositionGone(st, orders)
			}
			return
		}
		if pos != nil && pos.Amt() != 0 {
			if st.ReentryOrder != 0 {
				if err := e.cli.CancelOrder(st.Symbol, st.ReentryOrder); err != nil {
					if !isOrderNotFound(err) {
						st.Note = "手动开仓后待重开限价单撤销失败，暂停接管"
						st.RetryAt = time.Now().Add(5 * time.Second)
						e.logf("[%s] 手动开仓后撤销待重开限价单#%d失败，暂不重挂止盈: %v", st.Symbol, st.ReentryOrder, err)
						return
					}
				}
				e.logf("[%s] 检测到手动开仓，已取消待重开限价单#%d，以当前持仓为基准", st.Symbol, st.ReentryOrder)
				st.ReentryOrder = 0
			}
			// 中途手动开了新仓：以最新手动仓位的均价/数量为基准
			e.logf("[%s] 等待回调期间检测到新%s仓位: 均价 %s 数量 %s —— 以最新手动仓位为基准",
				st.Symbol, sideName(sign(pos.Amt())), FmtPrice(pos.Entry(), e.filts[st.Symbol]),
				FmtQty(math.Abs(pos.Amt()), e.filts[st.Symbol]))
			e.adopt(st, pos)
			return
		}
		if !e.cfg.AutoReentry || st.Side == 0 {
			return
		}
		if time.Now().Before(st.RetryAt) {
			return
		}
		// 重启或上次状态保存不完整时，先认领已经存在的本程序重开单，
		// 防止再次挂出第二张限价单。
		if orders != nil && st.ReentryOrder == 0 {
			if o := e.findOwnReentryOrder(st, orders); o != nil {
				st.ReentryOrder = o.OrderID
				st.Note = "重开限价单已恢复"
				e.saveStateLocked()
				return
			}
		}
		if orders != nil && st.ReentryOrder != 0 && !hasOrderID(orders, st.ReentryOrder) {
			o, err := e.cli.GetOrder(st.Symbol, st.ReentryOrder)
			if err != nil {
				if isOrderNotFound(err) {
					e.disableRoundtrip(st, "重开限价单已不存在，已自动关闭该币种的来回开平仓")
					return
				}
				st.Note = "重开限价单状态未知，暂停自动操作"
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
			switch o.Status {
			case "FILLED":
				e.logf("[%s] 重开限价单#%d已成交，等待持仓确认", st.Symbol, st.ReentryOrder)
				st.ReentryOrder = 0
				st.Phase = PhaseWaitPos
				st.RetryAt = time.Time{}
				e.saveStateLocked()
				return
			case "CANCELED", "EXPIRED", "REJECTED":
				e.disableRoundtrip(st, "重开限价单已被撤销，已自动关闭该币种的来回开平仓")
				return
			default:
				st.Note = fmt.Sprintf("重开限价单状态 %s，暂停自动操作", o.Status)
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
		}
		if st.ReentryOrder != 0 {
			return
		}
		e.placeReentryLimit(st)
	}
}

// adopt 采用当前持仓作为基准：方向、数量、均价，并进入止盈挂单阶段
func (e *Engine) adopt(st *SymState, pos *PositionRisk) {
	st.Side = sideFromPosition(pos)
	st.QtyStr = FmtQty(math.Abs(pos.Amt()), e.filts[st.Symbol])
	st.Entry = pos.Entry()
	st.LastEntry = pos.Entry()
	st.Act = e.calcActivation(st.Symbol, st.Entry, st.Side)
	st.Phase = PhaseTP
	st.Peak = 0
	st.Trailing = false
	st.ExtTP = ""
	st.ExtTPFilled = false
	st.ExtTPCanceled = false
	st.Note = ""
	st.RetryAt = time.Time{}
	st.TPOrder = 0 // 防御：新基准不带旧订单引用
	st.TPPlacedAt = time.Time{}
	st.SLOrder = 0
	st.SLPlacedAt = time.Time{}
	st.Reentry = 0 // 手动开仓后重置：重开目标等本轮止盈成交后再计算
	st.ReentryOrder = 0
	st.ExtTPOrder = 0
	e.resetManualGridState(st)
	e.saveStateLocked()
}

// protectionTPParams 合并后的统一移动止盈参数。普通币种使用来回开平仓
// 的激活/回调配置；BTC/ETH 继续沿用原有专用覆盖参数。自动重开只决定
// 止盈成交后的后续动作，不再切换另一套止盈单。
func (e *Engine) protectionTPParams(symbol string) (float64, float64) {
	if e.isFixedProtectionSymbol(symbol) {
		return e.cfg.BTCETHActivate, e.cfg.BTCETHCallback
	}
	return e.cfg.Activation, e.cfg.Callback
}

func (e *Engine) isFixedProtectionSymbol(symbol string) bool {
	for _, s := range e.cfg.TSFixedSymbols {
		if strings.EqualFold(s, symbol) {
			return true
		}
	}
	return false
}

func (e *Engine) protectionStopLossPct(symbol string) float64 {
	// GUI 中将统一止损设置为 0 时，所有币种都不挂止损；这也避免固定币种覆盖值意外重新启用止损。
	if e.cfg.TSStopLoss <= 0 {
		return 0
	}
	if e.isFixedProtectionSymbol(symbol) {
		return e.cfg.BTCETHStopLoss
	}
	return e.cfg.TSStopLoss
}

// calcActivation 计算止盈激活价：多=均价*(1+激活%)，空=均价*(1-激活%)
func (e *Engine) calcActivation(symbol string, entry float64, side int) float64 {
	activatePct, _ := e.protectionTPParams(symbol)
	if side == 1 {
		return entry * (1 + activatePct/100)
	}
	return entry * (1 - activatePct/100)
}

func (e *Engine) isManualGridMode() bool {
	mode := strings.ToLower(strings.TrimSpace(e.cfg.ProtectionMode))
	return mode == "grid" || mode == "hedge"
}

func (e *Engine) isManualHedgeMode() bool {
	if strings.EqualFold(strings.TrimSpace(e.cfg.ProtectionMode), "hedge") {
		return true
	}
	return strings.EqualFold(strings.TrimSpace(e.cfg.ProtectionMode), "grid") && manualGridReplenishMode(e.cfg) == manualGridReplenishHedge
}

func newQtyFloat(pos *PositionRisk) float64 {
	if pos == nil {
		return 0
	}
	return math.Abs(pos.Amt())
}

func (e *Engine) qtyTolerance(symbol string) float64 {
	if f := e.filts[symbol]; f != nil {
		if step, err := strconv.ParseFloat(f.StepSize, 64); err == nil && step > 0 {
			return step / 2
		}
	}
	return 1e-10
}

func (e *Engine) roundManualGridQty(symbol string, qty float64) float64 {
	if qty <= 0 {
		return 0
	}
	if f := e.filts[symbol]; f != nil {
		if step, err := strconv.ParseFloat(f.StepSize, 64); err == nil && step > 0 {
			return math.Floor(qty/step+1e-9) * step
		}
	}
	return qty
}

func (e *Engine) roundManualGridPrice(symbol string, side int, price float64) float64 {
	if price <= 0 {
		return 0
	}
	if f := e.filts[symbol]; f != nil {
		if tick, err := strconv.ParseFloat(f.TickSize, 64); err == nil && tick > 0 {
			units := price / tick
			if side == 1 {
				return math.Ceil(units-1e-9) * tick
			}
			return math.Floor(units+1e-9) * tick
		}
	}
	return price
}

// roundManualGridReplenishPrice 将回补价向持仓成本的有利方向取整：
// 多单回补价向下取整，空单回补价向上取整。这样即使交易所价格精度较粗，
// 第一档也不会因为成本价和减仓价取成同一个 tick 而失去“隔一格”价差。
func (e *Engine) roundManualGridReplenishPrice(symbol string, side int, price float64) float64 {
	return e.roundManualGridPrice(symbol, -side, price)
}

func (e *Engine) resetManualGridState(st *SymState) {
	if st == nil {
		return
	}
	st.GridEntry = 0
	st.GridQty = 0
	st.GridExpectedQty = 0
	st.GridExpectedQtySet = false
	st.GridPositionSyncPendingAt = 0
	st.GridRebasePending = false
	st.GridRebasePendingSinceMS = 0
	st.GridRangePct = 0
	st.GridLevelCount = 0
	st.GridReplenishMode = ""
	st.GridLevels = nil
	st.GridMismatchSince = 0
	if e.ordMap != nil {
		delete(e.ordMap, st.Symbol)
	}
}

func isManagedManualGridID(id string) bool {
	id = strings.ToLower(strings.TrimSpace(id))
	return strings.HasPrefix(id, "mgrid") || isManagedManualHedgeID(id)
}

func (e *Engine) manualGridSides(st *SymState) (closeSide, openSide, positionSide string) {
	closeSide, openSide, positionSide = "SELL", "BUY", "LONG"
	if st.Side == -1 {
		closeSide, openSide, positionSide = "BUY", "SELL", "SHORT"
	}
	return
}

func (e *Engine) isManualGridOrderForSide(st *SymState, o Order, side string) bool {
	if o.OrderID <= 0 || !isManagedManualGridID(o.ClientOrderID) || o.Type != "LIMIT" {
		return false
	}
	if o.Symbol != "" && !strings.EqualFold(o.Symbol, st.Symbol) {
		return false
	}
	_, _, posSide := e.manualGridSides(st)
	if o.Side != side {
		return false
	}
	if e.hedge {
		return strings.EqualFold(o.PositionSide, posSide)
	}
	return o.PositionSide == "" || strings.EqualFold(o.PositionSide, "BOTH")
}

func (e *Engine) isManualGridOrderFor(st *SymState, o Order) bool {
	closeSide, openSide, _ := e.manualGridSides(st)
	return e.isManualGridOrderForSide(st, o, closeSide) || e.isManualGridOrderForSide(st, o, openSide)
}

func (e *Engine) isManualGridCloseOrderFor(st *SymState, o Order) bool {
	closeSide, _, _ := e.manualGridSides(st)
	return e.isManualGridOrderForSide(st, o, closeSide)
}

func (e *Engine) manualGridLevelSide(st *SymState, level *ManualGridLevel) string {
	closeSide, openSide, _ := e.manualGridSides(st)
	if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
		return openSide
	}
	return closeSide
}

func manualGridActiveStatus(status string) bool {
	switch strings.ToUpper(strings.TrimSpace(status)) {
	case "NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL":
		return true
	default:
		return false
	}
}

func manualGridOrderRefMatches(a, b ManualGridOrderRef) bool {
	if a.OrderID > 0 && b.OrderID > 0 && a.OrderID == b.OrderID {
		return true
	}
	return strings.TrimSpace(a.ClientOrderID) != "" && strings.EqualFold(strings.TrimSpace(a.ClientOrderID), strings.TrimSpace(b.ClientOrderID))
}

func manualGridLevelMatchesRef(level *ManualGridLevel, ref ManualGridOrderRef) bool {
	if level == nil {
		return false
	}
	return manualGridOrderRefMatches(ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID}, ref)
}

func manualGridProgramCancelPending(st *SymState, ref ManualGridOrderRef) bool {
	if st == nil {
		return false
	}
	for _, pending := range st.GridProgramCancelOrders {
		if manualGridOrderRefMatches(pending, ref) {
			return true
		}
	}
	for i := range st.GridLevels {
		if st.GridLevels[i].ProgramCancelPending && manualGridLevelMatchesRef(&st.GridLevels[i], ref) {
			return true
		}
	}
	return false
}

func markManualGridProgramCancel(st *SymState, ref ManualGridOrderRef, attemptAtMS int64) {
	if st == nil || (ref.OrderID <= 0 && strings.TrimSpace(ref.ClientOrderID) == "") {
		return
	}
	for i := range st.GridLevels {
		if manualGridLevelMatchesRef(&st.GridLevels[i], ref) {
			st.GridLevels[i].ProgramCancelPending = true
		}
	}
	for i := range st.GridProgramCancelOrders {
		if manualGridOrderRefMatches(st.GridProgramCancelOrders[i], ref) {
			if attemptAtMS > st.GridProgramCancelOrders[i].LastAttemptAtMS {
				st.GridProgramCancelOrders[i].LastAttemptAtMS = attemptAtMS
			}
			return
		}
	}
	ref.LastAttemptAtMS = attemptAtMS
	st.GridProgramCancelOrders = append(st.GridProgramCancelOrders, ref)
}

func forgetManualGridProgramCancel(st *SymState, ref ManualGridOrderRef) {
	if st == nil {
		return
	}
	kept := st.GridProgramCancelOrders[:0]
	for _, pending := range st.GridProgramCancelOrders {
		if !manualGridOrderRefMatches(pending, ref) {
			kept = append(kept, pending)
		}
	}
	st.GridProgramCancelOrders = kept
	for i := range st.GridLevels {
		if manualGridLevelMatchesRef(&st.GridLevels[i], ref) {
			st.GridLevels[i].ProgramCancelPending = false
			clearManualGridOrder(&st.GridLevels[i])
		}
	}
}

func (e *Engine) cancelManualGridOrderRef(st *SymState, ref ManualGridOrderRef) error {
	if e == nil || e.cli == nil {
		return errors.New("缺少交易客户端")
	}
	if ref.OrderID > 0 {
		err := e.cli.CancelOrder(st.Symbol, ref.OrderID)
		if err == nil {
			return nil
		}
		if !isOrderNotFound(err) || strings.TrimSpace(ref.ClientOrderID) == "" {
			return err
		}
	}
	if strings.TrimSpace(ref.ClientOrderID) != "" {
		return e.cli.CancelOrderByClientID(st.Symbol, ref.ClientOrderID)
	}
	return nil
}

func (e *Engine) lookupManualGridOrderRef(st *SymState, ref ManualGridOrderRef, orders []Order) (*Order, error) {
	for i := range orders {
		if (ref.OrderID > 0 && orders[i].OrderID == ref.OrderID) ||
			(ref.ClientOrderID != "" && strings.EqualFold(orders[i].ClientOrderID, ref.ClientOrderID)) {
			return &orders[i], nil
		}
	}
	if e == nil || e.cli == nil {
		return nil, errors.New("缺少交易客户端，无法核对程序撤单状态")
	}
	if ref.OrderID > 0 {
		return e.cli.GetOrder(st.Symbol, ref.OrderID)
	}
	if ref.ClientOrderID != "" {
		return e.cli.GetOrderByClientID(st.Symbol, ref.ClientOrderID)
	}
	return nil, errors.New("程序撤单缺少订单引用")
}

// reconcileManualGridProgramCancels 等待程序主动撤销的订单真正进入终态。
// 币安的撤单回报可能晚于本地重建；在此期间既不认领旧订单，也不将其当作手动撤单。
func (e *Engine) reconcileManualGridProgramCancels(st *SymState, orders []Order) bool {
	if st == nil {
		return true
	}
	if time.Now().Before(st.RetryAt) {
		return false
	}
	if len(st.GridProgramCancelOrders) == 0 {
		if st.GridProgramCancelSettleUntilMS > time.Now().UnixMilli() {
			st.Note = "程序撤单已确认，等待成交后的持仓快照同步"
			st.RetryAt = time.Now().Add(300 * time.Millisecond)
			return false
		}
		st.GridProgramCancelSettleUntilMS = 0
		st.RetryAt = time.Time{}
		return true
	}
	if orders == nil {
		st.Note = "程序撤单状态暂不可确认，暂停重建网格"
		st.RetryAt = time.Now().Add(time.Second)
		return false
	}
	nowMS := time.Now().UnixMilli()
	for _, ref := range append([]ManualGridOrderRef(nil), st.GridProgramCancelOrders...) {
		latest, err := e.lookupManualGridOrderRef(st, ref, orders)
		if err != nil {
			if isOrderNotFound(err) {
				forgetManualGridProgramCancel(st, ref)
				continue
			}
			st.Note = fmt.Sprintf("程序撤销的网格订单状态查询失败，等待确认：%v", err)
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		if latest == nil {
			st.Note = "程序撤销的网格订单状态为空，等待确认"
			st.RetryAt = time.Now().Add(time.Second)
			return false
		}
		status := strings.ToUpper(strings.TrimSpace(latest.Status))
		if manualGridActiveStatus(status) {
			lastAttempt := int64(0)
			for _, pending := range st.GridProgramCancelOrders {
				if manualGridOrderRefMatches(pending, ref) {
					lastAttempt = pending.LastAttemptAtMS
					break
				}
			}
			if nowMS-lastAttempt >= 1000 {
				markManualGridProgramCancel(st, ref, nowMS)
				if !e.persistCancelIntentLocked(st) {
					st.Note = "程序撤单标记保存失败，未发送撤单重试"
					st.RetryAt = time.Now().Add(5 * time.Second)
					return false
				}
				if cancelErr := e.cancelManualGridOrderRef(st, ref); cancelErr != nil && !isOrderNotFound(cancelErr) {
					st.Note = fmt.Sprintf("程序撤销旧网格订单失败，等待重试：%v", cancelErr)
					st.RetryAt = time.Now().Add(2 * time.Second)
					return false
				}
			}
			st.Note = "正在确认程序撤销的旧网格订单，暂不重建"
			st.RetryAt = time.Now().Add(500 * time.Millisecond)
			return false
		}
		switch status {
		case "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED", "FILLED", "FINISHED":
			for i := range st.GridLevels {
				if manualGridLevelMatchesRef(&st.GridLevels[i], ref) {
					e.applyManualGridOrderExecution(st, &st.GridLevels[i], latest)
					break
				}
			}
			if manualGridExecutedQty(latest, 0) > e.qtyTolerance(st.Symbol) {
				settleUntil := nowMS + 1500
				if settleUntil > st.GridProgramCancelSettleUntilMS {
					st.GridProgramCancelSettleUntilMS = settleUntil
				}
			}
			forgetManualGridProgramCancel(st, ref)
		default:
			st.Note = fmt.Sprintf("程序撤销的网格订单状态 %s 未确认，等待查询", latest.Status)
			st.RetryAt = time.Now().Add(time.Second)
			return false
		}
	}
	e.saveStateLocked()
	if len(st.GridProgramCancelOrders) > 0 || st.GridProgramCancelSettleUntilMS > time.Now().UnixMilli() {
		st.RetryAt = time.Now().Add(300 * time.Millisecond)
		return false
	}
	st.GridProgramCancelSettleUntilMS = 0
	st.RetryAt = time.Time{}
	return true
}

func (e *Engine) cancelManualGridOrders(st *SymState, orders []Order) bool {
	if e.cli == nil {
		st.Note = "缺少交易客户端，手开网格订单无法撤销"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	}
	refs := make([]ManualGridOrderRef, 0, len(st.GridLevels)+len(orders))
	addRef := func(ref ManualGridOrderRef) {
		if ref.OrderID <= 0 && strings.TrimSpace(ref.ClientOrderID) == "" {
			return
		}
		for i := range refs {
			if manualGridOrderRefMatches(refs[i], ref) {
				if refs[i].OrderID <= 0 && ref.OrderID > 0 {
					refs[i].OrderID = ref.OrderID
				}
				if refs[i].ClientOrderID == "" {
					refs[i].ClientOrderID = ref.ClientOrderID
				}
				return
			}
		}
		refs = append(refs, ref)
	}
	for _, level := range st.GridLevels {
		addRef(ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
	}
	for _, o := range orders {
		if e.isManualGridOrderFor(st, o) && manualGridActiveStatus(o.Status) {
			addRef(ManualGridOrderRef{OrderID: o.OrderID, ClientOrderID: o.ClientOrderID})
		}
	}
	nowMS := time.Now().UnixMilli()
	for _, ref := range refs {
		markManualGridProgramCancel(st, ref, nowMS)
	}
	if len(refs) > 0 {
		// 撤单请求前先写入撤单意图，防止交易所延迟返回 CANCELED 时
		// 被下一轮误判为用户在手机上撤单。
		if !e.persistCancelIntentLocked(st) {
			st.Note = "程序撤单标记保存失败，未发送撤单请求"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
	}
	for _, ref := range refs {
		if err := e.cancelManualGridOrderRef(st, ref); err != nil && !isOrderNotFound(err) {
			label := ref.ClientOrderID
			if ref.OrderID > 0 {
				label = fmt.Sprintf("#%d", ref.OrderID)
			}
			st.Note = fmt.Sprintf("手开网格订单 %s 撤销失败，暂停自动操作", label)
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.logf("[%s] 手开网格订单 %s 撤销失败：%v", st.Symbol, label, err)
			return false
		}
	}
	if e.ordMap != nil {
		delete(e.ordMap, st.Symbol)
	}
	return true
}

func (e *Engine) manualGridPriceKey(symbol string, price float64) string {
	if f := e.filts[symbol]; f != nil {
		if tick, err := strconv.ParseFloat(f.TickSize, 64); err == nil && tick > 0 {
			return strconv.FormatInt(int64(math.Round(price/tick)), 10)
		}
	}
	return strconv.FormatFloat(price, 'f', 12, 64)
}

func (e *Engine) manualGridMinQty(symbol string, price float64) float64 {
	minQty := 0.0
	if f := e.filts[symbol]; f != nil {
		if v, err := strconv.ParseFloat(f.MinQty, 64); err == nil && v > minQty {
			minQty = v
		}
		if v, err := strconv.ParseFloat(f.MinNotional, 64); err == nil && v > 0 && price > 0 {
			if notionalQty := v / price; notionalQty > minQty {
				minQty = notionalQty
			}
		}
	}
	return minQty
}

func (e *Engine) buildManualGridLevelsForCount(st *SymState, count int) []ManualGridLevel {
	qty := e.roundManualGridQty(st.Symbol, st.GridQty)
	if qty <= 0 || count < 1 {
		return nil
	}
	chunk := e.roundManualGridQty(st.Symbol, qty/float64(count))
	levels := make([]ManualGridLevel, 0, count)
	priceIndex := map[string]int{}
	previousPrice := e.roundManualGridReplenishPrice(st.Symbol, st.Side, st.GridEntry)
	for i := 1; i <= count; i++ {
		levelQty := chunk
		if i == count {
			levelQty = e.roundManualGridQty(st.Symbol, qty-chunk*float64(count-1))
		}
		if levelQty <= 0 {
			continue
		}
		price := st.GridEntry * (1 + float64(st.Side)*e.cfg.ManualGridRangePct/100*float64(i)/float64(count))
		price = e.roundManualGridPrice(st.Symbol, st.Side, price)
		if price <= 0 {
			continue
		}
		key := e.manualGridPriceKey(st.Symbol, price)
		if previous, ok := priceIndex[key]; ok {
			// 价格精度不足时多个理论档位可能落在同一价格；合并数量，
			// 避免同一张交易所订单被错误匹配给多档，同时不丢持仓数量。
			levels[previous].Qty = e.roundManualGridQty(st.Symbol, levels[previous].Qty+levelQty)
			previousPrice = price
			continue
		}
		priceIndex[key] = len(levels)
		level := ManualGridLevel{Price: price, ClosePrice: price, ReplenishPrice: previousPrice, Qty: levelQty, Role: "close"}
		if manualGridReplenishMode(e.cfg) == manualGridReplenishStep {
			level.DynamicStep = e.dynamicGridStep(st.Symbol, st.Side, st.GridEntry*e.cfg.ManualGridRangePct/100/float64(count))
			e.updateDynamicReplenishPrice(st.Symbol, st.Side, &level)
			if level.ReplenishPrice <= 0 {
				return nil
			}
		}
		levels = append(levels, level)
		previousPrice = price
	}
	for _, level := range levels {
		if level.Qty+e.qtyTolerance(st.Symbol) < e.manualGridMinQty(st.Symbol, level.Price) {
			return nil
		}
		if manualGridReplenishMode(e.cfg) == manualGridReplenishStep && level.Qty+e.qtyTolerance(st.Symbol) < e.manualGridMinQty(st.Symbol, level.ReplenishPrice) {
			// 回补价可能低于减仓价（多单）或高于减仓价（空单），
			// 因此同一档数量必须同时满足两个价格的最小下单要求。
			return nil
		}
	}
	return levels
}

func (e *Engine) buildManualGridLevels(st *SymState) []ManualGridLevel {
	count := e.cfg.ManualGridLevels
	if count < 1 {
		count = 1
	}
	// 如果每档数量达不到交易所最小数量/最小名义价值，逐步减少档数，
	// 直到每一档都可合法下单；若连一档都不满足，则返回空并暂停。
	for candidate := count; candidate >= 1; candidate-- {
		if levels := e.buildManualGridLevelsForCount(st, candidate); len(levels) > 0 {
			return levels
		}
	}
	return nil
}

func (e *Engine) matchManualGridOrders(st *SymState, orders []Order) {
	used := map[int64]bool{}
	for i := range st.GridLevels {
		level := &st.GridLevels[i]
		for j := range orders {
			o := orders[j]
			if used[o.OrderID] || !manualGridActiveStatus(o.Status) {
				continue
			}
			if e.isManualGridOrderForSide(st, o, e.manualGridLevelSide(st, level)) && math.Abs(manualGridOrderPrice(o)-level.Price) <= e.priceTolerance(st.Symbol) {
				level.OrderID = o.OrderID
				level.ClientOrderID = o.ClientOrderID
				used[o.OrderID] = true
				break
			}
		}
	}
}

func manualGridOrderPrice(o Order) float64 {
	v, _ := strconv.ParseFloat(o.Price, 64)
	return v
}

func (e *Engine) priceTolerance(symbol string) float64 {
	if f := e.filts[symbol]; f != nil {
		if tick, err := strconv.ParseFloat(f.TickSize, 64); err == nil && tick > 0 {
			// 允许浮点解析误差，但不能跨到相邻价格档，否则一张单
			// 可能被错误认领给另一档。
			return tick * 0.51
		}
	}
	return 1e-8
}

func manualGridRemainingQty(o Order) float64 {
	orig, err := strconv.ParseFloat(o.OrigQty, 64)
	if err != nil || orig <= 0 {
		return 0
	}
	filled, err := strconv.ParseFloat(o.ExecutedQty, 64)
	if err != nil || filled < 0 {
		filled = 0
	}
	left := orig - filled
	if left < 0 {
		return 0
	}
	return left
}

func manualGridExecutedQty(o *Order, fallback float64) float64 {
	if o != nil {
		if qty, err := strconv.ParseFloat(o.ExecutedQty, 64); err == nil && qty > 0 {
			return qty
		}
	}
	return fallback
}

// applyManualGridOrderExecution 将某档订单新增的累计成交量记入程序预期仓位。
// AppliedQty 持久化保存，避免 200ms 轮询/重启时重复记同一笔成交。
func (e *Engine) applyManualGridOrderExecution(st *SymState, level *ManualGridLevel, order *Order) float64 {
	if st == nil || level == nil || order == nil || !st.GridExpectedQtySet {
		return 0
	}
	filled := manualGridExecutedQty(order, 0)
	if strings.EqualFold(strings.TrimSpace(order.Status), "FILLED") || strings.EqualFold(strings.TrimSpace(order.Status), "FINISHED") {
		filled = manualGridExecutedQty(order, level.Qty)
	}
	if filled > level.Qty && level.Qty > 0 {
		filled = level.Qty
	}
	tol := e.qtyTolerance(st.Symbol)
	if filled+tol < level.AppliedQty {
		st.Note = "网格订单累计成交量回退，暂停仓位同步"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return 0
	}
	delta := filled - level.AppliedQty
	if delta <= tol {
		return 0
	}
	if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
		st.GridExpectedQty += delta
	} else {
		st.GridExpectedQty -= delta
		if st.GridExpectedQty < tol {
			st.GridExpectedQty = 0
		}
	}
	level.AppliedQty = filled
	if st.GridPositionSyncPendingAt == 0 {
		st.GridPositionSyncPendingAt = time.Now().UnixMilli()
	}
	e.saveStateLocked()
	return delta
}

func (e *Engine) manualGridExpectedPositionQty(st *SymState, pos *PositionRisk, orders []Order) (float64, bool) {
	if st == nil || pos == nil {
		return 0, false
	}
	if !st.GridExpectedQtySet {
		// 兼容旧状态：从原始网格数量和当前档位角色反推程序已减/回补量。
		// 只有确认所有带订单引用的订单仍在活动快照中才完成迁移；若订单
		// 刚好消失，先让状态机查询终态，避免把成交重复计入或误认手动加仓。
		observed := make(map[int]float64, len(st.GridLevels))
		expected := st.GridQty
		if expected <= 0 {
			expected = newQtyFloat(pos)
		}
		for i := range st.GridLevels {
			level := &st.GridLevels[i]
			if level.Role == "open" || (level.Role == "close" && level.Filled) {
				expected -= level.Qty
			}
			if level.OrderID <= 0 && strings.TrimSpace(level.ClientOrderID) == "" {
				continue
			}
			found := false
			for j := range orders {
				if (level.OrderID > 0 && orders[j].OrderID == level.OrderID) ||
					(level.ClientOrderID != "" && strings.EqualFold(orders[j].ClientOrderID, level.ClientOrderID)) {
					if !manualGridActiveStatus(orders[j].Status) {
						return newQtyFloat(pos), false
					}
					observed[i] = manualGridExecutedQty(&orders[j], 0)
					if level.Role == "open" {
						expected += observed[i]
					} else {
						expected -= observed[i]
					}
					found = true
					break
				}
			}
			if !found {
				return newQtyFloat(pos), false
			}
		}
		if expected < e.qtyTolerance(st.Symbol) {
			expected = 0
		}
		st.GridExpectedQty = expected
		st.GridExpectedQtySet = true
		for i, qty := range observed {
			st.GridLevels[i].AppliedQty = qty
		}
		e.saveStateLocked()
		return st.GridExpectedQty, true
	}
	if orders == nil {
		return st.GridExpectedQty, false
	}
	for i := range st.GridLevels {
		level := &st.GridLevels[i]
		if level.Filled || (level.OrderID <= 0 && strings.TrimSpace(level.ClientOrderID) == "") {
			continue
		}
		var found *Order
		for j := range orders {
			if (level.OrderID > 0 && orders[j].OrderID == level.OrderID) ||
				(level.ClientOrderID != "" && strings.EqualFold(orders[j].ClientOrderID, level.ClientOrderID)) {
				found = &orders[j]
				break
			}
		}
		if found == nil || !manualGridActiveStatus(found.Status) {
			// 订单从活动快照消失时，必须先由 stepManualGrid 查询最终状态。
			// 在它被确认成交/撤销前，不用仓位差去猜测是手动加仓。
			return st.GridExpectedQty, false
		}
		e.applyManualGridOrderExecution(st, level, found)
	}
	return st.GridExpectedQty, true
}

func (e *Engine) manualGridPositionAdded(st *SymState, pos *PositionRisk, orders []Order) (bool, bool) {
	if st == nil || pos == nil || pos.Amt() == 0 {
		return false, false
	}
	if sign(pos.Amt()) != st.Side {
		return true, true
	}
	expected, known := e.manualGridExpectedPositionQty(st, pos, orders)
	if !known {
		return false, false
	}
	actual := newQtyFloat(pos)
	tol := e.qtyTolerance(st.Symbol)
	if st.GridPositionSyncPendingAt != 0 {
		if math.Abs(actual-expected) <= tol {
			st.GridPositionSyncPendingAt = 0
			e.saveStateLocked()
		} else if time.Now().UnixMilli()-st.GridPositionSyncPendingAt < 5000 {
			return false, true
		} else {
			// 成交已被交易所确认 5 秒仍未与仓位快照对齐，记录后再允许
			// 判断外部加仓，避免短暂的成交/持仓接口时序差造成误重建。
			st.GridPositionSyncPendingAt = 0
		}
	}
	return actual > expected+tol, true
}

func clearManualGridOrder(level *ManualGridLevel) {
	if level == nil {
		return
	}
	level.OrderID = 0
	level.ClientOrderID = ""
	level.ProgramCancelPending = false
}

func manualGridTerminalRetryDelay(level *ManualGridLevel, now time.Time) time.Duration {
	if level == nil {
		return 5 * time.Second
	}
	if level.TerminalRetryCount < 0 {
		level.TerminalRetryCount = 0
	}
	level.TerminalRetryCount++
	seconds := 5
	switch level.TerminalRetryCount {
	case 2:
		seconds = 10
	case 3:
		seconds = 20
	case 4:
		seconds = 40
	case 5:
		seconds = 60
	default:
		if level.TerminalRetryCount > 5 {
			seconds = 60
		}
	}
	delay := time.Duration(seconds) * time.Second
	level.RetryAfterMS = now.Add(delay).UnixMilli()
	return delay
}

func manualGridOrderRawField(raw json.RawMessage) string {
	if len(raw) == 0 || strings.EqualFold(strings.TrimSpace(string(raw)), "null") {
		return "-"
	}
	return strings.TrimSpace(string(raw))
}

func manualGridOrderTerminalDetails(order *Order) string {
	if order == nil {
		return "订单状态详情不可用"
	}
	return fmt.Sprintf("订单#%d side=%s positionSide=%s price=%s qty=%s/%s TIF=%s STP=%s expiryReason=%s(er=%s) preventedMatch=%s preventedQty=%s",
		order.OrderID, order.Side, order.PositionSide, order.Price, order.ExecutedQty, order.OrigQty,
		order.TimeInForce, order.SelfTradePreventionMode,
		manualGridOrderRawField(order.ExpiryReason), manualGridOrderRawField(order.StreamExpiryReason),
		manualGridOrderRawField(order.PreventedMatchID), manualGridOrderRawField(order.PreventedQuantity))
}

func isManualGridRetryableTerminal(status string) bool {
	switch strings.ToUpper(strings.TrimSpace(status)) {
	case "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED":
		return true
	default:
		return false
	}
}

func markManualGridPositionSyncPending(level *ManualGridLevel) {
	if level == nil {
		return
	}
	level.PositionSyncPending = true
	level.PositionSyncPendingAt = time.Now().UnixMilli()
}

func clearManualGridPositionSyncPending(level *ManualGridLevel) {
	if level == nil {
		return
	}
	level.PositionSyncPending = false
	level.PositionSyncPendingAt = 0
}

// manualGridPreviousPrice 根据固定网格锚点推导上一档价格，用于兼容旧 state.json
// 中没有 ClosePrice/ReplenishPrice 的网格状态。
func (e *Engine) manualGridPreviousPrice(st *SymState, closePrice float64) float64 {
	if st == nil || st.GridEntry <= 0 || st.Side == 0 || st.GridLevelCount <= 0 || st.GridRangePct <= 0 || closePrice <= 0 {
		return closePrice
	}
	stepPct := st.GridRangePct / float64(st.GridLevelCount)
	if stepPct <= 0 {
		return closePrice
	}
	levelIndex := int(math.Round(((closePrice/st.GridEntry - 1) * 100 / float64(st.Side)) / stepPct))
	if levelIndex < 1 {
		levelIndex = 1
	}
	previous := st.GridEntry * (1 + float64(st.Side)*stepPct*float64(levelIndex-1)/100)
	if levelIndex == 1 {
		return e.roundManualGridReplenishPrice(st.Symbol, st.Side, previous)
	}
	return e.roundManualGridPrice(st.Symbol, st.Side, previous)
}

func (e *Engine) ensureManualGridLevelPrices(st *SymState, level *ManualGridLevel) {
	if level == nil {
		return
	}
	if level.ClosePrice <= 0 {
		level.ClosePrice = level.Price
	}
	if level.ReplenishPrice <= 0 && level.DynamicStep == 0 {
		level.ReplenishPrice = e.manualGridPreviousPrice(st, level.ClosePrice)
	}
	if st != nil && manualGridReplenishMode(e.cfg) == manualGridReplenishStep {
		spacing := 0.0
		if st != nil && st.GridLevelCount > 0 {
			spacing = st.GridEntry * st.GridRangePct / 100 / float64(st.GridLevelCount)
		}
		e.ensureDynamicGridLevel(st.Symbol, st.Side, spacing, level)
	}
}

func (e *Engine) manualGridReplenishPrice(st *SymState, level *ManualGridLevel) float64 {
	e.ensureManualGridLevelPrices(st, level)
	if manualGridReplenishMode(e.cfg) == manualGridReplenishStep && (level.DynamicStep != 0 || level.ReplenishPrice > 0) {
		return level.ReplenishPrice
	}
	return level.ClosePrice
}

func (e *Engine) markManualGridCloseFilled(level *ManualGridLevel, filledQty float64) {
	e.markManualGridCloseFilledForSymbol("", level, filledQty)
}

func (e *Engine) markManualGridCloseFilledForSymbol(symbol string, level *ManualGridLevel, filledQty float64) {
	if filledQty > 0 {
		level.Qty = e.roundManualGridQty(symbol, filledQty)
		if level.Qty <= 0 {
			level.Qty = filledQty
		}
	}
	level.AppliedQty = 0
	mode := manualGridReplenishMode(e.cfg)
	if mode != manualGridReplenishNone {
		if level.ClosePrice <= 0 {
			level.ClosePrice = level.Price
		}
		if mode == manualGridReplenishStep && (level.DynamicStep != 0 || level.ReplenishPrice > 0) {
			level.Price = level.ReplenishPrice
		} else {
			level.Price = level.ClosePrice
		}
		level.Role = "open"
		level.ExpectedQty = 0
		level.Filled = false
		clearManualGridPositionSyncPending(level)
	} else {
		level.Role = "close"
		level.ExpectedQty = 0
		level.Filled = true
		clearManualGridPositionSyncPending(level)
	}
	clearManualGridOrder(level)
}

// handleManualGridCloseCanceled 处理减仓单撤销/过期时的成交部分。
// 订单可能先成交一部分再被撤掉：已成交部分进入回补周期，未成交部分
// 仍作为原价减仓档保留，避免把剩余数量静默丢掉。
func (e *Engine) handleManualGridCloseCanceled(st *SymState, index int, latest *Order) {
	if index < 0 || index >= len(st.GridLevels) {
		return
	}
	level := &st.GridLevels[index]
	e.applyManualGridOrderExecution(st, level, latest)
	e.ensureManualGridLevelPrices(st, level)
	tol := e.qtyTolerance(st.Symbol)
	filled := e.roundManualGridQty(st.Symbol, manualGridExecutedQty(latest, 0))
	if filled <= tol {
		level.AppliedQty = 0
		clearManualGridOrder(level)
		return
	}

	original := 0.0
	if latest != nil {
		original, _ = strconv.ParseFloat(latest.OrigQty, 64)
	}
	if original <= 0 {
		original = level.Qty
	}
	if original <= filled+tol {
		e.markManualGridCloseFilledForSymbol(st.Symbol, level, filled)
		return
	}

	remaining := e.roundManualGridQty(st.Symbol, original-filled)
	if remaining <= tol || remaining+tol < e.manualGridMinQty(st.Symbol, level.Price) {
		// 剩余数量已低于交易所允许的最小下单单位，不能反复提交必败订单。
		e.markManualGridCloseFilledForSymbol(st.Symbol, level, filled)
		st.Note = "网格减仓单部分成交后剩余数量低于最小下单量，已停止该档"
		return
	}

	closePrice := level.ClosePrice
	if closePrice <= 0 {
		closePrice = level.Price
	}
	level.ClosePrice = closePrice
	level.Price = closePrice
	level.Qty = remaining
	level.Role = "close"
	level.ExpectedQty = 0
	level.Filled = false
	level.AppliedQty = 0
	markManualGridPositionSyncPending(level)
	clearManualGridOrder(level)
	if manualGridReplenishMode(e.cfg) != manualGridReplenishNone {
		openPrice := e.manualGridReplenishPrice(st, level)
		st.GridLevels = append(st.GridLevels, ManualGridLevel{
			Price:          openPrice,
			ClosePrice:     closePrice,
			ReplenishPrice: level.ReplenishPrice,
			DynamicStep:    level.DynamicStep,
			Qty:            filled,
			Role:           "open",
			AppliedQty:     0,
		})
	}
}

// handleManualGridReentryCanceled 处理回补单部分成交后撤销的情况：已买回的数量
// 恢复为原减仓档，尚未买回的数量继续留在回补价等待，避免丢失回补数量。
func (e *Engine) handleManualGridReentryCanceled(st *SymState, index int, latest *Order) {
	if index < 0 || index >= len(st.GridLevels) {
		return
	}
	level := &st.GridLevels[index]
	e.applyManualGridOrderExecution(st, level, latest)
	e.ensureManualGridLevelPrices(st, level)
	tol := e.qtyTolerance(st.Symbol)
	filled := e.roundManualGridQty(st.Symbol, manualGridExecutedQty(latest, 0))
	if filled <= tol {
		level.AppliedQty = 0
		clearManualGridOrder(level)
		return
	}

	original := 0.0
	if latest != nil {
		original, _ = strconv.ParseFloat(latest.OrigQty, 64)
	}
	if original <= 0 {
		original = level.Qty
	}
	if original <= filled+tol {
		level.Qty = filled
		level.AppliedQty = 0
		e.completeDynamicGridReentry(st.Symbol, st.Side, level)
		return
	}

	remaining := e.roundManualGridQty(st.Symbol, original-filled)
	closePrice := level.ClosePrice
	if closePrice <= 0 {
		closePrice = level.Price
	}
	openPrice := level.Price
	remainingLevel := *level
	level.Qty = filled
	e.completeDynamicGridReentry(st.Symbol, st.Side, level)

	if remaining > tol && remaining+tol >= e.manualGridMinQty(st.Symbol, openPrice) {
		remainingLevel.ClosePrice = closePrice
		remainingLevel.Price = openPrice
		remainingLevel.ReplenishPrice = openPrice
		remainingLevel.Qty = remaining
		remainingLevel.AppliedQty = 0
		remainingLevel.ExpectedQty = 0
		clearManualGridOrder(&remainingLevel)
		clearManualGridPositionSyncPending(&remainingLevel)
		st.GridLevels = append(st.GridLevels, remainingLevel)
	} else {
		st.Note = "网格回补单部分成交后剩余数量低于最小下单量，已恢复已回补数量的减仓档"
	}
}

func markManualGridReentryFilled(level *ManualGridLevel) {
	if level.ClosePrice > 0 {
		level.Price = level.ClosePrice
	}
	level.Role = "close"
	level.ExpectedQty = 0
	level.Filled = false
	level.AppliedQty = 0
	markManualGridPositionSyncPending(level)
	clearManualGridOrder(level)
}

// recoverManualGridPartialTerminal 处理可自动恢复的交易所终态部分成交单。
// 调用方只对 EXPIRED/REJECTED 使用它；用户主动 CANCELED 即使部分成交，
// 也必须按用户的约定停止整个币种策略。
func (e *Engine) recoverManualGridPartialTerminal(st *SymState, index int, latest *Order) bool {
	if st == nil || index < 0 || index >= len(st.GridLevels) || latest == nil {
		return false
	}
	filled := manualGridExecutedQty(latest, 0)
	if filled <= e.qtyTolerance(st.Symbol) {
		return false
	}
	level := &st.GridLevels[index]
	kind := "减仓"
	if level.Role == "open" {
		kind = "回补"
		e.handleManualGridReentryCanceled(st, index, latest)
	} else {
		e.handleManualGridCloseCanceled(st, index, latest)
	}
	e.logf("[%s] 网格%s单终态%s但已成交 %s，已恢复剩余数量和对应档位，不停止策略", st.Symbol, kind, latest.Status, FmtQty(filled, e.filts[st.Symbol]))
	return true
}

func (e *Engine) retryManualGridTerminalOrder(st *SymState, level *ManualGridLevel, latest *Order, kind string) {
	delay := manualGridTerminalRetryDelay(level, time.Now())
	clearManualGridOrder(level)
	st.Note = fmt.Sprintf("网格%s单状态为%s，保留策略并等待该档重挂", kind, strings.ToUpper(strings.TrimSpace(latest.Status)))
	e.logf("[%s] 网格%s单终态%s，未判定为人工撤单；%.0f秒后仅重挂该档，其他网格单保持不动。%s",
		st.Symbol, kind, latest.Status, delay.Seconds(), manualGridOrderTerminalDetails(latest))
}

func (e *Engine) recoverManualGridPartialRetryableTerminal(st *SymState, index int, latest *Order, kind string) bool {
	before := len(st.GridLevels)
	if !e.recoverManualGridPartialTerminal(st, index, latest) {
		return false
	}
	delay := manualGridTerminalRetryDelay(&st.GridLevels[index], time.Now())
	deadline := st.GridLevels[index].RetryAfterMS
	retryCount := st.GridLevels[index].TerminalRetryCount
	for i := before; i < len(st.GridLevels); i++ {
		st.GridLevels[i].RetryAfterMS = deadline
		st.GridLevels[i].TerminalRetryCount = retryCount
	}
	e.logf("[%s] 网格%s单终态%s含部分成交，已恢复剩余档和回补档；%.0f秒后再提交相关档位。%s",
		st.Symbol, kind, latest.Status, delay.Seconds(), manualGridOrderTerminalDetails(latest))
	return true
}

func (e *Engine) stepManualGrid(st *SymState, pos *PositionRisk, orders []Order, price float64) {
	if st.Entry <= 0 || st.Side == 0 {
		return
	}
	if time.Now().Before(st.RetryAt) {
		return
	}
	if e.cli == nil {
		st.Note = "缺少交易客户端，手开网格暂停"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	// 切换模式时，先清理原有移动止盈/止损，下一拍再挂网格。
	if st.TPOrder != 0 || st.SLOrder != 0 {
		if !e.cancelOurProtection(st) {
			return
		}
		return
	}
	if !e.reconcileManualGridProgramCancels(st, orders) {
		return
	}
	// 外部条件止盈单与程序网格可以同时存在：外部单负责用户指定的
	// 条件止盈，网格单继续负责分批减仓。只有外部单真正成交后，才撤掉
	// 本程序网格，避免两套订单在同一时刻继续占用同一份仓位。
	var ext *Order
	if orders != nil {
		ext = findExistingTP(orders, st.Side, price, e.hedge)
	}
	// 极短竞态下，刷新结果可能已经带回外部单的终态，但本地还没有
	// 保存过它的订单号；同样按成交/撤销分别处理，不能继续挂旧网格。
	if ext == nil && orders != nil && st.ExtTPOrder == 0 {
		if terminal := findTerminalExternalTP(orders, st.Side, price, e.hedge); terminal != nil {
			st.ExtTP = describeOrder(terminal)
			st.ExtTPOrder = terminal.OrderID
			switch strings.ToUpper(strings.TrimSpace(terminal.Status)) {
			case "FILLED", "TRIGGERED", "FINISHED":
				if !e.cancelManualGridOrders(st, orders) {
					return
				}
				e.resetManualGridState(st)
				st.ExtTPFilled = true
				st.Note = "外部止盈已成交，等待持仓状态刷新"
				st.RetryAt = time.Now().Add(2 * time.Second)
				e.saveStateLocked()
				return
			case "CANCELED", "EXPIRED", "REJECTED":
				st.ExtTP = ""
				st.ExtTPOrder = 0
				st.ExtTPFilled = false
				st.ExtTPCanceled = true
				st.Note = "外部止盈单已取消，恢复手开网格"
			}
		}
	}
	if ext != nil {
		st.ExtTP = describeOrder(ext)
		st.ExtTPOrder = ext.OrderID
		st.ExtTPFilled = false
		st.ExtTPCanceled = false
		st.Note = "外部条件止盈已挂，网格继续运行"
	}
	// 外部条件单可能刚刚成交/撤销，已经不在当前挂单快照中；先核对
	// 最终状态，不能把它当成网格单被手动撤销。成交后先撤掉程序网格，
	// 并保留“已成交”标记，等待持仓快照确认归零后结束本轮。
	if st.ExtTPOrder != 0 && ext == nil {
		latest, err := e.getManagedTPOrder(st.Symbol, st.ExtTPOrder)
		if err != nil {
			st.Note = "外部止盈单状态未知，网格暂不新增订单"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return
		}
		switch strings.ToUpper(strings.TrimSpace(latest.Status)) {
		case "FILLED", "TRIGGERED", "FINISHED":
			if !st.ExtTPFilled {
				if !e.cancelManualGridOrders(st, orders) {
					return
				}
				e.resetManualGridState(st)
				st.ExtTPFilled = true
				e.logf("[%s] 外部条件止盈已成交，已撤销本程序网格挂单，等待持仓状态确认", st.Symbol)
			}
			st.Note = "外部止盈已成交，等待持仓状态刷新"
			st.RetryAt = time.Now().Add(2 * time.Second)
			return
		case "CANCELED", "EXPIRED", "REJECTED":
			st.ExtTP = ""
			st.ExtTPOrder = 0
			st.ExtTPFilled = false
			st.ExtTPCanceled = true
			st.Note = "外部止盈单已取消，恢复手开网格"
			st.RetryAt = time.Time{}
		default:
			// 外部单仍处于 NEW/PENDING 等活动状态时，按“已挂单”处理：
			// 不撤网格，也不暂停当前策略。只有状态无法确认时才等待重试。
			st.Note = fmt.Sprintf("外部止盈单状态 %s，网格继续运行", latest.Status)
		}
	}
	replenishMode := manualGridReplenishMode(e.cfg)
	if st.GridEntry > 0 {
		if st.GridReplenishMode == "" {
			hasOpen := false
			for _, level := range st.GridLevels {
				if level.Role == "open" {
					hasOpen = true
					break
				}
			}
			// 旧版状态没有记录回补模式；如果直接切到价差回补，
			// 先撤掉旧的同价回补单，避免沿用错误价格。
			if replenishMode == manualGridReplenishStep && hasOpen {
				if !e.cancelManualGridOrders(st, orders) {
					return
				}
				e.resetManualGridState(st)
				st.Note = "已切换价差回补模式，准备重建网格"
				return
			}
			st.GridReplenishMode = replenishMode
		} else if st.GridReplenishMode != replenishMode {
			if !e.cancelManualGridOrders(st, orders) {
				return
			}
			e.resetManualGridState(st)
			st.Note = "网格回补模式已改变，准备按新模式重建"
			return
		}
	}

	// GridEntry 是本轮网格的固定价格锚点。循环回补成交后，交易所的
	// 持仓均价可能变化，但不应因此重建并移动原有网格；只有配置档数/区间
	// 变化才需要撤单重建，手动加仓则已在 stepSym 中先被识别。
	if st.GridEntry > 0 && (math.Abs(st.GridRangePct-e.cfg.ManualGridRangePct) > 1e-9 || st.GridLevelCount != e.cfg.ManualGridLevels) {
		if !e.cancelManualGridOrders(st, orders) {
			return
		}
		e.resetManualGridState(st)
		// 撤单后的当前 orders 仍可能是本拍的旧快照，不能马上拿它
		// 去匹配新网格，否则旧订单会被误认成新网格已挂出。
		// resetManualGridState 会使本币种订单快照失效，下一次刷新后再重建。
		return
	}
	if st.GridEntry <= 0 {
		st.GridEntry = pos.Entry()
		st.GridQty = newQtyFloat(pos)
		if !st.GridExpectedQtySet {
			st.GridExpectedQty = st.GridQty
			st.GridExpectedQtySet = true
		}
		st.GridRangePct = e.cfg.ManualGridRangePct
		st.GridLevelCount = e.cfg.ManualGridLevels
		st.GridReplenishMode = replenishMode
		st.GridLevels = e.buildManualGridLevels(st)
		e.matchManualGridOrders(st, orders)
		if len(st.GridLevels) == 0 {
			st.Note = "持仓数量不足以按当前精度拆分网格"
			st.RetryAt = time.Now().Add(10 * time.Second)
			return
		}
		e.logf("[%s] 检测到%s手动仓位，准备挂%d档网格：均价 %s，区间 %.2f%%", st.Symbol, sideName(st.Side), len(st.GridLevels), FmtPrice(st.GridEntry, e.filts[st.Symbol]), st.GridRangePct)
	}
	for i := range st.GridLevels {
		e.ensureManualGridLevelPrices(st, &st.GridLevels[i])
		if st.GridLevels[i].Role != "open" {
			st.GridLevels[i].Role = "close"
			st.GridLevels[i].Price = st.GridLevels[i].ClosePrice
		}
	}
	// 从循环回补切回一次性网格时，撤掉尚未成交的回补单并重新挂减仓单。
	if manualGridReplenishMode(e.cfg) == manualGridReplenishNone {
		for _, level := range st.GridLevels {
			if level.Role == "open" {
				if !e.cancelManualGridOrders(st, orders) {
					return
				}
				e.resetManualGridState(st)
				st.Note = "已关闭网格自动回补，准备恢复一次性减仓网格"
				return
			}
		}
	}

	currentQty := newQtyFloat(pos)
	if currentQty > e.qtyTolerance(st.Symbol) {
		for i := range st.GridLevels {
			clearManualGridPositionSyncPending(&st.GridLevels[i])
		}
	}
	remainingOpen := 0.0
	activeCloseClientIDs := map[string]bool{}
	for _, o := range orders {
		if e.isManualGridCloseOrderFor(st, o) && manualGridActiveStatus(o.Status) {
			remainingOpen += manualGridRemainingQty(o)
			if strings.TrimSpace(o.ClientOrderID) != "" {
				activeCloseClientIDs[o.ClientOrderID] = true
			}
		}
	}
	for _, level := range st.GridLevels {
		if level.Role != "open" && !level.Filled && level.OrderID <= 0 && level.ClientOrderID != "" && !activeCloseClientIDs[level.ClientOrderID] {
			// 订单已提交但 orderId 尚未返回时，OpenOrders 看不到它；
			// 先把这笔客户端订单视为已占用的减仓数量，避免同拍重复挂单。
			remainingOpen += level.Qty
		}
	}
	if remainingOpen > currentQty+e.qtyTolerance(st.Symbol) {
		// 持仓接口和 OpenOrders 接口不是同一个快照：减仓成交后，
		// 持仓数量可能已经减少，但旧挂单快照仍短暂包含刚成交的订单。
		// 旧逻辑在这里立即撤掉整组网格，正是“价格波动时全部止盈单消失”
		// 的主要来源。先等待两个接口同步；只有不一致持续数秒，才按异常
		// 状态重建，避免把一次正常成交当成用户手动操作。
		nowMS := time.Now().UnixMilli()
		if st.GridMismatchSince == 0 {
			st.GridMismatchSince = nowMS
		}
		if nowMS-st.GridMismatchSince < 3000 {
			st.Note = fmt.Sprintf("网格减仓数量暂时等待同步（挂单 %.8g > 持仓 %.8g）", remainingOpen, currentQty)
			st.RetryAt = time.Now().Add(500 * time.Millisecond)
			e.saveStateLocked()
			return
		}
		e.logf("[%s] 网格减仓数量与持仓持续不一致（挂单 %.8g > 持仓 %.8g），撤旧单后按当前持仓重建", st.Symbol, remainingOpen, currentQty)
		if !e.cancelManualGridOrders(st, orders) {
			return
		}
		e.resetManualGridState(st)
		st.Note = "网格减仓数量持续与持仓不一致，已按当前仓位准备重建"
		return
	}
	st.GridMismatchSince = 0

	openByID := map[int64]bool{}
	for _, o := range orders {
		if e.isManualGridOrderFor(st, o) && manualGridActiveStatus(o.Status) {
			openByID[o.OrderID] = true
		}
	}
	hadError := false
	reservedCloseQty := remainingOpen
	for i := 0; i < len(st.GridLevels); i++ {
		level := &st.GridLevels[i]
		if level.Role != "open" {
			level.Role = "close"
		}
		if level.RetryAfterMS > 0 {
			if waitMS := level.RetryAfterMS - time.Now().UnixMilli(); waitMS > 0 {
				st.Note = fmt.Sprintf("网格第%d档遇到交易所终态，%.1f秒后重试该档", i+1, float64(waitMS)/1000)
				hadError = true
				continue
			}
			level.RetryAfterMS = 0
		}
		if level.OrderID > 0 {
			if openByID[level.OrderID] {
				for j := range orders {
					if orders[j].OrderID == level.OrderID {
						e.applyManualGridOrderExecution(st, level, &orders[j])
						break
					}
				}
				continue
			}
			// 先查询消失订单的最终状态，避免把手动撤单误判成成交。
			var latest *Order
			var queryErr error
			if e.cli != nil {
				latest, queryErr = e.cli.GetOrder(st.Symbol, level.OrderID)
			}
			if queryErr != nil && !isOrderNotFound(queryErr) {
				st.Note = fmt.Sprintf("网格订单 #%d 状态查询失败，暂停自动操作", level.OrderID)
				st.RetryAt = time.Now().Add(5 * time.Second)
				hadError = true
				continue
			}
			if isOrderNotFound(queryErr) {
				ref := ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID}
				if manualGridProgramCancelPending(st, ref) {
					forgetManualGridProgramCancel(st, ref)
					continue
				}
				forgetManualGridProgramCancel(st, ref)
				e.disableRoundtrip(st, "网格订单已不存在且无法确认成交状态，已停止该币种策略")
				return
			}
			if queryErr == nil && latest != nil && (strings.EqualFold(latest.Status, "FILLED") || strings.EqualFold(latest.Status, "FINISHED")) {
				e.applyManualGridOrderExecution(st, level, latest)
				if level.Role == "open" {
					e.completeDynamicGridReentry(st.Symbol, st.Side, level)
				} else {
					e.markManualGridCloseFilledForSymbol(st.Symbol, level, manualGridExecutedQty(latest, level.Qty))
				}
				continue
			} else if queryErr == nil && latest != nil && (strings.EqualFold(latest.Status, "CANCELED") || isManualGridRetryableTerminal(latest.Status)) {
				kind := "减仓"
				if level.Role == "open" {
					kind = "回补"
				}
				if isManualGridRetryableTerminal(latest.Status) {
					if e.recoverManualGridPartialRetryableTerminal(st, i, latest, kind) {
						continue
					}
					e.retryManualGridTerminalOrder(st, level, latest, kind)
					hadError = true
					continue
				}
				if manualGridProgramCancelPending(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID}) {
					forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
					continue
				}
				forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
				e.logf("[%s] 网格%s单已确认 CANCELED，按人工撤单停止该币种策略。%s", st.Symbol, kind, manualGridOrderTerminalDetails(latest))
				e.disableRoundtrip(st, fmt.Sprintf("检测到网格%s单被手动撤销，已停止该币种策略", kind))
				return
			} else if queryErr == nil && latest == nil {
				e.disableRoundtrip(st, "网格订单最终状态无法确认，已停止该币种策略")
				return
			} else if queryErr == nil && latest != nil && (strings.EqualFold(latest.Status, "NEW") || strings.EqualFold(latest.Status, "PARTIALLY_FILLED") || strings.EqualFold(latest.Status, "PENDING_NEW") || strings.EqualFold(latest.Status, "PENDING_CANCEL")) {
				e.applyManualGridOrderExecution(st, level, latest)
				// 查询结果表明订单仍然存在，即使 OpenOrders 快照暂时漏掉，
				// 也必须保留引用并等待下一轮，不能立即重复下单。
				// 若是减仓单，还要把漏掉的剩余数量计入占用量，
				// 防止同一拍再挂一张超出持仓的减仓单。
				if level.Role != "open" {
					reserved := manualGridRemainingQty(*latest)
					if reserved <= e.qtyTolerance(st.Symbol) {
						reserved = level.Qty
					}
					reservedCloseQty += reserved
				}
				continue
			} else if queryErr == nil && latest != nil {
				st.Note = fmt.Sprintf("网格订单 #%d 状态 %s 未确认，暂停自动操作", level.OrderID, latest.Status)
				st.RetryAt = time.Now().Add(5 * time.Second)
				hadError = true
				continue
			} else if level.Role == "open" && level.ExpectedQty > 0 && currentQty >= level.ExpectedQty-e.qtyTolerance(st.Symbol) {
				e.completeDynamicGridReentry(st.Symbol, st.Side, level)
			} else {
				clearManualGridOrder(level)
			}
			if level.OrderID != 0 || level.Filled {
				continue
			}
		}
		if level.Filled || level.Qty <= 0 {
			continue
		}
		if level.ClientOrderID != "" {
			o, err := e.cli.GetOrderByClientID(st.Symbol, level.ClientOrderID)
			if err == nil && o != nil {
				status := strings.ToUpper(strings.TrimSpace(o.Status))
				if status == "NEW" || status == "PARTIALLY_FILLED" || status == "PENDING_NEW" || status == "PENDING_CANCEL" {
					e.applyManualGridOrderExecution(st, level, o)
					if o.OrderID > 0 {
						level.OrderID = o.OrderID
					}
					if level.Role != "open" {
						reserved := manualGridRemainingQty(*o)
						if reserved <= e.qtyTolerance(st.Symbol) {
							reserved = level.Qty
						}
						reservedCloseQty += reserved
					}
					continue
				}
				if status == "FILLED" || status == "FINISHED" {
					e.applyManualGridOrderExecution(st, level, o)
					if level.Role == "open" {
						e.completeDynamicGridReentry(st.Symbol, st.Side, level)
					} else {
						e.markManualGridCloseFilledForSymbol(st.Symbol, level, manualGridExecutedQty(o, level.Qty))
					}
					continue
				}
				if status == "CANCELED" || isManualGridRetryableTerminal(status) {
					kind := "减仓"
					if level.Role == "open" {
						kind = "回补"
					}
					if isManualGridRetryableTerminal(status) {
						if e.recoverManualGridPartialRetryableTerminal(st, i, o, kind) {
							continue
						}
						e.retryManualGridTerminalOrder(st, level, o, kind)
						hadError = true
						continue
					}
					if manualGridProgramCancelPending(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID}) {
						forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
						continue
					}
					forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
					e.logf("[%s] 网格%s单已确认 CANCELED，按人工撤单停止该币种策略。%s", st.Symbol, kind, manualGridOrderTerminalDetails(o))
					e.disableRoundtrip(st, fmt.Sprintf("检测到网格%s单被手动撤销，已停止该币种策略", kind))
					return
				}
				st.Note = fmt.Sprintf("网格客户端订单 %s 状态未知，暂停自动操作", level.ClientOrderID)
				st.RetryAt = time.Now().Add(5 * time.Second)
				hadError = true
				continue
			}
			if err != nil && !isOrderNotFound(err) {
				// 查询失败不能清掉客户端订单号，否则下一拍会再发一张
				// 相同网格单，造成重复减仓/回补。
				st.Note = fmt.Sprintf("网格客户端订单 %s 查询失败，暂停自动操作", level.ClientOrderID)
				st.RetryAt = time.Now().Add(5 * time.Second)
				hadError = true
				continue
			}
			level.ClientOrderID = ""
		}
		clientID := "mgrid" + strconv.FormatInt(time.Now().UnixNano(), 36)
		if level.Price <= 0 {
			st.Note = "动态网格价格已到非正数边界，保留仓位并暂停该档"
			hadError = true
			continue
		}
		_, openSide, positionSide := e.manualGridSides(st)
		side := e.manualGridLevelSide(st, level)
		reduceOnly := side != openSide
		if !reduceOnly && manualGridReplenishMode(e.cfg) == manualGridReplenishNone {
			st.Note = "一次性减仓模式禁止提交回补单"
			hadError = true
			continue
		}
		// 平仓成交与持仓轮询存在极短竞态时，不要在仓位已经归零的情况下重新开仓。
		if !reduceOnly && currentQty <= e.qtyTolerance(st.Symbol) {
			continue
		}
		submittedQty := level.Qty
		if reduceOnly {
			available := currentQty - reservedCloseQty
			if available <= e.qtyTolerance(st.Symbol) {
				continue
			}
			if submittedQty > available {
				submittedQty = e.roundManualGridQty(st.Symbol, available)
				if submittedQty <= e.qtyTolerance(st.Symbol) {
					continue
				}
				level.Qty = submittedQty
			}
			if submittedQty+e.qtyTolerance(st.Symbol) < e.manualGridMinQty(st.Symbol, level.Price) {
				continue
			}
		} else if submittedQty+e.qtyTolerance(st.Symbol) < e.manualGridMinQty(st.Symbol, level.Price) {
			// 回补价与减仓价不同，较低的回补价可能需要更大的最小数量；
			// 不满足交易所规则时绝不提交必败订单。
			st.Note = "网格回补数量低于交易所最小下单量，等待可合法回补的数量"
			hadError = true
			continue
		}
		if ok, wait := e.reserveManualGridSubmitSlot(); !ok {
			st.Note = fmt.Sprintf("网格下单频率保护，剩余档位将在 %.1f 秒后继续", wait.Seconds())
			st.RetryAt = time.Now().Add(wait)
			hadError = true
			break
		}
		o, err := e.cli.PlaceManualGridLimitWithClientOrderID(st.Symbol, side, FmtQty(submittedQty, e.filts[st.Symbol]), FmtPrice(level.Price, e.filts[st.Symbol]), clientID, e.hedge, positionSide, reduceOnly)
		if err != nil {
			level.ClientOrderID = clientID
			if reduceOnly {
				reservedCloseQty += submittedQty
			}
			st.Note = map[bool]string{true: "网格减仓单下单失败：", false: "网格回补单下单失败："}[reduceOnly] + err.Error()
			st.RetryAt = time.Now().Add(10 * time.Second)
			hadError = true
			e.logf("[%s] 网格第%d档%s下单失败：%v —— 10秒后重试", st.Symbol, i+1, map[bool]string{true: "减仓", false: "回补"}[reduceOnly], err)
			continue
		}
		if o == nil || o.OrderID <= 0 {
			// 即使响应缺少 orderId，也必须保留本次 clientOrderId，
			// 下一轮先查询它，不能重新生成另一张订单。
			level.ClientOrderID = clientID
			if reduceOnly {
				reservedCloseQty += submittedQty
			}
			st.Note = map[bool]string{true: "网格减仓单未返回有效订单号", false: "网格回补单未返回有效订单号"}[reduceOnly]
			st.RetryAt = time.Now().Add(10 * time.Second)
			hadError = true
			continue
		}
		level.OrderID = o.OrderID
		level.ClientOrderID = o.ClientOrderID
		if level.ClientOrderID == "" {
			level.ClientOrderID = clientID
		}
		if !reduceOnly && level.ExpectedQty <= 0 {
			level.ExpectedQty = currentQty + submittedQty
		}
		level.TerminalRetryCount = 0
		level.RetryAfterMS = 0
		if reduceOnly {
			reservedCloseQty += submittedQty
		}
		e.logf("[%s] 已挂网格%s第%d/%d档：%s 数量 %s 价格 %s (订单#%d)", st.Symbol, map[bool]string{true: "减仓", false: "回补"}[reduceOnly], i+1, len(st.GridLevels), sideName(st.Side), FmtQty(submittedQty, e.filts[st.Symbol]), FmtPrice(level.Price, e.filts[st.Symbol]), o.OrderID)
	}
	if !hadError {
		replenishNote := ""
		switch manualGridReplenishMode(e.cfg) {
		case manualGridReplenishNone:
			replenishNote = "（不回补，一次性减仓）"
		case manualGridReplenishSame:
			replenishNote = "（同价循环回补）"
		case manualGridReplenishStep:
			replenishNote = "（动态价差回补：回补隔两格，减仓隔一格）"
		}
		st.Note = fmt.Sprintf("网格减仓：总区间 %.2f%%，活动 %d/%d 档%s", st.GridRangePct, manualGridOpenCount(st), len(st.GridLevels), replenishNote)
		if st.ExtTP != "" && !st.ExtTPFilled {
			st.Note += "；外部条件止盈共存，成交后撤网格"
		}
	}
	e.saveStateLocked()
}

// manualGridCanWaitForReentry 判断网格减仓后是否还有需要等待的回补档。
// 这一步不能只看当前持仓数量：回补模式下仓位可以暂时为 0，但交易所仍
// 应保留回补限价单，等价格回来后重新建立仓位。
func (e *Engine) manualGridCanWaitForReentry(st *SymState) bool {
	if st == nil || !e.isManualGridMode() || manualGridReplenishMode(e.cfg) == manualGridReplenishNone {
		return false
	}
	tol := e.qtyTolerance(st.Symbol)
	for _, level := range st.GridLevels {
		if level.Role == "open" && !level.Filled && level.Qty > tol && level.Price > 0 {
			return true
		}
	}
	return false
}

// manualGridPositionAddedDuringReentry 保留旧调用接口，由统一的订单成交账本
// 计算预期数量并识别回补等待阶段的外部加仓。
func (e *Engine) manualGridPositionAddedDuringReentry(st *SymState, pos *PositionRisk, orders []Order) bool {
	added, known := e.manualGridPositionAdded(st, pos, orders)
	return known && added
}

// lookupManualGridLevelOrder 获取一档网格单的当前/最终状态。
// OpenOrders 快照中找不到时必须再查一次最终状态，避免把成交误判成手动撤单。
func (e *Engine) lookupManualGridLevelOrder(st *SymState, level *ManualGridLevel, orders []Order) (*Order, error) {
	if level == nil {
		return nil, nil
	}
	if level.OrderID > 0 {
		for i := range orders {
			if orders[i].OrderID == level.OrderID {
				return &orders[i], nil
			}
		}
		if e.cli == nil {
			return nil, errors.New("缺少交易客户端，无法查询网格订单")
		}
		return e.cli.GetOrder(st.Symbol, level.OrderID)
	}
	if strings.TrimSpace(level.ClientOrderID) != "" {
		for i := range orders {
			if orders[i].ClientOrderID == level.ClientOrderID {
				return &orders[i], nil
			}
		}
		if e.cli == nil {
			return nil, errors.New("缺少交易客户端，无法查询网格客户端订单")
		}
		return e.cli.GetOrderByClientID(st.Symbol, level.ClientOrderID)
	}
	return nil, nil
}

// placeManualGridReentryLevel 在仓位已经为 0 时单独挂回补单。
// stepManualGrid 里的通用下单流程会阻止“无仓位时开仓”，这里是唯一允许
// 的例外：它只处理已经由本轮网格减仓产生的 open 档，不会凭空开新周期。
func (e *Engine) placeManualGridReentryLevel(st *SymState, level *ManualGridLevel) bool {
	if st == nil || level == nil || e.cli == nil || level.Qty <= 0 || level.Price <= 0 {
		return false
	}
	if waitMS := level.RetryAfterMS - time.Now().UnixMilli(); waitMS > 0 {
		st.Note = fmt.Sprintf("网格回补单遇到交易所终态，%.1f秒后重试该档", float64(waitMS)/1000)
		return false
	}
	if level.Qty+e.qtyTolerance(st.Symbol) < e.manualGridMinQty(st.Symbol, level.Price) {
		st.Note = "网格回补数量低于交易所最小下单量，已停止该币种策略"
		e.disableRoundtrip(st, st.Note)
		return false
	}
	_, openSide, positionSide := e.manualGridSides(st)
	if ok, wait := e.reserveManualGridSubmitSlot(); !ok {
		st.Note = fmt.Sprintf("网格回补下单频率保护，%.1f 秒后继续", wait.Seconds())
		st.RetryAt = time.Now().Add(wait)
		return false
	}
	clientID := "mgrid" + strconv.FormatInt(time.Now().UnixNano(), 36)
	level.ClientOrderID = clientID
	o, err := e.cli.PlaceManualGridLimitWithClientOrderID(st.Symbol, openSide, FmtQty(level.Qty, e.filts[st.Symbol]), FmtPrice(level.Price, e.filts[st.Symbol]), clientID, e.hedge, positionSide, false)
	if err != nil {
		st.Note = "网格回补单下单失败：" + err.Error()
		st.RetryAt = time.Now().Add(10 * time.Second)
		e.logf("[%s] 网格回补单下单失败：%v —— 10秒后重试", st.Symbol, err)
		return false
	}
	if o == nil || o.OrderID <= 0 {
		st.Note = "网格回补单未返回有效订单号"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return false
	}
	level.OrderID = o.OrderID
	level.TerminalRetryCount = 0
	level.RetryAfterMS = 0
	if o.ClientOrderID != "" {
		level.ClientOrderID = o.ClientOrderID
	}
	e.logf("[%s] 仓位暂时归零，已保留网格回补单：数量 %s 价格 %s (订单#%d)", st.Symbol, FmtQty(level.Qty, e.filts[st.Symbol]), FmtPrice(level.Price, e.filts[st.Symbol]), o.OrderID)
	return true
}

// handleManualGridExternalPositionGone 处理网格运行期间外部条件止盈结束仓位。
// 外部条件单成交属于正常止盈；只有确认外部单没有成交且仓位已经归零时，
// 才按人工停止处理本轮策略。
func (e *Engine) handleManualGridExternalPositionGone(st *SymState, orders []Order) bool {
	if st == nil || (st.ExtTPOrder == 0 && !st.ExtTPCanceled) {
		return false
	}
	if st.ExtTPCanceled {
		e.disableRoundtrip(st, "外部止盈单已取消且仓位已平，已停止该币种策略")
		return true
	}
	if orders == nil {
		st.Note = "仓位已空，但外部止盈单状态未知，暂停网格"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return true
	}
	latest, err := e.getManagedTPOrder(st.Symbol, st.ExtTPOrder)
	if err != nil {
		st.Note = "外部止盈单最终状态查询失败，暂停网格"
		st.RetryAt = time.Now().Add(5 * time.Second)
		e.logf("[%s] 外部止盈单#%d最终状态查询失败：暂停网格等待确认: %v", st.Symbol, st.ExtTPOrder, err)
		return true
	}
	switch strings.ToUpper(strings.TrimSpace(latest.Status)) {
	case "FILLED", "TRIGGERED", "FINISHED":
		st.Note = "外部条件止盈已成交，网格本轮结束，等待新的手动持仓"
		e.onManualGridPositionGone(st, orders)
		return true
	case "CANCELED", "EXPIRED", "REJECTED":
		st.ExtTPCanceled = true
		e.disableRoundtrip(st, "仓位已平且外部止盈单未成交，已停止该币种策略")
		return true
	default:
		st.Note = fmt.Sprintf("仓位已空，但外部止盈单状态 %s，暂停网格", latest.Status)
		st.RetryAt = time.Now().Add(5 * time.Second)
		return true
	}
}

// stepManualGridReentryWait 处理网格回补期间的空仓状态。
// 只有网格本身产生的 open 档才允许在空仓时继续挂单；任何一张回补单被
// 手机或其他地方撤销，都视为用户停止该币种策略，避免程序偷偷重挂。
func (e *Engine) stepManualGridReentryWait(st *SymState, orders []Order) {
	if st == nil {
		return
	}
	if manualGridReplenishMode(e.cfg) == manualGridReplenishNone {
		e.onManualGridPositionGone(st, orders)
		return
	}
	if time.Now().Before(st.RetryAt) {
		return
	}
	if e.cli == nil {
		st.Note = "缺少交易客户端，网格回补暂停"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	if orders == nil {
		st.Note = "仓位暂时归零，但回补单状态未知，暂停等待确认"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	if !e.reconcileManualGridProgramCancels(st, orders) {
		return
	}

	hadError := false
	hadFilled := false
	hadCloseFilled := false
	hadCloseActive := false
	awaitingPositionSync := false
	for i := 0; i < len(st.GridLevels); i++ {
		level := &st.GridLevels[i]
		e.ensureManualGridLevelPrices(st, level)
		if level.RetryAfterMS > 0 {
			if waitMS := level.RetryAfterMS - time.Now().UnixMilli(); waitMS > 0 {
				st.Note = fmt.Sprintf("网格回补第%d档遇到交易所终态，%.1f秒后重试该档", i+1, float64(waitMS)/1000)
				hadError = true
				continue
			}
			level.RetryAfterMS = 0
		}
		if level.Role == "" {
			level.Role = "close"
		}
		if (level.Role != "open" && level.Role != "close") || level.Filled || level.Qty <= e.qtyTolerance(st.Symbol) {
			continue
		}
		if level.Role == "close" && level.PositionSyncPending && level.OrderID == 0 && strings.TrimSpace(level.ClientOrderID) == "" {
			// 回补单成交后，订单引用会被转换成新的减仓档；持仓接口
			// 可能仍短暂返回 0。这个“无订单号的 close 档”是程序已知的
			// 正常过渡，不是人工撤单，给持仓快照一个有限的同步窗口。
			pendingAt := level.PositionSyncPendingAt
			if pendingAt == 0 {
				pendingAt = time.Now().UnixMilli()
				level.PositionSyncPendingAt = pendingAt
			}
			if time.Now().UnixMilli()-pendingAt < 5000 {
				awaitingPositionSync = true
				continue
			}
			// 超过同步窗口仍然是平仓状态，才按人工平仓/撤单处理，
			// 避免无限等待掩盖用户真的已经手动结束该币种。
		}
		latest, err := e.lookupManualGridLevelOrder(st, level, orders)
		if err != nil {
			if isOrderNotFound(err) {
				e.disableRoundtrip(st, "检测到网格回补单被手动撤销，已停止该币种策略")
				return
			}
			st.Note = fmt.Sprintf("网格回补单状态查询失败，暂停自动操作：%v", err)
			st.RetryAt = time.Now().Add(5 * time.Second)
			hadError = true
			continue
		}
		if latest == nil {
			if level.Role == "open" && level.OrderID == 0 && strings.TrimSpace(level.ClientOrderID) == "" {
				if !e.placeManualGridReentryLevel(st, level) {
					hadError = true
				}
				continue
			}
			e.disableRoundtrip(st, "网格回补单最终状态无法确认，已停止该币种策略")
			return
		}
		status := strings.ToUpper(strings.TrimSpace(latest.Status))
		switch status {
		case "FILLED", "FINISHED":
			e.applyManualGridOrderExecution(st, level, latest)
			if level.Role == "open" {
				e.completeDynamicGridReentry(st.Symbol, st.Side, level)
				hadFilled = true
			} else {
				// 价格/持仓轮询可能先看到仓位为 0，再看到减仓单最终
				// 状态；确认减仓成交后把该档转换成回补档并保留它。
				e.markManualGridCloseFilledForSymbol(st.Symbol, level, manualGridExecutedQty(latest, level.Qty))
				hadCloseFilled = true
			}
		case "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED":
			kind := "减仓"
			if level.Role == "open" {
				kind = "回补"
			}
			if isManualGridRetryableTerminal(latest.Status) {
				if e.recoverManualGridPartialRetryableTerminal(st, i, latest, kind) {
					continue
				}
				e.retryManualGridTerminalOrder(st, level, latest, kind)
				hadError = true
				continue
			}
			if manualGridProgramCancelPending(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID}) {
				forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
				continue
			}
			forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: level.OrderID, ClientOrderID: level.ClientOrderID})
			e.logf("[%s] 网格%s单已确认 CANCELED，按人工撤单停止该币种策略。%s", st.Symbol, kind, manualGridOrderTerminalDetails(latest))
			e.disableRoundtrip(st, fmt.Sprintf("检测到网格%s单被手动撤销，已停止该币种策略", kind))
			return
		case "NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL":
			e.applyManualGridOrderExecution(st, level, latest)
			if level.Role == "close" {
				hadCloseActive = true
			}
			if latest.OrderID > 0 {
				level.OrderID = latest.OrderID
			}
			if latest.ClientOrderID != "" {
				level.ClientOrderID = latest.ClientOrderID
			}
		default:
			st.Note = fmt.Sprintf("网格回补单状态 %s 未确认，暂停自动操作", latest.Status)
			st.RetryAt = time.Now().Add(5 * time.Second)
			hadError = true
		}
	}
	if hadFilled {
		if e.manualGridCanWaitForReentry(st) {
			st.Phase = PhaseGridReentryWait
			st.Note = "网格部分回补已成交，继续等待其余回补"
		} else {
			st.Phase = PhaseTP
			st.Note = "网格回补已成交，等待持仓状态确认"
		}
		st.RetryAt = time.Time{}
		e.saveStateLocked()
		return
	}
	if hadCloseFilled && e.manualGridCanWaitForReentry(st) {
		if awaitingPositionSync {
			st.Note = "回补成交已确认，等待持仓快照同步"
			st.RetryAt = time.Now().Add(500 * time.Millisecond)
			e.saveStateLocked()
			return
		}
		// 新生成的回补档还没有订单引用，立即进入下一次处理，确保仓位
		// 归零后不会出现“有回补状态但交易所没有回补单”的空窗。
		e.stepManualGridReentryWait(st, orders)
		return
	}
	if awaitingPositionSync {
		st.Note = "回补成交已确认，等待持仓快照同步"
		st.RetryAt = time.Now().Add(500 * time.Millisecond)
		e.saveStateLocked()
		return
	}
	if !e.manualGridCanWaitForReentry(st) {
		if hadCloseActive {
			st.Note = "仓位已归零，但减仓单最终状态仍在确认，暂停自动操作"
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.saveStateLocked()
			return
		}
		e.onManualGridPositionGone(st, orders)
		return
	}
	if !hadError {
		st.Note = "仓位已暂时归零，等待网格回补成交"
	}
	e.saveStateLocked()
}

func manualGridOpenCount(st *SymState) int {
	n := 0
	for _, level := range st.GridLevels {
		if level.OrderID > 0 && !level.Filled {
			n++
		}
	}
	return n
}

// cancelOurTP 撤销我们挂的止盈单
func (e *Engine) cancelOurTP(st *SymState) bool {
	if st.TPOrder != 0 {
		if err := e.cancelManagedTP(st.Symbol, st.TPOrder); err != nil {
			if isOrderNotFound(err) {
				e.logf("[%s] 旧止盈单 %d 已不存在，清理本地引用后继续", st.Symbol, st.TPOrder)
			} else {
				e.logf("[%s] 撤销旧止盈单 %d 失败: %v", st.Symbol, st.TPOrder, err)
				st.Note = "旧止盈单撤销失败，已暂停自动操作"
				st.RetryAt = time.Now().Add(5 * time.Second)
				return false
			}
		} else {
			e.logf("[%s] 已撤销旧止盈单 #%d", st.Symbol, st.TPOrder)
		}
		st.TPOrder = 0
	}
	st.ExtTP = ""
	st.ExtTPOrder = 0
	st.ExtTPFilled = false
	st.ExtTPCanceled = false
	st.Trailing = false
	st.Peak = 0
	return true
}

// tryPlaceTP 尝试挂追踪止盈单：先检查是否已有（我们的/外部的）同向止盈单
func (e *Engine) tryPlaceTP(st *SymState, orders []Order, price float64) {
	if st.Entry <= 0 {
		return
	}
	// 已有我们的止盈单 → 关联
	for i := range orders {
		if e.isOwnTP(st, orders[i]) {
			st.TPOrder = orders[i].OrderID
			st.TPPlacedAt = time.Now() // 已在挂单快照中，重置守卫避免误判
			if ap, err := strconv.ParseFloat(orders[i].ActivatePrice, 64); err == nil && ap > 0 {
				st.Act = ap
			}
			return
		}
	}
	if !e.cancelStaleOwnTP(st, orders) {
		return
	}
	// 已有外部止盈单 → 不重复挂，仅监控
	if ext := findExistingTP(orders, st.Side, price, e.hedge); ext != nil {
		st.ExtTP = describeOrder(ext)
		st.ExtTPOrder = ext.OrderID
		return
	}
	// 下单
	closeSide := "SELL"
	posSide := "LONG"
	if st.Side == -1 {
		closeSide = "BUY"
		posSide = "SHORT"
	}
	act := FmtPrice(st.Act, e.filts[st.Symbol])
	_, callback := e.protectionTPParams(st.Symbol)
	cb := fmtByPrec(callback, 1)
	o, err := e.cli.PlaceTrailingTP(st.Symbol, closeSide, st.QtyStr, act, cb, e.hedge, posSide)
	if err != nil {
		st.Note = "挂止盈失败: " + err.Error()
		st.RetryAt = time.Now().Add(10 * time.Second)
		e.logf("[%s] 挂止盈失败(%s) %v —— 10秒后重试", st.Symbol, st.Symbol, err)
		return
	}
	st.TPOrder = o.OrderID
	st.TPPlacedAt = time.Now()
	st.RetryAt = time.Time{}
	e.logf("[%s] 已挂追踪止盈: %s %s 激活价 %s 回撤 %s%% 数量 %s (订单#%d)",
		st.Symbol, sideName(st.Side), closeSideName(st.Side), act, cb, st.QtyStr, o.OrderID)
	e.saveStateLocked()
}

// cancelOurProtection 撤销当前仓位由合并引擎维护的止盈和止损。
func (e *Engine) cancelOurProtection(st *SymState) bool {
	if !e.cancelOurTP(st) {
		return false
	}
	if st.SLOrder == 0 {
		return true
	}
	if e.cli == nil {
		st.Note = "缺少交易客户端，旧止损单状态无法确认"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	}
	if err := e.cli.CancelAlgoOrder(st.Symbol, st.SLOrder); err != nil && !isOrderNotFound(err) {
		st.Note = "旧止损单撤销失败，已暂停自动操作"
		st.RetryAt = time.Now().Add(5 * time.Second)
		e.logf("[%s] 撤销旧止损单 %d 失败: %v", st.Symbol, st.SLOrder, err)
		return false
	}
	st.SLOrder = 0
	st.SLPlacedAt = time.Time{}
	return true
}

func isManagedTrailingID(id string) bool {
	return strings.HasPrefix(id, "tptg") || strings.HasPrefix(id, "tsTp")
}

func isManagedStopID(id string) bool {
	return strings.HasPrefix(id, "tsSl")
}

func (e *Engine) isManagedStopOrderFor(st *SymState, o Order) bool {
	if o.OrderID <= 0 || o.Type != "STOP_MARKET" || !isManagedStopID(o.ClientOrderID) {
		return false
	}
	if o.Symbol != "" && !strings.EqualFold(o.Symbol, st.Symbol) {
		return false
	}
	closeSide, positionSide := "SELL", "LONG"
	if st.Side == -1 {
		closeSide, positionSide = "BUY", "SHORT"
	}
	if o.Side != closeSide {
		return false
	}
	if e.hedge {
		return strings.EqualFold(o.PositionSide, positionSide)
	}
	return o.PositionSide == "" || strings.EqualFold(o.PositionSide, "BOTH")
}

// tryPlaceSL 确保当前仓位存在且只存在一张本程序止损条件单。
func (e *Engine) tryPlaceSL(st *SymState, orders []Order) {
	if e.protectionStopLossPct(st.Symbol) <= 0 {
		// 设置为 0 后，清理本地记录以及可能在上一轮已经挂出的本程序止损单。
		if st.SLOrder != 0 && e.cli != nil {
			if err := e.cli.CancelAlgoOrder(st.Symbol, st.SLOrder); err != nil && !isOrderNotFound(err) {
				st.Note = "止损已关闭，但旧止损单撤销失败"
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
		}
		for _, o := range orders {
			if e.isManagedStopOrderFor(st, o) && e.cli != nil {
				if err := e.cli.CancelAlgoOrder(st.Symbol, o.OrderID); err != nil && !isOrderNotFound(err) {
					st.Note = "止损已关闭，但旧止损单撤销失败"
					st.RetryAt = time.Now().Add(5 * time.Second)
					return
				}
			}
		}
		st.SLOrder = 0
		st.SLPlacedAt = time.Time{}
		return
	}
	for i := range orders {
		o := orders[i]
		if !e.isManagedStopOrderFor(st, o) {
			continue
		}
		st.SLOrder = o.OrderID
		st.SLPlacedAt = time.Now()
		return
	}
	if st.Entry <= 0 || st.Side == 0 {
		return
	}
	closeSide, positionSide := "SELL", "LONG"
	stop := st.Entry * (1 - e.protectionStopLossPct(st.Symbol)/100)
	if st.Side == -1 {
		closeSide, positionSide = "BUY", "SHORT"
		stop = st.Entry * (1 + e.protectionStopLossPct(st.Symbol)/100)
	}
	if !e.hedge {
		positionSide = "BOTH"
	}
	ao, err := e.cli.PlaceAlgoStopMarket(st.Symbol, closeSide, positionSide, FmtPrice(stop, e.filts[st.Symbol]))
	if err != nil {
		st.Note = "挂止损失败: " + err.Error()
		st.RetryAt = time.Now().Add(10 * time.Second)
		e.logf("[%s] 挂止损失败: %v —— 10秒后重试", st.Symbol, err)
		return
	}
	if ao == nil || ao.AlgoID <= 0 {
		st.Note = "止损单未返回有效订单号"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	st.SLOrder = ao.AlgoID
	st.SLPlacedAt = time.Now()
	e.logf("[%s] 已挂止损: 触发价 %s (Algo#%d)", st.Symbol, FmtPrice(stop, e.filts[st.Symbol]), ao.AlgoID)
}

// reconcileSL 校验已记录的止损单仍然有效。状态快照成功但订单消失时，
// 先查询最终状态再决定补挂，避免把刚触发的止损误当成手动撤单。
func (e *Engine) reconcileSL(st *SymState, orders []Order) bool {
	if e.protectionStopLossPct(st.Symbol) <= 0 {
		if st.SLOrder == 0 {
			return true
		}
		if e.cli == nil {
			st.Note = "止损已关闭，但缺少交易客户端，旧止损单状态无法确认"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		if err := e.cli.CancelAlgoOrder(st.Symbol, st.SLOrder); err != nil && !isOrderNotFound(err) {
			st.Note = "止损已关闭，但旧止损单撤销失败"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		st.SLOrder = 0
		st.SLPlacedAt = time.Time{}
		return true
	}
	if st.SLOrder == 0 || orders == nil || time.Since(st.SLPlacedAt) <= 3*time.Second {
		return true
	}
	for i := range orders {
		if orders[i].OrderID == st.SLOrder && isManagedStopID(orders[i].ClientOrderID) {
			return true
		}
	}
	o, err := e.getManagedTPOrder(st.Symbol, st.SLOrder)
	if err != nil {
		if isOrderNotFound(err) {
			st.SLOrder = 0
			st.SLPlacedAt = time.Time{}
			return true
		}
		st.Note = "止损单状态未知，暂停重挂"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	}
	switch strings.ToUpper(strings.TrimSpace(o.Status)) {
	case "CANCELED", "EXPIRED", "REJECTED":
		st.SLOrder = 0
		st.SLPlacedAt = time.Time{}
		return true
	case "FILLED", "TRIGGERED", "FINISHED":
		// 仓位快照可能慢一拍；保留引用，当前持仓确认后再清理。
		st.Note = "止损已触发，等待持仓状态刷新"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	default:
		st.Note = fmt.Sprintf("止损单状态 %s，暂停重挂", o.Status)
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	}
}

// cancelStaleOwnTP 清理同币种、同平仓方向但参数已过期的本程序旧单。
// 另一侧对冲仓位的 tptg 单不在这里处理，避免越权撤单。
func (e *Engine) cancelStaleOwnTP(st *SymState, orders []Order) bool {
	closeSide := "SELL"
	posSide := "LONG"
	if st.Side == -1 {
		closeSide = "BUY"
		posSide = "SHORT"
	}
	for i := range orders {
		o := orders[i]
		if !isManagedTrailingID(o.ClientOrderID) || o.Side != closeSide {
			continue
		}
		if e.hedge && o.PositionSide != posSide {
			continue
		}
		if err := e.cancelManagedTP(st.Symbol, o.OrderID); err != nil {
			if isOrderNotFound(err) {
				e.logf("[%s] 参数过期的旧止盈单#%d已不存在，跳过撤销", st.Symbol, o.OrderID)
				continue
			}
			st.Note = "旧止盈单参数过期且撤销失败，已暂停自动操作"
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.logf("[%s] 旧止盈单#%d参数已过期，撤销失败：暂停自动操作: %v", st.Symbol, o.OrderID, err)
			return false
		}
		e.logf("[%s] 已清理参数过期的旧止盈单#%d", st.Symbol, o.OrderID)
	}
	return true
}

// isOwnTP 判断订单是否确实属于当前币种、方向和数量，避免把旧单或另一侧
// 对冲仓位的 tptg 订单错误关联到当前状态。
func (e *Engine) isOwnTP(st *SymState, o Order) bool {
	if o.OrderID == 0 || !isManagedTrailingID(o.ClientOrderID) || o.Type != "TRAILING_STOP_MARKET" {
		return false
	}
	if o.Symbol != "" && o.Symbol != st.Symbol {
		return false
	}
	closeSide := "SELL"
	posSide := "LONG"
	if st.Side == -1 {
		closeSide = "BUY"
		posSide = "SHORT"
	}
	if o.Side != closeSide {
		return false
	}
	if e.hedge {
		if o.PositionSide != posSide {
			return false
		}
	} else if o.PositionSide != "" && o.PositionSide != "BOTH" {
		return false
	}
	expectedQty, err := strconv.ParseFloat(st.QtyStr, 64)
	if err != nil || expectedQty <= 0 {
		return false
	}
	orderQty, err := strconv.ParseFloat(o.OrigQty, 64)
	if err != nil || orderQty <= 0 || math.Abs(orderQty-expectedQty) > math.Max(1e-12, expectedQty*1e-8) {
		return false
	}
	if ap, err := strconv.ParseFloat(o.ActivatePrice, 64); err == nil && ap > 0 && st.Act > 0 {
		if math.Abs(ap-st.Act) > math.Max(1e-8, st.Act*0.0002) {
			return false
		}
	}
	_, callback := e.protectionTPParams(st.Symbol)
	if rate, err := strconv.ParseFloat(o.PriceRate, 64); err == nil && rate > 0 && math.Abs(rate-callback) > 0.0001 {
		return false
	}
	return true
}

// findOwnReentryOrder 从有效普通挂单中恢复本程序的重开限价单。
func (e *Engine) findOwnReentryOrder(st *SymState, orders []Order) *Order {
	target := st.Reentry
	if target <= 0 {
		target = st.LastEntry
	}
	if target <= 0 {
		return nil
	}
	openSide := "BUY"
	posSide := "LONG"
	if st.Side == -1 {
		openSide = "SELL"
		posSide = "SHORT"
	}
	expectedQty, _ := strconv.ParseFloat(st.QtyStr, 64)
	for i := range orders {
		o := &orders[i]
		if o.OrderID <= 0 || o.Type != "LIMIT" || !strings.HasPrefix(o.ClientOrderID, "rtRe") || o.Side != openSide {
			continue
		}
		if e.hedge && o.PositionSide != posSide {
			continue
		}
		qty, _ := strconv.ParseFloat(o.OrigQty, 64)
		price, _ := strconv.ParseFloat(o.Price, 64)
		if expectedQty <= 0 || qty <= 0 || math.Abs(qty-expectedQty) > math.Max(1e-12, expectedQty*1e-8) {
			continue
		}
		if price <= 0 || math.Abs(price-target) > math.Max(1e-8, target*0.0002) {
			continue
		}
		return o
	}
	return nil
}

func isTerminalOrderStatus(status string) bool {
	switch status {
	case "FILLED", "CANCELED", "EXPIRED", "REJECTED", "FINISHED":
		return true
	default:
		return false
	}
}

// isOrderNotFound 判断订单是否已经离开交易所的可查询范围。
// 撤单和状态查询存在竞态：订单可能刚刚触发、成交或被手动撤掉，
// 此时继续重试同一个 ID 没有意义，应清理本地引用后继续状态机。
func isOrderNotFound(err error) bool {
	if err == nil {
		return false
	}
	var apiErr *APIError
	if errors.As(err, &apiErr) {
		return apiErr.Code == -2011 || apiErr.Code == -2013
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "unknown order") || strings.Contains(msg, "order does not exist")
}

func hasOrderID(orders []Order, orderID int64) bool {
	for i := range orders {
		if orders[i].OrderID == orderID {
			return true
		}
	}
	return false
}

// disableRoundtrip 处理移动止盈被手动撤销的情况。当前持仓期间不再补挂止盈
// 或自动重开；确认空仓后，下一次手动开仓会自动恢复监控。
func (e *Engine) disableRoundtrip(st *SymState, reason string) {
	if len(st.GridLevels) > 0 || st.GridEntry > 0 {
		_ = e.cancelManualGridOrders(st, nil)
		e.resetManualGridState(st)
	}
	if st.SLOrder != 0 && e.cli != nil {
		if err := e.cli.CancelAlgoOrder(st.Symbol, st.SLOrder); err != nil && !isOrderNotFound(err) {
			e.logf("[%s] 关闭持仓保护时撤销止损单#%d失败：%v", st.Symbol, st.SLOrder, err)
		}
	}
	st.Enabled = false
	st.ManualOff = true
	st.AutoRearm = true
	st.Phase = PhaseWaitPos
	st.TPOrder = 0
	st.TPPlacedAt = time.Time{}
	st.SLOrder = 0
	st.SLPlacedAt = time.Time{}
	st.ExtTP = ""
	st.ExtTPOrder = 0
	st.ExtTPFilled = false
	st.Trailing = false
	st.Peak = 0
	st.ReentryOrder = 0
	st.RetryAt = time.Time{}
	st.Note = reason
	e.saveStateLocked()
	e.logf("[%s] %s", st.Symbol, reason)
}

// getManagedTPOrder 查询来回开平仓的 Algo 止盈单；兼容迁移前遗留的普通订单。
// Algo 单触发后若返回了实际订单号，再查询实际订单以取得成交均价。
func (e *Engine) getManagedTPOrder(symbol string, orderID int64) (*Order, error) {
	if ao, err := e.cli.GetAlgoOrder(symbol, orderID); err == nil {
		// Algo 单触发后通常会返回实际订单号；FINISHED 也可能已经
		// 完成了触发后的普通订单，因此两种状态都尝试查询实际订单。
		if (ao.AlgoStatus == "TRIGGERED" || ao.AlgoStatus == "FINISHED") && ao.OrderID > 0 {
			if o, err := e.cli.GetOrder(symbol, ao.OrderID); err == nil {
				return o, nil
			}
		}
		return algoOrderAsOrder(ao), nil
	}
	return e.cli.GetOrder(symbol, orderID)
}

// cancelManagedTP 优先撤销 Algo 单；只有确认它不是 Algo 单时才回退到
// 迁移前的普通订单接口，避免同一个条件单被重复处理。
func (e *Engine) cancelManagedTP(symbol string, orderID int64) error {
	err := e.cli.CancelAlgoOrder(symbol, orderID)
	if err == nil {
		return nil
	}
	if _, algoErr := e.cli.GetAlgoOrder(symbol, orderID); algoErr == nil {
		return err
	}
	return e.cli.CancelOrder(symbol, orderID)
}

// onPositionGone 仓位没了：判定止盈成交或手动平仓，转入等待回调
func (e *Engine) onPositionGone(st *SymState, orders []Order) {
	if time.Now().Before(st.RetryAt) {
		return
	}
	if e.isManualGridMode() {
		e.onManualGridPositionGone(st, orders)
		return
	}
	// 挂单快照失败时不能把“查不到”当成“没有挂单”，否则可能带着未知
	// 的保护单进入自动重开。
	if orders == nil {
		st.Note = "仓位已空，但挂单状态未知，暂停自动重开"
		st.RetryAt = time.Now().Add(5 * time.Second)
		e.logf("[%s] 仓位已空，但挂单查询失败：暂停自动重开，等待状态确认", st.Symbol)
		return
	}

	// 先判断止损是否触发。止损平仓不能进入来回重开，否则一次止损
	// 会被误判成止盈，形成“亏损后自动追单”。
	if st.SLOrder != 0 {
		if hasOrderID(orders, st.SLOrder) {
			if err := e.cli.CancelAlgoOrder(st.Symbol, st.SLOrder); err != nil && !isOrderNotFound(err) {
				st.Note = "止损单撤销失败，暂停自动重开"
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
			st.SLOrder = 0
			st.SLPlacedAt = time.Time{}
		} else {
			o, err := e.getManagedTPOrder(st.Symbol, st.SLOrder)
			if err != nil {
				// 无法确认止损最终状态时宁可不重开，避免未知的亏损
				// 平仓被当作止盈处理。
				st.Note = "止损最终状态未知，跳过自动重开"
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
			switch strings.ToUpper(strings.TrimSpace(o.Status)) {
			case "FILLED", "TRIGGERED", "FINISHED":
				if st.TPOrder != 0 {
					if err := e.cancelManagedTP(st.Symbol, st.TPOrder); err != nil && !isOrderNotFound(err) {
						st.Note = "止损已触发，但移动止盈撤销失败，暂停后续接管"
						st.RetryAt = time.Now().Add(5 * time.Second)
						return
					}
				}
				st.SLOrder = 0
				st.SLPlacedAt = time.Time{}
				st.TPOrder = 0
				st.TPPlacedAt = time.Time{}
				st.ExtTP = ""
				st.ExtTPOrder = 0
				st.ExtTPFilled = false
				st.ExtTPCanceled = false
				st.Phase = PhaseWaitPos
				st.Trailing = false
				st.Peak = 0
				st.Note = "止损已触发，等待新的手动持仓"
				e.saveStateLocked()
				e.logf("[%s] 止损已触发，当前周期结束，不自动重开", st.Symbol)
				return
			case "CANCELED", "EXPIRED", "REJECTED":
				st.SLOrder = 0
				st.SLPlacedAt = time.Time{}
			default:
				st.Note = fmt.Sprintf("止损单状态 %s，暂停自动重开", o.Status)
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
		}
	}

	// 我们的止盈单还挂着 → 说明仓位被手动平了 → 撤掉止盈单
	for i := range orders {
		if orders[i].OrderID == st.TPOrder && st.TPOrder != 0 {
			if err := e.cancelManagedTP(st.Symbol, st.TPOrder); err != nil {
				e.logf("[%s] 撤销止盈单失败: %v", st.Symbol, err)
				st.Note = "止盈单撤销失败，暂停自动重开"
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			} else {
				e.logf("[%s] 仓位被手动平仓，已撤销止盈单#%d", st.Symbol, st.TPOrder)
			}
			break
		}
	}
	// 查询止盈单最终状态
	if st.TPOrder != 0 {
		o, err := e.getManagedTPOrder(st.Symbol, st.TPOrder)
		if err != nil {
			st.Note = "止盈单最终状态查询失败，暂停自动重开"
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.logf("[%s] 止盈单#%d最终状态查询失败：暂停自动重开等待确认: %v", st.Symbol, st.TPOrder, err)
			return
		}
		switch o.Status {
		case "FILLED":
			fill, _ := strconv.ParseFloat(o.AvgPrice, 64)
			st.FillPrice = fill
			pct := 0.0
			if st.Entry > 0 && fill > 0 {
				pct = (fill - st.Entry) / st.Entry * float64(st.Side) * 100
			}
			// 重开触发价 = 止盈实际成交价回撤激活%（多） / 上浮激活%（空）
			if fill > 0 {
				if st.Side == 1 {
					st.Reentry = fill * (1 - e.cfg.Activation/100)
				} else {
					st.Reentry = fill * (1 + e.cfg.Activation/100)
				}
			}
			e.logf("[%s] 止盈成交! 成交价 %s (相对开仓均价 %+.2f%%) —— 等待价格回调至 %s 重开%s",
				st.Symbol, o.AvgPrice, pct, FmtPrice(st.Reentry, e.filts[st.Symbol]), sideName(st.Side))
		case "CANCELED":
			e.disableRoundtrip(st, "移动止盈已撤销，已自动关闭该仓位的来回开平仓")
			return
		case "EXPIRED", "REJECTED":
			e.logf("[%s] 止盈单被取消(状态:%s)，仓位已平 —— 等待价格回调至 %s 重开%s",
				st.Symbol, o.Status, FmtPrice(st.LastEntry, e.filts[st.Symbol]), sideName(st.Side))
		case "FINISHED":
			e.logf("[%s] 止盈单已结束(状态:FINISHED)，仓位已平 —— 等待价格回调至 %s 重开%s",
				st.Symbol, FmtPrice(st.LastEntry, e.filts[st.Symbol]), sideName(st.Side))
		default:
			st.Note = fmt.Sprintf("止盈单状态 %s，暂停自动重开", o.Status)
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.logf("[%s] 止盈单状态 %s 非终态，暂停自动重开等待确认", st.Symbol, o.Status)
			return
		}
	} else if st.ExtTP != "" {
		if st.ExtTPOrder != 0 {
			o, err := e.getManagedTPOrder(st.Symbol, st.ExtTPOrder)
			if err != nil {
				st.Note = "外部止盈单最终状态查询失败，暂停自动重开"
				st.RetryAt = time.Now().Add(5 * time.Second)
				e.logf("[%s] 外部止盈单#%d最终状态查询失败：暂停自动重开等待确认: %v", st.Symbol, st.ExtTPOrder, err)
				return
			}
			if !isTerminalOrderStatus(o.Status) {
				st.Note = fmt.Sprintf("外部止盈单状态 %s，暂停自动重开", o.Status)
				st.RetryAt = time.Now().Add(5 * time.Second)
				e.logf("[%s] 外部止盈单状态 %s 非终态，暂停自动重开等待确认", st.Symbol, o.Status)
				return
			}
		}
		e.logf("[%s] 外部止盈单(%s)已了结仓位 —— 等待价格回调至 %s 重开%s",
			st.Symbol, st.ExtTP, FmtPrice(st.LastEntry, e.filts[st.Symbol]), sideName(st.Side))
	}
	st.Phase = PhaseReentryWait
	st.TPOrder = 0
	st.TPPlacedAt = time.Time{}
	st.SLOrder = 0
	st.SLPlacedAt = time.Time{}
	st.ExtTP = ""
	st.ExtTPOrder = 0
	st.ExtTPFilled = false
	st.ExtTPCanceled = false
	st.Trailing = false
	st.Peak = 0
	st.ReentryOrder = 0
	e.saveStateLocked()
	if e.cfg.AutoReentry {
		e.placeReentryLimit(st)
	}
}

func (e *Engine) onManualGridPositionGone(st *SymState, orders []Order) {
	if orders == nil {
		st.Note = "仓位已空，但网格挂单状态未知，暂停清理"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	if !e.cancelManualGridOrders(st, orders) {
		return
	}
	st.Phase = PhaseWaitPos
	st.Side = 0
	st.QtyStr = ""
	st.Entry = 0
	st.LastEntry = 0
	st.Act = 0
	st.Peak = 0
	st.Trailing = false
	st.ExtTP = ""
	st.ExtTPOrder = 0
	st.ExtTPFilled = false
	st.ExtTPCanceled = false
	st.Reentry = 0
	st.ReentryOrder = 0
	st.FillPrice = 0
	e.resetManualGridState(st)
	st.Note = "手开网格仓位已平，等待新的手动持仓"
	e.saveStateLocked()
	e.logf("[%s] 手开网格仓位已平，当前网格周期结束", st.Symbol)
}

// placeReentryLimit 止盈后提前挂同方向限价开仓单，数量与上次一致。
func (e *Engine) placeReentryLimit(st *SymState) {
	if e.isManualGridMode() {
		st.Note = "网格模式禁止通用止盈整仓重开"
		return
	}
	target := st.Reentry
	if target <= 0 {
		target = st.LastEntry
	}
	if target <= 0 || st.QtyStr == "" || st.Side == 0 {
		st.Note = "缺少重开价格或数量，无法挂重开限价单"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	posSide := "LONG"
	if st.Side == -1 {
		posSide = "SHORT"
	}
	openSide := "BUY"
	if st.Side == -1 {
		openSide = "SELL"
	}
	price := FmtPrice(target, e.filts[st.Symbol])
	o, err := e.cli.PlaceLimit(st.Symbol, openSide, st.QtyStr, price, e.hedge, posSide)
	if err != nil {
		st.RetryAt = time.Now().Add(10 * time.Second)
		st.Note = "重开限价单失败: " + err.Error()
		e.logf("[%s] 挂重开限价单失败(%s 数量 %s 价格 %s): %v —— 10秒后重试", st.Symbol, sideName(st.Side), st.QtyStr, price, err)
		return
	}
	st.ReentryOrder = o.OrderID
	if st.ReentryOrder <= 0 {
		st.Note = "重开限价单未返回有效订单号"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	e.logf("[%s] 已挂重开限价单: %s 价格 %s 数量 %s (订单#%d) —— 成交后以新均价重挂止盈",
		st.Symbol, sideName(st.Side), price, st.QtyStr, o.OrderID)
	st.RetryAt = time.Time{}
	e.saveStateLocked()
}

// updateTrailingDisplay 展示追踪状态（激活前/追踪中）
func (e *Engine) updateTrailingDisplay(st *SymState, price float64) {
	if price <= 0 || st.Act <= 0 {
		return
	}
	if st.Side == 1 && price >= st.Act {
		st.Trailing = true
		if price > st.Peak {
			st.Peak = price
		}
	} else if st.Side == -1 && price <= st.Act {
		st.Trailing = true
		if st.Peak == 0 || price < st.Peak {
			st.Peak = price
		}
	}
}

// pushRows 生成 UI 行数据并回调（内部已加锁）
func (e *Engine) pushRows() {
	e.mu.Lock()
	rows := buildRowsLocked(e)
	e.mu.Unlock()
	if e.rowsF != nil {
		e.rowsF(rows)
	}
}

// maybeLogPnl 周期性输出持仓盈亏日志
func (e *Engine) maybeLogPnl() {
	interval := time.Duration(e.cfg.PnlLogSecs) * time.Second
	if time.Since(e.lastPnl) < interval {
		return
	}
	e.lastPnl = time.Now()
	e.mu.Lock()
	defer e.mu.Unlock()
	if len(e.posMap) == 0 {
		return
	}
	parts := make([]string, 0, len(e.posMap))
	for _, p := range e.posMap {
		price := e.prices[p.Symbol]
		entry := p.Entry()
		pct := 0.0
		if entry > 0 && price > 0 {
			pct = (price - entry) / entry * float64(sign(p.Amt())) * 100
		}
		parts = append(parts, fmt.Sprintf("%s %+.2f%%", p.Symbol, pct))
	}
	e.logf("持仓盈亏: %s", join(parts, " | "))
}

// saveStateLocked 持久化运行状态（需已持锁）
func (e *Engine) saveStateLocked() bool {
	sv := &SavedState{Symbols: map[string]*SymSaved{}}
	for _, st := range e.syms {
		key := e.stateKey(st)
		if key == "" {
			key = st.Symbol
		}
		// 对冲账户在状态文件中必须按方向保存；否则多空两边会互相覆盖。
		if e.hedge && st.Side != 0 && key == st.Symbol {
			key = sideKey(st.Symbol, st.Side)
			st.StateKey = key
		}
		saved := &SymSaved{
			Enabled:                        st.Enabled,
			ManualOff:                      st.ManualOff,
			AutoRearm:                      st.AutoRearm,
			Side:                           st.Side,
			Qty:                            st.QtyStr,
			Entry:                          st.Entry,
			Act:                            st.Act,
			LastEntry:                      st.LastEntry,
			Reentry:                        st.Reentry,
			ReentryOrderID:                 st.ReentryOrder,
			FillPrice:                      st.FillPrice,
			Phase:                          st.Phase,
			TPOrderID:                      st.TPOrder,
			ExtTPOrderID:                   st.ExtTPOrder,
			ExtTPFilled:                    st.ExtTPFilled,
			ExtTPCanceled:                  st.ExtTPCanceled,
			GridEntry:                      st.GridEntry,
			GridQty:                        st.GridQty,
			GridExpectedQty:                st.GridExpectedQty,
			GridExpectedQtySet:             st.GridExpectedQtySet,
			GridPositionSyncPendingAt:      st.GridPositionSyncPendingAt,
			GridRebasePending:              st.GridRebasePending,
			GridRebasePendingSinceMS:       st.GridRebasePendingSinceMS,
			GridProgramCancelSettleUntilMS: st.GridProgramCancelSettleUntilMS,
			GridProgramCancelOrders:        append([]ManualGridOrderRef(nil), st.GridProgramCancelOrders...),
			GridRangePct:                   st.GridRangePct,
			GridLevelCount:                 st.GridLevelCount,
			GridReplenishMode:              st.GridReplenishMode,
			HedgeChild:                     st.HedgeChild,
			HedgeLeaderKey:                 st.HedgeLeaderKey,
			Hedge:                          st.Hedge,
		}
		sv.Symbols[key] = saved
		for _, level := range st.GridLevels {
			saved.GridLevels = append(saved.GridLevels, GridLevelSaved{
				Price: level.Price, Qty: level.Qty, OrderID: level.OrderID, ClientOrderID: level.ClientOrderID, Filled: level.Filled, Role: level.Role, ExpectedQty: level.ExpectedQty, ClosePrice: level.ClosePrice, ReplenishPrice: level.ReplenishPrice,
				DynamicStep: level.DynamicStep, AppliedQty: level.AppliedQty, ProgramCancelPending: level.ProgramCancelPending, PositionSyncPending: level.PositionSyncPending, PositionSyncPendingAt: level.PositionSyncPendingAt,
			})
		}
	}
	// 高频状态机每 200ms 都可能走到这里；内容没有变化时不重复写盘。
	// 订单请求前后会显式调用本函数，因此真正变化仍会立即持久化。
	encoded, err := json.Marshal(sv)
	if err != nil {
		e.logf("运行状态序列化失败: %v", err)
		return false
	}
	fingerprint := string(encoded)
	if fingerprint == e.lastSavedStateJSON {
		return true
	}
	if err := SaveSavedState(e.cfg.Testnet, sv); err != nil {
		msg := err.Error()
		if msg != e.lastStateSaveError {
			e.logf("运行状态保存失败: %v", err)
			e.lastStateSaveError = msg
		}
		return false
	}
	e.lastSavedStateJSON = fingerprint
	e.lastStateSaveError = ""
	return true
}

// LoadState 启动时恢复持久化状态
func (e *Engine) LoadState() {
	sv := LoadSavedState(e.cfg.Testnet)
	e.mu.Lock()
	defer e.mu.Unlock()
	for key, s := range sv.Symbols {
		if s == nil {
			continue
		}
		symbol, parsedSide, ok := splitStateKey(key)
		if !ok {
			symbol = key
		}
		side := s.Side
		if side == 0 {
			side = parsedSide
		}
		st := &SymState{
			Symbol:                         symbol,
			StateKey:                       key,
			Enabled:                        s.Enabled,
			ManualOff:                      s.ManualOff,
			AutoRearm:                      s.AutoRearm,
			Phase:                          s.Phase,
			Side:                           side,
			QtyStr:                         s.Qty,
			Entry:                          s.Entry,
			Act:                            s.Act,
			LastEntry:                      s.LastEntry,
			Reentry:                        s.Reentry,
			ReentryOrder:                   s.ReentryOrderID,
			FillPrice:                      s.FillPrice,
			TPOrder:                        s.TPOrderID,
			ExtTPOrder:                     s.ExtTPOrderID,
			ExtTPFilled:                    s.ExtTPFilled,
			ExtTPCanceled:                  s.ExtTPCanceled,
			GridEntry:                      s.GridEntry,
			GridQty:                        s.GridQty,
			GridExpectedQty:                s.GridExpectedQty,
			GridExpectedQtySet:             s.GridExpectedQtySet,
			GridPositionSyncPendingAt:      s.GridPositionSyncPendingAt,
			GridRebasePending:              s.GridRebasePending,
			GridRebasePendingSinceMS:       s.GridRebasePendingSinceMS,
			GridProgramCancelSettleUntilMS: s.GridProgramCancelSettleUntilMS,
			GridProgramCancelOrders:        append([]ManualGridOrderRef(nil), s.GridProgramCancelOrders...),
			GridRangePct:                   s.GridRangePct,
			GridLevelCount:                 s.GridLevelCount,
			GridReplenishMode:              s.GridReplenishMode,
			HedgeChild:                     s.HedgeChild,
			HedgeLeaderKey:                 s.HedgeLeaderKey,
			Hedge:                          s.Hedge,
		}
		for _, level := range s.GridLevels {
			st.GridLevels = append(st.GridLevels, ManualGridLevel{
				Price: level.Price, Qty: level.Qty, OrderID: level.OrderID, ClientOrderID: level.ClientOrderID, Filled: level.Filled, Role: level.Role, ExpectedQty: level.ExpectedQty, ClosePrice: level.ClosePrice, ReplenishPrice: level.ReplenishPrice,
				DynamicStep: level.DynamicStep, AppliedQty: level.AppliedQty, ProgramCancelPending: level.ProgramCancelPending, PositionSyncPending: level.PositionSyncPending, PositionSyncPendingAt: level.PositionSyncPendingAt,
			})
		}
		e.syms[key] = st
	}
}

// ---------------- 工具 ----------------

func sign(v float64) int {
	if v > 0 {
		return 1
	}
	if v < 0 {
		return -1
	}
	return 0
}

func sideName(side int) string {
	if side == 1 {
		return "多"
	}
	if side == -1 {
		return "空"
	}
	return "未知"
}

func closeSideName(side int) string {
	if side == 1 {
		return "卖出止盈"
	}
	return "买入止盈"
}

func join(parts []string, sep string) string {
	out := ""
	for i, p := range parts {
		if i > 0 {
			out += sep
		}
		out += p
	}
	return out
}

// findExistingTP 查找已存在的止盈型挂单（外部手动挂的）
func findExistingTP(orders []Order, side int, price float64, hedge bool) *Order {
	closeSide := "SELL"
	posSide := "LONG"
	if side == -1 {
		closeSide = "BUY"
		posSide = "SHORT"
	}
	for i := range orders {
		o := orders[i]
		if isManagedTrailingID(o.ClientOrderID) || isManagedManualGridID(o.ClientOrderID) {
			continue // 本程序订单由各自策略单独校验，不能降级为外部单
		}
		if status := strings.ToUpper(strings.TrimSpace(o.Status)); status != "" && isTerminalOrderStatus(status) {
			continue // 已成交/已撤销的历史订单不能当成仍在保护的外部单
		}
		if o.Side != closeSide {
			continue
		}
		if hedge && o.PositionSide != posSide {
			continue
		}
		switch o.Type {
		case "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET", "LIMIT":
			if o.Type == "LIMIT" && !hedge && !o.ReduceOnly {
				continue // 单向模式普通限价单可能是开仓单，不能当保护止盈
			}
			return &orders[i]
		case "STOP", "STOP_MARKET":
			sp, _ := strconv.ParseFloat(o.StopPrice, 64)
			if side == 1 && price > 0 && sp >= price {
				return &orders[i] // 多头止损价高于现价 → 视为止盈型
			}
			if side == -1 && price > 0 && sp <= price && sp > 0 {
				return &orders[i]
			}
		}
	}
	return nil
}

func findTerminalExternalTP(orders []Order, side int, price float64, hedge bool) *Order {
	closeSide := "SELL"
	posSide := "LONG"
	if side == -1 {
		closeSide = "BUY"
		posSide = "SHORT"
	}
	for i := range orders {
		o := orders[i]
		if isManagedTrailingID(o.ClientOrderID) || isManagedManualGridID(o.ClientOrderID) {
			continue
		}
		status := strings.ToUpper(strings.TrimSpace(o.Status))
		if !isTerminalOrderStatus(status) || o.Side != closeSide {
			continue
		}
		if hedge && o.PositionSide != posSide {
			continue
		}
		switch o.Type {
		case "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET", "LIMIT":
			if o.Type == "LIMIT" && !hedge && !o.ReduceOnly {
				continue
			}
			return &orders[i]
		case "STOP", "STOP_MARKET":
			sp, _ := strconv.ParseFloat(o.StopPrice, 64)
			if side == 1 && price > 0 && sp >= price {
				return &orders[i]
			}
			if side == -1 && price > 0 && sp <= price && sp > 0 {
				return &orders[i]
			}
		}
	}
	return nil
}

func describeOrder(o *Order) string {
	typ := map[string]string{
		"TAKE_PROFIT_MARKET":   "止盈市价",
		"TAKE_PROFIT":          "止盈限价",
		"TRAILING_STOP_MARKET": "追踪止盈",
		"LIMIT":                "限价",
		"STOP_MARKET":          "止损市价",
	}[o.Type]
	if typ == "" {
		typ = o.Type
	}
	if o.ActivatePrice != "" && o.ActivatePrice != "0" {
		return fmt.Sprintf("%s@%s(回撤%s%%)", typ, o.ActivatePrice, o.PriceRate)
	}
	if o.StopPrice != "" && o.StopPrice != "0" {
		return fmt.Sprintf("%s@%s", typ, o.StopPrice)
	}
	return fmt.Sprintf("%s@%s", typ, o.Price)
}

// manualHedgeStateForRowLocked 找到当前表格行对应的双向组合状态。
// 双向策略的反向腿使用独立的子状态展示，因此多、空两行都要引用同一
// 个组合状态，但每一行只读取自己 positionSide 的盈亏字段。
func (e *Engine) manualHedgeStateForRowLocked(st *SymState, symbol string) *ManualHedgeState {
	if e == nil {
		return nil
	}
	if st != nil {
		if st.Hedge != nil {
			return st.Hedge
		}
		if st.HedgeLeaderKey != "" {
			if leader := e.syms[st.HedgeLeaderKey]; leader != nil && leader.Hedge != nil {
				return leader.Hedge
			}
		}
	}
	if symbol != "" {
		if leader := e.findManualHedgeLeaderLocked(symbol); leader != nil {
			return leader.Hedge
		}
	}
	return nil
}

// applyManualHedgeRowStatusLocked 填充双向独立网格的共同状态。
// 反向腿使用 HedgeChild 状态仅用于展示和持仓归属，它的 Phase 会保持在
// PhaseWaitPos 以避免重复执行主状态机；因此不能直接用 child.Phase 判断面板状态。
func (e *Engine) applyManualHedgeRowStatusLocked(r *RowDisplay, st *SymState, symbol string, price float64) bool {
	if e == nil || r == nil || st == nil {
		return false
	}
	h := e.manualHedgeStateForRowLocked(st, symbol)
	if h == nil {
		return false
	}
	r.Cb = fmt.Sprintf("%.2f%% / %d档", e.cfg.ManualGridRangePct, e.cfg.ManualGridLevels)
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	net := e.manualHedgeNetPnl(h, long, short, price, true)
	if h.InitialTriggerPending {
		r.Status = fmt.Sprintf("等待手动仓盈利 %.1f%% 后开反向仓", manualHedgeReverseTriggerPct)
	} else if h.InitialPending {
		r.Status = "等待反向仓确认"
	} else if h.Closing {
		r.Status = "双向组合平仓中"
	} else {
		r.Status = fmt.Sprintf("双向独立网格（多%d档/空%d档）", len(h.LongLevels), len(h.ShortLevels))
	}
	if h.InitialNotional > 0 {
		target := h.InitialNotional * e.cfg.ManualGridRangePct / 100
		r.Note = fmt.Sprintf("组合净收益 %+.4f / 目标 %.4f USDT；多仓向上、空仓向下独立网格", net, target)
	} else {
		r.Note = "等待多空两腿建立"
	}
	if st.Note != "" {
		r.Note = st.Note
	}
	return true
}

// buildRowsLocked 组装 UI 显示行（需已持锁）
func buildRowsLocked(e *Engine) []*RowDisplay {
	keys := map[string]bool{}
	for key := range e.posMap {
		keys[key] = true
	}
	for key, st := range e.syms {
		if st.Enabled {
			keys[key] = true
		}
	}
	list := make([]string, 0, len(keys))
	for key := range keys {
		list = append(list, key)
	}
	sort.Strings(list)

	rows := make([]*RowDisplay, 0, len(list))
	for _, key := range list {
		pos := e.posMap[key]
		st := e.syms[key]
		symbol := key
		if parsedSymbol, _, ok := splitStateKey(key); ok {
			symbol = parsedSymbol
		}
		if st != nil && st.Symbol != "" {
			symbol = st.Symbol
		}
		if pos != nil && pos.Symbol != "" {
			symbol = pos.Symbol
		}
		price := e.prices[symbol]
		f := e.filts[symbol]

		r := &RowDisplay{StateKey: key, Symbol: symbol, PnlRate: "—", Leverage: "—", Notional: "—", RealizedPnl: "—", NetPnl: "—"}
		var unrealizedPnl float64
		var unrealizedPnlOK bool
		if pos != nil {
			r.HasPos = true
			r.Side = sideName(sideFromPosition(pos))
			r.Qty = FmtQty(math.Abs(pos.Amt()), f)
			r.Entry = FmtPrice(pos.Entry(), f)
			if pnl, ok := parsePositionNumber(pos.UnRealizedProfit); ok {
				unrealizedPnl = pnl
				unrealizedPnlOK = true
				r.Pnl = fmt.Sprintf("%+.4f USDT", pnl)
			} else {
				r.Pnl = "—"
			}
			markPrice := price
			if riskMark, ok := parsePositionNumber(pos.MarkPrice); ok && riskMark > 0 {
				markPrice = riskMark
			}
			if markPrice > 0 && pos.Entry() > 0 {
				pct := (markPrice - pos.Entry()) / pos.Entry() * float64(sideFromPosition(pos)) * 100
				r.PnlRate = fmt.Sprintf("%+.2f%%", pct)
				r.Notional = fmt.Sprintf("%.2f USDT", math.Abs(pos.Amt())*markPrice)
			}
			if leverage, ok := parsePositionNumber(pos.Leverage); ok && leverage > 0 {
				r.Leverage = fmt.Sprintf("%.0fx", leverage)
			} else {
				r.Leverage = "—"
			}
			price = markPrice
		} else {
			r.Side = "—"
			if st != nil && st.Side != 0 {
				r.Side = sideName(st.Side)
			}
			r.Qty = "—"
			r.Entry = "—"
			r.Pnl = "—"
		}
		if pos != nil {
			if h := e.manualHedgeStateForRowLocked(st, symbol); h != nil && h.PnlFromExchange {
				side := sideFromPosition(pos)
				if side != 0 {
					realized := manualHedgeSideRealizedNetPnl(h, side)
					prefix := ""
					if h.SideFundingEstimated {
						prefix = "≈"
					}
					r.RealizedPnl = prefix + fmt.Sprintf("%+.4f USDT", realized)
					if unrealizedPnlOK {
						r.NetPnl = prefix + fmt.Sprintf("%+.4f USDT", realized+unrealizedPnl)
					}
				}
			}
			if passive, ok := e.passivePnlByStateKey[key]; ok && passive.Known {
				r.RealizedPnl = fmt.Sprintf("%+.4f USDT", passive.RealizedNet)
				if unrealizedPnlOK {
					r.NetPnl = fmt.Sprintf("%+.4f USDT", passive.RealizedNet+unrealizedPnl)
				}
			}
		}
		if price > 0 {
			r.Price = FmtPrice(price, f)
		} else {
			r.Price = "—"
		}

		if st == nil || !st.Enabled {
			r.Status = "未启用"
			if st != nil {
				if st.ManualOff {
					r.Status = "已关闭自动监控"
				}
				r.Note = st.Note
			}
		} else {
			r.Enabled = true
			_, callback := e.protectionTPParams(symbol)
			r.Cb = fmt.Sprintf("%.1f%%", callback)
			// 双向网格的反向腿是展示用子状态，PhaseWaitPos 不能代表它的
			// 实际策略状态；多空两行都从主状态读取同一份组合网格状态。
			hedgeRow := st.HedgeChild && e.applyManualHedgeRowStatusLocked(r, st, symbol, price)
			if !hedgeRow {
				switch st.Phase {
				case PhaseWaitPos:
					if st.Side != 0 && st.QtyStr != "" {
						r.Status = "重开单成交确认中…"
					} else {
						r.Status = "等待手动开仓确定方向…"
					}
				case PhaseTP:
					if e.applyManualHedgeRowStatusLocked(r, st, symbol, price) {
						break
					}
					if e.isManualGridMode() {
						r.Cb = fmt.Sprintf("%.2f%% / %d档", st.GridRangePct, st.GridLevelCount)
						r.Status = fmt.Sprintf("网格减仓 %d/%d 档", manualGridOpenCount(st), len(st.GridLevels))
						if st.GridEntry > 0 {
							prices := make([]string, 0, len(st.GridLevels))
							for _, level := range st.GridLevels {
								prices = append(prices, FmtPrice(level.Price, f))
							}
							r.Note = "减仓价 " + join(prices, " / ")
						}
						if st.ExtTP != "" {
							r.Note = "外部止盈单存在，网格继续运行：" + st.ExtTP
						}
						if st.Note != "" {
							r.Note = st.Note
						}
						break
					}
					r.Act = FmtPrice(st.Act, f)
					if st.ExtTP != "" {
						r.Status = "外部止盈单存在"
						r.Note = st.ExtTP
					} else if st.Trailing {
						r.Status = fmt.Sprintf("追踪中(极值 %s)", FmtPrice(st.Peak, f))
					} else {
						r.Status = fmt.Sprintf("止盈监控(激活 %s)", FmtPrice(st.Act, f))
					}
					if st.TPOrder != 0 {
						r.Note = fmt.Sprintf("订单#%d", st.TPOrder)
					}
					if st.SLOrder != 0 {
						r.Note += fmt.Sprintf(" 止损#%d", st.SLOrder)
					}
				case PhaseGridReentryWait:
					r.Cb = fmt.Sprintf("%.2f%% / %d档", st.GridRangePct, st.GridLevelCount)
					r.Status = "仓位已归零，等待网格回补"
					r.Note = "回补单仍在等待价格返回"
					if st.Note != "" {
						r.Note = st.Note
					}
				case PhaseReentryWait:
					dir := "≤"
					if st.Side == -1 {
						dir = "≥"
					}
					target := st.Reentry
					if target <= 0 {
						target = st.LastEntry
					}
					r.Status = fmt.Sprintf("已挂限价,等成交 %s %s", dir, FmtPrice(target, f))
					if st.FillPrice > 0 {
						r.Act = FmtPrice(st.FillPrice, f)
						r.Note = fmt.Sprintf("止盈成交 %s → 重开限价单", FmtPrice(st.FillPrice, f))
					} else {
						r.Note = fmt.Sprintf("上次均价 %s", FmtPrice(st.LastEntry, f))
					}
					if st.ReentryOrder != 0 {
						r.Note = fmt.Sprintf("重开限价单 #%d · %s", st.ReentryOrder, r.Note)
					}
				}
			}
			if st.Note != "" && r.Note == "" {
				r.Note = st.Note
			}
		}
		rows = append(rows, r)
	}
	return rows
}

// buildPassivePositionRows 生成策略未启动时的只读持仓列表。
// 这里复用同一套持仓字段格式化逻辑，但不创建策略状态，也不会触发任何交易动作。
func buildPassivePositionRows(arr []PositionRisk) []*RowDisplay {
	return buildPassivePositionRowsWithPnl(arr, nil)
}

func buildPassivePositionRowsWithPnl(arr []PositionRisk, pnls map[string]PassivePositionPnl) []*RowDisplay {
	posMap := make(map[string]*PositionRisk)
	prices := make(map[string]float64)
	for i := range arr {
		p := &arr[i]
		amt := p.Amt()
		if amt == 0 {
			continue
		}
		key := p.Symbol
		if side := sideFromPosition(p); side != 0 && strings.ToUpper(strings.TrimSpace(p.PositionSide)) != "BOTH" {
			key = sideKey(p.Symbol, side)
		}
		if old, ok := posMap[key]; ok {
			if math.Abs(old.Amt()) >= math.Abs(amt) {
				continue
			}
		}
		posMap[key] = p
		if mark, ok := parsePositionNumber(p.MarkPrice); ok && mark > 0 {
			prices[p.Symbol] = mark
		}
	}

	// buildRowsLocked 只读这些字段；没有 SymState 时不会计算或挂任何策略订单。
	view := &Engine{
		posMap:               posMap,
		prices:               prices,
		syms:                 map[string]*SymState{},
		filts:                map[string]*SymbolFilters{},
		passivePnlByStateKey: pnls,
	}
	rows := buildRowsLocked(view)
	for _, row := range rows {
		row.Status = "策略未启动"
		row.Note = "仅展示当前持仓，未启动自动监控"
	}
	return rows
}

func parsePositionNumber(raw string) (float64, bool) {
	v, err := strconv.ParseFloat(strings.TrimSpace(raw), 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
		return 0, false
	}
	return v, true
}

// RowDisplay UI 表格行
type RowDisplay struct {
	StateKey    string `json:"stateKey"`
	Symbol      string `json:"symbol"`
	Enabled     bool   `json:"enabled"`
	HasPos      bool   `json:"hasPos"`
	Side        string `json:"side"`
	Qty         string `json:"qty"`
	Entry       string `json:"entry"`
	Price       string `json:"price"`
	Pnl         string `json:"pnl"`
	RealizedPnl string `json:"realizedPnl"`
	NetPnl      string `json:"netPnl"`
	PnlRate     string `json:"pnlRate"`
	Leverage    string `json:"leverage"`
	Notional    string `json:"notional"`
	Act         string `json:"act"`
	Cb          string `json:"cb"`
	Status      string `json:"status"`
	Note        string `json:"note"`
}
