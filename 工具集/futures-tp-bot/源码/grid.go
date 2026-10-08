package main

import (
	"crypto/sha256"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// GridRowDisplay 是单币网格页的状态卡片数据。数值均已格式化，GUI 不需要知道交易精度。
type GridRowDisplay struct {
	Symbol      string `json:"symbol"`
	Mode        string `json:"mode"`
	Price       string `json:"price"`
	LongQty     string `json:"longQty"`
	ShortQty    string `json:"shortQty"`
	LongEntry   string `json:"longEntry"`
	ShortEntry  string `json:"shortEntry"`
	NetPnl      string `json:"netPnl"`
	RealizedPnl string `json:"realizedPnl"`
	Fills       string `json:"fills"`
	Status      string `json:"status"`
	Note        string `json:"note"`
}

type GridBacktestMetrics struct {
	Bars                  int     `json:"bars"`
	Cycles                int     `json:"cycles"`
	Completed             int     `json:"completed"`
	Stopped               int     `json:"stopped"`
	Fills                 int     `json:"fills"`
	ProfitChecks          int     `json:"profitChecks"`
	ProfitCheckWins       int     `json:"profitCheckWins"`
	ProfitCheckWinRatePct float64 `json:"profitCheckWinRatePct"`
	PreferredChecks       int     `json:"preferredChecks"` // 多空合计不超过优先单数的周期数
	PreferredCheckWins    int     `json:"preferredCheckWins"`
	PreferredWinRatePct   float64 `json:"preferredCheckWinRatePct"`
	NetUSDT               float64 `json:"netUsdt"`
	NetPct                float64 `json:"netPct"`
	MaxDrawdownPct        float64 `json:"maxDrawdownPct"`
	WinRatePct            float64 `json:"winRatePct"`
	PositiveCycles        int     `json:"positiveCycles"`    // 所有结束轮次中，扣除手续费后净盈利的轮次
	LosingCycles          int     `json:"losingCycles"`      // 所有结束轮次中，净收益<=0的轮次
	CycleWinRatePct       float64 `json:"cycleWinRatePct"`   // 净盈利轮次 / 所有结束轮次
	WorstCycleNetUSDT     float64 `json:"worstCycleNetUsdt"` // 单轮最差净收益
	WorstCycleNetPct      float64 `json:"worstCycleNetPct"`  // 单轮最差净收益 / 该轮初始名义价值
	StopLossCycles        int     `json:"stopLossCycles"`    // 触发最大亏损保护而结束的轮次
	TimeoutCycles         int     `json:"timeoutCycles"`     // 超时结束的轮次
	EndOfDataCycles       int     `json:"endOfDataCycles"`   // 数据结束时仍未完成而按收盘价结算的轮次
	UnresolvedCycles      int     `json:"unresolvedCycles"`  // 数据结束时仍未由策略主动平仓的轮次
	UnresolvedNetUSDT     float64 `json:"unresolvedNetUsdt"` // 未完成轮次按末价结算的净值，仅用于暴露尾部风险
	AverageCycleMin       float64 `json:"averageCycleMin"`
}

type GridBacktestResult struct {
	Symbol                       string                `json:"symbol"`
	DataFile                     string                `json:"dataFile"`
	From                         string                `json:"from"`
	To                           string                `json:"to"`
	Train                        GridBacktestMetrics   `json:"train"`
	Validation                   GridBacktestMetrics   `json:"validation"`
	Test                         GridBacktestMetrics   `json:"test"`
	SelectedSpacingPct           float64               `json:"selectedSpacingPercent"`
	SelectedTargetPct            float64               `json:"selectedTargetPercent"`
	SelectedOrderValue           float64               `json:"selectedOrderValue"`
	SelectedOrderMode            string                `json:"selectedOrderMode"`
	SelectedAddMode              string                `json:"selectedAddMode"`
	SelectedUnprofitableExitMode string                `json:"selectedUnprofitableExitMode"`
	SelectedRebalanceFraction    float64               `json:"selectedRebalanceFraction"`
	SelectedEntryMin             float64               `json:"selectedEntryMinMovePercent"`
	SelectedEntryMax             float64               `json:"selectedEntryMaxMovePercent"`
	SelectedEntryEff             float64               `json:"selectedEntryEfficiencyMin"`
	SelectedEntryMinPath         float64               `json:"selectedEntryMinPathPercent"`
	SelectedEntryMaxPath         float64               `json:"selectedEntryMaxPathPercent"`
	SelectedEntryEdgeMin         float64               `json:"selectedEntryEdgeMinPercent"`
	SelectedEntryEdge            float64               `json:"selectedEntryEdgeMaxPercent"`
	SelectedEntryMinTurns        int                   `json:"selectedEntryMinTurns"`
	ProfitCheckFills             int                   `json:"profitCheckFills"`
	PreferredFills               int                   `json:"preferredFills"`
	WalkForwardWindows           int                   `json:"walkForwardWindows"`
	WalkForwardPositive          int                   `json:"walkForwardPositive"`
	WalkForwardPositivePct       float64               `json:"walkForwardPositivePct"`
	WalkForwardMinPositive       int                   `json:"walkForwardMinPositive"`
	WalkForwardMinCycles         int                   `json:"walkForwardMinCyclesPerWindow"`
	WalkForwardObservedMinCycles int                   `json:"walkForwardObservedMinCycles"`
	WalkForwardMetrics           []GridBacktestMetrics `json:"walkForwardMetrics"`
	SafetyMinWinRatePct          float64               `json:"safetyMinWinRatePct"`
	RoundProfitSafe              bool                  `json:"roundProfitSafe"`
	WalkForwardRoundProfitSafe   bool                  `json:"walkForwardRoundProfitSafe"`
	LiveEligible                 bool                  `json:"liveEligible"`
	BacktestSignature            string                `json:"backtestSignature"`
	CandidateCount               int                   `json:"candidateCount"`
	Note                         string                `json:"note"`
}

type gridBarRange struct {
	Bars []Kline
}

type gridCandidate struct {
	SpacingPct         float64
	TargetPct          float64
	OrderValue         float64
	AddMode            string
	EntryMinMovePct    float64
	EntryMaxMovePct    float64
	EntryEfficiencyMin float64
	EntryMinPathPct    float64
	EntryMaxPathPct    float64
	EntryEdgeMinPct    float64
	EntryEdgeMaxPct    float64
	EntryMinTurns      int
	RebalanceFraction  float64
}

type gridCycle struct {
	Base                   float64
	Anchor                 float64
	InitialNotional        float64
	LongQty                float64
	ShortQty               float64
	LongEntry              float64
	ShortEntry             float64
	Fills                  int
	LongAdds               int
	ShortAdds              int
	UpAdds                 int
	DownAdds               int
	Fees                   float64
	RealizedPnl            float64
	RebalanceSteps         int
	StartedAt              int64
	AddsFrozen             bool
	ProfitCheckReached     bool
	ProfitCheckPositive    bool
	PreferredCheckReached  bool
	PreferredCheckPositive bool
	UnprofitableExitHeld   bool
	lastRebalanceBar       int64
	rebalancesInBar        int
}

type gridSimConfig struct {
	SpacingPct               float64
	TargetPct                float64
	MaxLossPct               float64
	MaxFills                 int  // 多空合计成交到此单时做盈利检查，不是盈利保证
	PreferredFills           int  // 多空合计到此单数时检查是否净盈利
	RequireProfitByPreferred bool // 达到 PreferredFills 未转正时停止继续补仓
	AddMode                  string
	OrderMode                string
	OrderValue               float64
	OpenFeePct               float64
	CloseFeePct              float64
	TimeoutMin               int
	Cooldown                 int
	LossCooldown             int
	LossRearmRequired        bool
	LossRearmBars            int
	EntryLookbackMin         int
	EntryMinMovePct          float64
	EntryMaxMovePct          float64
	EntryEfficiency          float64
	EntryMinPathPct          float64
	EntryMaxPathPct          float64
	EntryEdgeMinPct          float64
	EntryEdgeMaxPct          float64
	EntryMinTurns            int
	MaxSideRatio             float64
	RebalanceFraction        float64
	MaxRebalancesPerBar      int
	EntryCache               []gridEntrySnapshot
	EntryCacheOffset         int
	RebalanceBarID           int64
	UnprofitableExitMode     string
}

type gridEntrySnapshot struct {
	Valid    bool
	Lookback int
	First    float64
	Last     float64
	PathSum  float64
	Low      float64
	High     float64
	Turns    int
}

type gridCloseReason string

const (
	gridCloseTarget  gridCloseReason = "target"
	gridCloseStop    gridCloseReason = "stop"
	gridCloseTimeout gridCloseReason = "timeout"
	gridCloseEnd     gridCloseReason = "end"
)

func gridCooldownSeconds(reason gridCloseReason, normal, loss int) int {
	if reason == gridCloseStop || reason == gridCloseTimeout {
		return loss
	}
	return normal
}

// gridLossRearmStep 按“新的时间桶”累计入场条件失效次数。实盘传入分钟
// 时间戳，回测传入每根1m K线的索引；同一时间桶重复轮询不会重复计数。
func gridLossRearmStep(required bool, observed, requiredBars int, lastBar, currentBar int64, allowed bool) (bool, int, int64) {
	if !required {
		return false, 0, 0
	}
	if requiredBars < 1 {
		requiredBars = 1
	}
	if currentBar == lastBar {
		return true, observed, lastBar
	}
	lastBar = currentBar
	if allowed {
		return true, 0, lastBar
	}
	observed++
	if observed >= requiredBars {
		return false, 0, 0
	}
	return true, observed, lastBar
}

type gridCycleResult struct {
	Net      float64
	Reason   gridCloseReason
	Fills    int
	Duration float64
}

// GridEngine 只负责一个指定交易对；实盘与仿真都受同一套多空合计检查单数和熔断规则约束。
type GridEngine struct {
	cli                   *Client
	cfg                   *Config
	logf                  func(string, ...interface{})
	rowsF                 func([]*GridRowDisplay)
	stop                  chan struct{}
	once                  sync.Once
	mu                    sync.Mutex
	cycle                 *gridCycle
	price                 float64
	last                  time.Time
	filters               *SymbolFilters
	hedge                 bool
	status                string
	lastPositionCheck     time.Time
	initialPending        *gridInitialPair
	rebalancePending      *gridRebalancePair
	lastInternalRebalance time.Time
	lossRearmRequired     bool
	lossRearmBars         int
	lossRearmLastBar      int64
}

func NewGridEngine(cli *Client, cfg *Config, logf func(string, ...interface{}), rowsF func([]*GridRowDisplay)) *GridEngine {
	return &GridEngine{cli: cli, cfg: cfg, logf: logf, rowsF: rowsF, stop: make(chan struct{}), status: "准备启动"}
}

func (e *GridEngine) Stop() { e.once.Do(func() { close(e.stop) }) }

func (e *GridEngine) Run() {
	if err := e.prepare(); err != nil {
		e.logf("[单币网格] 启动失败：%v", err)
		e.setStatus("启动失败：" + err.Error())
		return
	}
	defer e.abortInitialPair()
	defer e.cancelRebalanceOrders()
	defer e.pushRows()
	interval := time.Second
	if e.cfg.PollMs >= 500 {
		interval = time.Duration(e.cfg.PollMs) * time.Millisecond
	}
	t := time.NewTicker(interval)
	defer t.Stop()
	e.logf("[单币网格] %s 已进入%s轮询（多空合计第%d单盈利检查，上限第%d单）", e.cfg.GridSymbol, map[bool]string{true: "实盘", false: "仿真"}[e.cfg.GridLive], e.cfg.GridPreferredFills, e.cfg.GridMaxFills)
	for {
		select {
		case <-e.stop:
			e.setStatus("已停止")
			return
		case <-t.C:
			if err := e.tick(); err != nil {
				e.logf("[单币网格] %s：%v", e.cfg.GridSymbol, err)
			}
		}
	}
}

func (e *GridEngine) prepare() error {
	if e.cli == nil {
		return errors.New("交易客户端为空")
	}
	if strings.TrimSpace(e.cfg.GridSymbol) == "" {
		return errors.New("未设置交易对")
	}
	if e.cfg.GridLive {
		if e.cfg.APIKey == "" || e.cfg.APISecret == "" {
			return errors.New("实盘模式需要 API Key/Secret")
		}
		hedge, err := e.cli.DualSidePosition()
		if err != nil {
			return fmt.Errorf("读取持仓模式失败：%w", err)
		}
		if !hedge {
			return errors.New("单币网格要求币安账户开启双向持仓(对冲)模式")
		}
		e.hedge = true
		arr, err := e.cli.PositionRiskAll()
		if err != nil {
			return fmt.Errorf("读取已有持仓失败：%w", err)
		}
		for _, p := range arr {
			if strings.EqualFold(p.Symbol, e.cfg.GridSymbol) && math.Abs(p.Amt()) > 0 {
				return fmt.Errorf("%s 已有持仓，网格不会接管手动仓位", e.cfg.GridSymbol)
			}
		}
		filters, err := e.cli.ExchangeFilters()
		if err != nil {
			return fmt.Errorf("读取交易精度失败：%w", err)
		}
		e.filters = filters[e.cfg.GridSymbol]
		if e.filters == nil {
			return fmt.Errorf("交易对不存在或不可交易：%s", e.cfg.GridSymbol)
		}
		if err := e.cancelStaleGridOrders(); err != nil {
			return err
		}
		// 旧挂单在查询与撤销之间仍可能成交；清理后再次确认账户，
		// 避免把残留成交误认为本次新周期的初始仓位。
		arr, err = e.cli.PositionRiskAll()
		if err != nil {
			return fmt.Errorf("清理旧网格挂单后复核持仓失败：%w", err)
		}
		for _, p := range arr {
			if strings.EqualFold(p.Symbol, e.cfg.GridSymbol) && math.Abs(p.Amt()) > 0 {
				return fmt.Errorf("清理旧网格挂单后发现 %s 仍有持仓，请先手动处理", e.cfg.GridSymbol)
			}
		}
	} else {
		e.status = "仿真等待价格"
	}
	return nil
}

// cancelStaleGridOrders 只清理本程序创建的普通网格限价单，不触碰用户
// 手动挂单或其他引擎订单。程序异常退出后，必须先做这一步，否则旧的
// GTC 单可能在新进程没有内存状态时成交，形成无人管理的裸仓。
func (e *GridEngine) cancelStaleGridOrders() error {
	if e == nil || e.cli == nil || e.cfg == nil {
		return errors.New("无法清理旧网格挂单")
	}
	orders, err := e.cli.OpenOrders(e.cfg.GridSymbol)
	if err != nil {
		return fmt.Errorf("读取旧网格挂单失败：%w", err)
	}
	count := 0
	var failures []string
	for _, order := range orders {
		if !strings.HasPrefix(strings.ToLower(strings.TrimSpace(order.ClientOrderID)), "grid") {
			continue
		}
		count++
		if order.OrderID > 0 {
			err = e.cli.CancelOrder(e.cfg.GridSymbol, order.OrderID)
		} else if strings.TrimSpace(order.ClientOrderID) != "" {
			err = e.cli.CancelOrderByClientID(e.cfg.GridSymbol, order.ClientOrderID)
		} else {
			err = errors.New("订单缺少 orderId 和客户端订单号")
		}
		if err != nil && !gridUnknownOrderError(err) {
			failures = append(failures, fmt.Sprintf("%d：%v", order.OrderID, err))
		}
	}
	if len(failures) > 0 {
		return fmt.Errorf("清理%d张旧网格挂单失败：%s", count, strings.Join(failures, "；"))
	}
	if count > 0 {
		e.logf("[单币网格] 已清理%d张上次进程遗留的网格挂单", count)
	}
	return nil
}

func (e *GridEngine) tick() error {
	price, err := e.cli.Price(e.cfg.GridSymbol)
	if err != nil {
		return fmt.Errorf("获取价格失败：%w", err)
	}
	e.mu.Lock()
	prev := e.price
	e.price = price
	e.mu.Unlock()
	if e.cfg.GridLive && e.cycle != nil {
		if e.initialPending != nil {
			ready, err := e.reconcileInitialPair()
			if err != nil {
				e.logf("[单币网格] %s 初始双边仓未能完整建立：%v", e.cfg.GridSymbol, err)
				e.Stop()
				return err
			}
			if !ready {
				e.pushRows()
				return nil
			}
			// 初始双边刚完成，下一次轮询再挂上下两组再平衡单，
			// 给持仓接口和成交回报一个完整的对账周期。
			e.pushRows()
			return nil
		}
		if gridRuntimeMode(e.cfg.GridAddMode) == "rebalance" {
			if err := e.reconcileRebalanceOrders(); err != nil {
				return err
			}
		}
		ended, err := e.reconcileLiveCycle()
		if err != nil {
			return err
		}
		if ended {
			e.pushRows()
			return nil
		}
	}
	if e.cycle == nil {
		if time.Now().Before(e.last) {
			e.setStatus("周期结束，冷却中")
			e.pushRows()
			return nil
		}
		allowed, err := e.entryAllowed()
		if err != nil {
			return err
		}
		if e.lossRearmRequired {
			// 轮询可能是每秒一次，但这里的重置计数必须按 1m K
			// 线去重，否则“连续10根1m”会被错误缩短成10秒。
			bar := time.Now().UnixMilli() / 60_000
			wasRequired := e.lossRearmRequired
			e.lossRearmRequired, e.lossRearmBars, e.lossRearmLastBar = gridLossRearmStep(e.lossRearmRequired, e.lossRearmBars, e.cfg.GridLossRearmBars, e.lossRearmLastBar, bar, allowed)
			if wasRequired && !e.lossRearmRequired {
				e.setStatus("风险信号已重置，等待新入场")
			}
			if e.lossRearmRequired {
				rearmBars := e.cfg.GridLossRearmBars
				if rearmBars < 1 {
					rearmBars = 1
				}
				e.setStatus(fmt.Sprintf("风险退出后等待信号重置 %d/%d", e.lossRearmBars, rearmBars))
				e.pushRows()
				return nil
			}
		}
		if !allowed {
			e.setStatus("趋势过强，暂不新开")
			e.pushRows()
			return nil
		}
		return e.startCycle(price)
	}
	if prev <= 0 {
		prev = e.cycle.Base
	}
	if gridRuntimeMode(e.cfg.GridAddMode) == "rebalance" {
		return e.moveRebalanceCycle(prev, price, time.Now().UnixMilli())
	}
	return e.moveCycle(prev, price, time.Now().UnixMilli())
}

// reconcileLiveCycle 对账实盘真实持仓，避免用户手动加减仓后引擎仍使用旧的内存数量继续补仓。
// 外部改仓时只冻结当前周期，不擅自接管用户仓位；双边都消失时结束周期并进入冷却。
func (e *GridEngine) reconcileLiveCycle() (bool, error) {
	if e.cycle == nil || e.cli == nil || !e.cfg.GridLive {
		return false, nil
	}
	interval := time.Duration(e.cfg.GridPositionCheckSecs) * time.Second
	if interval <= 0 {
		interval = 2 * time.Second
	}
	now := time.Now()
	if !e.lastPositionCheck.IsZero() && now.Sub(e.lastPositionCheck) < interval {
		return false, nil
	}
	e.lastPositionCheck = now

	positions, err := e.cli.PositionRiskAll()
	if err != nil {
		return false, fmt.Errorf("读取网格持仓对账失败：%w", err)
	}
	longQty, shortQty := 0.0, 0.0
	longEntry, shortEntry := 0.0, 0.0
	for i := range positions {
		p := &positions[i]
		if !strings.EqualFold(p.Symbol, e.cfg.GridSymbol) {
			continue
		}
		qty := math.Abs(p.Amt())
		switch strings.ToUpper(strings.TrimSpace(p.PositionSide)) {
		case "LONG":
			longQty = qty
			longEntry = p.Entry()
		case "SHORT":
			shortQty = qty
			shortEntry = p.Entry()
		}
	}

	c := e.cycle
	tolerance := e.positionTolerance()
	// 下单后给交易所持仓接口留出两个对账周期，避免刚建立仓位时的短暂空响应
	// 被误判成用户已经平仓。
	if longQty <= tolerance && shortQty <= tolerance && now.UnixMilli()-c.StartedAt < int64(interval*2/time.Millisecond) {
		return false, nil
	}
	if longQty <= tolerance && shortQty <= tolerance {
		e.logf("[单币网格] %s 检测到双边持仓已被外部平掉，结束当前周期", e.cfg.GridSymbol)
		e.cycle = nil
		e.last = now.Add(time.Duration(e.cfg.GridCooldownSecs) * time.Second)
		e.setStatus("外部平仓，冷却中")
		return true, nil
	}

	changed := math.Abs(longQty-c.LongQty) > tolerance || math.Abs(shortQty-c.ShortQty) > tolerance
	if changed {
		// 再平衡成交后持仓接口可能暂时仍返回旧快照；给交易所两个对账周期
		// 完成更新，避免把引擎自己的配对成交误判成用户手动改仓。
		if !e.lastInternalRebalance.IsZero() && now.Sub(e.lastInternalRebalance) < interval*2 {
			return false, nil
		}
		e.logf("[单币网格] %s 检测到手动改仓：多 %s→%s，空 %s→%s，已冻结本周期补仓",
			e.cfg.GridSymbol, e.formatQty(c.LongQty), e.formatQty(longQty), e.formatQty(c.ShortQty), e.formatQty(shortQty))
		c.LongQty, c.ShortQty = longQty, shortQty
		if longQty > tolerance && longEntry > 0 {
			c.LongEntry = longEntry
		}
		if shortQty > tolerance && shortEntry > 0 {
			c.ShortEntry = shortEntry
		}
		c.AddsFrozen = true
		// 外部改仓意味着当前周期已经不再由引擎独立管理。先撤掉
		// 内存中仍记录的所有再平衡 GTC 单，否则下一次轮询可能在
		// “已冻结”状态下仍有订单成交，继续扩大用户刚刚改过的仓位。
		e.cancelRebalanceOrders()
		e.setStatus("检测到外部改仓，已冻结补仓")
	}
	if longQty <= tolerance || shortQty <= tolerance {
		c.AddsFrozen = true
		// 单边仓位无法继续执行“加一边、减另一边”的原子配对，
		// 同样必须撤掉可能尚未被上一轮对账收走的预挂单。
		e.cancelRebalanceOrders()
		if !changed {
			e.setStatus("检测到单边持仓，已冻结补仓")
		}
	}
	return false, nil
}

func (e *GridEngine) positionTolerance() float64 {
	tolerance := 1e-9
	if e.filters != nil {
		if step, _ := strconv.ParseFloat(e.filters.StepSize, 64); step > 0 {
			tolerance = math.Max(tolerance, step/2)
		}
	}
	if e.cycle != nil {
		maxQty := math.Max(e.cycle.LongQty, e.cycle.ShortQty)
		tolerance = math.Max(tolerance, maxQty*1e-6)
	}
	return tolerance
}

func (e *GridEngine) startCycle(price float64) error {
	if e.cfg.GridLive {
		// 每个新周期开始前再次确认该币已经完全空仓。保护性平仓的
		// HTTP 响应即使看起来成功，也不能让残留仓位被下一轮初始
		// 双边单叠加；同时避免接管用户在冷却期间手动开的仓。
		if err := e.ensureGridFlat(); err != nil {
			e.setStatus("等待确认网格空仓")
			return err
		}
	}
	c := &gridCycle{Base: price, Anchor: price, StartedAt: time.Now().UnixMilli()}
	qty := e.orderQty(price)
	if qty <= 0 {
		return errors.New("下单数量计算为 0，请检查固定数量/固定金额和交易精度")
	}
	longPx, shortPx := price, price
	if e.cfg.GridLive {
		pending, err := e.placeInitialHedgePair(qty, price)
		if pending == nil {
			pending = &gridInitialPair{Qty: qty, StartedAt: time.Now().UnixMilli()}
		}
		e.cycle = c
		e.initialPending = pending
		if err != nil {
			abortErr := e.abortInitialPair()
			e.setStatus("初始双边挂单失败，已停止网格")
			e.Stop()
			if abortErr != nil {
				return fmt.Errorf("初始双边挂单失败：%w；保护性处理失败：%v", err, abortErr)
			}
			return fmt.Errorf("初始双边挂单失败：%w", err)
		}
		e.setStatus("等待初始多空同时成交")
		e.logf("[单币网格] %s 已同时预挂初始多空限价，等待两边完整成交（超时%d秒）", e.cfg.GridSymbol, e.cfg.GridInitialFillTimeoutSecs)
		e.pushRows()
		return nil
	} else {
		c.Fees += e.fee(longPx, qty) + e.fee(shortPx, qty)
	}
	c.LongQty, c.ShortQty = qty, qty
	c.LongEntry, c.ShortEntry = longPx, shortPx
	c.InitialNotional = qty * (longPx + shortPx)
	c.Fills = 2
	e.cycle = c
	e.last = time.Now()
	e.setStatus("双向运行")
	if gridRuntimeMode(e.cfg.GridAddMode) == "rebalance" && e.cfg.GridLive {
		if err := e.placeRebalancePair(c); err != nil {
			_ = e.closeCycle(c, price, gridCloseStop)
			return fmt.Errorf("预挂双向再平衡订单失败：%w", err)
		}
	}
	e.pushRows()
	return nil
}

func (e *GridEngine) ensureGridFlat() error {
	if e == nil || e.cli == nil || e.cfg == nil {
		return errors.New("无法确认网格账户持仓")
	}
	positions, err := e.cli.PositionRiskAll()
	if err != nil {
		return fmt.Errorf("新周期前复核持仓失败：%w", err)
	}
	tolerance := e.positionTolerance()
	for i := range positions {
		p := &positions[i]
		if strings.EqualFold(p.Symbol, e.cfg.GridSymbol) && math.Abs(p.Amt()) > tolerance {
			return fmt.Errorf("新周期前发现%s仍有%s仓位%s", e.cfg.GridSymbol, strings.ToUpper(strings.TrimSpace(p.PositionSide)), e.formatQty(math.Abs(p.Amt())))
		}
	}
	return nil
}

func (e *GridEngine) entryAllowed() (bool, error) {
	lookback := e.cfg.GridEntryLookbackMin
	if lookback <= 0 {
		return true, nil
	}
	// 多数情况下币安最后一根是正在形成的K线；过滤器只能使用已收盘
	// K线，再把当前 ticker 价格作为最后一个观察点，避免把未完成K线
	// 的暂时收盘价带入实盘判断。回测使用同样的“历史收盘 + 当前开盘”口径。
	klines, err := e.cli.Klines(e.cfg.GridSymbol, "1m", lookback+2, 0)
	if err != nil {
		return false, fmt.Errorf("读取入场趋势失败：%w", err)
	}
	now := time.Now().UnixMilli()
	closed := klines
	for len(closed) > 0 && closed[len(closed)-1].CloseTime > now {
		closed = closed[:len(closed)-1]
	}
	if len(closed) < lookback {
		return false, nil
	}
	start := len(closed) - lookback
	first := closed[start].Close
	last := e.price
	if last <= 0 {
		last = closed[len(closed)-1].Close
	}
	if first <= 0 || last <= 0 {
		return false, nil
	}
	pathSum := 0.0
	prev := first
	for i := start + 1; i < len(closed); i++ {
		pathSum += math.Abs(closed[i].Close - prev)
		prev = closed[i].Close
	}
	pathSum += math.Abs(last - prev)
	if e.cfg.GridEntryMinTurns > 0 && gridEntryTurnCount(closed[start:], last) < e.cfg.GridEntryMinTurns {
		return false, nil
	}
	if !gridEntryRangeAllowed(closed[start:], last, e.cfg.GridEntryEdgeMinPct, e.cfg.GridEntryEdgeMaxPct) {
		return false, nil
	}
	return gridEntryAllowedMetricsWithPathRange(first, last, pathSum, gridEntryMode(e.cfg.GridAddMode), e.cfg.GridEntryMinMovePct, e.cfg.GridEntryMaxMovePct, e.cfg.GridEntryEfficiency, e.cfg.GridEntryMinPathPct, e.cfg.GridEntryMaxPathPct), nil
}

func gridAddMode(mode string) string {
	switch strings.ToLower(strings.TrimSpace(mode)) {
	case "trend":
		return "trend"
	case "rebalance":
		return "rebalance"
	default:
		return "reversal"
	}
}

func gridRuntimeMode(mode string) string {
	if strings.EqualFold(strings.TrimSpace(mode), "auto") {
		return "rebalance"
	}
	return gridAddMode(mode)
}

func gridEntryMode(mode string) string {
	if gridRuntimeMode(mode) == "trend" {
		return "trend"
	}
	return "reversal"
}

// gridAdditionLimit 是本轮允许继续增加敞口的单数边界。默认要求在
// PreferredFills 内转正，因此达到该边界后只允许等待回归、止损或超时，
// 不再用更多补仓去掩盖单边行情；关闭该配置时仍可使用 MaxFills 的旧模式。
func gridAdditionLimit(cfg gridSimConfig) int {
	limit := cfg.MaxFills
	if cfg.RequireProfitByPreferred && cfg.PreferredFills >= 2 && cfg.PreferredFills < limit {
		limit = cfg.PreferredFills
	}
	return limit
}

func (e *GridEngine) gridAdditionLimit() int {
	if e == nil || e.cfg == nil {
		return 0
	}
	return gridAdditionLimit(gridSimConfig{MaxFills: e.cfg.GridMaxFills, PreferredFills: e.cfg.GridPreferredFills, RequireProfitByPreferred: e.cfg.GridRequireProfitByPreferred})
}

func gridEntryAllowedKlines(klines []Kline, mode string, minMove, maxMove, minEfficiency float64) bool {
	return gridEntryAllowedKlinesWithPath(klines, mode, minMove, maxMove, minEfficiency, 0)
}

func gridEntryAllowedKlinesWithPath(klines []Kline, mode string, minMove, maxMove, minEfficiency, minPathPct float64) bool {
	if len(klines) < 2 {
		return false
	}
	first, last := klines[0].Close, klines[len(klines)-1].Close
	if first <= 0 || last <= 0 {
		return false
	}
	pathSum := 0.0
	prev := first
	for i := 1; i < len(klines); i++ {
		pathSum += math.Abs(klines[i].Close - prev)
		prev = klines[i].Close
	}
	return gridEntryAllowedMetricsWithPath(first, last, pathSum, gridEntryMode(mode), minMove, maxMove, minEfficiency, minPathPct)
}

func gridEntryAllowedAt(bars []Kline, i int, cfg gridSimConfig) bool {
	return gridEntryAllowedAtWithPath(bars, i, cfg, 0)
}

func gridEntryAllowedAtWithPath(bars []Kline, i int, cfg gridSimConfig, minPathPct float64) bool {
	lookback := cfg.EntryLookbackMin
	if lookback <= 0 {
		return true
	}
	if i < lookback || i >= len(bars) {
		return false
	}
	if cached, ok := gridEntrySnapshotAt(cfg, i, lookback); ok {
		if !cached.Valid || (cfg.EntryMinTurns > 0 && cached.Turns < cfg.EntryMinTurns) {
			return false
		}
		if !gridEntryRangeAllowedBounds(cached.Low, cached.High, cached.Last, cfg.EntryEdgeMinPct, cfg.EntryEdgeMaxPct) {
			return false
		}
		return gridEntryAllowedMetricsWithPathRange(cached.First, cached.Last, cached.PathSum, gridEntryMode(cfg.AddMode), cfg.EntryMinMovePct, cfg.EntryMaxMovePct, cfg.EntryEfficiency, minPathPct, cfg.EntryMaxPathPct)
	}
	first := bars[i-lookback].Close
	last := bars[i].Open
	if first <= 0 || last <= 0 {
		return false
	}
	pathSum := 0.0
	prev := first
	for j := i - lookback + 1; j < i; j++ {
		pathSum += math.Abs(bars[j].Close - prev)
		prev = bars[j].Close
	}
	pathSum += math.Abs(last - prev)
	if cfg.EntryMinTurns > 0 && gridEntryTurnCount(bars[i-lookback:i], last) < cfg.EntryMinTurns {
		return false
	}
	if !gridEntryRangeAllowed(bars[i-lookback:i], last, cfg.EntryEdgeMinPct, cfg.EntryEdgeMaxPct) {
		return false
	}
	return gridEntryAllowedMetricsWithPathRange(first, last, pathSum, gridEntryMode(cfg.AddMode), cfg.EntryMinMovePct, cfg.EntryMaxMovePct, cfg.EntryEfficiency, minPathPct, cfg.EntryMaxPathPct)
}

func gridEntrySnapshotAt(cfg gridSimConfig, i, lookback int) (gridEntrySnapshot, bool) {
	if len(cfg.EntryCache) == 0 {
		return gridEntrySnapshot{}, false
	}
	index := i + cfg.EntryCacheOffset
	if index < 0 || index >= len(cfg.EntryCache) {
		return gridEntrySnapshot{}, false
	}
	snapshot := cfg.EntryCache[index]
	if snapshot.Lookback != lookback {
		return gridEntrySnapshot{}, false
	}
	return snapshot, true
}

func buildGridEntrySnapshots(bars []Kline, lookback int) []gridEntrySnapshot {
	if lookback <= 0 || len(bars) == 0 {
		return nil
	}
	out := make([]gridEntrySnapshot, len(bars))
	for i := lookback; i < len(bars); i++ {
		first := bars[i-lookback].Close
		last := bars[i].Open
		if first <= 0 || last <= 0 {
			continue
		}
		pathSum := 0.0
		prev := first
		valid := true
		low, high := math.Inf(1), math.Inf(-1)
		for j := i - lookback; j < i; j++ {
			if bars[j].Close <= 0 {
				valid = false
				break
			}
			low = math.Min(low, bars[j].Low)
			high = math.Max(high, bars[j].High)
		}
		if !valid {
			continue
		}
		for j := i - lookback + 1; j < i; j++ {
			pathSum += math.Abs(bars[j].Close - prev)
			prev = bars[j].Close
		}
		pathSum += math.Abs(last - prev)
		out[i] = gridEntrySnapshot{Valid: true, Lookback: lookback, First: first, Last: last, PathSum: pathSum, Low: low, High: high, Turns: gridEntryTurnCount(bars[i-lookback:i], last)}
	}
	return out
}

func gridEntryTurnCount(history []Kline, last float64) int {
	if len(history) == 0 || history[0].Close <= 0 || last <= 0 {
		return 0
	}
	previous := history[0].Close
	previousSign := 0
	turns := 0
	observe := func(price float64) {
		if price <= 0 || previous <= 0 {
			previous = price
			return
		}
		delta := price - previous
		sign := 0
		if delta > 0 {
			sign = 1
		} else if delta < 0 {
			sign = -1
		}
		if sign != 0 {
			if previousSign != 0 && sign != previousSign {
				turns++
			}
			previousSign = sign
		}
		previous = price
	}
	for i := 1; i < len(history); i++ {
		observe(history[i].Close)
	}
	observe(last)
	return turns
}

// gridEntryRangeEdgeAllowed 保留旧的最大边缘阈值接口；新逻辑由
// gridEntryRangeAllowed 同时支持“至少离边缘多远”和“最多离边缘多远”。
func gridEntryRangeEdgeAllowed(history []Kline, price, maxEdgePct float64) bool {
	return gridEntryRangeAllowed(history, price, 0, maxEdgePct)
}

// gridEntryRangeAllowed 只使用已经完成的历史K线，判断当前入场价是否位于
// 前窗口高低区间。边缘占比 0 表示贴近高点或低点，50 表示区间中部；
// 突破前窗口高低点的价格直接拒绝，避免把单边突破误判成“在边缘”。
func gridEntryRangeAllowed(history []Kline, price, minEdgePct, maxEdgePct float64) bool {
	if minEdgePct <= 0 && maxEdgePct <= 0 {
		return true
	}
	if len(history) == 0 || price <= 0 {
		return false
	}
	low, high := math.Inf(1), math.Inf(-1)
	for _, k := range history {
		if k.Low <= 0 || k.High <= 0 || k.High < k.Low {
			return false
		}
		low = math.Min(low, k.Low)
		high = math.Max(high, k.High)
	}
	return gridEntryRangeAllowedBounds(low, high, price, minEdgePct, maxEdgePct)
}

func gridEntryRangeAllowedBounds(low, high, price, minEdgePct, maxEdgePct float64) bool {
	if minEdgePct <= 0 && maxEdgePct <= 0 {
		return true
	}
	if !math.IsInf(low, 0) && !math.IsInf(high, 0) && high > low && price >= low && price <= high {
		edgePct := math.Min(price-low, high-price) / (high - low) * 100
		if minEdgePct > 0 && edgePct < minEdgePct-1e-9 {
			return false
		}
		if maxEdgePct > 0 && edgePct > maxEdgePct+1e-9 {
			return false
		}
		return true
	}
	return false
}

func gridEntryAllowedMetrics(first, last, pathSum float64, mode string, minMove, maxMove, minEfficiency float64) bool {
	return gridEntryAllowedMetricsWithPath(first, last, pathSum, mode, minMove, maxMove, minEfficiency, 0)
}

func gridEntryAllowedMetricsWithPath(first, last, pathSum float64, mode string, minMove, maxMove, minEfficiency, minPathPct float64) bool {
	return gridEntryAllowedMetricsWithPathRange(first, last, pathSum, mode, minMove, maxMove, minEfficiency, minPathPct, 0)
}

func gridEntryAllowedMetricsWithPathRange(first, last, pathSum float64, mode string, minMove, maxMove, minEfficiency, minPathPct, maxPathPct float64) bool {
	if first <= 0 || last <= 0 {
		return false
	}
	pathPct := pathSum / first * 100
	if minPathPct > 0 && pathPct < minPathPct {
		return false
	}
	if maxPathPct > 0 && pathPct > maxPathPct+1e-9 {
		return false
	}
	move := math.Abs(last/first-1) * 100
	if minMove > 0 && move < minMove {
		return false
	}
	if maxMove > 0 && move > maxMove {
		return false
	}
	if minEfficiency <= 0 {
		return true
	}
	efficiency := 0.0
	if pathSum > 0 {
		efficiency = math.Abs(last-first) / pathSum
	}
	if gridEntryMode(mode) == "trend" {
		return efficiency >= minEfficiency
	}
	// 回撤反转侧只在低方向效率窗口入场，过滤持续单边行情。
	return efficiency <= minEfficiency
}

func validGridEntryRange(minMove, maxMove float64) bool {
	return maxMove <= 0 || minMove <= maxMove
}

// holdUnprofitableCycle 是“只等净盈利”模式的运行时分支。它不会继续
// 增加任何敞口，也不会把止损/超时伪装成盈利；只撤掉预挂单并保持当前
// 双边仓位，直到 netPnl 真正转正或用户手动停止引擎。默认 protect 模式
// 不经过此分支，仍按最大亏损/超时保护性平仓。
func (e *GridEngine) holdUnprofitableCycle(c *gridCycle, reason gridCloseReason) bool {
	if e == nil || e.cfg == nil || c == nil || gridUnprofitableExitMode(e.cfg.GridUnprofitableExitMode) != "wait_profit" {
		return false
	}
	if reason != gridCloseStop && reason != gridCloseTimeout {
		return false
	}
	if c.UnprofitableExitHeld {
		return true
	}
	c.AddsFrozen = true
	c.UnprofitableExitHeld = true
	e.cancelRebalanceOrders()
	label := "止损"
	if reason == gridCloseTimeout {
		label = "超时"
	}
	e.setStatus(label + "后等待本轮净盈利")
	e.logf("[单币网格] %s 已触发%s，但当前为只等净盈利模式：冻结新增敞口，等待多空合计净值转正", e.cfg.GridSymbol, label)
	return true
}

func (e *GridEngine) moveCycle(from, to float64, now int64) error {
	c := e.cycle
	if c == nil {
		if time.UnixMilli(now).Before(e.last) {
			e.setStatus("周期结束，冷却中")
			e.pushRows()
			return nil
		}
		return e.startCycle(to)
	}
	if !c.AddsFrozen && to > from {
		for c.Fills < e.gridAdditionLimit() && to >= e.levelUp(c.UpAdds+1, c.Base) {
			level := e.levelUp(c.UpAdds+1, c.Base)
			qty := e.orderQty(level)
			if !gridSideRatioAllowed(c.LongQty, c.ShortQty, qty, true, e.cfg.GridMaxSideRatio) {
				c.AddsFrozen = true
				e.setStatus("单边仓量比达到上限，已冻结补仓")
				e.logf("[单币网格] %s 单边仓量比达到 %.2fx，冻结继续补仓", e.cfg.GridSymbol, e.cfg.GridMaxSideRatio)
				break
			}
			orderPrice := level
			if e.cfg.GridLive && gridAddMode(e.cfg.GridAddMode) == "trend" {
				// 趋势侧的网格层已被价格越过，使用当前观察价作为限价上限，
				// 避免把 BUY 限价挂在市场下方而永远不成交。
				orderPrice = to
			}
			var err error
			if gridAddMode(e.cfg.GridAddMode) == "trend" {
				err = e.addLong(c, level, orderPrice)
			} else {
				err = e.addShort(c, level, orderPrice)
			}
			if err != nil {
				return err
			}
			c.UpAdds++
			if e.cfg.GridLive {
				// 实盘跳价时不在同一个观察价瞬间补满多层，降低集中成交和裸仓回滚风险。
				break
			}
		}
	} else if !c.AddsFrozen && to < from {
		for c.Fills < e.gridAdditionLimit() && to <= e.levelDown(c.DownAdds+1, c.Base) {
			level := e.levelDown(c.DownAdds+1, c.Base)
			qty := e.orderQty(level)
			if !gridSideRatioAllowed(c.LongQty, c.ShortQty, qty, false, e.cfg.GridMaxSideRatio) {
				c.AddsFrozen = true
				e.setStatus("单边仓量比达到上限，已冻结补仓")
				e.logf("[单币网格] %s 单边仓量比达到 %.2fx，冻结继续补仓", e.cfg.GridSymbol, e.cfg.GridMaxSideRatio)
				break
			}
			orderPrice := level
			if e.cfg.GridLive && gridAddMode(e.cfg.GridAddMode) == "trend" {
				// 趋势侧下跌补空同理，以当前观察价作为卖出限价下限。
				orderPrice = to
			}
			var err error
			if gridAddMode(e.cfg.GridAddMode) == "trend" {
				err = e.addShort(c, level, orderPrice)
			} else {
				err = e.addLong(c, level, orderPrice)
			}
			if err != nil {
				return err
			}
			c.DownAdds++
			if e.cfg.GridLive {
				break
			}
		}
	}
	pnl := e.netPnl(c, to, true)
	e.checkPreferredBoundary(c, pnl)
	e.checkProfitBoundary(c, pnl)
	baseNotional := c.InitialNotional
	if c.PreferredCheckReached && gridNetPositive(c, pnl) {
		return e.closeCycle(c, to, gridCloseTarget)
	}
	if pnl >= baseNotional*e.cfg.GridPairTargetPct/100 {
		return e.closeCycle(c, to, gridCloseTarget)
	}
	if pnl <= -baseNotional*e.cfg.GridMaxLossPct/100 {
		if e.holdUnprofitableCycle(c, gridCloseStop) {
			e.pushRows()
			return nil
		}
		return e.closeCycle(c, to, gridCloseStop)
	}
	if now-c.StartedAt >= int64(e.cfg.GridCycleTimeoutMin)*60_000 {
		if e.holdUnprofitableCycle(c, gridCloseTimeout) {
			e.pushRows()
			return nil
		}
		return e.closeCycle(c, to, gridCloseTimeout)
	}
	e.pushRows()
	return nil
}

// checkPreferredBoundary 在配置的合计单数检查点记录一次结果。默认未转正
// 就冻结新增敞口；只有显式关闭 RequireProfitByPreferred 才继续到 MaxFills。
func (e *GridEngine) checkPreferredBoundary(c *gridCycle, pnl float64) {
	preferred := e.cfg.GridPreferredFills
	if preferred < 2 || c == nil || c.PreferredCheckReached || c.Fills < preferred {
		return
	}
	c.PreferredCheckReached = true
	c.PreferredCheckPositive = gridNetPositive(c, pnl)
	if c.PreferredCheckPositive {
		e.setStatus(fmt.Sprintf("多空合计%d单内盈利，双边平仓", preferred))
	} else if e.cfg.GridRequireProfitByPreferred {
		c.AddsFrozen = true
		e.cancelRebalanceOrders()
		e.setStatus(fmt.Sprintf("多空合计%d单未转正，已停止补仓，等待回归或保护", preferred))
		e.logf("[单币网格] %s 多空合计到第%d单仍未净盈利，已停止继续补仓，等待回归、止损或超时", e.cfg.GridSymbol, preferred)
	} else if preferred < e.cfg.GridMaxFills {
		e.setStatus(fmt.Sprintf("多空合计%d单未转正，继续有限补仓至%d单", preferred, e.cfg.GridMaxFills))
		e.logf("[单币网格] %s 多空合计到第%d单仍未净盈利，继续有限补仓至合计第%d单", e.cfg.GridSymbol, preferred, e.cfg.GridMaxFills)
	}
}

// checkProfitBoundary 在多空合计达到盈利检查单数时冻结继续补仓，并记录是否已经净盈利。
// 净收益包含开仓手续费和预计平仓手续费；未盈利时不会假装达到“N 单解决”。
func (e *GridEngine) checkProfitBoundary(c *gridCycle, pnl float64) {
	if c == nil || c.ProfitCheckReached || c.Fills < e.cfg.GridMaxFills {
		return
	}
	c.ProfitCheckReached = true
	c.ProfitCheckPositive = gridNetPositive(c, pnl)
	c.AddsFrozen = true
	e.cancelRebalanceOrders()
	if c.ProfitCheckPositive {
		e.setStatus(fmt.Sprintf("%d 单内合计盈利，等待平仓", e.cfg.GridMaxFills))
	} else {
		e.setStatus(fmt.Sprintf("%d 单内未盈利，已冻结补仓", e.cfg.GridMaxFills))
		e.logf("[单币网格] %s 多空合计到第%d单仍未净盈利，冻结继续补仓，等待回到盈利或触发保护", e.cfg.GridSymbol, e.cfg.GridMaxFills)
	}
}

func (e *GridEngine) addLong(c *gridCycle, level, orderPrice float64) error {
	qty := e.orderQty(level)
	if qty <= 0 {
		return errors.New("多单补仓数量为 0")
	}
	fill := level
	if e.cfg.GridLive {
		o, err := e.placeLimitFill("BUY", "LONG", qty, orderPrice)
		if err != nil {
			return fmt.Errorf("第 %d 次多单补仓失败：%w", c.Fills+1, err)
		}
		fill = parseOrderPrice(o, orderPrice)
	}
	c.LongEntry = weighted(c.LongEntry, c.LongQty, fill, qty)
	c.LongQty += qty
	c.Fills++
	c.LongAdds++
	c.Fees += e.fee(fill, qty)
	e.logf("[单币网格] %s 第%d单补多，触发层 %s，成交价 %s，累计多仓 %s", e.cfg.GridSymbol, c.Fills, FmtPrice(level, e.filters), FmtPrice(fill, e.filters), e.formatQty(c.LongQty))
	return nil
}

func (e *GridEngine) addShort(c *gridCycle, level, orderPrice float64) error {
	qty := e.orderQty(level)
	if qty <= 0 {
		return errors.New("空单补仓数量为 0")
	}
	fill := level
	if e.cfg.GridLive {
		o, err := e.placeLimitFill("SELL", "SHORT", qty, orderPrice)
		if err != nil {
			return fmt.Errorf("第 %d 次空单补仓失败：%w", c.Fills+1, err)
		}
		fill = parseOrderPrice(o, orderPrice)
	}
	c.ShortEntry = weighted(c.ShortEntry, c.ShortQty, fill, qty)
	c.ShortQty += qty
	c.Fills++
	c.ShortAdds++
	c.Fees += e.fee(fill, qty)
	e.logf("[单币网格] %s 第%d单补空，触发层 %s，成交价 %s，累计空仓 %s", e.cfg.GridSymbol, c.Fills, FmtPrice(level, e.filters), FmtPrice(fill, e.filters), e.formatQty(c.ShortQty))
	return nil
}

func (e *GridEngine) closeCycle(c *gridCycle, price float64, reason gridCloseReason) error {
	if c == nil {
		return errors.New("平仓周期为空")
	}
	// closeLiveSide 会按真实成交量递减 c.LongQty/c.ShortQty；仿真路径
	// 仍需先保存平仓前口径，否则后面的日志会漏掉刚要实现的浮动盈亏。
	closingNet := 0.0
	if !e.cfg.GridLive {
		closingNet = e.netPnl(c, price, true)
	}
	if e.cfg.GridLive {
		e.cancelRebalanceOrders()
		if err := e.closeLivePair(c, price); err != nil {
			c.AddsFrozen = true
			e.setStatus("保护性平仓未完成，已停止继续开仓")
			return err
		}
	}
	net := closingNet
	if e.cfg.GridLive {
		// 平仓函数已经把每笔实际成交的毛收益和手续费写回周期；若双边
		// 都成功，仓量为零，此处直接得到完整的实际净收益。若有一边
		// 失败，前面已经记账的部分也会保留在周期中供后续保护重试使用。
		net = e.netPnl(c, price, false)
	}
	mins := float64(time.Now().UnixMilli()-c.StartedAt) / 60000
	e.logf("[单币网格] %s 双边同时平仓：原因=%s，净收益 %.4f USDT，成交 %d 单", e.cfg.GridSymbol, reason, net, c.Fills)
	e.cycle = nil
	// 没有入场过滤时没有可观察的“失效信号”，只使用独立冷却，
	// 避免风险重置状态永久阻塞后续周期。
	e.lossRearmRequired = e.cfg.GridLossRearmRequired && e.cfg.GridEntryLookbackMin > 0 && (reason == gridCloseStop || reason == gridCloseTimeout)
	e.lossRearmBars = 0
	if e.lossRearmRequired {
		e.lossRearmLastBar = time.Now().UnixMilli() / 60_000
	} else {
		e.lossRearmLastBar = 0
	}
	cooldownSecs := gridCooldownSeconds(reason, e.cfg.GridCooldownSecs, e.cfg.GridLossCooldownSecs)
	e.last = time.Now().Add(time.Duration(cooldownSecs) * time.Second)
	e.setStatus("周期结束，冷却中")
	_ = mins
	return nil
}

// closeLiveSide 先用当前价 IOC 限价平仓，剩余未成交量再用市价保护性平仓。
// 返回实际成交的毛收益和手续费；即使后续仍有未成交量，已经成交的部分
// 也必须由调用方写回周期，避免保护性重试时漏算或重复计算。
func (e *GridEngine) closeLiveSide(qty *float64, entry float64, side, positionSide string, price float64) (float64, float64, error) {
	if qty == nil || *qty <= 0 {
		return 0, 0, nil
	}
	if entry <= 0 {
		entry = price
	}
	actualGross, actualFee := 0.0, 0.0
	recordFill := func(o *Order, requested float64, assumeFull bool) {
		if requested <= 0 {
			return
		}
		filled := orderExecutedQty(o)
		if filled <= 0 && assumeFull {
			filled = requested
		}
		if filled <= 0 {
			return
		}
		if filled > requested {
			filled = requested
		}
		fillPrice := parseOrderPrice(o, price)
		gross := filled * (fillPrice - entry)
		if side == "BUY" {
			gross = filled * (entry - fillPrice)
		}
		actualGross += gross
		actualFee += e.cfg.GridCloseFeePct / 100 * fillPrice * filled
	}
	if price > 0 {
		limitPrice := e.roundPrice(price)
		before := *qty
		clientOrderID := "gridClose" + strconv.FormatInt(time.Now().UnixNano(), 36)
		o, err := e.cli.PlaceGridReduceLimitWithClientOrderID(e.cfg.GridSymbol, side, e.formatQty(before), FmtPrice(limitPrice, e.filters), clientOrderID, true, positionSide)
		if err != nil {
			o, err = e.recoverGridCloseOrder(clientOrderID, positionSide, before, limitPrice, err)
		}
		if err != nil {
			return actualGross, actualFee, err
		}
		if o != nil && (strings.EqualFold(strings.TrimSpace(o.Status), "NEW") || strings.EqualFold(strings.TrimSpace(o.Status), "PARTIALLY_FILLED")) {
			// IOC 正常应立即进入终态；若请求错误后查询到仍在活动，
			// 先按同一客户端订单号撤掉，再考虑市价兜底，避免两张平仓单重叠。
			cancelErr := e.cli.CancelOrderByClientID(e.cfg.GridSymbol, clientOrderID)
			if cancelErr != nil && !gridUnknownOrderError(cancelErr) {
				return actualGross, actualFee, fmt.Errorf("IOC保护性平仓订单%s仍未终态，撤销失败：%w", clientOrderID, cancelErr)
			}
			// 撤单成功或返回“未知订单”都再确认一次；后者可能是
			// 订单刚好在撤单前成交，不能拿旧的 NEW 状态直接发送市价单。
			resolved, resolveErr := e.recoverGridCloseOrder(clientOrderID, positionSide, before, limitPrice, cancelErr)
			if resolveErr != nil {
				return actualGross, actualFee, resolveErr
			}
			o = resolved
		}
		recordFill(o, before, o != nil && strings.EqualFold(strings.TrimSpace(o.Status), "FILLED"))
		*qty = remainingLimitQty(before, o)
	}
	if *qty <= 0 {
		return actualGross, actualFee, nil
	}
	before := *qty
	clientOrderID := "gridClose" + strconv.FormatInt(time.Now().UnixNano(), 36)
	o, err := e.cli.PlaceMarketReduceOnlyWithClientOrderID(e.cfg.GridSymbol, side, e.formatQty(before), clientOrderID, true, positionSide)
	if err != nil {
		o, err = e.recoverGridCloseOrder(clientOrderID, positionSide, before, price, err)
		if err != nil {
			return actualGross, actualFee, err
		}
		if orderExecutedQty(o) <= 0 {
			return actualGross, actualFee, fmt.Errorf("市价保护性平仓订单%s请求失败且未确认成交", clientOrderID)
		}
	}
	recordFill(o, before, closeOrderAssumesFull(o))
	*qty = remainingQty(before, o)
	if *qty > 0 {
		return actualGross, actualFee, fmt.Errorf("保护性平仓仍有未成交数量 %s", e.formatQty(*qty))
	}
	return actualGross, actualFee, nil
}

// recoverGridCloseOrder 在保护性平仓请求返回错误时，先按客户端订单号查询。
// 查询不到时再读取对应方向的真实持仓：只有账户仓量确认减少，才把减少量
// 记为已经成交；否则返回一个“未成交”订单，让上层决定是否安全兜底。
// 这样不会因为网络错误就盲目重复发送对冲模式订单。
func (e *GridEngine) recoverGridCloseOrder(clientOrderID, positionSide string, requested, price float64, placementErr error) (*Order, error) {
	latest, err := e.cli.GetOrderByClientID(e.cfg.GridSymbol, clientOrderID)
	if err == nil && latest != nil {
		return latest, nil
	}
	if err != nil && !gridUnknownOrderError(err) {
		return nil, fmt.Errorf("保护性平仓订单%s状态不可确认：原始错误=%v，查询=%v", clientOrderID, placementErr, err)
	}
	actual, err := e.gridLivePositionQty(positionSide)
	if err != nil {
		return nil, fmt.Errorf("保护性平仓订单%s查询不到且持仓复核失败：原始错误=%v，复核=%v", clientOrderID, placementErr, err)
	}
	tolerance := e.positionTolerance()
	if actual > requested+tolerance {
		return nil, fmt.Errorf("保护性平仓订单%s复核到%s仓量大于提交前数量%s，拒绝重复下单", clientOrderID, e.formatQty(actual), e.formatQty(requested))
	}
	filled := requested - actual
	if filled > 1e-12 {
		priceText := strconv.FormatFloat(price, 'f', -1, 64)
		return &Order{Status: "PARTIALLY_FILLED", ExecutedQty: strconv.FormatFloat(filled, 'f', -1, 64), AvgPrice: priceText, Price: priceText}, nil
	}
	return &Order{Status: "CANCELED", ExecutedQty: "0", Price: strconv.FormatFloat(price, 'f', -1, 64)}, nil
}

func (e *GridEngine) gridLivePositionQty(positionSide string) (float64, error) {
	if e == nil || e.cli == nil || e.cfg == nil {
		return 0, errors.New("交易客户端或网格配置为空")
	}
	positions, err := e.cli.PositionRiskAll()
	if err != nil {
		return 0, err
	}
	found := false
	qty := 0.0
	for i := range positions {
		p := &positions[i]
		if !strings.EqualFold(p.Symbol, e.cfg.GridSymbol) || !strings.EqualFold(strings.TrimSpace(p.PositionSide), strings.TrimSpace(positionSide)) {
			continue
		}
		found = true
		qty = math.Abs(p.Amt())
		break
	}
	if !found {
		return 0, fmt.Errorf("账户持仓响应中没有%s/%s记录", e.cfg.GridSymbol, positionSide)
	}
	return qty, nil
}

// syncGridCycleFromAccount 用交易所真实持仓覆盖周期中的多空数量和均价。
// 只在记账异常或保护路径调用；正常成交仍使用订单实际成交量，避免把
// 持仓接口的短暂延迟混入每一组配对的盈亏计算。
func (e *GridEngine) syncGridCycleFromAccount(c *gridCycle) error {
	if e == nil || e.cli == nil || e.cfg == nil || c == nil {
		return errors.New("交易客户端、网格配置或周期为空")
	}
	positions, err := e.cli.PositionRiskAll()
	if err != nil {
		return err
	}
	var longFound, shortFound bool
	var longQty, shortQty, longEntry, shortEntry float64
	for i := range positions {
		p := &positions[i]
		if !strings.EqualFold(p.Symbol, e.cfg.GridSymbol) {
			continue
		}
		switch strings.ToUpper(strings.TrimSpace(p.PositionSide)) {
		case "LONG":
			longFound = true
			longQty, longEntry = math.Abs(p.Amt()), p.Entry()
		case "SHORT":
			shortFound = true
			shortQty, shortEntry = math.Abs(p.Amt()), p.Entry()
		}
	}
	if !longFound || !shortFound {
		return fmt.Errorf("账户持仓响应缺少%s的完整多空记录", e.cfg.GridSymbol)
	}
	c.LongQty, c.ShortQty = longQty, shortQty
	if longQty > 0 && longEntry > 0 {
		c.LongEntry = longEntry
	}
	if shortQty > 0 && shortEntry > 0 {
		c.ShortEntry = shortEntry
	}
	return nil
}

// closeLivePair 同时启动多、空两侧的保护性平仓流程。每一侧仍然是
// “当前价 IOC 限价 + 剩余数量市价兜底”，但不会等一侧完整返回后才提交
// 另一侧，减少净敞口在平仓瞬间继续变化的时间。
func (e *GridEngine) closeLivePair(c *gridCycle, price float64) error {
	if e == nil || c == nil {
		return fmt.Errorf("双边平仓周期为空")
	}
	type result struct {
		long       bool
		remaining  float64
		gross, fee float64
		err        error
	}
	results := make(chan result, 2)
	longQty, shortQty := c.LongQty, c.ShortQty
	go func() {
		gross, fee, err := e.closeLiveSide(&longQty, c.LongEntry, "SELL", "LONG", price)
		results <- result{long: true, remaining: longQty, gross: gross, fee: fee, err: err}
	}()
	go func() {
		gross, fee, err := e.closeLiveSide(&shortQty, c.ShortEntry, "BUY", "SHORT", price)
		results <- result{remaining: shortQty, gross: gross, fee: fee, err: err}
	}()
	var longErr, shortErr error
	for i := 0; i < 2; i++ {
		item := <-results
		if item.long {
			c.LongQty = item.remaining
			longErr = item.err
		} else {
			c.ShortQty = item.remaining
			shortErr = item.err
		}
		c.RealizedPnl += item.gross
		c.Fees += item.fee
	}
	var closeErrors []string
	if longErr != nil {
		closeErrors = append(closeErrors, "平多："+longErr.Error())
	}
	if shortErr != nil {
		closeErrors = append(closeErrors, "平空："+shortErr.Error())
	}
	if len(closeErrors) > 0 {
		return fmt.Errorf("保护性双边平仓未完成：%s", strings.Join(closeErrors, "；"))
	}
	return nil
}

// closeOrderAssumesFull 只在响应明确表示已完成，或客户端没有拿到响应对象
// 时，才允许把空 executedQty 当作全量成交。显式的 NEW/CANCELED/REJECTED
// 响应必须保留仓位，避免把未平仓误判成已平仓。
func closeOrderAssumesFull(o *Order) bool {
	if o == nil {
		return true
	}
	if strings.TrimSpace(o.ExecutedQty) != "" {
		return false
	}
	status := strings.ToUpper(strings.TrimSpace(o.Status))
	return status == "" || status == "FILLED"
}

// remainingQty 根据实际成交数量更新周期，避免一边平仓成功后重试时再次提交同一边。
// 市价单通常会完整成交；但如果交易所明确返回未完成状态，必须保留剩余仓位。
func remainingQty(before float64, o *Order) float64 {
	if before <= 0 {
		return 0
	}
	if o == nil {
		return 0
	}
	executed := strings.TrimSpace(o.ExecutedQty)
	if executed == "" {
		status := strings.ToUpper(strings.TrimSpace(o.Status))
		if status == "" || status == "FILLED" {
			return 0
		}
		return before
	}
	filled, err := strconv.ParseFloat(executed, 64)
	if err != nil || filled <= 0 {
		return before
	}
	left := before - filled
	if left < 1e-12 {
		return 0
	}
	return left
}

// remainingLimitQty 对 IOC 限价单采用保守处理：没有成交数量时保留原仓位，
// 由后续保护性市价单继续平仓；只有明确 FILLED 或有实际成交量才扣减。
func remainingLimitQty(before float64, o *Order) float64 {
	if before <= 0 {
		return 0
	}
	if o == nil {
		return before
	}
	if strings.EqualFold(o.Status, "FILLED") && strings.TrimSpace(o.ExecutedQty) == "" {
		return 0
	}
	if strings.TrimSpace(o.ExecutedQty) == "" {
		return before
	}
	filled, err := strconv.ParseFloat(o.ExecutedQty, 64)
	if err != nil || filled <= 0 {
		return before
	}
	left := before - filled
	if left < 1e-12 {
		return 0
	}
	return left
}

func (e *GridEngine) levelUp(n int, base float64) float64 {
	return base * (1 + e.cfg.GridSpacingPct/100*float64(n))
}
func (e *GridEngine) levelDown(n int, base float64) float64 {
	return base * (1 - e.cfg.GridSpacingPct/100*float64(n))
}

func (e *GridEngine) orderQty(price float64) float64 {
	if e.cfg.GridOrderMode == "quantity" {
		return e.roundQty(e.cfg.GridOrderValue)
	}
	if price <= 0 {
		return 0
	}
	return e.roundQty(e.cfg.GridOrderValue / price)
}
func (e *GridEngine) roundQty(v float64) float64 {
	if e.filters == nil || e.filters.StepSize == "" {
		return v
	}
	step, _ := strconv.ParseFloat(e.filters.StepSize, 64)
	if step <= 0 {
		return v
	}
	return math.Floor(v/step+1e-10) * step
}
func (e *GridEngine) formatQty(v float64) string     { return FmtQty(e.roundQty(v), e.filters) }
func (e *GridEngine) fee(price, qty float64) float64 { return price * qty * e.cfg.GridOpenFeePct / 100 }

// placeLimitFill 只接受完整限价成交。未成交或部分成交会撤单，并立即尝试平掉已成交部分，
// 避免“以为成交、实际只成交一部分”导致双边数量失衡。下单和查询统一使用客户端
// 订单号；这样 POST 超时但交易所已接受订单时，不会因为没有 orderId 而漏掉残单。
func (e *GridEngine) placeLimitFill(side, positionSide string, qty, price float64) (*Order, error) {
	price = e.roundPrice(price)
	clientOrderID := "grid" + strconv.FormatInt(time.Now().UnixNano(), 36)
	o, err := e.cli.PlaceGridLimitWithClientOrderID(e.cfg.GridSymbol, side, e.formatQty(qty), FmtPrice(price, e.filters), clientOrderID, true, positionSide)
	if err != nil {
		// 网络/HTTP 错误不等于交易所没有接受订单。先按客户端订单号确认；
		// 若确认不到，再尝试按客户端订单号撤销，避免残留 GTC 单继续改变仓位。
		recovered, queryErr := e.cli.GetOrderByClientID(e.cfg.GridSymbol, clientOrderID)
		if queryErr != nil {
			cancelErr := e.cli.CancelOrderByClientID(e.cfg.GridSymbol, clientOrderID)
			if cancelErr != nil && !gridUnknownOrderError(cancelErr) {
				return nil, fmt.Errorf("限价下单失败，且客户端订单 %s 状态不可确认：原始错误=%v，查询=%v，撤单=%v", clientOrderID, err, queryErr, cancelErr)
			}
			return nil, fmt.Errorf("限价下单失败，且客户端订单 %s 状态不可确认：原始错误=%v，查询=%v（已尝试撤单）", clientOrderID, err, queryErr)
		}
		o = recovered
	}
	if o == nil {
		return nil, fmt.Errorf("限价下单返回空订单")
	}
	if !strings.EqualFold(strings.TrimSpace(o.Status), "FILLED") {
		var latest *Order
		var qerr error
		if o.OrderID > 0 {
			latest, qerr = e.cli.GetOrder(e.cfg.GridSymbol, o.OrderID)
		} else {
			latest, qerr = e.cli.GetOrderByClientID(e.cfg.GridSymbol, clientOrderID)
		}
		if qerr == nil && latest != nil {
			o = latest
		}
	}
	if strings.EqualFold(strings.TrimSpace(o.Status), "FILLED") {
		return o, nil
	}
	var cancelErr error
	if o.OrderID > 0 {
		cancelErr = e.cli.CancelOrder(e.cfg.GridSymbol, o.OrderID)
	} else {
		cancelErr = e.cli.CancelOrderByClientID(e.cfg.GridSymbol, clientOrderID)
	}
	filled, _ := strconv.ParseFloat(o.ExecutedQty, 64)
	var closeErr error
	if filled > 0 {
		closeSide := "SELL"
		if side == "SELL" {
			closeSide = "BUY"
		}
		_, closeErr = e.cli.PlaceMarketReduceOnly(e.cfg.GridSymbol, closeSide, e.formatQty(filled), true, positionSide)
	}
	if cancelErr != nil && !gridUnknownOrderError(cancelErr) {
		return nil, fmt.Errorf("限价单未完整成交（状态 %s），撤单失败：%v；保护性平仓：%v", o.Status, cancelErr, closeErr)
	}
	if closeErr != nil {
		return nil, fmt.Errorf("限价单未完整成交（状态 %s），已撤销；已成交部分保护性平仓失败：%v", o.Status, closeErr)
	}
	return nil, fmt.Errorf("限价单未完整成交（状态 %s），已撤销", o.Status)
}

func (e *GridEngine) roundPrice(v float64) float64 {
	if e.filters == nil || e.filters.TickSize == "" {
		return v
	}
	tick, _ := strconv.ParseFloat(e.filters.TickSize, 64)
	if tick <= 0 {
		return v
	}
	return math.Floor(v/tick+1e-10) * tick
}
func (e *GridEngine) netPnl(c *gridCycle, price float64, closing bool) float64 {
	if c == nil || price <= 0 {
		return 0
	}
	closeLong, closeShort := price, price
	fees := c.Fees
	if closing {
		fees += closeLong*c.LongQty*e.cfg.GridCloseFeePct/100 + closeShort*c.ShortQty*e.cfg.GridCloseFeePct/100
	}
	return c.RealizedPnl + c.LongQty*(closeLong-c.LongEntry) + c.ShortQty*(c.ShortEntry-closeShort) - fees
}
func weighted(a, aq, b, bq float64) float64 {
	if aq+bq <= 0 {
		return 0
	}
	return (a*aq + b*bq) / (aq + bq)
}
func parseOrderPrice(o *Order, fallback float64) float64 {
	if o != nil {
		for _, s := range []string{o.AvgPrice, o.Price} {
			if v, _ := strconv.ParseFloat(s, 64); v > 0 {
				return v
			}
		}
	}
	return fallback
}
func (e *GridEngine) setStatus(s string) { e.mu.Lock(); e.status = s; e.mu.Unlock() }
func (e *GridEngine) pushRows() {
	e.mu.Lock()
	p, c, status := e.price, e.cycle, e.status
	e.mu.Unlock()
	if p <= 0 && c != nil {
		p = c.Base
	}
	r := &GridRowDisplay{Symbol: e.cfg.GridSymbol, Mode: map[bool]string{true: "实盘", false: "仿真"}[e.cfg.GridLive], Price: FmtPrice(p, e.filters), Status: status}
	if c == nil {
		r.Note = "等待建立双向初始仓；启动前不会接管已有仓位"
	} else {
		r.LongQty = e.formatQty(c.LongQty)
		r.ShortQty = e.formatQty(c.ShortQty)
		r.LongEntry = FmtPrice(c.LongEntry, e.filters)
		r.ShortEntry = FmtPrice(c.ShortEntry, e.filters)
		// 状态卡片展示“按当前价立即双边平仓”的净值，必须与第6/10单
		// 盈利检查使用同一口径，包含预计平仓手续费。
		r.NetPnl = fmt.Sprintf("%+.4f USDT", e.netPnl(c, p, true))
		r.RealizedPnl = fmt.Sprintf("%+.4f USDT", c.RealizedPnl)
		fillLimit := e.gridAdditionLimit()
		if fillLimit <= 0 {
			fillLimit = e.cfg.GridMaxFills
		}
		r.Fills = fmt.Sprintf("%d/%d", c.Fills, fillLimit)
		if e.initialPending != nil {
			r.Note = fmt.Sprintf("初始多空已同时挂单，等待完整成交（超时%d秒）", e.cfg.GridInitialFillTimeoutSecs)
		} else if c.UnprofitableExitHeld {
			r.Note = "已触发亏损/超时保护；只等本轮净盈利，冻结新增敞口并等待净值转正"
		} else if c.ProfitCheckReached {
			if c.ProfitCheckPositive {
				r.Note = fmt.Sprintf("多空合计第%d单已盈利；达到目标后双边平仓", e.cfg.GridMaxFills)
			} else {
				r.Note = fmt.Sprintf("多空合计第%d单未盈利；已冻结补仓，等待盈利或保护退出", e.cfg.GridMaxFills)
			}
		} else if c.PreferredCheckReached {
			if e.cfg.GridRequireProfitByPreferred {
				r.Note = fmt.Sprintf("多空合计第%d单未盈利；已停止补仓，等待回归或保护退出", e.cfg.GridPreferredFills)
			} else {
				r.Note = fmt.Sprintf("多空合计第%d单未盈利；继续有限补仓至上限%d单", e.cfg.GridPreferredFills, e.cfg.GridMaxFills)
			}
		} else {
			r.Note = fmt.Sprintf("多空合计第%d单检查；当前已成交 %d 单，新增上限%d单，硬上限%d单", e.cfg.GridPreferredFills, c.Fills, fillLimit, e.cfg.GridMaxFills)
		}
	}
	if e.rowsF != nil {
		e.rowsF([]*GridRowDisplay{r})
	}
}

// ---------------- 本地 CSV 严格向前回测 ----------------

func RunGridBacktest(cfg *Config) (*GridBacktestResult, error) {
	if cfg == nil {
		return nil, errors.New("网格回测配置为空")
	}
	normalizeConfig(cfg)
	symbol := strings.ToUpper(strings.TrimSpace(cfg.GridSymbol))
	if symbol == "" {
		return nil, errors.New("请先设置回测交易对")
	}
	path, err := resolveGridDataFile(cfg.GridDataDir, symbol)
	if err != nil {
		return nil, err
	}
	bars, err := loadGridCSV(path)
	if err != nil {
		return nil, err
	}
	if len(bars) < 3000 {
		return nil, fmt.Errorf("%s 数据不足，仅 %d 根 1 分钟K线", symbol, len(bars))
	}
	n := len(bars)
	trainEnd := n * 60 / 100
	validEnd := n * 80 / 100
	walkStart := trainEnd / 2
	// 入场窗口的路径、区间和方向反转次数只依赖历史K线与固定回看长度，
	// 先在整段数据上计算一次，避免每个候选在每根K线重复扫描 lookback。
	entryCache := buildGridEntrySnapshots(bars, cfg.GridEntryLookbackMin)
	baseValues := make([]float64, 0, len(cfg.GridOrderMultipliers))
	for _, multiplier := range cfg.GridOrderMultipliers {
		baseValues = append(baseValues, cfg.GridOrderValue*multiplier)
	}
	if cfg.GridOrderMode == "quantity" {
		baseValues = []float64{cfg.GridOrderValue}
	}
	// 间隔限定在略高于 0.3% 的有限集合，避免为了回测分数搜索过密网格。
	spacings := cfg.GridSpacingCandidates
	targets := cfg.GridTargetCandidates
	var candidates []gridCandidate
	modes := []string{"reversal"}
	if cfg.GridAddMode == "auto" || cfg.GridAddMode == "rebalance" {
		// auto 是实盘默认模式：只搜索用户要求的“双向再平衡”，
		// 不能因为旧的单边补仓模式在某段历史上分数更高，就把推荐
		// 参数悄悄切换成另一种策略。旧模式仍可通过显式配置回测。
		modes = []string{"rebalance"}
	} else if cfg.GridAddMode == "trend" {
		modes = []string{"trend"}
	}
	for _, mode := range modes {
		minMoves, maxMoves, efficiencies := cfg.GridReversalMinCandidates, cfg.GridReversalMaxCandidates, cfg.GridReversalEfficiencyCandidates
		if mode == "trend" {
			minMoves, maxMoves, efficiencies = cfg.GridTrendMinCandidates, cfg.GridTrendMaxCandidates, cfg.GridTrendEfficiencyCandidates
		}
		modeTargets := targets
		if mode == "rebalance" {
			// 再平衡模式净值一旦转正就平仓，固定目标不会参与执行；
			// 不为无效维度重复搜索，降低回测过拟合和等待时间。
			modeTargets = []float64{cfg.GridPairTargetPct}
		}
		for _, s := range spacings {
			for _, t := range modeTargets {
				for _, v := range baseValues {
					for _, minMove := range minMoves {
						for _, maxMove := range maxMoves {
							// 最小涨跌不能大于最大涨跌；否则该候选永远不会
							// 入场，不能让“零周期”参数参与排序。
							if !validGridEntryRange(minMove, maxMove) {
								continue
							}
							for _, efficiency := range efficiencies {
								minTurnsCandidates := []int{cfg.GridEntryMinTurns}
								if mode == "rebalance" {
									minTurnsCandidates = cfg.GridEntryMinTurnCandidates
								}
								for _, minTurns := range minTurnsCandidates {
									for _, minPath := range cfg.GridEntryMinPathCandidates {
										maxPaths := []float64{cfg.GridEntryMaxPathPct}
										if mode == "rebalance" {
											maxPaths = cfg.GridEntryMaxPathCandidates
										}
										for _, maxPath := range maxPaths {
											if maxPath > 0 && minPath > maxPath {
												continue
											}
											edgeMins := []float64{cfg.GridEntryEdgeMinPct}
											if mode == "rebalance" {
												edgeMins = cfg.GridEntryEdgeMinCandidates
											}
											edges := []float64{cfg.GridEntryEdgeMaxPct}
											if mode == "rebalance" {
												edges = cfg.GridEntryEdgeCandidates
											}
											fractions := []float64{cfg.GridRebalanceFraction}
											if mode == "rebalance" {
												fractions = cfg.GridRebalanceFractionCandidates
											}
											for _, edgeMin := range edgeMins {
												for _, edge := range edges {
													if edgeMin > 0 && edge > 0 && edgeMin > edge {
														continue
													}
													for _, fraction := range fractions {
														// 双向再平衡至少要让“一格下跌后回到原位”
														// 的理论毛差价覆盖初始开仓、再平衡和最终
														// 平仓手续费；否则该候选不可能稳定做到净正。
														if mode == "rebalance" && !gridRebalanceEconomicallyViableWithMargin(s, fraction, cfg.GridOpenFeePct, cfg.GridCloseFeePct, cfg.GridEconomicMinEdgePct) {
															continue
														}
														candidates = append(candidates, gridCandidate{SpacingPct: s, TargetPct: t, OrderValue: v, AddMode: mode, EntryMinMovePct: minMove, EntryMaxMovePct: maxMove, EntryEfficiencyMin: efficiency, EntryMinPathPct: minPath, EntryMaxPathPct: maxPath, EntryEdgeMinPct: edgeMin, EntryEdgeMaxPct: edge, EntryMinTurns: minTurns, RebalanceFraction: fraction})
													}
												}
											}
										}
									}
								}
							}
						}
					}
				}
			}
		}
	}
	if len(candidates) == 0 {
		return nil, errors.New("没有有效的网格回测候选，请检查趋势最小/最大涨跌候选配置")
	}
	// 先在训练集筛选，再用验证集挑选；最后一段测试集只运行一次，避免偷看。
	type scored struct {
		c      gridCandidate
		score  float64
		metric GridBacktestMetrics
	}
	// 候选仿真是纯函数；用有界 worker 并行，只改变等待时间，不改变
	// 候选顺序、评分和 60/20/20 数据边界。限制 worker 数避免 Server
	// 环境同时跑过多完整 CSV 仿真，挤压 GUI 和行情线程。
	trainScores := make([]scored, len(candidates))
	workers := runtime.GOMAXPROCS(0)
	if workers > 8 {
		workers = 8
	}
	jobs := make(chan int)
	var wg sync.WaitGroup
	for worker := 0; worker < workers; worker++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range jobs {
				candidate := candidates[i]
				m := runGridRange(bars[:trainEnd], simCfg(cfg, candidate, entryCache, 0))
				trainScores[i] = scored{c: candidate, score: metricScore(m), metric: m}
			}
		}()
	}
	for i := range candidates {
		jobs <- i
	}
	close(jobs)
	wg.Wait()
	sort.Slice(trainScores, func(i, j int) bool { return trainScores[i].score > trainScores[j].score })
	keep := cfg.GridBacktestKeep
	if len(trainScores) < keep {
		keep = len(trainScores)
	}
	best := trainScores[0].c
	bestEval := gridCandidateEvaluation{score: -math.MaxFloat64}
	bestBaseEval := gridCandidateEvaluation{score: -math.MaxFloat64}
	haveBaseEval := false
	selectionPool := make([]scored, 0, keep*3)
	seenCandidate := func(candidate gridCandidate) bool {
		for _, existing := range selectionPool {
			if existing.c == candidate {
				return true
			}
		}
		return false
	}
	addSelectionCandidate := func(x scored) {
		if !seenCandidate(x.c) {
			selectionPool = append(selectionPool, x)
		}
	}
	// 训练分数前列可能被极少数周期的偶然结果占满。保留原排序前列
	// 供验证，但另外强制纳入足够训练样本的候选；这样后面的验证/向前
	// 安全层级才有机会把低样本方案排除，而不是从一开始就看不到基准。
	for _, x := range trainScores[:keep] {
		addSelectionCandidate(x)
	}
	minimumTrainCycles := cfg.GridSafetyMinChecks / 2
	if minimumTrainCycles < 10 {
		minimumTrainCycles = 10
	}
	meaningfulAdded := 0
	for _, x := range trainScores {
		if x.metric.Cycles < minimumTrainCycles {
			continue
		}
		before := len(selectionPool)
		addSelectionCandidate(x)
		if len(selectionPool) > before {
			meaningfulAdded++
		}
		if meaningfulAdded >= keep {
			break
		}
	}
	// 严格的入场过滤 + 亏损后重新武装可能让所有候选都达不到
	// 最低训练周期。无论是否已经找到少量“有意义样本”，都纳入实际
	// 周期数最多的一批候选；否则低样本的训练分数前列可能垄断参考值，
	// 后面的验证、向前和实盘门就看不到更有解释力的基准。
	byCycles := append([]scored(nil), trainScores...)
	sort.SliceStable(byCycles, func(i, j int) bool {
		if byCycles[i].metric.Cycles != byCycles[j].metric.Cycles {
			return byCycles[i].metric.Cycles > byCycles[j].metric.Cycles
		}
		if byCycles[i].metric.LosingCycles != byCycles[j].metric.LosingCycles {
			return byCycles[i].metric.LosingCycles < byCycles[j].metric.LosingCycles
		}
		return byCycles[i].score > byCycles[j].score
	})
	cycleAdded := 0
	for _, x := range byCycles {
		before := len(selectionPool)
		addSelectionCandidate(x)
		if len(selectionPool) > before {
			cycleAdded++
		}
		if cycleAdded >= keep {
			break
		}
	}
	// 可选的入场边缘过滤可能因为样本变少而在训练集分数靠前；
	// 再保留最好的无边缘过滤基准，过滤器只有通过完整稳健门时才允许
	// 替代基础方案。这里最多再加 keep 个，控制验证计算量。
	baseAdded := 0
	for _, x := range trainScores {
		if x.c.EntryEdgeMaxPct > 0 {
			continue
		}
		before := len(selectionPool)
		addSelectionCandidate(x)
		if len(selectionPool) > before {
			baseAdded++
		}
		if baseAdded >= keep {
			break
		}
	}
	for _, x := range selectionPool {
		// 训练指标已在前面的并行筛选阶段计算过；直接复用，避免
		// 扩大候选池后把同一段数据再完整仿真一遍。
		trainMetric := x.metric
		validMetric := runGridRange(bars[trainEnd:validEnd], simCfg(cfg, x.c, entryCache, trainEnd))
		walk := gridWalkForward(bars, simCfg(cfg, x.c, entryCache, 0), walkStart, validEnd, cfg.GridWalkForwardWindows)
		walkRoundSafe, _ := gridWalkForwardRoundProfitGate(bars, simCfg(cfg, x.c, entryCache, 0), walkStart, validEnd, cfg.GridWalkForwardWindows, cfg.GridWalkForwardMinCycles)
		// 选择时同时看训练和验证，避免某个候选只在验证片段偶然占优，
		// 却把训练段已经亏损的参数推荐出来。测试段仍然只在最后运行一次。
		// 前80%的连续窗口用于检查不同历史阶段，绝不读取最后20%的测试段。
		score := metricScore(validMetric)*0.50 + metricScore(trainMetric)*0.30 + walk.AverageScore*0.20
		trainSafe, _ := gridSafetyGate(trainMetric, cfg.GridPreferredFills, cfg.GridMaxFills, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks)
		validSafe, _ := gridSafetyGate(validMetric, cfg.GridPreferredFills, cfg.GridMaxFills, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks)
		trainRoundSafe, _ := gridRoundProfitGate(trainMetric)
		validRoundSafe, _ := gridRoundProfitGate(validMetric)
		positiveRoundRequired := !cfg.GridSafetyRequirePositiveRounds || (trainRoundSafe && validRoundSafe && walkRoundSafe)
		evidence := gridCandidateHasSelectionEvidence(trainMetric, validMetric, walk, cfg.GridSafetyMinChecks, cfg.GridWalkForwardWindows, cfg.GridWalkForwardMinCycles)
		robust := trainMetric.NetPct > 0 && validMetric.NetPct > 0 && trainSafe && validSafe && walk.Positive >= cfg.GridWalkForwardMinPositive && positiveRoundRequired && evidence
		eval := gridCandidateEvaluation{
			candidate:      x.c,
			score:          score,
			robust:         robust,
			evidence:       evidence,
			roundPositive:  trainRoundSafe && validRoundSafe && walkRoundSafe,
			losingCycles:   trainMetric.LosingCycles + validMetric.LosingCycles + walk.LosingCycles,
			observedCycles: trainMetric.Cycles + validMetric.Cycles + walk.Cycles,
		}
		if betterGridCandidate(eval, bestEval) {
			best, bestEval = x.c, eval
		}
		if x.c.EntryEdgeMaxPct <= 0 && (!haveBaseEval || betterGridCandidate(eval, bestBaseEval)) {
			bestBaseEval, haveBaseEval = eval, true
		}
	}
	if bestEval.candidate.EntryEdgeMaxPct > 0 && !bestEval.robust && haveBaseEval {
		best, bestEval = bestBaseEval.candidate, bestBaseEval
	}
	train := runGridRange(bars[:trainEnd], simCfg(cfg, best, entryCache, 0))
	valid := runGridRange(bars[trainEnd:validEnd], simCfg(cfg, best, entryCache, trainEnd))
	test := runGridRange(bars[validEnd:], simCfg(cfg, best, entryCache, validEnd))
	walkResult := gridWalkForward(bars, simCfg(cfg, best, entryCache, 0), walkStart, validEnd, cfg.GridWalkForwardWindows)
	walkPositive, walkWindows := walkResult.Positive, walkResult.Total
	walkRoundSafe, walkRoundReason := gridWalkForwardRoundProfitGate(bars, simCfg(cfg, best, entryCache, 0), walkStart, validEnd, cfg.GridWalkForwardWindows, cfg.GridWalkForwardMinCycles)
	walkPct := 0.0
	if walkWindows > 0 {
		walkPct = float64(walkPositive) / float64(walkWindows) * 100
	}
	note := fmt.Sprintf("按时间 60%% 训练 / 20%% 验证 / 20%% 未见测试；前80%%另做%d个连续向前窗口检查（通过%d个，每窗口至少%d个完整周期），仅从有限候选中选择，未使用测试集调参。每根1m K线同时压力测试 O-H-L-C 与 O-L-H-C，结果取更差路径；按预挂限价成交，不计滑点，但计入开仓/平仓手续费；每根1m K线最多完成%d组再平衡配对，避免用OHLC路径虚构同一分钟内的多次重挂成交；结果不代表未来收益。多空合计第%d单检查，最多到合计上限第%d单；实盘还要求三段净收益均为正，并通过盈利检查门槛。", walkWindows, walkPositive, cfg.GridWalkForwardMinCycles, cfg.GridBacktestMaxRebalancesPerBar, cfg.GridPreferredFills, cfg.GridMaxFills)
	if cfg.GridRequireProfitByPreferred {
		note += fmt.Sprintf(" 已启用第%d单转正边界：未转正时停止新增敞口，不继续补到第%d单。", cfg.GridPreferredFills, cfg.GridMaxFills)
	}
	if detail := gridWalkForwardMetricsNote(walkResult.WindowMetrics); detail != "" {
		note += " 向前窗口明细：" + detail + "。"
	}
	exitModeLabel := "保护性平仓"
	if gridUnprofitableExitMode(cfg.GridUnprofitableExitMode) == "wait_profit" {
		exitModeLabel = "只等净盈利"
	}
	note += fmt.Sprintf(" 亏损/超时处理=%s；只等净盈利模式会冻结新增敞口，数据结束仍未主动平仓的周期计为未完成并拒绝实盘。", exitModeLabel)
	testSafe, testSafetyReason := gridSafetyGate(test, cfg.GridPreferredFills, cfg.GridMaxFills, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks)
	trainSafe, _ := gridSafetyGate(train, cfg.GridPreferredFills, cfg.GridMaxFills, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks)
	validSafe, _ := gridSafetyGate(valid, cfg.GridPreferredFills, cfg.GridMaxFills, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks)
	trainRoundSafe, trainReason := gridRoundProfitGate(train)
	validRoundSafe, validReason := gridRoundProfitGate(valid)
	testRoundSafe, testReason := gridRoundProfitGate(test)
	roundProfitSafe := trainRoundSafe && validRoundSafe && testRoundSafe
	var roundProfitReason string
	if !trainRoundSafe {
		roundProfitReason = "训练集" + trainReason
	} else if !validRoundSafe {
		roundProfitReason = "验证集" + validReason
	} else if !testRoundSafe {
		roundProfitReason = "测试集" + testReason
	}
	positiveRoundGate := !cfg.GridSafetyRequirePositiveRounds || (roundProfitSafe && walkRoundSafe)
	walkEvidence := walkWindows >= cfg.GridWalkForwardWindows && walkResult.MinWindowCycles >= cfg.GridWalkForwardMinCycles
	liveEligible := train.NetPct > 0 && valid.NetPct > 0 && test.NetPct > 0 && walkPositive >= cfg.GridWalkForwardMinPositive && walkEvidence && trainSafe && validSafe && testSafe && positiveRoundGate
	if train.NetPct <= 0 || valid.NetPct <= 0 {
		note += " 训练集与验证集没有同时保持正收益，不建议实盘。"
	}
	if walkPositive < cfg.GridWalkForwardMinPositive {
		note += fmt.Sprintf(" 连续向前窗口仅通过%d/%d，未达到%d个安全门槛。", walkPositive, walkWindows, cfg.GridWalkForwardMinPositive)
	}
	if !walkEvidence {
		note += fmt.Sprintf(" 连续向前窗口最少仅%d个完整周期，未达到每窗口%d个样本的证据门槛。", walkResult.MinWindowCycles, cfg.GridWalkForwardMinCycles)
	}
	if test.NetPct <= 0 || !testSafe {
		if testSafetyReason == "" {
			testSafetyReason = "净收益未为正"
		}
		note += fmt.Sprintf(" 当前测试集%s，未达到 %.1f%% 实盘安全门槛。", testSafetyReason, cfg.GridSafetyMinWinRatePct)
	}
	if cfg.GridSafetyRequirePositiveRounds && !roundProfitSafe {
		note += " 每轮净盈利安全门未通过：" + roundProfitReason + "。"
	}
	if cfg.GridSafetyRequirePositiveRounds && !walkRoundSafe {
		note += " 连续向前窗口未做到每轮净盈利：" + walkRoundReason + "。"
	}
	return &GridBacktestResult{Symbol: symbol, DataFile: path, From: time.UnixMilli(bars[0].OpenTime).UTC().Format(time.RFC3339), To: time.UnixMilli(bars[len(bars)-1].CloseTime).UTC().Format(time.RFC3339), Train: train, Validation: valid, Test: test, SelectedSpacingPct: best.SpacingPct, SelectedTargetPct: best.TargetPct, SelectedOrderValue: best.OrderValue, SelectedOrderMode: cfg.GridOrderMode, SelectedAddMode: best.AddMode, SelectedUnprofitableExitMode: gridUnprofitableExitMode(cfg.GridUnprofitableExitMode), SelectedRebalanceFraction: best.RebalanceFraction, SelectedEntryMin: best.EntryMinMovePct, SelectedEntryMax: best.EntryMaxMovePct, SelectedEntryEff: best.EntryEfficiencyMin, SelectedEntryMinPath: best.EntryMinPathPct, SelectedEntryMaxPath: best.EntryMaxPathPct, SelectedEntryEdgeMin: best.EntryEdgeMinPct, SelectedEntryEdge: best.EntryEdgeMaxPct, SelectedEntryMinTurns: best.EntryMinTurns, ProfitCheckFills: cfg.GridMaxFills, PreferredFills: cfg.GridPreferredFills, WalkForwardWindows: walkWindows, WalkForwardPositive: walkPositive, WalkForwardPositivePct: walkPct, WalkForwardMinPositive: cfg.GridWalkForwardMinPositive, WalkForwardMinCycles: cfg.GridWalkForwardMinCycles, WalkForwardObservedMinCycles: walkResult.MinWindowCycles, WalkForwardMetrics: walkResult.WindowMetrics, SafetyMinWinRatePct: cfg.GridSafetyMinWinRatePct, RoundProfitSafe: roundProfitSafe, WalkForwardRoundProfitSafe: walkRoundSafe, LiveEligible: liveEligible, BacktestSignature: gridBacktestSignature(cfg), CandidateCount: len(candidates), Note: note}, nil
}

// gridBacktestSignature 覆盖所有会改变仿真结果或候选选择的参数，不包含 API 凭据和实盘开关。
// 实盘启动时用它阻止“改了配置却沿用旧回测”的风险。
func gridBacktestSignature(cfg *Config) string {
	type signature struct {
		ModelVersion                                                                                                                                                                                                                                                            string
		Symbol, DataDir                                                                                                                                                                                                                                                         string
		MaxLoss, OpenFee, CloseFee, EconomicMinEdge, SafetyMinWinRate, MaxSideRatio                                                                                                                                                                                             float64
		UnprofitableExitMode                                                                                                                                                                                                                                                    string
		SafetyMinChecks                                                                                                                                                                                                                                                         int
		PreferredFills, MaxFills, Timeout, InitialFillTimeout, Cooldown, LossCooldown, LossRearmBars, Lookback, Keep, MaxRebalancesPerBar, WalkWindows, WalkMin, WalkMinCycles, EntryMinTurns                                                                                   int
		SpacingCandidates, TargetCandidates, OrderMultipliers                                                                                                                                                                                                                   []float64
		ReversalMaxCandidates, ReversalMinCandidates, ReversalEfficiencyCandidates, RebalanceFractionCandidates, TrendMinCandidates, TrendMaxCandidates, TrendEfficiencyCandidates, EntryMinPathCandidates, EntryMaxPathCandidates, EntryEdgeMinCandidates, EntryEdgeCandidates []float64
		EntryMinTurnCandidates                                                                                                                                                                                                                                                  []int
		RebalanceFraction                                                                                                                                                                                                                                                       float64
		EntryMinPath, EntryMaxPath, EntryEdgeMin, EntryEdgeMax                                                                                                                                                                                                                  float64
		SafetyRequirePositiveRounds, RequireProfitByPreferred                                                                                                                                                                                                                   bool
		LossRearmRequired                                                                                                                                                                                                                                                       bool
	}
	value := signature{
		ModelVersion: "grid-v16-unprofitable-exit",
		Symbol:       cfg.GridSymbol, DataDir: cfg.GridDataDir,
		MaxLoss: cfg.GridMaxLossPct, OpenFee: cfg.GridOpenFeePct, CloseFee: cfg.GridCloseFeePct, EconomicMinEdge: cfg.GridEconomicMinEdgePct, MaxSideRatio: cfg.GridMaxSideRatio,
		UnprofitableExitMode: gridUnprofitableExitMode(cfg.GridUnprofitableExitMode),
		PreferredFills:       cfg.GridPreferredFills, MaxFills: cfg.GridMaxFills, Timeout: cfg.GridCycleTimeoutMin,
		Cooldown: cfg.GridCooldownSecs, InitialFillTimeout: cfg.GridInitialFillTimeoutSecs, LossCooldown: cfg.GridLossCooldownSecs, LossRearmBars: cfg.GridLossRearmBars, Lookback: cfg.GridEntryLookbackMin, Keep: cfg.GridBacktestKeep, MaxRebalancesPerBar: cfg.GridBacktestMaxRebalancesPerBar,
		WalkWindows: cfg.GridWalkForwardWindows, WalkMin: cfg.GridWalkForwardMinPositive, WalkMinCycles: cfg.GridWalkForwardMinCycles,
		EntryMinTurns:    cfg.GridEntryMinTurns,
		SafetyMinWinRate: cfg.GridSafetyMinWinRatePct, SafetyMinChecks: cfg.GridSafetyMinChecks,
		SpacingCandidates: cfg.GridSpacingCandidates, TargetCandidates: cfg.GridTargetCandidates,
		OrderMultipliers: cfg.GridOrderMultipliers, ReversalMaxCandidates: cfg.GridReversalMaxCandidates, ReversalMinCandidates: cfg.GridReversalMinCandidates, ReversalEfficiencyCandidates: cfg.GridReversalEfficiencyCandidates,
		TrendMinCandidates: cfg.GridTrendMinCandidates, TrendMaxCandidates: cfg.GridTrendMaxCandidates,
		TrendEfficiencyCandidates: cfg.GridTrendEfficiencyCandidates,
		RebalanceFraction:         cfg.GridRebalanceFraction, RebalanceFractionCandidates: cfg.GridRebalanceFractionCandidates,
		SafetyRequirePositiveRounds: cfg.GridSafetyRequirePositiveRounds, RequireProfitByPreferred: cfg.GridRequireProfitByPreferred,
		LossRearmRequired: cfg.GridLossRearmRequired,
		EntryMinPath:      cfg.GridEntryMinPathPct, EntryMinPathCandidates: cfg.GridEntryMinPathCandidates, EntryMaxPath: cfg.GridEntryMaxPathPct, EntryMaxPathCandidates: cfg.GridEntryMaxPathCandidates, EntryEdgeMin: cfg.GridEntryEdgeMinPct, EntryEdgeMinCandidates: cfg.GridEntryEdgeMinCandidates, EntryEdgeMax: cfg.GridEntryEdgeMaxPct, EntryEdgeCandidates: cfg.GridEntryEdgeCandidates,
		EntryMinTurnCandidates: cfg.GridEntryMinTurnCandidates,
	}
	data, _ := json.Marshal(value)
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func simCfgBase(cfg *Config, c gridCandidate, entryCache []gridEntrySnapshot, cacheOffset int) gridSimConfig {
	return gridSimConfig{SpacingPct: c.SpacingPct, TargetPct: c.TargetPct, MaxLossPct: cfg.GridMaxLossPct, MaxFills: cfg.GridMaxFills, PreferredFills: cfg.GridPreferredFills, AddMode: c.AddMode, OrderMode: cfg.GridOrderMode, OrderValue: c.OrderValue, OpenFeePct: cfg.GridOpenFeePct, CloseFeePct: cfg.GridCloseFeePct, TimeoutMin: cfg.GridCycleTimeoutMin, Cooldown: cfg.GridCooldownSecs, LossCooldown: cfg.GridLossCooldownSecs, LossRearmRequired: cfg.GridLossRearmRequired, LossRearmBars: cfg.GridLossRearmBars, EntryLookbackMin: cfg.GridEntryLookbackMin, EntryMinMovePct: c.EntryMinMovePct, EntryMaxMovePct: c.EntryMaxMovePct, EntryEfficiency: c.EntryEfficiencyMin, EntryMinPathPct: c.EntryMinPathPct, EntryMaxPathPct: c.EntryMaxPathPct, EntryEdgeMinPct: c.EntryEdgeMinPct, EntryEdgeMaxPct: c.EntryEdgeMaxPct, EntryMinTurns: c.EntryMinTurns, MaxSideRatio: cfg.GridMaxSideRatio, RebalanceFraction: c.RebalanceFraction, MaxRebalancesPerBar: cfg.GridBacktestMaxRebalancesPerBar, EntryCache: entryCache, EntryCacheOffset: cacheOffset, UnprofitableExitMode: gridUnprofitableExitMode(cfg.GridUnprofitableExitMode)}
}

func simCfg(cfg *Config, c gridCandidate, entryCache []gridEntrySnapshot, cacheOffset int) gridSimConfig {
	sim := simCfgBase(cfg, c, entryCache, cacheOffset)
	sim.RequireProfitByPreferred = cfg.GridRequireProfitByPreferred
	return sim
}

// gridRebalanceEconomicallyViable 判断一组双向再平衡参数是否至少有机会
// 在“向下走一格、再向上走一格”的最差最小闭环中净正。参数中的 spacing、
// openFee、closeFee 都以百分数表示，fraction 是基础单量比例。1m OHLC 无法
// 证明真实成交顺序，因此这里采用向下先发生、再向上走一格的保守闭环，并完整
// 计入初始双边开仓、两次配对调整和最终双边平仓费用。毛差价使用固定数量模式
// 的较低下界；手续费使用固定金额模式的较高上界，避免把任一订单模式误判成
// “数学上必亏”，但仍不把历史回测当成收益保证。
func gridRebalanceEconomicallyViable(spacing, fraction, openFee, closeFee float64) bool {
	return gridRebalanceEconomicallyViableWithMargin(spacing, fraction, openFee, closeFee, 0)
}

// gridRebalanceEconomicallyViableWithMargin 在基础费用门槛上再要求理论净边际
// 至少达到 minEdge。它只用于候选预筛和实盘启动保护，不代替历史向前回测。
func gridRebalanceEconomicallyViableWithMargin(spacing, fraction, openFee, closeFee, minEdge float64) bool {
	if spacing <= 0 || fraction <= 0 || openFee < 0 || closeFee < 0 {
		return false
	}
	if minEdge < 0 {
		return false
	}
	step := spacing / 100
	if step >= 1 {
		return false
	}
	firstRatio := 1 - step
	// 固定数量模式的共同保守毛差价：两次配对调整形成的价差，按初始
	// 双边名义价值归一化后为 fraction*spacing*(1-step)。固定金额模式
	// 的毛差价不会低于这个下界。
	grossPct := fraction * spacing * firstRatio
	// 初始双边开仓和最终双边平仓按完整双边名义计费。这里的理论
	// 闭环包含“向下一格的一组配对 + 锚点再向上一格的一组配对”；
	// 每组各有一笔开仓和一笔平仓，两组合计相对于初始双边名义价值
	// 正好是 fraction*(openFee+closeFee)。这与 simFee 对四笔真实腿
	// 的计费口径一致，不能再除以 2。
	feePct := openFee + closeFee + fraction*(openFee+closeFee)
	return grossPct-feePct > minEdge+1e-9
}

func metricScore(m GridBacktestMetrics) float64 {
	score := m.NetPct - m.MaxDrawdownPct*0.8 - float64(m.Stopped)*0.03
	if m.Cycles == 0 {
		return score - 1000
	}
	// 训练集排序优先看“每轮是否净盈利”，再看累计净值；
	// 使用胜率的保守置信下界，避免只靠少数大盈利轮次掩盖不适合
	// 超短线的尾部风险。低样本候选即使暂时全胜，也不能压过有更多
	// 历史周期支持的方案。
	lossRate := float64(m.LosingCycles) / float64(m.Cycles)
	score += gridCycleWinRateLowerBoundPct(m) * 1.5
	score -= lossRate * 50
	if m.WorstCycleNetPct < 0 {
		score += m.WorstCycleNetPct * 0.5
	}
	return score
}

// gridCycleWinRateLowerBoundPct 使用 Wilson 95% 置信下界估计周期胜率。
// 它只用于候选排序，不改变实际成交或安全门：1/1 的“全胜”会被明显
// 收缩，而 80/100 的胜率仍会保留较高但更可信的分数。
func gridCycleWinRateLowerBoundPct(m GridBacktestMetrics) float64 {
	if m.Cycles <= 0 || m.PositiveCycles < 0 {
		return 0
	}
	wins := m.PositiveCycles
	if wins > m.Cycles {
		wins = m.Cycles
	}
	n := float64(m.Cycles)
	p := float64(wins) / n
	z := 1.96
	z2 := z * z
	denominator := 1 + z2/n
	centre := p + z2/(2*n)
	margin := z * math.Sqrt((p*(1-p)+z2/(4*n))/n)
	return 100 * (centre - margin) / denominator
}

type gridWalkForwardMetrics struct {
	Positive        int
	Total           int
	Cycles          int
	LosingCycles    int
	MinWindowCycles int
	AverageScore    float64
	WindowMetrics   []GridBacktestMetrics
}

type gridCandidateEvaluation struct {
	candidate      gridCandidate
	score          float64
	robust         bool
	evidence       bool
	roundPositive  bool
	losingCycles   int
	observedCycles int
}

// betterGridCandidate 排序时把“每轮净盈利”放在累计分数前面，同时拒绝
// 没有训练/验证/向前周期样本的低样本候选。这样在没有候选通过全部实盘门槛
// 时，回测展示的也会是“有证据的最少亏损方案”，不会被零交易或极少交易的
// 偶然高分参数劫持。
func betterGridCandidate(a, b gridCandidateEvaluation) bool {
	tier := func(v gridCandidateEvaluation) int {
		switch {
		case v.robust:
			return 3
		case v.evidence && v.roundPositive:
			return 2
		case v.evidence:
			return 1
		default:
			return 0
		}
	}
	at, bt := tier(a), tier(b)
	if at != bt {
		return at > bt
	}
	// 当候选处于同一安全层级时，先排除极少样本的偶然结果。
	// evidence 的训练/验证门本身也是10个周期，但这里再保护一次，
	// 处理“所有候选都没有足够证据”时的参考参数选择。
	aHasSample := a.observedCycles >= 10
	bHasSample := b.observedCycles >= 10
	if aHasSample != bHasSample {
		return aHasSample
	}
	// 同一安全层级内，先比较“非盈利轮次比例”的 Wilson 95% 保守上界。
	// 这样 0/5 不能仅凭表面全胜压过 1/20；低样本的失败率不确定性
	// 会被显式计入排序，而不是等到实盘才暴露。
	aLossRisk := gridCycleLossUpperBoundPct(a.observedCycles, a.losingCycles)
	bLossRisk := gridCycleLossUpperBoundPct(b.observedCycles, b.losingCycles)
	if math.Abs(aLossRisk-bLossRisk) > 1e-9 {
		return aLossRisk < bLossRisk
	}
	if a.losingCycles != b.losingCycles {
		return a.losingCycles < b.losingCycles
	}
	if a.score != b.score {
		return a.score > b.score
	}
	return a.observedCycles > b.observedCycles
}

// gridCycleLossUpperBoundPct 用 Wilson 95% 上界估计非盈利轮次比例。
// 它只用于候选排序；真正的实盘门仍要求每轮净盈利和足够的独立样本。
func gridCycleLossUpperBoundPct(cycles, losing int) float64 {
	if cycles <= 0 {
		return 100
	}
	if losing < 0 {
		losing = 0
	}
	if losing > cycles {
		losing = cycles
	}
	n := float64(cycles)
	p := float64(losing) / n
	z := 1.959963984540054
	z2 := z * z
	denominator := 1 + z2/n
	centre := p + z2/(2*n)
	margin := z * math.Sqrt((p*(1-p)+z2/(4*n))/n)
	return 100 * (centre + margin) / denominator
}

// gridCandidateHasSelectionEvidence 只用于候选排序，不是实盘放行门槛。
// 将实盘最少检查样本折算为一个较低但不低于 10 个周期的候选证据门槛，
// 避免训练/验证只有少数周期的过滤器因为“恰好全胜”压过有更多样本的
// 基准；真正实盘仍由 gridSafetyGate 使用完整的 GridSafetyMinChecks 检查。
func gridCandidateHasSelectionEvidence(train, valid GridBacktestMetrics, walk gridWalkForwardMetrics, minChecks, windows, minWindowCycles int) bool {
	// 候选排序也必须有足够的样本，否则极少数“恰好全胜”的轮次
	// 会压过有更多样本但收益略低的参数。实盘安全门仍使用完整的
	// GridSafetyMinChecks；这里的下限只是防止回测结果被低样本误导。
	minimumCycles := minChecks / 2
	if minimumCycles < 10 {
		minimumCycles = 10
	}
	if windows < 1 {
		windows = 1
	}
	if minWindowCycles < 1 {
		minWindowCycles = 1
	}
	return train.Cycles >= minimumCycles && valid.Cycles >= minimumCycles && walk.Total >= windows && walk.MinWindowCycles >= minWindowCycles
}

func gridWalkForward(bars []Kline, cfg gridSimConfig, start, end, windows int) gridWalkForwardMetrics {
	result := gridWalkForwardMetrics{}
	if windows < 1 || end <= start {
		return result
	}
	span := (end - start) / windows
	if span < 2 {
		return result
	}
	result.MinWindowCycles = -1
	for i := 0; i < windows; i++ {
		from := start + i*span
		to := start + (i+1)*span
		if i == windows-1 {
			to = end
		}
		if to-from < 2 {
			continue
		}
		windowCfg := cfg
		windowCfg.EntryCacheOffset += from
		m := runGridRange(bars[from:to], windowCfg)
		result.Total++
		result.Cycles += m.Cycles
		result.LosingCycles += m.LosingCycles
		if m.NetPct > 0 {
			result.Positive++
		}
		if result.MinWindowCycles < 0 || m.Cycles < result.MinWindowCycles {
			result.MinWindowCycles = m.Cycles
		}
		result.WindowMetrics = append(result.WindowMetrics, m)
		result.AverageScore += metricScore(m)
	}
	if result.Total > 0 {
		result.AverageScore /= float64(result.Total)
	} else {
		result.MinWindowCycles = 0
	}
	return result
}

func gridWalkForwardMetricsNote(metrics []GridBacktestMetrics) string {
	if len(metrics) == 0 {
		return ""
	}
	parts := make([]string, 0, len(metrics))
	for i, m := range metrics {
		parts = append(parts, fmt.Sprintf("窗口%d净%.2f%%/周期%d/非盈利%d/最差%.4fUSDT", i+1, m.NetPct, m.Cycles, m.LosingCycles, m.WorstCycleNetUSDT))
	}
	return strings.Join(parts, "；")
}

// gridWalkForwardRoundProfitGate 检查每个连续向前窗口内的每一轮是否都在扣除手续费后为正。
// 它与累计净收益门槛并列：累计收益为正但中间存在亏损轮次，也不能宣称“每轮净盈利”。
func gridWalkForwardRoundProfitGate(bars []Kline, cfg gridSimConfig, start, end, windows, minCyclesPerWindow int) (bool, string) {
	if windows < 1 || end <= start {
		return false, "向前窗口配置无效"
	}
	if minCyclesPerWindow < 1 {
		minCyclesPerWindow = 1
	}
	span := (end - start) / windows
	if span < 2 {
		return false, "向前窗口长度不足"
	}
	checked := 0
	for i := 0; i < windows; i++ {
		from := start + i*span
		to := start + (i+1)*span
		if i == windows-1 {
			to = end
		}
		if to-from < 2 {
			continue
		}
		checked++
		windowCfg := cfg
		windowCfg.EntryCacheOffset += from
		m := runGridRange(bars[from:to], windowCfg)
		if m.Cycles < minCyclesPerWindow {
			return false, fmt.Sprintf("第%d个窗口周期样本仅%d，少于最少%d个", i+1, m.Cycles, minCyclesPerWindow)
		}
		if ok, reason := gridRoundProfitGate(m); !ok {
			return false, fmt.Sprintf("第%d个窗口%s", i+1, reason)
		}
	}
	if checked == 0 {
		return false, "没有有效向前窗口"
	}
	return true, ""
}

// runGridRange 同时测试一根K线可能出现的两种合法盘中顺序：
// O-H-L-C 与 O-L-H-C。1m OHLC 不包含真实成交顺序；只采用其中一条路径，
// 在同一根K线同时触发上下方限价时会产生路径偏差。再平衡模式默认每根1m
// K线只允许有限组配对成交（由配置控制），回测结果取更差场景，让“每轮
// 净盈利”必须在两种路径下都成立。
func runGridRange(bars []Kline, cfg gridSimConfig) GridBacktestMetrics {
	highFirst := runGridRangePath(bars, cfg, true)
	lowFirst := runGridRangePath(bars, cfg, false)
	return worseGridScenario(highFirst, lowFirst)
}

func runGridRangePath(bars []Kline, cfg gridSimConfig, highFirst bool) GridBacktestMetrics {
	if len(bars) == 0 {
		return GridBacktestMetrics{}
	}
	equity, peak := 0.0, 0.0
	maxDD := 0.0
	cycles, completed, stopped, fills, wins, profitChecks, profitWins := 0, 0, 0, 0, 0, 0, 0
	stopLossCycles, timeoutCycles, endOfDataCycles := 0, 0, 0
	unresolvedCycles := 0
	unresolvedNetUSDT := 0.0
	positiveCycles, losingCycles := 0, 0
	worstCycleNet, worstCyclePct := 0.0, 0.0
	haveWorstCycle := false
	preferredChecks, preferredWins := 0, 0
	var totalMin float64
	cooldown := 0
	lossRearmRequired := false
	lossRearmBars := 0
	lossRearmLastBar := int64(-1)
	var c *gridCycle
	closeOne := func(price float64, reason gridCloseReason, started, closedAt int64) {
		if c == nil {
			return
		}
		net := simNet(c, price, cfg, true)
		if reason == gridCloseEnd {
			unresolvedCycles++
			unresolvedNetUSDT += net
		}
		cycleInitial := c.InitialNotional
		if cycleInitial <= 0 {
			cycleInitial = cfg.OrderValue * 2
			if cfg.OrderMode == "quantity" && len(bars) > 0 {
				cycleInitial = bars[0].Open * cfg.OrderValue * 2
			}
		}
		cyclePct := 0.0
		if cycleInitial > 0 {
			cyclePct = net / cycleInitial * 100
		}
		if gridNetPositive(c, net) {
			positiveCycles++
		} else {
			losingCycles++
		}
		if !haveWorstCycle || net < worstCycleNet {
			worstCycleNet, worstCyclePct = net, cyclePct
			haveWorstCycle = true
		}
		equity += net
		if equity > peak {
			peak = equity
		}
		initial := cfg.OrderValue * 2
		if cfg.OrderMode == "quantity" && len(bars) > 0 {
			initial = bars[0].Open * cfg.OrderValue * 2
		}
		if equity < peak && initial > 0 {
			dd := (peak - equity) / initial * 100
			if dd > maxDD {
				maxDD = dd
			}
		}
		cycles++
		fills += c.Fills
		if c.ProfitCheckReached {
			profitChecks++
			if c.ProfitCheckPositive {
				profitWins++
			}
		}
		if c.PreferredCheckReached {
			preferredChecks++
			if c.PreferredCheckPositive {
				preferredWins++
			}
		} else if cfg.PreferredFills >= 2 && c.Fills <= cfg.PreferredFills {
			// 在达到第6单前就已净盈利并平仓，同样属于“6单内成功”；
			// 不能因为没有走到第6单检查点而把它错误记成无样本。
			preferredChecks++
			if gridNetPositive(c, net) {
				preferredWins++
			}
		}
		totalMin += float64(closedAt-started) / 60000
		if reason == gridCloseTarget {
			completed++
			if gridNetPositive(c, net) {
				wins++
			}
		} else {
			switch reason {
			case gridCloseStop:
				stopLossCycles++
				stopped++
			case gridCloseTimeout:
				timeoutCycles++
				stopped++
			case gridCloseEnd:
				endOfDataCycles++
			}
		}
		c = nil
		cooldownSecs := gridCooldownSeconds(reason, cfg.Cooldown, cfg.LossCooldown)
		cooldown = int(math.Ceil(float64(cooldownSecs) / 60))
		// 没有入场过滤时不存在“连续失效信号”可以等待；冷却结束后
		// 必须允许新周期重新武装，否则关闭过滤器会把引擎永久卡住。
		lossRearmRequired = cfg.LossRearmRequired && cfg.EntryLookbackMin > 0 && (reason == gridCloseStop || reason == gridCloseTimeout)
		lossRearmBars = 0
		lossRearmLastBar = -1
	}
	for i, k := range bars {
		if cooldown > 0 {
			cooldown--
			continue
		}
		if c == nil {
			allowed := gridEntryAllowedAtWithPath(bars, i, cfg, cfg.EntryMinPathPct)
			if lossRearmRequired {
				lossRearmRequired, lossRearmBars, lossRearmLastBar = gridLossRearmStep(lossRearmRequired, lossRearmBars, cfg.LossRearmBars, lossRearmLastBar, int64(i), allowed)
				if lossRearmRequired || !allowed {
					continue
				}
			}
			if !allowed {
				continue
			}
			c = &gridCycle{Base: k.Open, Anchor: k.Open, LongEntry: k.Open, ShortEntry: k.Open, StartedAt: k.OpenTime, Fills: 2, lastRebalanceBar: -1}
			q := simQty(cfg, k.Open)
			c.LongQty, c.ShortQty = q, q
			c.InitialNotional = q * (c.LongEntry + c.ShortEntry)
			c.Fees = simFee(c.LongEntry, q, cfg.OpenFeePct) + simFee(c.ShortEntry, q, cfg.OpenFeePct)
		}
		path := gridOHLCPath(k, highFirst)
		barCfg := cfg
		barCfg.RebalanceBarID = int64(i)
		for j := 1; j < len(path) && c != nil; j++ {
			simSegment(c, path[j-1], path[j], barCfg)
			if reason := simExit(c, path[j], cfg, k.CloseTime); reason != "" {
				closeOne(path[j], reason, c.StartedAt, k.CloseTime)
				break
			}
		}
		if c != nil {
			if reason := simExit(c, k.Close, cfg, k.CloseTime); reason != "" {
				closeOne(k.Close, reason, c.StartedAt, k.CloseTime)
			}
		}
	}
	if c != nil {
		closeOne(bars[len(bars)-1].Close, gridCloseEnd, c.StartedAt, bars[len(bars)-1].CloseTime)
	}
	initial := float64(cfg.OrderValue * 2)
	if cfg.OrderMode == "quantity" {
		initial = bars[0].Open * cfg.OrderValue * 2
	}
	netPct := 0.0
	if initial > 0 {
		netPct = equity / initial * 100
	}
	wr := 0.0
	if completed > 0 {
		wr = float64(wins) / float64(completed) * 100
	}
	avg := 0.0
	if cycles > 0 {
		avg = totalMin / float64(cycles)
	}
	profitRate := 0.0
	if profitChecks > 0 {
		profitRate = float64(profitWins) / float64(profitChecks) * 100
	}
	preferredRate := 0.0
	if preferredChecks > 0 {
		preferredRate = float64(preferredWins) / float64(preferredChecks) * 100
	}
	cycleWinRate := 0.0
	if cycles > 0 {
		cycleWinRate = float64(positiveCycles) / float64(cycles) * 100
	}
	return GridBacktestMetrics{Bars: len(bars), Cycles: cycles, Completed: completed, Stopped: stopped, Fills: fills, ProfitChecks: profitChecks, ProfitCheckWins: profitWins, ProfitCheckWinRatePct: profitRate, PreferredChecks: preferredChecks, PreferredCheckWins: preferredWins, PreferredWinRatePct: preferredRate, NetUSDT: equity, NetPct: netPct, MaxDrawdownPct: maxDD, WinRatePct: wr, PositiveCycles: positiveCycles, LosingCycles: losingCycles, CycleWinRatePct: cycleWinRate, WorstCycleNetUSDT: worstCycleNet, WorstCycleNetPct: worstCyclePct, StopLossCycles: stopLossCycles, TimeoutCycles: timeoutCycles, EndOfDataCycles: endOfDataCycles, UnresolvedCycles: unresolvedCycles, UnresolvedNetUSDT: unresolvedNetUSDT, AverageCycleMin: avg}
}

func gridOHLCPath(k Kline, highFirst bool) []float64 {
	if highFirst {
		return []float64{k.Open, k.High, k.Low, k.Close}
	}
	return []float64{k.Open, k.Low, k.High, k.Close}
}

// worseGridScenario 选择更保守的盘中路径。只比较历史结果，不使用未来数据。
// 只要任一路径出现非净盈利轮次，就优先返回该路径，让严格安全门不能被
// 另一条较乐观路径掩盖；两边都同类时再按累计净收益、最差轮次和回撤排序。
func worseGridScenario(a, b GridBacktestMetrics) GridBacktestMetrics {
	if a.UnresolvedCycles != b.UnresolvedCycles {
		if a.UnresolvedCycles > b.UnresolvedCycles {
			return a
		}
		return b
	}
	aHasLoss, bHasLoss := a.LosingCycles > 0, b.LosingCycles > 0
	if aHasLoss != bHasLoss {
		if aHasLoss {
			return a
		}
		return b
	}
	if a.NetUSDT != b.NetUSDT {
		if a.NetUSDT < b.NetUSDT {
			return a
		}
		return b
	}
	if a.WorstCycleNetUSDT != b.WorstCycleNetUSDT {
		if a.WorstCycleNetUSDT < b.WorstCycleNetUSDT {
			return a
		}
		return b
	}
	if a.MaxDrawdownPct != b.MaxDrawdownPct {
		if a.MaxDrawdownPct > b.MaxDrawdownPct {
			return a
		}
		return b
	}
	if a.CycleWinRatePct <= b.CycleWinRatePct {
		return a
	}
	return b
}

func simSegment(c *gridCycle, from, to float64, cfg gridSimConfig) {
	if c == nil || c.AddsFrozen || c.Fills >= gridAdditionLimit(cfg) {
		return
	}
	if gridAddMode(cfg.AddMode) == "rebalance" {
		simRebalanceSegment(c, from, to, cfg)
		return
	}
	if to > from {
		// 实盘 moveCycle 每次观察最多提交一张补仓单；即使价格跳过多层，
		// 也不会在同一次观察中假定所有层都成交。回测必须保持同一节奏，
		// 否则可能跨过第6单检查点，产生不现实的盈利结果。
		level := c.Base * (1 + cfg.SpacingPct/100*float64(c.UpAdds+1))
		if to < level || from >= level {
			return
		}
		q := simQty(cfg, level)
		if !gridSideRatioAllowed(c.LongQty, c.ShortQty, q, true, cfg.MaxSideRatio) {
			c.AddsFrozen = true
			return
		}
		fill := level
		if gridAddMode(cfg.AddMode) == "trend" {
			// 实盘趋势侧是在越过触发层后才提交限价保护单，成交价不能
			// 直接假定为已经错过的触发层；用当前观察价对齐实盘行为。
			fill = to
			c.LongEntry = weighted(c.LongEntry, c.LongQty, fill, q)
			c.LongQty += q
			c.LongAdds++
		} else {
			c.ShortEntry = weighted(c.ShortEntry, c.ShortQty, fill, q)
			c.ShortQty += q
			c.ShortAdds++
		}
		c.UpAdds++
		c.Fills++
		c.Fees += simFee(fill, q, cfg.OpenFeePct)
	} else if to < from {
		level := c.Base * (1 - cfg.SpacingPct/100*float64(c.DownAdds+1))
		if to > level || from <= level {
			return
		}
		q := simQty(cfg, level)
		if !gridSideRatioAllowed(c.LongQty, c.ShortQty, q, false, cfg.MaxSideRatio) {
			c.AddsFrozen = true
			return
		}
		fill := level
		if gridAddMode(cfg.AddMode) == "trend" {
			// 下跌趋势侧同理：空单按越过触发层后的当前观察价估算。
			fill = to
			c.ShortEntry = weighted(c.ShortEntry, c.ShortQty, fill, q)
			c.ShortQty += q
			c.ShortAdds++
		} else {
			c.LongEntry = weighted(c.LongEntry, c.LongQty, fill, q)
			c.LongQty += q
			c.LongAdds++
		}
		c.DownAdds++
		c.Fills++
		c.Fees += simFee(fill, q, cfg.OpenFeePct)
	}
}
func simExit(c *gridCycle, price float64, cfg gridSimConfig, now int64) gridCloseReason {
	if c == nil {
		return ""
	}
	base := c.InitialNotional
	p := simNet(c, price, cfg, true)
	// 双向再平衡的目标是收割价差：只要扣除开/平仓手续费后的
	// 本轮合计净值转正，就立即结束，不再等待更高的固定目标或继续挂单。
	if gridAddMode(cfg.AddMode) == "rebalance" && gridNetPositive(c, p) {
		return gridCloseTarget
	}
	if cfg.PreferredFills >= 2 && !c.PreferredCheckReached && c.Fills >= cfg.PreferredFills {
		c.PreferredCheckReached = true
		c.PreferredCheckPositive = gridNetPositive(c, p)
		if cfg.RequireProfitByPreferred && !c.PreferredCheckPositive {
			c.AddsFrozen = true
		}
	}
	if c.PreferredCheckReached && gridNetPositive(c, p) {
		return gridCloseTarget
	}
	if !c.ProfitCheckReached && c.Fills >= cfg.MaxFills {
		c.ProfitCheckReached = true
		c.ProfitCheckPositive = gridNetPositive(c, p)
		c.AddsFrozen = true
	}
	if c.ProfitCheckReached && c.ProfitCheckPositive && gridNetPositive(c, p) {
		return gridCloseTarget
	}
	if p >= base*cfg.TargetPct/100 {
		return gridCloseTarget
	}
	if p <= -base*cfg.MaxLossPct/100 {
		if gridUnprofitableExitMode(cfg.UnprofitableExitMode) == "wait_profit" {
			c.AddsFrozen = true
			c.UnprofitableExitHeld = true
			return ""
		}
		return gridCloseStop
	}
	if now-c.StartedAt >= int64(cfg.TimeoutMin)*60_000 {
		if gridUnprofitableExitMode(cfg.UnprofitableExitMode) == "wait_profit" {
			c.AddsFrozen = true
			c.UnprofitableExitHeld = true
			return ""
		}
		return gridCloseTimeout
	}
	return ""
}
func simQty(cfg gridSimConfig, price float64) float64 {
	if cfg.OrderMode == "quantity" {
		return cfg.OrderValue
	}
	if price <= 0 {
		return 0
	}
	return cfg.OrderValue / price
}

func gridSideRatioAllowed(longQty, shortQty, addQty float64, addingLong bool, maxRatio float64) bool {
	if maxRatio <= 0 || addQty <= 0 {
		return true
	}
	if addingLong {
		return shortQty > 0 && (longQty+addQty)/shortQty <= maxRatio+1e-9
	}
	return longQty > 0 && (shortQty+addQty)/longQty <= maxRatio+1e-9
}

func simFee(price, qty, feePct float64) float64 { return price * qty * feePct / 100 }

// gridNetPositive treats floating-point residue smaller than one billionth of
// the cycle notional as zero. Without this tolerance, an exactly flat hedge
// can become "profitable" because weighted-average arithmetic leaves a tiny
// positive residue, causing a premature freeze/close in backtests and live
// checks with zero-fee test configurations.
func gridNetPositive(c *gridCycle, net float64) bool {
	epsilon := 1e-9
	if c != nil && math.Abs(c.InitialNotional) > 1 {
		epsilon *= math.Abs(c.InitialNotional)
	}
	return net > epsilon
}

func simNet(c *gridCycle, p float64, cfg gridSimConfig, closing bool) float64 {
	lp, sp := p, p
	fees := c.Fees
	if closing {
		fees += simFee(lp, c.LongQty, cfg.CloseFeePct) + simFee(sp, c.ShortQty, cfg.CloseFeePct)
	}
	return c.RealizedPnl + c.LongQty*(lp-c.LongEntry) + c.ShortQty*(c.ShortEntry-sp) - fees
}

func resolveGridDataFile(dir, symbol string) (string, error) {
	if !validGridSymbol(symbol) {
		return "", fmt.Errorf("交易对格式无效：%s", symbol)
	}
	dir = strings.TrimSpace(dir)
	if dir == "" {
		dir = "..\\..\\kline_6mos"
	}
	if !filepath.IsAbs(dir) {
		dir = filepath.Join(exeDir(), dir)
	}
	candidates := []string{filepath.Join(dir, "1m", symbol+"_1m.csv"), filepath.Join(dir, symbol+"_1m.csv")}
	for _, p := range candidates {
		if st, err := os.Stat(p); err == nil && !st.IsDir() {
			return filepath.Clean(p), nil
		}
	}
	return "", fmt.Errorf("找不到 %s 的 1m 数据，当前目录：%s", symbol, dir)
}
func validGridSymbol(s string) bool {
	if len(s) < 5 || len(s) > 30 {
		return false
	}
	for _, r := range s {
		if !(r >= 'A' && r <= 'Z') && !(r >= '0' && r <= '9') {
			return false
		}
	}
	return strings.HasSuffix(s, "USDT")
}
func loadGridCSV(path string) ([]Kline, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	r := csv.NewReader(f)
	r.ReuseRecord = true
	r.FieldsPerRecord = -1
	var out []Kline
	for {
		rec, err := r.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("读取 %s 失败：%w", path, err)
		}
		if len(rec) < 7 || rec[0] == "open_time" {
			continue
		}
		ot, e1 := strconv.ParseInt(strings.TrimSpace(rec[0]), 10, 64)
		op, e2 := strconv.ParseFloat(rec[1], 64)
		hi, e3 := strconv.ParseFloat(rec[2], 64)
		lo, e4 := strconv.ParseFloat(rec[3], 64)
		cl, e5 := strconv.ParseFloat(rec[4], 64)
		ct, e6 := strconv.ParseInt(strings.TrimSpace(rec[6]), 10, 64)
		if e1 != nil || e2 != nil || e3 != nil || e4 != nil || e5 != nil || e6 != nil || op <= 0 || hi < lo || cl <= 0 {
			continue
		}
		vol, qv := 0.0, 0.0
		if len(rec) > 5 {
			vol, _ = strconv.ParseFloat(rec[5], 64)
		}
		if len(rec) > 7 {
			qv, _ = strconv.ParseFloat(rec[7], 64)
		}
		out = append(out, Kline{OpenTime: ot, Open: op, High: hi, Low: lo, Close: cl, Volume: vol, CloseTime: ct, QuoteVol: qv})
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("%s 没有有效K线", path)
	}
	if err := validateGridBars(out); err != nil {
		return nil, fmt.Errorf("%s 数据质量校验失败：%w", path, err)
	}
	return out, nil
}

// validateGridBars 防止 CSV 中的乱序、重复或缺口被仿真当成连续行情。
// 缺口后的开盘价不能和上一根收盘价直接连成一段 1m 路径，否则会把数据
// 缺失造成的跳变误算成策略可成交的盘中波动。
func validateGridBars(bars []Kline) error {
	if len(bars) < 2 {
		return nil
	}
	const oneMinuteMS int64 = 60_000
	for i := 1; i < len(bars); i++ {
		delta := bars[i].OpenTime - bars[i-1].OpenTime
		switch {
		case delta <= 0:
			return fmt.Errorf("第%d根与第%d根时间未严格递增", i, i+1)
		case delta != oneMinuteMS:
			return fmt.Errorf("第%d根与第%d根之间存在%d毫秒缺口", i, i+1, delta-oneMinuteMS)
		}
	}
	return nil
}
