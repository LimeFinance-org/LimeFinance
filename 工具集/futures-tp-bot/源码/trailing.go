package main

// Deprecated: TSEngine 保留用于兼容旧版测试和调用方。生产 GUI 已通过
// App.StartRT 使用 engine.go 中的合并持仓保护引擎，不再启动此独立扫描器。

import (
	"errors"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	tsTPPrefix = "tsTp"
	tsSLPrefix = "tsSl"
)

// TSPosition 单向持仓（缓存键 = symbol_positionSide）
type TSPosition struct {
	Symbol           string
	PositionSide     string // BOTH(单向) / LONG/SHORT(对冲)
	Side             int    // 1=多 -1=空（按 positionAmt 正负）
	Amt              float64
	Entry            float64
	MarkPrice        float64
	UnRealizedProfit float64
	Leverage         float64
}

// TSCache 单持仓缓存
type TSCache struct {
	TrailingAlgoID int64
	StopAlgoID     int64
	PositionAmt    float64
	EntryPrice     float64
	ActPriceStr    string // 实际挂单激活价（展示）
	CbRateStr      string // 实际挂单回调率（展示）
	StopPriceStr   string // 实际挂单止损触发价（展示）
}

// TSRowDisplay TS 页表格行
type TSRowDisplay struct {
	Symbol    string `json:"symbol"`
	Side      string `json:"side"`
	Qty       string `json:"qty"`
	Entry     string `json:"entry"`
	Price     string `json:"price"`
	Pnl       string `json:"pnl"`
	ActPrice  string `json:"actPrice"`
	CbRate    string `json:"cbRate"`
	StopPrice string `json:"stopPrice"`
	Status    string `json:"status"`
}

// TSEngine 实时移动止盈引擎
type TSEngine struct {
	mu        sync.Mutex
	cli       *Client
	cfg       *Config
	filts     map[string]*SymbolFilters
	cache     map[string]*TSCache // key = symbol_positionSide
	cooldown  map[string]time.Time
	stopCh    chan struct{}
	stopOnce  sync.Once
	logF      func(string)
	rowsF     func([]*TSRowDisplay)
	lastStep  time.Time // 持仓检测节流：每秒1次（权重控制）
	lastAudit time.Time // Algo 单存在性审计时间
}

func NewTSEngine(cli *Client, cfg *Config, logF func(string), rowsF func([]*TSRowDisplay)) *TSEngine {
	return &TSEngine{
		cli:      cli,
		cfg:      cfg,
		cache:    map[string]*TSCache{},
		cooldown: map[string]time.Time{},
		stopCh:   make(chan struct{}),
		logF:     logF,
		rowsF:    rowsF,
	}
}

func (e *TSEngine) logf(format string, a ...interface{}) {
	if e.logF != nil {
		e.logF(fmt.Sprintf(format, a...))
	}
}

// Stop 停止
func (e *TSEngine) Stop() {
	e.stopOnce.Do(func() { close(e.stopCh) })
}

// Run 主循环（持仓检测每秒1次，控制API权重在限额内；
// 止盈/止损触发由交易所侧执行，1秒检测延迟无实际影响）
func (e *TSEngine) Run() {
	e.logf("[移动止盈] 初始化：连接 %s ...", e.cli.base)
	filts, err := e.cli.ExchangeFilters()
	if err != nil {
		e.logf("[移动止盈] 获取交易规则失败: %v", err)
		filts = map[string]*SymbolFilters{}
	} else {
		e.logf("[移动止盈] 已加载 %d 个交易对精度规则", len(filts))
	}
	e.mu.Lock()
	e.filts = filts
	e.mu.Unlock()

	// 缓存只在内存，重启后通过 clientAlgoId 前缀恢复本程序的订单。
	// 不再使用“按币种撤销全部 Algo 单”，避免误伤用户手动设置的条件单。

	ticker := time.NewTicker(200 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-e.stopCh:
			return
		case <-ticker.C:
		}
		e.mu.Lock()
		due := time.Since(e.lastStep) >= time.Second
		if due {
			e.lastStep = time.Now()
		}
		e.mu.Unlock()
		if !due {
			continue
		}
		e.step()
	}
}

// fetchPositions 拉取 v3 持仓并转换为活跃持仓
func (e *TSEngine) fetchPositions() ([]*TSPosition, error) {
	arr, err := e.cli.PositionRiskV3()
	if err != nil {
		return nil, err
	}
	var out []*TSPosition
	for i := range arr {
		p := &arr[i]
		amt := p.Amt()
		if amt == 0 {
			continue
		}
		ps := p.PositionSide
		if ps != "LONG" && ps != "SHORT" {
			ps = "BOTH" // 单向持仓模式
		}
		lev, _ := strconv.ParseFloat(p.Leverage, 64)
		mark, _ := strconv.ParseFloat(p.MarkPrice, 64)
		unreal, _ := strconv.ParseFloat(p.UnRealizedProfit, 64)
		out = append(out, &TSPosition{
			Symbol:           p.Symbol,
			PositionSide:     ps,
			Side:             sign(amt),
			Amt:              math.Abs(amt),
			Entry:            p.Entry(),
			MarkPrice:        mark,
			UnRealizedProfit: unreal,
			Leverage:         lev,
		})
	}
	return out, nil
}

// tsKey 缓存键
func tsKey(symbol, positionSide string) string {
	return symbol + "_" + positionSide
}

// dropSymbolCache 清掉该币种全部缓存键（对冲模式下同币可能有两方向）
func (e *TSEngine) dropSymbolCache(symbol string) {
	prefix := symbol + "_"
	for k := range e.cache {
		if strings.HasPrefix(k, prefix) {
			delete(e.cache, k)
		}
	}
}

// step 单次检测
func (e *TSEngine) step() {
	positions, err := e.fetchPositions()
	if err != nil {
		e.logf("[移动止盈] 获取持仓失败: %v", err)
		return
	}

	// 新仓位或定期审计时查询 Algo 单。查询失败时不盲目补单，避免因网络瞬断造成重复条件单。
	e.mu.Lock()
	auditDue := time.Since(e.lastAudit) >= 15*time.Second
	if auditDue {
		e.lastAudit = time.Now()
	}
	querySymbols := map[string]bool{}
	for _, p := range positions {
		key := tsKey(p.Symbol, p.PositionSide)
		if auditDue || func() bool { _, ok := e.cache[key]; return !ok }() {
			querySymbols[p.Symbol] = true
		}
	}
	e.mu.Unlock()

	snapshots := map[string][]AlgoOrder{}
	queryFailed := map[string]bool{}
	for symbol := range querySymbols {
		orders, err := e.cli.OpenAlgoOrders(symbol)
		if err != nil {
			e.logf("[移动止盈] 查询 %s Algo 单失败，本轮跳过补单: %v", symbol, err)
			queryFailed[symbol] = true
			continue
		}
		snapshots[symbol] = orders
	}

	e.mu.Lock()
	defer e.mu.Unlock()

	activeKeys := map[string]bool{}
	for _, p := range positions {
		key := tsKey(p.Symbol, p.PositionSide)
		activeKeys[key] = true
		if orders, ok := snapshots[p.Symbol]; ok {
			e.reconcileAlgoCache(p, key, orders)
		}

		cached, exists := e.cache[key]

		if !exists {
			if queryFailed[p.Symbol] {
				continue
			}
			// 下单失败冷却检查
			if t, ok := e.cooldown[key]; ok && time.Since(t) < 10*time.Second {
				continue
			}
			e.logf("[移动止盈] 🆕 新仓位 %s %s | 均价 %s | 数量 %s",
				p.Symbol, posSideName(p), FmtPrice(p.Entry, e.filts[p.Symbol]), FmtQty(p.Amt, e.filts[p.Symbol]))
			e.placeMissing(p, key)
		} else if math.Abs(p.Amt-cached.PositionAmt) > 1e-9 ||
			(cached.EntryPrice > 0 && p.Entry > 0 && math.Abs(p.Entry-cached.EntryPrice)/cached.EntryPrice > 0.0002) {
			// 数量或均价变化 → 只撤本程序的旧单并重挂
			e.logf("[移动止盈] 🔄 仓位变化 %s %s | 数量 %s -> %s",
				p.Symbol, posSideName(p), FmtQty(cached.PositionAmt, e.filts[p.Symbol]), FmtQty(p.Amt, e.filts[p.Symbol]))
			e.cancelCachedAlgos(cached, p.Symbol)
			e.dropSymbolCache(p.Symbol)
			if t, ok := e.cooldown[key]; ok && time.Since(t) < 10*time.Second {
				continue
			}
			e.placeMissing(p, key)
		} else if cached.TrailingAlgoID == 0 || cached.StopAlgoID == 0 {
			// 数量未变但单不齐（此前部分失败）→ 冷却后补缺
			if t, ok := e.cooldown[key]; ok && time.Since(t) < 10*time.Second {
				continue
			}
			e.placeMissing(p, key)
		}
	}

	// 清理已关闭仓位的缓存
	for key := range e.cache {
		if !activeKeys[key] {
			var symbol string
			for i := len(key) - 1; i >= 0; i-- {
				if key[i] == '_' {
					symbol = key[:i]
					break
				}
			}
			if symbol != "" {
				// 关闭仓位时只撤该持仓对应的两张本程序订单。
				e.cancelCachedAlgos(e.cache[key], symbol)
				delete(e.cache, key)
				delete(e.cooldown, key)
			}
			e.logf("[移动止盈] 📤 仓位关闭，已清理 %s", key)
		}
	}

	e.pushRowsLocked(positions)
}

func isOwnedAlgo(clientID, prefix string) bool {
	return strings.HasPrefix(clientID, prefix)
}

func algoMatchesPosition(o AlgoOrder, p *TSPosition) bool {
	if o.Symbol != "" && o.Symbol != p.Symbol {
		return false
	}
	if o.Side != "" && ((p.Side == 1 && o.Side != "SELL") || (p.Side == -1 && o.Side != "BUY")) {
		return false
	}
	return o.PositionSide == "" || o.PositionSide == p.PositionSide
}

// reconcileAlgoCache 从交易所快照恢复/校验本程序的两张条件单。
func (e *TSEngine) reconcileAlgoCache(p *TSPosition, key string, orders []AlgoOrder) {
	c, ok := e.cache[key]
	if !ok {
		c = &TSCache{}
		e.cache[key] = c
	}
	c.PositionAmt = p.Amt
	c.EntryPrice = p.Entry
	for _, o := range orders {
		if o.AlgoStatus != "" && o.AlgoStatus != "NEW" {
			continue
		}
		if o.OrderType == "TRAILING_STOP_MARKET" && isOwnedAlgo(o.ClientAlgoID, tsTPPrefix) && algoMatchesPosition(o, p) {
			c.TrailingAlgoID = o.AlgoID
			c.ActPriceStr = o.ActivatePrice
			c.CbRateStr = o.CallbackRate
		}
		if o.OrderType == "STOP_MARKET" && isOwnedAlgo(o.ClientAlgoID, tsSLPrefix) && algoMatchesPosition(o, p) {
			c.StopAlgoID = o.AlgoID
			c.StopPriceStr = o.TriggerPrice
		}
	}
	// 快照是成功获取的，缺失的本程序订单应当被视为需要补挂。
	if c.TrailingAlgoID > 0 {
		found := false
		for _, o := range orders {
			if o.AlgoID == c.TrailingAlgoID {
				found = true
				break
			}
		}
		if !found {
			c.TrailingAlgoID = 0
			c.ActPriceStr = ""
			c.CbRateStr = ""
		}
	}
	if c.StopAlgoID > 0 {
		found := false
		for _, o := range orders {
			if o.AlgoID == c.StopAlgoID {
				found = true
				break
			}
		}
		if !found {
			c.StopAlgoID = 0
			c.StopPriceStr = ""
		}
	}
}

func (e *TSEngine) cancelCachedAlgos(c *TSCache, symbol string) {
	if c == nil {
		return
	}
	ids := []int64{c.TrailingAlgoID, c.StopAlgoID}
	seen := map[int64]bool{}
	for _, id := range ids {
		if id <= 0 || seen[id] {
			continue
		}
		seen[id] = true
		if err := e.cli.CancelAlgoOrder(symbol, id); err != nil {
			e.logf("[移动止盈] ⚠️ 撤销本程序 Algo 单#%d失败 %s: %v", id, symbol, err)
		}
	}
}

// placeMissing 补挂缺失的条件单：新仓位两个都缺；此前部分失败只补缺的那张，
// 避免重试时把已成功的单重复挂一遍
func (e *TSEngine) placeMissing(p *TSPosition, key string) {
	c, ok := e.cache[key]
	if !ok {
		c = &TSCache{PositionAmt: p.Amt, EntryPrice: p.Entry}
		e.cache[key] = c
	}
	if c.TrailingAlgoID == 0 {
		id, actPrice, cbRate, err := e.placeTrailing(p)
		if err != nil {
			e.logf("[移动止盈] ❌ 移动止盈失败 %s: %v", p.Symbol, err)
		} else {
			c.TrailingAlgoID = id
			c.ActPriceStr = actPrice
			c.CbRateStr = cbRate
			e.logf("[移动止盈] ✅ %s %s 移动止盈已挂: 激活 %s 回调 %s%% (Algo#%d)",
				p.Symbol, posSideName(p), actPrice, cbRate, id)
		}
	}
	if c.StopAlgoID == 0 {
		id, stopPrice, err := e.placeStopLoss(p)
		if err != nil {
			e.logf("[移动止盈] ❌ 止损失败 %s: %v", p.Symbol, err)
		} else {
			c.StopAlgoID = id
			c.StopPriceStr = stopPrice
			e.logf("[移动止盈] ✅ %s %s 止损已挂: 触发 %s (Algo#%d)",
				p.Symbol, posSideName(p), stopPrice, id)
		}
	}
	c.PositionAmt = p.Amt
	c.EntryPrice = p.Entry
	if c.TrailingAlgoID > 0 && c.StopAlgoID > 0 {
		delete(e.cooldown, key)
	} else {
		e.cooldown[key] = time.Now()
	}
}

// tsParams 取该币的激活%/回调%（BTC/ETH 固定，其他用配置）
func (e *TSEngine) tsParams(symbol string) (actPct, cbRate float64) {
	if e.isFixedSymbol(symbol) {
		return e.cfg.BTCETHActivate, e.cfg.BTCETHCallback
	}
	return e.cfg.TSActivate, e.cfg.TSCallback
}

func (e *TSEngine) isFixedSymbol(symbol string) bool {
	for _, s := range e.cfg.TSFixedSymbols {
		if strings.EqualFold(s, symbol) {
			return true
		}
	}
	return false
}

// placeTrailing 下移动止盈算法条件单（含 -2021 立即触发重试）
func (e *TSEngine) placeTrailing(p *TSPosition) (algoID int64, actPriceStr, cbRateStr string, err error) {
	f := e.filts[p.Symbol]
	actPct, cbRate := e.tsParams(p.Symbol)
	cbRateStr = fmtByPrec(cbRate, 1)

	side := "SELL"
	activate := p.Entry * (1 + actPct/100)
	if p.Side == -1 {
		side = "BUY"
		activate = p.Entry * (1 - actPct/100)
	}
	actPriceStr = FmtPrice(activate, f)
	qty := FmtQty(p.Amt, f)

	ao, err := e.cli.PlaceAlgoTrailing(p.Symbol, side, p.PositionSide, qty, actPriceStr, cbRateStr)
	if err != nil {
		var ae *APIError
		if errors.As(err, &ae) && ae.Code == -2021 {
			// 当前价格已超激活价 → 按标记价格重算后重试
			mark := p.MarkPrice
			if mark <= 0 {
				e.logf("[移动止盈] ⚠️ %s 立即触发(-2021)且无标记价格", p.Symbol)
				return 0, "", "", err
			}
			if p.Side == 1 {
				activate = mark * (1 + actPct/100)
			} else {
				activate = mark * (1 - actPct/100)
			}
			actPriceStr = FmtPrice(activate, f)
			e.logf("[移动止盈] 🔄 %s 激活价按最新价 %s 重算为 %s", p.Symbol, FmtPrice(mark, f), actPriceStr)
			ao, err = e.cli.PlaceAlgoTrailing(p.Symbol, side, p.PositionSide, qty, actPriceStr, cbRateStr)
			if err != nil {
				return 0, "", "", err
			}
		} else {
			return 0, "", "", err
		}
	}
	return ao.AlgoID, actPriceStr, cbRateStr, nil
}

// placeStopLoss 下止损条件单（触发后全平仓）
func (e *TSEngine) placeStopLoss(p *TSPosition) (algoID int64, stopPriceStr string, err error) {
	f := e.filts[p.Symbol]
	lossPct := e.cfg.TSStopLoss
	if e.isFixedSymbol(p.Symbol) {
		lossPct = e.cfg.BTCETHStopLoss
	}
	side := "SELL"
	stop := p.Entry * (1 - lossPct/100)
	if p.Side == -1 {
		side = "BUY"
		stop = p.Entry * (1 + lossPct/100)
	}
	stopPriceStr = FmtPrice(stop, f)
	ao, err := e.cli.PlaceAlgoStopMarket(p.Symbol, side, p.PositionSide, stopPriceStr)
	if err != nil {
		return 0, "", err
	}
	return ao.AlgoID, stopPriceStr, nil
}

// pushRowsLocked 生成 UI 行（需已持锁）
func (e *TSEngine) pushRowsLocked(positions []*TSPosition) {
	if e.rowsF == nil {
		return
	}
	sorted := make([]*TSPosition, len(positions))
	copy(sorted, positions)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i].Symbol < sorted[j].Symbol })

	rows := make([]*TSRowDisplay, 0, len(sorted))
	for _, p := range sorted {
		f := e.filts[p.Symbol]
		key := tsKey(p.Symbol, p.PositionSide)
		actPct, cb := e.tsParams(p.Symbol)
		lossPct := e.cfg.TSStopLoss
		if e.isFixedSymbol(p.Symbol) {
			lossPct = e.cfg.BTCETHStopLoss
		}

		r := &TSRowDisplay{
			Symbol:    p.Symbol,
			Side:      posSideName(p),
			Qty:       FmtQty(p.Amt, f),
			Entry:     FmtPrice(p.Entry, f),
			Price:     FmtPrice(p.MarkPrice, f),
			ActPrice:  "—",
			CbRate:    "—",
			StopPrice: "—",
			Status:    "未挂单",
		}
		if p.MarkPrice > 0 && p.Entry > 0 {
			r.Pnl = fmt.Sprintf("%+.2f%%", (p.MarkPrice-p.Entry)/p.Entry*float64(p.Side)*100)
		} else {
			r.Pnl = "—"
		}
		if c, ok := e.cache[key]; ok {
			// 优先展示实际挂单价（-2021 重试后可能与公式值不同）
			if c.ActPriceStr != "" {
				r.ActPrice = c.ActPriceStr
			} else if p.Side == 1 {
				r.ActPrice = FmtPrice(p.Entry*(1+actPct/100), f)
			} else {
				r.ActPrice = FmtPrice(p.Entry*(1-actPct/100), f)
			}
			if c.StopPriceStr != "" {
				r.StopPrice = c.StopPriceStr
			} else if p.Side == 1 {
				r.StopPrice = FmtPrice(p.Entry*(1-lossPct/100), f)
			} else {
				r.StopPrice = FmtPrice(p.Entry*(1+lossPct/100), f)
			}
			if c.CbRateStr != "" {
				r.CbRate = c.CbRateStr + "%"
			} else {
				r.CbRate = fmt.Sprintf("%.1f%%", cb)
			}
			if c.TrailingAlgoID > 0 && c.StopAlgoID > 0 {
				r.Status = fmt.Sprintf("已挂单(止盈#%d 止损#%d)", c.TrailingAlgoID, c.StopAlgoID)
			} else if c.TrailingAlgoID > 0 {
				r.Status = fmt.Sprintf("仅止盈(止损待补#%d)", c.TrailingAlgoID)
			} else if c.StopAlgoID > 0 {
				r.Status = fmt.Sprintf("仅止损(止盈待补#%d)", c.StopAlgoID)
			} else {
				r.Status = "待挂单"
			}
		}
		rows = append(rows, r)
	}
	go e.rowsF(rows)
}

func posSideName(p *TSPosition) string {
	if p.PositionSide == "LONG" || p.Side == 1 {
		return "多"
	}
	return "空"
}
