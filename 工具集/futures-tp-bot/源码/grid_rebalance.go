package main

import (
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"time"
)

// gridPendingOrder 是一张预挂的 GTC 限价单。一个 group 由“加一边+减另一边”两张单组成。
type gridPendingOrder struct {
	OrderID                int64
	ClientOrderID          string
	Group                  int
	Kind                   string
	Side                   string
	PositionSide           string
	Qty                    float64
	Price                  float64
	PlacementAttemptFailed bool
}

type gridRebalancePair struct {
	Orders []*gridPendingOrder
}

// gridInitialPair 记录初始多空两张 GTC 限价单。两张单必须先全部挂出，
// 再等待完整成交；不能像旧实现一样等待开多成交后才提交开空。
type gridInitialPair struct {
	Orders    []*gridPendingOrder
	Qty       float64
	StartedAt int64
}

type gridInitialObservation struct {
	Pending *gridPendingOrder
	Order   *Order
	Filled  float64
	Status  string
	Final   bool
}

// gridPlacementSpec 描述一张需要同时提交的 GTC 限价单。订单请求在
// 独立 goroutine 中发出，但所有结果仍由调用方按 spec 顺序收集，避免
// 在并发请求中直接写共享的 pending slice。
type gridPlacementSpec struct {
	Group        int
	Kind         string
	Side         string
	PositionSide string
	Qty          float64
	Price        float64
}

type gridPlacementResult struct {
	Index   int
	Pending *gridPendingOrder
	Err     error
}

const (
	gridRebalanceDown = 0
	gridRebalanceUp   = 1
)

// gridRebalanceStepQty 以基础单量的配置比例计算每次“补一点/减一点”的数量。
// 这使每步大小可通过 config.json 调整，而不是藏在代码里。
func gridRebalanceStepQty(cfg gridSimConfig, price float64) float64 {
	fraction := cfg.RebalanceFraction
	if fraction <= 0 {
		fraction = 0.25
	}
	return simQty(cfg, price) * fraction
}

func gridRebalanceAllowed(longQty, shortQty, step float64, down bool, maxRatio float64) bool {
	if step <= 0 || longQty <= 0 || shortQty <= 0 {
		return false
	}
	longAfter, shortAfter := longQty, shortQty
	if down {
		longAfter += step
		shortAfter -= step
	} else {
		longAfter -= step
		shortAfter += step
	}
	if longAfter <= 0 || shortAfter <= 0 {
		return false
	}
	if maxRatio <= 0 {
		return true
	}
	return longAfter/shortAfter <= maxRatio+1e-9 && shortAfter/longAfter <= maxRatio+1e-9
}

// applyGridRebalanceLeg 把交易所实际成交的一条腿写入周期状态。
// 减仓产生的已实现盈亏会保留在周期里，随后与剩余仓位的未实现盈亏合并判断。
func applyGridRebalanceLeg(c *gridCycle, kind string, qty, price, openFeePct, closeFeePct float64) bool {
	if c == nil || qty <= 0 || price <= 0 {
		return false
	}
	switch kind {
	case "addLong":
		c.LongEntry = weighted(c.LongEntry, c.LongQty, price, qty)
		c.LongQty += qty
		c.LongAdds++
		c.Fees += simFee(price, qty, openFeePct)
	case "addShort":
		c.ShortEntry = weighted(c.ShortEntry, c.ShortQty, price, qty)
		c.ShortQty += qty
		c.ShortAdds++
		c.Fees += simFee(price, qty, openFeePct)
	case "reduceLong":
		if qty > c.LongQty+1e-9 {
			return false
		}
		c.RealizedPnl += qty * (price - c.LongEntry)
		c.LongQty -= qty
		c.Fees += simFee(price, qty, closeFeePct)
	case "reduceShort":
		if qty > c.ShortQty+1e-9 {
			return false
		}
		c.RealizedPnl += qty * (c.ShortEntry - price)
		c.ShortQty -= qty
		c.Fees += simFee(price, qty, closeFeePct)
	default:
		return false
	}
	if c.LongQty < 1e-12 {
		c.LongQty = 0
	}
	if c.ShortQty < 1e-12 {
		c.ShortQty = 0
	}
	return true
}

func applyGridRebalancePair(c *gridCycle, down bool, level, addPrice, reducePrice, qty, openFeePct, closeFeePct float64) bool {
	return applyGridRebalancePairWithRatio(c, down, level, addPrice, reducePrice, qty, openFeePct, closeFeePct, 0)
}

func applyGridRebalancePairWithRatio(c *gridCycle, down bool, level, addPrice, reducePrice, qty, openFeePct, closeFeePct, maxRatio float64) bool {
	if c == nil || qty <= 0 || !gridRebalanceAllowed(c.LongQty, c.ShortQty, qty, down, maxRatio) {
		return false
	}
	addKind, reduceKind := "addLong", "reduceShort"
	if !down {
		addKind, reduceKind = "addShort", "reduceLong"
	}
	// 两条腿必须作为一个记账事务提交。虽然上面的仓量检查已经
	// 覆盖正常路径，但实盘对账可能遇到旧状态、手动改仓或异常数量；
	// 如果第二条腿失败，不能留下“只加未减”的内存状态再走保护流程。
	before := *c
	if !applyGridRebalanceLeg(c, addKind, qty, addPrice, openFeePct, closeFeePct) {
		return false
	}
	if !applyGridRebalanceLeg(c, reduceKind, qty, reducePrice, openFeePct, closeFeePct) {
		*c = before
		return false
	}
	if down {
		c.DownAdds++
	} else {
		c.UpAdds++
	}
	// 真实订单口径：一对再平衡包含一张加仓单和一张减仓单，计 2 单。
	c.Fills += 2
	c.RebalanceSteps++
	c.Anchor = level
	return true
}

// simRebalanceSegment 按实盘预挂限价模型处理一段价格路径。实盘每次只在
// 当前锚点上下预挂一组，再平衡成交后会撤掉另一组并等待下一次轮询重挂；
// 因此一段价格路径最多模拟一组配对成交；runGridRangePath 还会按配置
// 限制同一根 1m K 线的总配对数，避免把未真实存在的多层限价单当成已成交，
// 夸大历史收益。
func simRebalanceSegment(c *gridCycle, from, to float64, cfg gridSimConfig) {
	if c == nil || c.AddsFrozen || c.Fills >= gridAdditionLimit(cfg) || c.Anchor <= 0 {
		return
	}
	if cfg.MaxRebalancesPerBar > 0 {
		if c.lastRebalanceBar != cfg.RebalanceBarID {
			c.lastRebalanceBar = cfg.RebalanceBarID
			c.rebalancesInBar = 0
		}
		if c.rebalancesInBar >= cfg.MaxRebalancesPerBar {
			return
		}
	}
	if c.Fills+2 > gridAdditionLimit(cfg) {
		return
	}
	down := to < from
	if to == from {
		return
	}
	level := c.Anchor * (1 + cfg.SpacingPct/100)
	if down {
		level = c.Anchor * (1 - cfg.SpacingPct/100)
		if to > level || from <= level {
			return
		}
	} else {
		if to < level || from >= level {
			return
		}
	}
	qty := gridRebalanceStepQty(cfg, level)
	if !gridRebalanceAllowed(c.LongQty, c.ShortQty, qty, down, cfg.MaxSideRatio) {
		c.AddsFrozen = true
		return
	}
	if !applyGridRebalancePair(c, down, level, level, level, qty, cfg.OpenFeePct, cfg.CloseFeePct) {
		c.AddsFrozen = true
		return
	}
	if cfg.MaxRebalancesPerBar > 0 {
		c.rebalancesInBar++
	}
	// 在每个真实的配对成交点检查盈利，不能因为一根大K线跨过检查点而多做
	// 未经检查的补仓。simExit 会在当前K线段返回后完成平仓。
	pnl := simNet(c, level, cfg, true)
	if gridNetPositive(c, pnl) {
		// 再平衡按“价差转正即收割”执行；不能在同一根K线里
		// 继续成交下一对订单，把刚刚形成的净盈利重新暴露给单边行情。
		c.AddsFrozen = true
		return
	}
	if cfg.PreferredFills >= 2 && !c.PreferredCheckReached && c.Fills >= cfg.PreferredFills {
		c.PreferredCheckReached = true
		c.PreferredCheckPositive = gridNetPositive(c, pnl)
		if c.PreferredCheckPositive {
			c.AddsFrozen = true
			return
		}
		if cfg.RequireProfitByPreferred {
			// 用户要求“多空合计到第6单必须转正”。未转正时
			// 不再增加单边敞口，只等待价格回归、止损或超时收口。
			c.AddsFrozen = true
			return
		}
	}
	if pnl >= c.InitialNotional*cfg.TargetPct/100 {
		c.AddsFrozen = true
		return
	}
	if pnl <= -c.InitialNotional*cfg.MaxLossPct/100 {
		c.AddsFrozen = true
		return
	}
	if c.Fills >= gridAdditionLimit(cfg) {
		c.ProfitCheckReached = true
		c.ProfitCheckPositive = gridNetPositive(c, pnl)
		c.AddsFrozen = true
		return
	}
}

func (e *GridEngine) placeGridPending(spec gridPlacementSpec, prefix string) (*gridPendingOrder, error) {
	clientOrderID := prefix + strconv.FormatInt(time.Now().UnixNano(), 36)
	pending := &gridPendingOrder{
		ClientOrderID: clientOrderID,
		Group:         spec.Group,
		Kind:          spec.Kind,
		Side:          spec.Side,
		PositionSide:  spec.PositionSide,
		Qty:           spec.Qty,
		Price:         spec.Price,
	}
	o, err := e.cli.PlaceGridLimitWithClientOrderID(e.cfg.GridSymbol, spec.Side, e.formatQty(spec.Qty), FmtPrice(spec.Price, e.filters), clientOrderID, true, spec.PositionSide)
	if err != nil {
		// POST 超时或返回错误不代表交易所一定没有接受订单；保留客户端
		// 订单号，由后续对账流程确认、撤销或保护性平仓。
		pending.PlacementAttemptFailed = true
		return pending, err
	}
	if o == nil {
		return pending, fmt.Errorf("%s订单返回为空", spec.Kind)
	}
	pending.OrderID = o.OrderID
	return pending, nil
}

// placeGridPendingPair 同时提交一个再平衡配对的两条腿，并按输入顺序
// 返回结果。这样“加仓 + 减仓”之间不再人为等待一整次 HTTP 往返；若任意
// 一条提交失败，调用方会把成功、失败和可能已成交的订单一起对账。
func (e *GridEngine) placeGridPendingPair(specs []gridPlacementSpec, prefix string) ([]*gridPendingOrder, []string) {
	if len(specs) == 0 {
		return nil, nil
	}
	results := make(chan gridPlacementResult, len(specs))
	for index, spec := range specs {
		go func(index int, spec gridPlacementSpec) {
			pending, err := e.placeGridPending(spec, prefix)
			results <- gridPlacementResult{Index: index, Pending: pending, Err: err}
		}(index, spec)
	}
	pending := make([]*gridPendingOrder, len(specs))
	errors := make([]string, 0, len(specs))
	for range specs {
		result := <-results
		pending[result.Index] = result.Pending
		if result.Err != nil {
			errors = append(errors, fmt.Sprintf("%s：%v", specs[result.Index].Kind, result.Err))
		}
	}
	orders := make([]*gridPendingOrder, 0, len(pending))
	for _, item := range pending {
		if item != nil {
			orders = append(orders, item)
		}
	}
	return orders, errors
}

func (e *GridEngine) rebalanceStepQty(price float64) float64 {
	if e == nil || e.cfg == nil || price <= 0 {
		return 0
	}
	qty := e.orderQty(price) * e.cfg.GridRebalanceFraction
	return e.roundQty(qty)
}

// placeInitialHedgePair 先把开多、开空两张 GTC 限价单都提交出去，
// 不在中间等待任意一张成交。返回的订单状态由后续轮询统一对账，
// 这样初始建仓也遵守“成对成交，否则保护性撤销/平仓”的规则。
func (e *GridEngine) placeInitialHedgePair(qty, price float64) (*gridInitialPair, error) {
	pair := &gridInitialPair{Qty: qty, StartedAt: time.Now().UnixMilli()}
	if e == nil || e.cli == nil || e.cfg == nil {
		return pair, fmt.Errorf("初始双边订单缺少交易客户端或配置")
	}
	price = e.roundPrice(price)
	if qty <= 0 || price <= 0 || e.formatQty(qty) == "0" {
		return pair, fmt.Errorf("初始双边订单数量或价格无效")
	}
	orders, placementErrors := e.placeGridPendingPair([]gridPlacementSpec{
		{Kind: "initialLong", Side: "BUY", PositionSide: "LONG", Qty: qty, Price: price},
		{Kind: "initialShort", Side: "SELL", PositionSide: "SHORT", Qty: qty, Price: price},
	}, "gridInit")
	pair.Orders = orders
	if len(placementErrors) > 0 {
		return pair, fmt.Errorf("初始双边限价提交失败：%s", strings.Join(placementErrors, "；"))
	}
	return pair, nil
}

func (e *GridEngine) observeInitialPair(pair *gridInitialPair) ([]gridInitialObservation, error) {
	if pair == nil {
		return nil, nil
	}
	observed := make([]gridInitialObservation, 0, len(pair.Orders))
	for _, pending := range pair.Orders {
		latest, err := e.getPendingOrder(pending)
		if err != nil {
			if pending.PlacementAttemptFailed && gridUnknownOrderError(err) {
				latest = &Order{OrderID: pending.OrderID, ClientOrderID: pending.ClientOrderID, Status: "CANCELED"}
			} else {
				return nil, fmt.Errorf("读取初始%s订单状态失败：%w", pending.Kind, err)
			}
		}
		status := strings.ToUpper(strings.TrimSpace(latest.Status))
		filled := orderExecutedQty(latest)
		if filled <= 0 && status == "FILLED" && strings.TrimSpace(latest.ExecutedQty) == "" {
			filled = pending.Qty
		}
		final := status == "FILLED" || status == "CANCELED" || status == "EXPIRED" || status == "REJECTED"
		observed = append(observed, gridInitialObservation{Pending: pending, Order: latest, Filled: filled, Status: status, Final: final})
	}
	return observed, nil
}

func (e *GridEngine) initialQuantityTolerance(qty float64) float64 {
	tolerance := math.Max(1e-9, qty*1e-6)
	if e != nil && e.filters != nil {
		if step, _ := strconv.ParseFloat(e.filters.StepSize, 64); step > 0 {
			tolerance = math.Max(tolerance, step/2)
		}
	}
	return tolerance
}

// applyInitialObservations 把两张初始订单的真实成交量和均价写入周期。
// 失败场景也必须记账，之后保护性平仓才能只平实际成交的数量。
func (e *GridEngine) applyInitialObservations(c *gridCycle, observed []gridInitialObservation) {
	if c == nil {
		return
	}
	c.LongQty, c.ShortQty = 0, 0
	c.LongEntry, c.ShortEntry = 0, 0
	c.Fees, c.RealizedPnl, c.Fills = 0, 0, 0
	for _, item := range observed {
		if item.Filled <= 0 {
			continue
		}
		fillPrice := parseOrderPrice(item.Order, item.Pending.Price)
		if fillPrice <= 0 {
			continue
		}
		if item.Pending.Kind == "initialLong" {
			c.LongQty = item.Filled
			c.LongEntry = fillPrice
		} else if item.Pending.Kind == "initialShort" {
			c.ShortQty = item.Filled
			c.ShortEntry = fillPrice
		}
		c.Fees += simFee(fillPrice, item.Filled, e.cfg.GridOpenFeePct)
	}
	c.InitialNotional = c.LongQty*c.LongEntry + c.ShortQty*c.ShortEntry
}

func (e *GridEngine) failInitialPair(observed []gridInitialObservation, reason string) error {
	if e == nil {
		return fmt.Errorf("初始双边失败：%s", reason)
	}
	if e.initialPending != nil {
		e.cancelPending(e.initialPending.Orders)
		e.initialPending = nil
	}
	c := e.cycle
	if c == nil {
		e.setStatus("初始双边未完整成交")
		return fmt.Errorf("%s", reason)
	}
	e.applyInitialObservations(c, observed)
	if c.LongQty > 0 || c.ShortQty > 0 {
		price := e.price
		if price <= 0 {
			price = c.Base
		}
		if err := e.closeCycle(c, price, gridCloseStop); err != nil {
			e.setStatus("初始双边未完整成交，保护性平仓失败")
			return fmt.Errorf("%s；保护性双边平仓失败：%w", reason, err)
		}
	} else {
		e.cycle = nil
		e.setStatus("初始双边未完整成交，已取消")
	}
	return fmt.Errorf("%s", reason)
}

// protectInitialFromAccount 是订单状态接口连续失败时的最后一道兜底：
// 直接读取账户真实仓位，再按真实多空数量保护性平仓，避免把未知成交
// 当成“没有成交”而留下裸仓。
func (e *GridEngine) protectInitialFromAccount(c *gridCycle) error {
	if e == nil || e.cli == nil || c == nil {
		return fmt.Errorf("无法读取初始双边真实仓位")
	}
	positions, err := e.cli.PositionRiskAll()
	if err != nil {
		return fmt.Errorf("读取初始双边真实仓位失败：%w", err)
	}
	c.LongQty, c.ShortQty = 0, 0
	c.LongEntry, c.ShortEntry = 0, 0
	for i := range positions {
		p := &positions[i]
		if !strings.EqualFold(p.Symbol, e.cfg.GridSymbol) {
			continue
		}
		qty := math.Abs(p.Amt())
		if qty <= 0 {
			continue
		}
		switch strings.ToUpper(strings.TrimSpace(p.PositionSide)) {
		case "LONG":
			c.LongQty, c.LongEntry = qty, p.Entry()
		case "SHORT":
			c.ShortQty, c.ShortEntry = qty, p.Entry()
		}
	}
	if c.LongQty <= 0 && c.ShortQty <= 0 {
		e.cycle = nil
		e.setStatus("初始订单状态不可确认，账户当前无该币持仓")
		return nil
	}
	price := e.price
	if price <= 0 {
		price = c.Base
	}
	if err := e.closeCycle(c, price, gridCloseStop); err != nil {
		return err
	}
	return nil
}

// reconcileInitialPair 只有两张订单都完整 FILLED 且数量匹配时才让周期进入
// 正常状态；任何撤单、超时或数量不一致都撤掉另一边并保护性平仓。
func (e *GridEngine) reconcileInitialPair() (bool, error) {
	pair := e.initialPending
	if pair == nil {
		return true, nil
	}
	observed, err := e.observeInitialPair(pair)
	if err != nil {
		e.cancelPending(pair.Orders)
		return false, err
	}
	var longItem, shortItem *gridInitialObservation
	for i := range observed {
		item := &observed[i]
		switch item.Pending.Kind {
		case "initialLong":
			longItem = item
		case "initialShort":
			shortItem = item
		}
	}
	if longItem == nil || shortItem == nil {
		return false, e.failInitialPair(observed, "初始多空订单记录不完整")
	}
	if longItem.Status == "FILLED" && shortItem.Status == "FILLED" && longItem.Filled > 0 && shortItem.Filled > 0 && math.Abs(longItem.Filled-shortItem.Filled) <= e.initialQuantityTolerance(pair.Qty) {
		e.applyInitialObservations(e.cycle, observed)
		e.cycle.Fills = 2
		e.initialPending = nil
		e.lastInternalRebalance = time.Now()
		e.setStatus("初始多空已完整成交，准备预挂再平衡")
		e.logf("[单币网格] %s 初始多空同时成交：多/空数量 %s，成交价 %s / %s", e.cfg.GridSymbol, e.formatQty(math.Min(longItem.Filled, shortItem.Filled)), FmtPrice(e.cycle.LongEntry, e.filters), FmtPrice(e.cycle.ShortEntry, e.filters))
		return true, nil
	}
	for _, item := range observed {
		if item.Final && item.Status != "FILLED" {
			return false, e.failInitialPair(observed, fmt.Sprintf("初始%s订单已%s，未形成完整双边仓", item.Pending.Kind, item.Status))
		}
	}
	if pair.StartedAt <= 0 {
		pair.StartedAt = time.Now().UnixMilli()
	}
	if time.Now().UnixMilli()-pair.StartedAt >= int64(e.cfg.GridInitialFillTimeoutSecs)*1000 {
		return false, e.failInitialPair(observed, fmt.Sprintf("初始多空订单超过%d秒仍未完整成交", e.cfg.GridInitialFillTimeoutSecs))
	}
	e.setStatus("等待初始多空同时成交")
	return false, nil
}

// abortInitialPair 用于停止引擎时清理尚未完成的初始双边单，避免退出 GUI
// 后仍有一张 GTC 单留在交易所。
func (e *GridEngine) abortInitialPair() error {
	if e == nil || e.initialPending == nil {
		return nil
	}
	observed, err := e.observeInitialPair(e.initialPending)
	if err != nil {
		e.cancelPending(e.initialPending.Orders)
		e.initialPending = nil
		if protectErr := e.protectInitialFromAccount(e.cycle); protectErr != nil {
			return fmt.Errorf("%v；%v", err, protectErr)
		}
		return err
	}
	return e.failInitialPair(observed, "网格停止时初始双边尚未完整成交")
}

func (e *GridEngine) placeRebalancePair(c *gridCycle) error {
	if e == nil || e.cli == nil || c == nil {
		return fmt.Errorf("再平衡周期或客户端为空")
	}
	remainingPairs := (e.gridAdditionLimit() - c.Fills) / 2
	if remainingPairs < 1 || c.AddsFrozen {
		return nil
	}
	anchor := c.Anchor
	if anchor <= 0 {
		anchor = c.Base
	}
	spacing := e.cfg.GridSpacingPct / 100
	downLevel := e.roundPrice(anchor * (1 - spacing))
	upLevel := e.roundPrice(anchor * (1 + spacing))
	orders := make([]*gridPendingOrder, 0, 4)
	downQty := e.rebalanceStepQty(downLevel)
	upQty := e.rebalanceStepQty(upLevel)
	// 只预挂仍在当前价前方的层。若价格已经越过下一层，再挂 BUY/SELL
	// 会变成可立即成交的追价单，和历史模型的“提前挂限价”不是同一件事；
	// 此时宁可只保留反向回归的一侧，避免单边行情中连续追仓。
	current := e.price
	canPlaceDown := current <= 0 || current > downLevel
	canPlaceUp := current <= 0 || current < upLevel
	// 一个再平衡配对占用两张订单。若本轮只剩一组容量，不能同时
	// 预挂上下两组，否则快速行情可能在同一次轮询前把两组都成交，
	// 让实际成交单数超过配置上限。此时优先选择当前价格运动方向
	// 上更接近的那一侧；价格在锚点时默认选择下方，避免无方向时
	// 随机同时暴露两组风险。
	if remainingPairs == 1 && canPlaceDown && canPlaceUp {
		if current > anchor {
			canPlaceDown = false
		} else {
			canPlaceUp = false
		}
	}
	recoverPlacementFailure := func(label string, placementErrors []string) error {
		// 下单接口失败不等于交易所一定没有接受上一张订单。所有已提交
		// 的成功/失败请求都进入同一套状态对账流程，先确认实际成交量，
		// 再冻结或保护性平仓，不能只清理内存订单。
		if len(orders) > 0 {
			e.rebalancePending = &gridRebalancePair{Orders: append([]*gridPendingOrder(nil), orders...)}
			e.cancelPending(orders)
			if err := e.reconcileRebalanceOrders(); err != nil {
				return fmt.Errorf("%s：%s；已返回订单对账/保护失败：%v", label, strings.Join(placementErrors, "；"), err)
			}
		}
		// 即使已接受的那一组刚好完整成交，另一组提交失败也不能在
		// 下一次轮询中继续重挂；先冻结本轮，后续仍由净盈利、超时或
		// 用户停止路径负责收口。
		if e.cycle != nil {
			e.cycle.AddsFrozen = true
		}
		e.setStatus("再平衡挂单提交失败，已冻结本轮")
		return fmt.Errorf("%s：%s", label, strings.Join(placementErrors, "；"))
	}
	placedDown := false
	if canPlaceDown && gridRebalanceAllowed(c.LongQty, c.ShortQty, downQty, true, e.cfg.GridMaxSideRatio) {
		pairOrders, placementErrors := e.placeGridPendingPair([]gridPlacementSpec{
			{Group: gridRebalanceDown, Kind: "addLong", Side: "BUY", PositionSide: "LONG", Qty: downQty, Price: downLevel},
			{Group: gridRebalanceDown, Kind: "reduceShort", Side: "BUY", PositionSide: "SHORT", Qty: downQty, Price: downLevel},
		}, "grid")
		orders = append(orders, pairOrders...)
		if len(placementErrors) > 0 {
			return recoverPlacementFailure("下方再平衡限价提交失败", placementErrors)
		}
		placedDown = true
	}
	// 重新根据剩余容量判断；第一组已经预挂后，只有还剩至少两组
	// 空间时才允许再挂另一方向。remainingPairs 是本次调用开始时
	// 的容量，订单尚未成交，所以一组只能占用其中一组配对槽位。
	if canPlaceUp && (remainingPairs >= 2 || !placedDown) && gridRebalanceAllowed(c.LongQty, c.ShortQty, upQty, false, e.cfg.GridMaxSideRatio) {
		pairOrders, placementErrors := e.placeGridPendingPair([]gridPlacementSpec{
			{Group: gridRebalanceUp, Kind: "reduceLong", Side: "SELL", PositionSide: "LONG", Qty: upQty, Price: upLevel},
			{Group: gridRebalanceUp, Kind: "addShort", Side: "SELL", PositionSide: "SHORT", Qty: upQty, Price: upLevel},
		}, "grid")
		orders = append(orders, pairOrders...)
		if len(placementErrors) > 0 {
			return recoverPlacementFailure("上方再平衡限价提交失败", placementErrors)
		}
	}
	if len(orders) == 0 {
		return fmt.Errorf("当前仓量保护不允许继续预挂再平衡订单")
	}
	e.rebalancePending = &gridRebalancePair{Orders: orders}
	e.setStatus("上下双向限价已预挂")
	e.logf("[单币网格] %s 已预挂再平衡限价：下方 %s / 上方 %s，每步按基础单量 %.2f 调整", e.cfg.GridSymbol, FmtPrice(downLevel, e.filters), FmtPrice(upLevel, e.filters), e.cfg.GridRebalanceFraction)
	return nil
}

func (e *GridEngine) cancelPending(orders []*gridPendingOrder) {
	for _, pending := range orders {
		if pending == nil {
			continue
		}
		var err error
		if pending.OrderID > 0 {
			err = e.cli.CancelOrder(e.cfg.GridSymbol, pending.OrderID)
		} else if strings.TrimSpace(pending.ClientOrderID) != "" {
			err = e.cli.CancelOrderByClientID(e.cfg.GridSymbol, pending.ClientOrderID)
		}
		if err != nil && !gridUnknownOrderError(err) {
			if pending.OrderID > 0 {
				e.logf("[单币网格] %s 撤销预挂单 %d 失败：%v", e.cfg.GridSymbol, pending.OrderID, err)
			} else {
				e.logf("[单币网格] %s 按客户端订单号撤销预挂单 %s 失败：%v", e.cfg.GridSymbol, pending.ClientOrderID, err)
			}
		}
	}
}

func gridUnknownOrderError(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "unknown order") || strings.Contains(msg, "order does not exist") || strings.Contains(msg, "order not found")
}

func (e *GridEngine) getPendingOrder(pending *gridPendingOrder) (*Order, error) {
	if pending == nil {
		return nil, fmt.Errorf("预挂订单为空")
	}
	if pending.OrderID > 0 {
		return e.cli.GetOrder(e.cfg.GridSymbol, pending.OrderID)
	}
	if strings.TrimSpace(pending.ClientOrderID) != "" {
		return e.cli.GetOrderByClientID(e.cfg.GridSymbol, pending.ClientOrderID)
	}
	return nil, fmt.Errorf("预挂订单缺少 orderId 和客户端订单号")
}

func (e *GridEngine) cancelRebalanceOrders() {
	if e == nil || e.rebalancePending == nil {
		return
	}
	e.cancelPending(e.rebalancePending.Orders)
	e.rebalancePending = nil
}

func orderExecutedQty(o *Order) float64 {
	if o == nil {
		return 0
	}
	v, _ := strconv.ParseFloat(strings.TrimSpace(o.ExecutedQty), 64)
	return math.Max(v, 0)
}

func orderEventTime(o *Order) int64 {
	if o == nil {
		return 0
	}
	if o.UpdateTime > 0 {
		return o.UpdateTime
	}
	return o.Time
}

func (e *GridEngine) reconcileRebalanceOrders() error {
	if e == nil || e.cycle == nil || e.rebalancePending == nil {
		return nil
	}
	type observed struct {
		pending *gridPendingOrder
		order   *Order
		filled  float64
		final   bool
	}
	obs := make([]observed, 0, len(e.rebalancePending.Orders))
	for _, pending := range e.rebalancePending.Orders {
		latest, err := e.getPendingOrder(pending)
		if err != nil {
			// 这是一次已经返回错误的下单尝试；查询不到客户端订单号
			// 只代表该订单最终没有保留下来，按已撤销处理。普通运行中的
			// 订单查询失败仍必须冻结，不能把网络错误当成未成交。
			if pending.PlacementAttemptFailed && gridUnknownOrderError(err) {
				latest = &Order{OrderID: pending.OrderID, ClientOrderID: pending.ClientOrderID, Status: "CANCELED"}
			} else {
				// 订单状态不可确认时不继续挂单，宁可冻结本轮并等待持仓对账，
				// 也不能把一张可能已成交的单当成未成交而重复下单。
				e.cancelRebalanceOrders()
				e.cycle.AddsFrozen = true
				e.setStatus("预挂订单状态不可确认，已冻结本轮")
				e.logf("[单币网格] %s 读取预挂单 %d 失败：%v，已撤销剩余订单并冻结本轮", e.cfg.GridSymbol, pending.OrderID, err)
				return nil
			}
		}
		if latest == nil {
			// 查询成功但没有订单对象同样属于不可确认状态，不能把它
			// 当成 NEW 继续等待，否则下一次可能重复挂出同一方向。
			e.cancelRebalanceOrders()
			e.cycle.AddsFrozen = true
			e.setStatus("预挂订单返回为空，已冻结本轮")
			e.logf("[单币网格] %s 读取预挂单 %d 返回为空，已撤销剩余订单并冻结本轮", e.cfg.GridSymbol, pending.OrderID)
			return nil
		}
		status := strings.ToUpper(strings.TrimSpace(latest.Status))
		final := status == "FILLED" || status == "CANCELED" || status == "EXPIRED" || status == "REJECTED"
		filled := orderExecutedQty(latest)
		if filled <= 0 && status == "FILLED" && strings.TrimSpace(latest.ExecutedQty) == "" {
			// 部分 Binance 响应/测试网代理会省略 executedQty。FILLED
			// 已是终态，此时只能采用本地提交量；后续仍会用 pending.Qty
			// 和配对数量校验限制它，避免把真实成交误判成撤单。
			filled = pending.Qty
		}
		obs = append(obs, observed{pending: pending, order: latest, filled: filled, final: final})
	}
	groups := make(map[int][]observed)
	filledGroups := make([]int, 0, 2)
	finalGroups := make([]int, 0, 2)
	for _, item := range obs {
		groups[item.pending.Group] = append(groups[item.pending.Group], item)
	}
	for group, items := range groups {
		hasFill, hasFinal := false, false
		for _, item := range items {
			hasFill = hasFill || item.filled > 0
			hasFinal = hasFinal || item.final
		}
		if hasFill {
			filledGroups = append(filledGroups, group)
		}
		if hasFinal {
			finalGroups = append(finalGroups, group)
		}
	}
	if len(filledGroups) == 0 {
		if len(finalGroups) == 0 {
			return nil
		}
		// 手动撤掉任意一张预挂单就停止本轮，不自动偷偷恢复。
		e.cancelRebalanceOrders()
		e.cycle.AddsFrozen = true
		e.setStatus("预挂订单已撤销，已冻结本轮")
		e.logf("[单币网格] %s 检测到预挂再平衡订单已撤销，已关闭本轮自动再平衡", e.cfg.GridSymbol)
		return nil
	}
	// 极快行情可能在一次轮询前同时成交上下两组。不能随机挑一组而
	// 丢掉另一组的成交；优先按交易所更新时间处理，缺失时间时按下/上组处理。
	groupTime := func(group int) int64 {
		var earliest int64
		for _, item := range groups[group] {
			when := orderEventTime(item.order)
			if when > 0 && (earliest == 0 || when < earliest) {
				earliest = when
			}
		}
		return earliest
	}
	sort.SliceStable(filledGroups, func(i, j int) bool {
		left, right := groupTime(filledGroups[i]), groupTime(filledGroups[j])
		if left == right || left == 0 || right == 0 {
			return filledGroups[i] < filledGroups[j]
		}
		return left < right
	})

	incomplete := false
	canceledWithoutFill := false
	for _, item := range obs {
		status := strings.ToUpper(strings.TrimSpace(item.order.Status))
		if item.filled <= 0 && (status == "CANCELED" || status == "EXPIRED" || status == "REJECTED") {
			canceledWithoutFill = true
		}
	}
	overflow := false
	for _, group := range filledGroups {
		items := groups[group]
		var addItem, reduceItem *observed
		complete := len(items) == 2 && (group == gridRebalanceDown || group == gridRebalanceUp)
		for i := range items {
			item := &items[i]
			status := ""
			if item.order != nil {
				status = strings.ToUpper(strings.TrimSpace(item.order.Status))
			}
			if item.pending.Kind == "addLong" || item.pending.Kind == "addShort" {
				addItem = item
			} else if item.pending.Kind == "reduceLong" || item.pending.Kind == "reduceShort" {
				reduceItem = item
			} else {
				complete = false
			}
			if status != "FILLED" || item.filled <= 0 || item.filled > item.pending.Qty+e.positionTolerance() {
				complete = false
			}
		}
		if group == gridRebalanceDown && (addItem == nil || reduceItem == nil || addItem.pending.Kind != "addLong" || reduceItem.pending.Kind != "reduceShort") {
			complete = false
		}
		if group == gridRebalanceUp && (addItem == nil || reduceItem == nil || addItem.pending.Kind != "addShort" || reduceItem.pending.Kind != "reduceLong") {
			complete = false
		}
		if addItem == nil || reduceItem == nil || math.Abs(addItem.filled-reduceItem.filled) > e.positionTolerance() {
			complete = false
		}
		if complete {
			down := group == gridRebalanceDown
			level := addItem.pending.Price
			addPrice := parseOrderPrice(addItem.order, addItem.pending.Price)
			reducePrice := parseOrderPrice(reduceItem.order, reduceItem.pending.Price)
			if !applyGridRebalancePairWithRatio(e.cycle, down, level, addPrice, reducePrice, addItem.filled, e.cfg.GridOpenFeePct, e.cfg.GridCloseFeePct, e.cfg.GridMaxSideRatio) {
				// 交易所已经报告两条腿都成交时，内存中的保护条件
				// （例如旧进程留下的仓量比）不能让这笔真实成交消失。
				// 先用无比例限制的记账路径同步真实仓位，再冻结并
				// 保护性平仓；否则下次重启前可能残留未管理仓位。
				if !applyGridRebalancePair(e.cycle, down, level, addPrice, reducePrice, addItem.filled, e.cfg.GridOpenFeePct, e.cfg.GridCloseFeePct) {
					e.cancelRebalanceOrders()
					e.cycle.AddsFrozen = true
					if syncErr := e.syncGridCycleFromAccount(e.cycle); syncErr != nil {
						return fmt.Errorf("再平衡成交后更新仓位失败，且真实持仓复核失败：%v；已冻结本轮", syncErr)
					}
					e.setStatus("再平衡成交记账异常，保护性平仓")
					if closeErr := e.closeCycle(e.cycle, e.price, gridCloseStop); closeErr != nil {
						return fmt.Errorf("再平衡成交后更新仓位失败，保护性平仓失败：%w", closeErr)
					}
					return nil
				}
				overflow = true
			}
			if e.cycle.Fills > e.cfg.GridMaxFills {
				overflow = true
			}
			e.logf("[单币网格] %s 再平衡配对成交：%s，数量 %s，锚点更新为 %s；已实现盈亏 %.4f USDT", e.cfg.GridSymbol, map[bool]string{true: "下跌加多减空", false: "上涨减多加空"}[down], e.formatQty(addItem.filled), FmtPrice(level, e.filters), e.cycle.RealizedPnl)
			continue
		}

		// 只成交一条腿、部分成交，或两腿数量不一致时，精确记录所有
		// 已成交量；随后撤掉全部剩余预挂单并冻结本轮，避免继续扩大裸仓。
		incomplete = true
		for _, item := range items {
			if item.filled <= 0 {
				continue
			}
			price := parseOrderPrice(item.order, item.pending.Price)
			if !applyGridRebalanceLeg(e.cycle, item.pending.Kind, item.filled, price, e.cfg.GridOpenFeePct, e.cfg.GridCloseFeePct) {
				e.cancelRebalanceOrders()
				e.cycle.AddsFrozen = true
				if syncErr := e.syncGridCycleFromAccount(e.cycle); syncErr != nil {
					return fmt.Errorf("部分成交后更新仓位失败，且真实持仓复核失败：%v；已冻结本轮", syncErr)
				}
				e.setStatus("部分成交记账异常，保护性平仓")
				if closeErr := e.closeCycle(e.cycle, e.price, gridCloseStop); closeErr != nil {
					return fmt.Errorf("部分成交后更新仓位失败，保护性平仓失败：%w", closeErr)
				}
				return nil
			}
			e.cycle.Fills++
		}
	}
	e.cancelRebalanceOrders()
	e.lastInternalRebalance = time.Now()
	if canceledWithoutFill && !incomplete && e.cycle != nil {
		// 一条配对腿已成交、另一方向却被撤掉时，当前周期仍然是
		// 可管理的对称仓位，但用户已经明确取消了后续挂单。冻结
		// 本轮，避免下一次轮询又把被撤的限价单悄悄挂回来。
		e.cycle.AddsFrozen = true
		e.setStatus("预挂方向已撤销，已冻结本轮")
		e.logf("[单币网格] %s 检测到未成交的预挂方向已撤销，已关闭本轮自动加减仓", e.cfg.GridSymbol)
	}
	if incomplete {
		e.cycle.AddsFrozen = true
		e.setStatus("再平衡配对未完整成交，保护性平仓")
		e.logf("[单币网格] %s 再平衡配对未完整成交，已撤销剩余预挂单，立即保护性双边平仓", e.cfg.GridSymbol)
		// 一条腿部分成交时，多空数量可能已经不再对称。仅冻结后等待
		// 价格回到盈利，会把不完整成交暴露在单边行情中；这里直接用
		// 当前已确认的真实仓量做保护性双边平仓，下一轮重新评估入场。
		if err := e.closeCycle(e.cycle, e.price, gridCloseStop); err != nil {
			return fmt.Errorf("不完整再平衡保护性平仓失败：%w", err)
		}
	}
	if overflow && e.cycle != nil {
		e.cycle.AddsFrozen = true
		e.setStatus("再平衡成交超过单数上限，已保护性平仓")
		e.logf("[单币网格] %s 检测到已成交配对超过配置的合计单数上限，已保护性双边平仓", e.cfg.GridSymbol)
		if err := e.closeCycle(e.cycle, e.price, gridCloseStop); err != nil {
			return fmt.Errorf("超限再平衡保护性平仓失败：%w", err)
		}
	}
	return nil
}

func (e *GridEngine) moveRebalanceCycle(_, price float64, now int64) error {
	c := e.cycle
	if c == nil {
		if time.UnixMilli(now).Before(e.last) {
			e.setStatus("周期结束，冷却中")
			e.pushRows()
			return nil
		}
		return e.startCycle(price)
	}
	pnl := e.netPnl(c, price, true)
	e.checkPreferredBoundary(c, pnl)
	e.checkProfitBoundary(c, pnl)
	if gridNetPositive(c, pnl) {
		return e.closeCycle(c, price, gridCloseTarget)
	}
	if pnl >= c.InitialNotional*e.cfg.GridPairTargetPct/100 {
		return e.closeCycle(c, price, gridCloseTarget)
	}
	if pnl <= -c.InitialNotional*e.cfg.GridMaxLossPct/100 {
		if e.holdUnprofitableCycle(c, gridCloseStop) {
			e.pushRows()
			return nil
		}
		return e.closeCycle(c, price, gridCloseStop)
	}
	if now-c.StartedAt >= int64(e.cfg.GridCycleTimeoutMin)*60_000 {
		if e.holdUnprofitableCycle(c, gridCloseTimeout) {
			e.pushRows()
			return nil
		}
		return e.closeCycle(c, price, gridCloseTimeout)
	}
	if c.AddsFrozen {
		// 冻结可能来自持仓对账、手动撤单或盈利检查；这些路径都
		// 不允许把旧的 GTC 单留在交易所继续改变仓位。
		e.cancelRebalanceOrders()
		e.pushRows()
		return nil
	}
	if c.Fills >= e.cfg.GridMaxFills {
		e.cancelRebalanceOrders()
		e.pushRows()
		return nil
	}
	if e.cfg.GridLive && e.rebalancePending == nil {
		if err := e.placeRebalancePair(c); err != nil {
			c.AddsFrozen = true
			return err
		}
	}
	e.setStatus("双向再平衡监控中")
	e.pushRows()
	return nil
}
