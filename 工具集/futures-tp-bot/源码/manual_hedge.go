package main

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// ManualHedgeState 是“双向下移一格回补（赚取价差）”一轮策略的持久化状态。
// 主状态保留用户最初开仓方向；反向仓由程序创建，但仍按真实 LONG/SHORT
// 持仓分别对账，不能只依赖内存中的数量。
type ManualHedgeState struct {
	LeaderSide            int                `json:"leaderSide"`
	InitialQty            float64            `json:"initialQty"`
	InitialNotional       float64            `json:"initialNotional"`
	BasePrice             float64            `json:"basePrice"`
	Anchor                float64            `json:"anchor"`
	LongQty               float64            `json:"longQty"`
	ShortQty              float64            `json:"shortQty"`
	LongEntry             float64            `json:"longEntry"`
	ShortEntry            float64            `json:"shortEntry"`
	RealizedPnl           float64            `json:"realizedPnl"`
	Fees                  float64            `json:"fees"`
	FundingPnl            float64            `json:"fundingPnl"` // 币安 FUNDING_FEE，正=收到，负=支付
	LongInitialNotional   float64            `json:"longInitialNotional"`
	ShortInitialNotional  float64            `json:"shortInitialNotional"`
	LongRealizedPnl       float64            `json:"longRealizedPnl"`
	ShortRealizedPnl      float64            `json:"shortRealizedPnl"`
	LongFees              float64            `json:"longFees"`
	ShortFees             float64            `json:"shortFees"`
	LongFundingPnl        float64            `json:"longFundingPnl"`
	ShortFundingPnl       float64            `json:"shortFundingPnl"`
	SideFundingEstimated  bool               `json:"sideFundingEstimated"` // 币安资金费无 positionSide，逐边值仅可分摊估算
	PnlFromExchange       bool               `json:"pnlFromExchange"`      // 是否已成功同步账户真实成交/资金费
	PnlStartTime          int64              `json:"pnlStartTime"`         // 本轮盈亏查询起点(ms)，不回看手动历史成交
	PnlInitialOrderID     int64              `json:"pnlInitialOrderId"`    // 程序初始反向市价单；单独精确纳入其手续费
	PnlWindowVersion      int                `json:"pnlWindowVersion"`     // 真实盈亏窗口版本；用于安全迁移旧的向前回看状态
	PnlStartTradeID       int64              `json:"pnlStartTradeId"`      // 启动边界前最后一笔成交ID，排除同毫秒旧成交
	PnlBaseRealizedPnl    float64            `json:"pnlBaseRealizedPnl"`
	PnlBaseFees           float64            `json:"pnlBaseFees"`
	PnlBaseFundingPnl     float64            `json:"pnlBaseFundingPnl"`
	PnlBaseLongRealized   float64            `json:"pnlBaseLongRealized"`
	PnlBaseShortRealized  float64            `json:"pnlBaseShortRealized"`
	PnlBaseLongFees       float64            `json:"pnlBaseLongFees"`
	PnlBaseShortFees      float64            `json:"pnlBaseShortFees"`
	PnlBaseLongFunding    float64            `json:"pnlBaseLongFunding"`
	PnlBaseShortFunding   float64            `json:"pnlBaseShortFunding"`
	PnlSyncedAt           int64              `json:"pnlSyncedAt"`     // 最近一次成功同步(ms)
	PnlTradeCount         int                `json:"pnlTradeCount"`   // 本轮已读取的成交条数
	PnlFundingCount       int                `json:"pnlFundingCount"` // 本轮已读取的资金费条数
	PnlSyncError          string             `json:"pnlSyncError"`    // 最近一次同步错误，便于日志/状态排查
	Steps                 int                `json:"steps"`
	InitialPending        bool               `json:"initialPending"`
	InitialTriggerPending bool               `json:"initialTriggerPending"`
	InitialOrderID        int64              `json:"initialOrderId"`
	InitialClientID       string             `json:"initialClientId"`
	Pending               []ManualHedgeOrder `json:"pending"`
	// 程序主动撤销的网格订单可能在下一次查询时才返回 CANCELED；该列表
	// 跨越网格重建保留订单身份，避免把程序撤单误判成手机端手动撤单。
	ProgramCancelOrders []ManualHedgeOrder `json:"programCancelOrders,omitempty"`
	Closing             bool               `json:"closing"`
	DisableAfterClose   bool               `json:"disableAfterClose"`
	ClosingReason       string             `json:"closingReason"`
	CloseLongOrderID    int64              `json:"closeLongOrderId"`
	CloseLongClientID   string             `json:"closeLongClientId"`
	CloseShortOrderID   int64              `json:"closeShortOrderId"`
	CloseShortClientID  string             `json:"closeShortClientId"`
	GridInitialized     bool               `json:"gridInitialized"`
	LongGridStopped     bool               `json:"longGridStopped"`
	ShortGridStopped    bool               `json:"shortGridStopped"`
	LongLevels          []ManualGridLevel  `json:"longLevels"`
	ShortLevels         []ManualGridLevel  `json:"shortLevels"`
	// 盈利扩展只消费组合净盈利的新高部分，避免 200ms 轮询把同一笔盈利重复投入。
	ProfitExpandHighWater   float64   `json:"profitExpandHighWater"`
	ProfitExpandMargin      float64   `json:"profitExpandMargin"`
	ProfitExpandRounds      int       `json:"profitExpandRounds"`
	ProfitExpandLongAnchor  float64   `json:"profitExpandLongAnchor"`  // 下方做多扩展的当前基准价
	ProfitExpandShortAnchor float64   `json:"profitExpandShortAnchor"` // 上方做空扩展的当前基准价
	RetryAt                 time.Time `json:"-"`
	// GridFillReconcile*At 用于仓位先于订单终态更新时的兜底对账节流。多空必须
	// 各自计时，避免一侧真实手动调整时阻塞另一侧程序网格成交的归因。
	// 它们不持久化：重启后仍会立即以交易所成交明细为准。
	GridFillReconcileLongAt  time.Time `json:"-"`
	GridFillReconcileShortAt time.Time `json:"-"`
	PnlNextSyncAt            time.Time `json:"-"`
}

// ManualHedgeOrder 是双向独立网格中的一条 GTC 限价单。
// 多仓和空仓分别维护自己的减仓/回补档位；网格单和下一格回补单都只能走这个订单模型；
// 只有初始反向仓和最终收口保护单允许使用市价单。
type ManualHedgeOrder struct {
	Direction       int     `json:"direction"` // 1=上方，-1=下方
	Kind            string  `json:"kind"`      // reduceLong/addShort/addLong/reduceShort
	Side            string  `json:"side"`
	PositionSide    string  `json:"positionSide"`
	Qty             float64 `json:"qty"`
	Price           float64 `json:"price"`
	OrderID         int64   `json:"orderId"`
	ClientID        string  `json:"clientId"`
	AppliedQty      float64 `json:"appliedQty"`
	CancelUncertain bool    `json:"cancelUncertain,omitempty"`
	CancelAttemptMS int64   `json:"cancelAttemptMs,omitempty"`
}

const (
	manualHedgeOrderPrefix  = "mhedge"
	manualHedgeMaxSideRatio = 6.0
	manualHedgeOrderWindow  = 10 * time.Second
	// 双向模式检测到手动仓位后，先等待该手动仓位自身盈利达到这个固定
	// 阈值，再用市价开相同数量的反向仓。该阈值不是用户配置项。
	manualHedgeReverseTriggerPct = 0.2
	// 币安账户级限制通常为 20 单/10秒。程序自身最多占 18 个名额，
	// 给手机下单、初始对冲和保护性收口保留最少两个缓冲位。
	manualHedgeOrderLimit = 18
	// 防止盈利扩网无限追加未成交订单并最终撞上单币种最大挂单数。
	manualHedgeMaxLevelsPerSide = 80
)

func isManagedManualHedgeID(id string) bool {
	return strings.HasPrefix(strings.ToLower(strings.TrimSpace(id)), manualHedgeOrderPrefix)
}

func isManagedManualHedgeGridID(id string) bool {
	return strings.HasPrefix(strings.ToLower(strings.TrimSpace(id)), manualHedgeOrderPrefix+"grid")
}

// reserveManualHedgeOrderSlot 避免本程序短时间内超过币安的 20 单 / 10 秒
// 限制。触顶时不把未提交的订单写进档位引用，下一轮到期后继续补挂，不能
// 把交易所拒单误判成用户手动撤单。
func (e *Engine) reserveManualHedgeOrderSlot(st *SymState) bool {
	if e == nil {
		return false
	}
	now := time.Now()
	cutoff := now.Add(-manualHedgeOrderWindow)
	kept := e.manualHedgeSubmitTimes[:0]
	for _, submittedAt := range e.manualHedgeSubmitTimes {
		if submittedAt.After(cutoff) {
			kept = append(kept, submittedAt)
		}
	}
	e.manualHedgeSubmitTimes = kept
	if len(kept) >= manualHedgeOrderLimit {
		retryAt := kept[0].Add(manualHedgeOrderWindow + 100*time.Millisecond)
		if st != nil {
			st.RetryAt = retryAt
			st.Note = fmt.Sprintf("双向网格新单达到币安 %d 单/10 秒限制，等待后继续补挂", manualHedgeOrderLimit)
		}
		return false
	}
	e.manualHedgeSubmitTimes = append(e.manualHedgeSubmitTimes, now)
	return true
}

// manualHedgeOrderRejectedBeforeAcceptance 用于识别“交易所明确没有接收订单”
// 的错误。此类错误必须清掉本地 clientOrderId，否则下一轮查询不到该订单时会
// 被错误地当作用户撤单，并停止整个方向的网格。
func manualHedgeOrderRejectedBeforeAcceptance(err error) bool {
	var apiErr *APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	switch apiErr.Code {
	case -1013, -1015, -1100, -1102, -1111, -2010, -2019, -2022:
		return true
	default:
		return false
	}
}

// manualHedgeInitialProfitPct 返回主手动仓相对其当前均价的价格盈利百分比。
// 优先使用 positionRisk 的 markPrice；接口尚未返回标记价时才使用轮询价格。
// 这里不乘杠杆，0.2% 指的是币价方向上的实际盈利幅度。
func manualHedgeInitialProfitPct(pos *PositionRisk, fallbackPrice float64) float64 {
	if pos == nil || pos.Entry() <= 0 {
		return 0
	}
	mark := fallbackPrice
	if value, ok := parsePositionNumber(pos.MarkPrice); ok && value > 0 {
		mark = value
	}
	if mark <= 0 {
		return 0
	}
	return (mark - pos.Entry()) / pos.Entry() * float64(sideFromPosition(pos)) * 100
}

func (e *Engine) findManualHedgeLeaderLocked(symbol string) *SymState {
	for _, st := range e.syms {
		if st == nil || st.HedgeChild || !strings.EqualFold(st.Symbol, symbol) || st.Hedge == nil {
			continue
		}
		return st
	}
	return nil
}

// ensureManualHedgeChildLocked 创建程序反向腿对应的展示状态。
// 子状态不独立执行任何策略，避免多空同时存在时两边各自再开一组对冲仓。
func (e *Engine) ensureManualHedgeChildLocked(st *SymState) *SymState {
	if st == nil || st.Hedge == nil || st.Hedge.LeaderSide == 0 {
		return nil
	}
	childSide := -st.Hedge.LeaderSide
	key := sideKey(st.Symbol, childSide)
	child := e.symKey(key)
	child.StateKey = key
	child.Symbol = st.Symbol
	child.Side = childSide
	// 反向腿是主状态的一部分，不独立执行策略，但必须作为“运行中”状态
	// 展示。旧实现每次持仓刷新都写 false，导致做空行的监控开关反复显示
	// 暂停，用户重新打开后下一次刷新又被关闭。
	child.Enabled = true
	child.ManualOff = false
	child.HedgeChild = true
	child.HedgeLeaderKey = e.stateKey(st)
	child.Phase = PhaseWaitPos
	return child
}

// syncManualHedgeChildrenLocked 在持仓快照已经创建完多空状态后补齐程序反向腿。
func (e *Engine) syncManualHedgeChildrenLocked() bool {
	changed := false
	for _, st := range e.syms {
		if st != nil && !st.HedgeChild && st.Hedge != nil {
			key := sideKey(st.Symbol, -st.Hedge.LeaderSide)
			before := e.syms[key]
			wasEnabled := before != nil && before.Enabled
			wasManualOff := before != nil && before.ManualOff
			wasChild := before != nil && before.HedgeChild
			wasLeader := before != nil && before.HedgeLeaderKey == e.stateKey(st)
			e.ensureManualHedgeChildLocked(st)
			after := e.syms[key]
			if after != nil && (!wasEnabled || wasManualOff || !wasChild || !wasLeader) {
				changed = true
			}
		}
	}
	return changed
}

func (e *Engine) manualHedgePositionsLocked(symbol string) (long, short *PositionRisk) {
	if e == nil || e.posMap == nil {
		return nil, nil
	}
	long = e.posMap[sideKey(symbol, 1)]
	short = e.posMap[sideKey(symbol, -1)]
	return long, short
}

func manualHedgeQty(p *PositionRisk) float64 {
	if p == nil {
		return 0
	}
	return math.Abs(p.Amt())
}

func (e *Engine) manualHedgeQtyTolerance(symbol string) float64 {
	return math.Max(e.qtyTolerance(symbol), 1e-9)
}

func manualHedgeActiveStatus(status string) bool {
	switch strings.ToUpper(strings.TrimSpace(status)) {
	case "NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL":
		return true
	default:
		return false
	}
}

func manualHedgeFilledQty(o *Order, fallback float64) float64 {
	if o == nil {
		return fallback
	}
	if q, err := strconv.ParseFloat(o.ExecutedQty, 64); err == nil && q > 0 {
		return q
	}
	if strings.EqualFold(strings.TrimSpace(o.Status), "FILLED") || strings.EqualFold(strings.TrimSpace(o.Status), "FINISHED") {
		return fallback
	}
	return 0
}

func manualHedgeOrderMatch(p ManualHedgeOrder, o Order) bool {
	if p.OrderID > 0 && p.OrderID == o.OrderID {
		return true
	}
	return p.ClientID != "" && p.ClientID == o.ClientOrderID
}

func manualHedgeLevelMatchesOrder(level ManualGridLevel, item ManualHedgeOrder) bool {
	if item.OrderID > 0 && level.OrderID > 0 && item.OrderID == level.OrderID {
		return true
	}
	return item.ClientID != "" && item.ClientID == level.ClientOrderID
}

func manualHedgeOrderRefsEqual(a, b ManualHedgeOrder) bool {
	if a.OrderID > 0 && b.OrderID > 0 && a.OrderID == b.OrderID {
		return true
	}
	return a.ClientID != "" && b.ClientID != "" && strings.EqualFold(a.ClientID, b.ClientID)
}

// manualHedgeProgramCancelPending 不依赖当前网格档位查找程序撤单标记。
// 重建时 LongLevels/ShortLevels 会被替换，单独保存订单身份才能覆盖币安
// 撤单状态异步到达的窗口。
func manualHedgeProgramCancelPending(st *SymState, item ManualHedgeOrder) bool {
	if st == nil || st.Hedge == nil {
		return false
	}
	for _, levels := range [][]ManualGridLevel{st.Hedge.LongLevels, st.Hedge.ShortLevels} {
		for _, level := range levels {
			if level.ProgramCancelPending && manualHedgeLevelMatchesOrder(level, item) {
				return true
			}
		}
	}
	for _, pending := range st.Hedge.ProgramCancelOrders {
		if manualHedgeOrderRefsEqual(pending, item) {
			return true
		}
	}
	return false
}

func forgetManualHedgeProgramCancel(st *SymState, item ManualHedgeOrder) {
	if st == nil || st.Hedge == nil {
		return
	}
	kept := st.Hedge.ProgramCancelOrders[:0]
	for _, pending := range st.Hedge.ProgramCancelOrders {
		if !manualHedgeOrderRefsEqual(pending, item) {
			kept = append(kept, pending)
		}
	}
	st.Hedge.ProgramCancelOrders = kept
}

// pruneManualHedgeProgramCancelOrders 清理交易所已经不再返回、且未被当前
// 网格档位引用的旧撤单标记，避免状态文件无限增长。
func pruneManualHedgeProgramCancelOrders(st *SymState, orders []Order) {
	if st == nil || st.Hedge == nil || len(st.Hedge.ProgramCancelOrders) == 0 {
		return
	}
	isReferenced := func(item ManualHedgeOrder) bool {
		for _, levels := range [][]ManualGridLevel{st.Hedge.LongLevels, st.Hedge.ShortLevels} {
			for _, level := range levels {
				if (item.OrderID > 0 && level.OrderID == item.OrderID) ||
					(item.ClientID != "" && strings.EqualFold(item.ClientID, level.ClientOrderID)) {
					return true
				}
			}
		}
		for _, order := range orders {
			if manualHedgeOrderMatch(item, order) {
				return true
			}
		}
		return false
	}
	kept := st.Hedge.ProgramCancelOrders[:0]
	for _, item := range st.Hedge.ProgramCancelOrders {
		if item.CancelUncertain || isReferenced(item) {
			kept = append(kept, item)
		}
	}
	st.Hedge.ProgramCancelOrders = kept
}

// markManualHedgeProgramCancel 记录程序主动撤销的档位。币安的撤单结果是
// 异步可见的：本轮撤单成功后，下一次查询仍可能拿到旧档位的 CANCELED。
// 没有这个标记时，状态机会把自己的撤单误认为手机端人工撤单并停止方向网格。
func markManualHedgeProgramCancel(st *SymState, item ManualHedgeOrder) {
	if st == nil || st.Hedge == nil {
		return
	}
	mark := func(levels []ManualGridLevel) {
		for i := range levels {
			if manualHedgeLevelMatchesOrder(levels[i], item) {
				levels[i].ProgramCancelPending = true
			}
		}
	}
	mark(st.Hedge.LongLevels)
	mark(st.Hedge.ShortLevels)
	for i, pending := range st.Hedge.ProgramCancelOrders {
		if manualHedgeOrderRefsEqual(pending, item) {
			if item.CancelAttemptMS > 0 {
				st.Hedge.ProgramCancelOrders[i].CancelAttemptMS = item.CancelAttemptMS
				st.Hedge.ProgramCancelOrders[i].CancelUncertain = item.CancelUncertain
			}
			return
		}
	}
	if item.OrderID > 0 || item.ClientID != "" {
		st.Hedge.ProgramCancelOrders = append(st.Hedge.ProgramCancelOrders, item)
	}
}

// lookupManualHedgeOrder 先使用本轮快照，再查询最终状态。
// 快照中没有订单不代表已撤销，必须先走订单查询，避免误判后重复下单。
func (e *Engine) lookupManualHedgeOrder(st *SymState, pending ManualHedgeOrder, orders []Order) (*Order, error) {
	for i := range orders {
		if manualHedgeOrderMatch(pending, orders[i]) {
			return &orders[i], nil
		}
	}
	if e == nil || e.cli == nil {
		return nil, fmt.Errorf("缺少交易客户端")
	}
	if pending.OrderID > 0 {
		return e.cli.GetOrder(st.Symbol, pending.OrderID)
	}
	if pending.ClientID != "" {
		return e.cli.GetOrderByClientID(st.Symbol, pending.ClientID)
	}
	return nil, fmt.Errorf("双向网格订单缺少订单引用")
}

func (e *Engine) cancelManualHedgeOrderList(st *SymState, items []ManualHedgeOrder) bool {
	if e == nil || e.cli == nil || st == nil {
		if st != nil {
			st.Note = "缺少交易客户端，双向网格订单无法撤销"
			st.RetryAt = time.Now().Add(5 * time.Second)
		}
		return false
	}
	seenOrders := map[int64]bool{}
	seenClients := map[string]bool{}
	for _, item := range items {
		clientID := strings.TrimSpace(item.ClientID)
		item.ClientID = clientID
		if item.OrderID > 0 {
			if seenOrders[item.OrderID] {
				continue
			}
			seenOrders[item.OrderID] = true
		}
		if item.OrderID <= 0 && clientID == "" {
			continue
		}
		if clientID != "" {
			if seenClients[clientID] {
				continue
			}
			seenClients[clientID] = true
		}
		// 上次请求未确认（包括重启），必须先查真实状态再决定是否重试。
		if pending, uncertain := manualHedgeUncertainCancel(st, item); uncertain {
			latest, queryErr := e.lookupManualHedgeCancelFresh(st, item)
			if resolved, ok := e.resolveManualHedgeCancelQuery(st, item, latest, queryErr); resolved {
				if !ok {
					return false
				}
				continue
			}
			if queryErr != nil || latest == nil || !manualHedgeActiveStatus(latest.Status) {
				e.waitManualHedgeCancel(st, "程序撤单结果尚未确认，保留撤单标记并等待查询")
				return false
			}
			if time.Now().UnixMilli()-pending.CancelAttemptMS < 1000 {
				st.Note = "程序撤单尚未完成，等待后再重试"
				st.RetryAt = time.Now().Add(time.Second)
				return false
			}
		}
		item.CancelUncertain = true
		item.CancelAttemptMS = time.Now().UnixMilli()
		if st.Hedge != nil {
			markManualHedgeProgramCancel(st, item)
		} else {
			// 启动时清理孤儿单还没有 Hedge 状态，复用独立撤单身份列表。
			markManualGridProgramCancel(st, ManualGridOrderRef{OrderID: item.OrderID, ClientOrderID: clientID}, item.CancelAttemptMS)
		}
		if !e.persistCancelIntentLocked(st) {
			st.Note = "程序撤单标记保存失败，未发送撤单请求"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		ref := ManualGridOrderRef{OrderID: item.OrderID, ClientOrderID: clientID}
		if err := e.cancelManualGridOrderRef(st, ref); err != nil {
			latest, queryErr := e.lookupManualHedgeCancelFresh(st, item)
			if resolved, ok := e.resolveManualHedgeCancelQuery(st, item, latest, queryErr); resolved {
				if !ok {
					return false
				}
				continue
			}
			e.waitManualHedgeCancel(st, "程序撤单回报未确认，已保留撤单标记，等待查询后再操作")
			return false
		}
		if !e.confirmManualHedgeCancelReceipt(st, item) {
			return false
		}
	}
	return true
}

func (e *Engine) cancelManualHedgeOrders(st *SymState, orders []Order) bool {
	if st == nil || st.Hedge == nil {
		return true
	}
	items := append([]ManualHedgeOrder(nil), st.Hedge.Pending...)
	for _, sideLevels := range []struct {
		side   int
		levels []ManualGridLevel
	}{{1, st.Hedge.LongLevels}, {-1, st.Hedge.ShortLevels}} {
		for _, level := range sideLevels.levels {
			if manualHedgeLevelHasOrder(level) {
				items = append(items, e.manualHedgeLevelOrder(sideLevels.side, &level))
			}
		}
	}
	for _, o := range orders {
		if !isManagedManualHedgeID(o.ClientOrderID) || !strings.EqualFold(o.Symbol, st.Symbol) {
			continue
		}
		found := false
		for _, item := range items {
			if manualHedgeOrderMatch(item, o) {
				found = true
				break
			}
		}
		if !found {
			items = append(items, ManualHedgeOrder{OrderID: o.OrderID, ClientID: o.ClientOrderID})
		}
	}
	return e.cancelManualHedgeOrderList(st, items)
}

func manualHedgeGridOrderMatchesLevel(side int, level *ManualGridLevel, order Order, priceTol float64) bool {
	if level == nil || !isManagedManualHedgeGridID(order.ClientOrderID) || !manualHedgeActiveStatus(order.Status) {
		return false
	}
	if !strings.EqualFold(strings.TrimSpace(order.PositionSide), manualHedgePositionSide(side)) {
		return false
	}
	wantSide := "SELL"
	if side < 0 {
		wantSide = "BUY"
	}
	if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
		if side > 0 {
			wantSide = "BUY"
		} else {
			wantSide = "SELL"
		}
	}
	if !strings.EqualFold(strings.TrimSpace(order.Side), wantSide) {
		return false
	}
	return math.Abs(manualGridOrderPrice(order)-level.Price) <= priceTol
}

// reconcileManualHedgeOpenOrders 在重启后把交易所仍活动的 mhedgegrid 订单
// 重新认领到本地档位。找不到对应档位的孤儿单先撤掉，绝不能直接再挂一套。
// 返回 false 表示刚撤过孤儿单，需要等下一次挂单快照刷新后再继续。
func (e *Engine) reconcileManualHedgeOpenOrders(st *SymState, orders []Order) bool {
	if st == nil || st.Hedge == nil || orders == nil {
		return orders != nil
	}
	if !st.RetryAt.IsZero() && time.Now().Before(st.RetryAt) {
		return false
	}
	if !e.resumeManualHedgeUncertainCancels(st) {
		return false
	}
	pruneManualHedgeProgramCancelOrders(st, orders)
	used := map[int64]bool{}
	matchSide := func(side int, levels *[]ManualGridLevel) {
		if levels == nil {
			return
		}
		for i := range *levels {
			level := &(*levels)[i]
			for j := range orders {
				o := orders[j]
				if used[o.OrderID] || !strings.EqualFold(o.Symbol, st.Symbol) {
					continue
				}
				if level.OrderID > 0 && level.OrderID == o.OrderID {
					// orderId 是交易所订单的主标识。客户端订单号在旧状态
					// 恢复/重建窗口中可能还没来得及同步，不能因此把同一张
					// 活跃网格单当成孤儿撤掉。
					level.ClientOrderID = o.ClientOrderID
					used[o.OrderID] = true
					break
				}
				if level.ClientOrderID != "" && strings.EqualFold(level.ClientOrderID, o.ClientOrderID) {
					level.OrderID = o.OrderID
					used[o.OrderID] = true
					break
				}
				// 同一方向、同一价格只能对应一个网格档位。即使本地
				// 仍留有过期引用，也允许用当前活动订单重新认领，避免
				// 重建期间误撤程序自己的订单。
				if manualHedgeGridOrderMatchesLevel(side, level, o, e.priceTolerance(st.Symbol)) {
					level.OrderID = o.OrderID
					level.ClientOrderID = o.ClientOrderID
					used[o.OrderID] = true
					break
				}
			}
		}
	}
	matchSide(1, &st.Hedge.LongLevels)
	matchSide(-1, &st.Hedge.ShortLevels)

	orphans := make([]ManualHedgeOrder, 0)
	for _, o := range orders {
		if used[o.OrderID] || !strings.EqualFold(o.Symbol, st.Symbol) || !isManagedManualHedgeGridID(o.ClientOrderID) || !manualHedgeActiveStatus(o.Status) {
			continue
		}
		orphans = append(orphans, ManualHedgeOrder{OrderID: o.OrderID, ClientID: o.ClientOrderID})
	}
	if len(orphans) == 0 {
		pruneManualHedgeProgramCancelOrders(st, orders)
		return true
	}
	if !e.cancelManualHedgeOrderList(st, orphans) {
		return false
	}
	st.Note = fmt.Sprintf("检测到 %d 张未被本地状态认领的双向网格旧单，已先撤销，等待按当前仓位安全补挂", len(orphans))
	st.RetryAt = time.Now().Add(time.Second)
	pruneManualHedgeProgramCancelOrders(st, orders)
	e.logf("[%s] %s", st.Symbol, st.Note)
	e.saveStateLocked()
	return false
}

func managedManualHedgeGridOrders(orders []Order, symbol string) []ManualHedgeOrder {
	items := make([]ManualHedgeOrder, 0)
	for _, o := range orders {
		if strings.EqualFold(o.Symbol, symbol) && isManagedManualHedgeGridID(o.ClientOrderID) && manualHedgeActiveStatus(o.Status) {
			items = append(items, ManualHedgeOrder{OrderID: o.OrderID, ClientID: o.ClientOrderID})
		}
	}
	return items
}

func (e *Engine) manualHedgeSetLeaderFields(st *SymState, side int, pos *PositionRisk) {
	st.Side = side
	st.QtyStr = FmtQty(manualHedgeQty(pos), e.filts[st.Symbol])
	st.Entry = pos.Entry()
	st.LastEntry = st.Entry
	st.Act = 0
	st.Peak = 0
	st.Trailing = false
	st.Phase = PhaseTP
	st.TPOrder = 0
	st.SLOrder = 0
	st.ExtTP = ""
	st.ExtTPOrder = 0
	st.ExtTPFilled = false
	st.ExtTPCanceled = false
	st.Reentry = 0
	st.ReentryOrder = 0
	st.FillPrice = 0
}

// submitManualHedgeInitial 在手动仓位达到固定盈利触发条件后，提交等量
// 反向市价仓。客户端订单号会在请求前保存；即使请求返回错误，也能在
// 下一轮按订单号查询，避免网络超时后重复开反向仓。
func (e *Engine) submitManualHedgeInitial(st *SymState, pos *PositionRisk) {
	if st == nil || st.Hedge == nil || pos == nil || e.cli == nil {
		return
	}
	h := st.Hedge
	qty := manualHedgeQty(pos)
	if qty <= 0 {
		return
	}
	if !e.reserveManualHedgeOrderSlot(st) {
		return
	}
	clientID := manualHedgeOrderPrefix + "init" + strconv.FormatInt(time.Now().UnixNano(), 36)
	h.InitialClientID = clientID
	h.InitialTriggerPending = false
	// 请求发出前先持久化客户端订单号。即使进程在网络请求中途退出，
	// 重启后也会按同一 ID 查询，而不会重复开第二张反向仓。
	if !e.saveStateLocked() {
		h.InitialClientID = ""
		h.InitialTriggerPending = true
		st.Note = "反向开仓前无法保存运行状态，暂不下单，等待重试"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	openSide, positionSide := "SELL", "SHORT"
	if st.Side == -1 {
		openSide, positionSide = "BUY", "LONG"
	}
	o, err := e.cli.placeMarketWithClientOrderID(st.Symbol, openSide, FmtQty(qty, e.filts[st.Symbol]), e.hedge, positionSide, false, clientID)
	if err != nil {
		if recovered, qerr := e.cli.GetOrderByClientID(st.Symbol, clientID); qerr == nil && recovered != nil {
			o = recovered
			err = nil
		}
	}
	if err != nil {
		if manualHedgeOrderRejectedBeforeAcceptance(err) {
			// 明确的交易所拒单（例如保证金不足）不代表用户撤单，
			// 不能把本币种永久标记为 ManualOff；保留手动仓位，稍后
			// 自动重试，避免用户必须重新点击监控开关。
			h.InitialOrderID = 0
			h.InitialClientID = ""
			h.InitialTriggerPending = true
			st.Note = "反向开仓被交易所拒绝，已保留手动仓位，稍后自动重试：" + err.Error()
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.logf("[%s] 双向下移一格回补反向开%s被交易所拒绝，保留手动仓位并自动重试：%v", st.Symbol, sideName(-st.Side), err)
			e.saveStateLocked()
			return
		}
		st.Note = "反向开仓请求未确认，正在按订单号复核：" + err.Error()
		st.RetryAt = time.Now().Add(5 * time.Second)
		e.logf("[%s] 双向下移一格回补反向开%s请求未确认，客户端订单 %s：%v", st.Symbol, sideName(-st.Side), clientID, err)
		e.saveStateLocked()
		return
	}
	if o != nil {
		h.InitialOrderID = o.OrderID
		if o.ClientOrderID != "" {
			h.InitialClientID = o.ClientOrderID
		}
	}
	st.Note = fmt.Sprintf("已检测到手动%s仓位，已市价开相同数量反向%s，等待多空仓位确认", sideName(st.Side), sideName(-st.Side))
	st.RetryAt = time.Now().Add(2 * time.Second)
	e.logf("[%s] 检测到手动%s仓位，已提交相同数量反向%s：%s（客户端订单 %s）", st.Symbol, sideName(st.Side), sideName(-st.Side), FmtQty(qty, e.filts[st.Symbol]), h.InitialClientID)
	e.saveStateLocked()
}

func (e *Engine) startManualHedge(st *SymState, pos *PositionRisk, orders []Order, _ float64) {
	if st == nil || pos == nil || pos.Amt() == 0 {
		return
	}
	if !e.hedge {
		st.Note = "双向下移一格回补（赚取价差）需要币安双向持仓模式，当前账户为单向持仓，未执行"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	if leader := e.findManualHedgeLeaderLocked(st.Symbol); leader != nil && leader != st {
		st.HedgeChild = true
		st.HedgeLeaderKey = e.stateKey(leader)
		st.Enabled = false
		st.ManualOff = false
		return
	}
	// 没有 Hedge 状态时的孤儿单清理也可能超时；重启/空快照不能跳过
	// 已保存的撤单意图直接开反向仓，必须先查询确认旧单终态。
	if len(st.GridProgramCancelOrders) > 0 && !e.reconcileManualGridProgramCancels(st, orders) {
		return
	}
	if st.GridEntry > 0 || len(st.GridLevels) > 0 {
		if orders == nil || !e.cancelManualGridOrders(st, orders) {
			return
		}
		e.resetManualGridState(st)
		st.Note = "正在从普通网格切换到双向下移一格回补（赚取价差），旧网格已撤销"
		return
	}
	if st.TPOrder != 0 || st.SLOrder != 0 {
		if !e.cancelOurProtection(st) {
			return
		}
		return
	}
	// 本地状态丢失/损坏但交易所仍留有旧 mhedgegrid 单时，先撤旧单再接管
	// 当前真实仓位。不能直接建立新状态，否则会产生两套重叠网格。
	if orphaned := managedManualHedgeGridOrders(orders, st.Symbol); len(orphaned) > 0 {
		if !e.cancelManualHedgeOrderList(st, orphaned) {
			return
		}
		st.Note = fmt.Sprintf("启动时发现 %d 张遗留双向网格单，已撤销，等待挂单快照刷新后重新建立", len(orphaned))
		st.RetryAt = time.Now().Add(time.Second)
		e.logf("[%s] %s", st.Symbol, st.Note)
		e.saveStateLocked()
		return
	}
	qty := manualHedgeQty(pos)
	entry := pos.Entry()
	if qty <= 0 || entry <= 0 {
		return
	}
	if orders == nil {
		// 无法确认交易所是否还留有上次运行的 mhedgegrid 单时，绝不新开
		// 反向仓或新网格；等待挂单快照恢复后再安全接管。
		st.Note = "双向策略等待挂单快照，暂不建立反向仓，避免与遗留订单重复"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	e.manualHedgeSetLeaderFields(st, sideFromPosition(pos), pos)
	h := &ManualHedgeState{
		LeaderSide:            st.Side,
		InitialQty:            qty,
		BasePrice:             entry,
		Anchor:                entry,
		InitialPending:        true,
		InitialTriggerPending: true,
	}
	resetManualHedgePnlWindow(h)
	st.Hedge = h
	e.ensureManualHedgeChildLocked(st)
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	opposite := short
	if st.Side == -1 {
		opposite = long
	}
	if opposite != nil && manualHedgeQty(opposite) > e.manualHedgeQtyTolerance(st.Symbol) {
		if math.Abs(manualHedgeQty(opposite)-qty) > e.manualHedgeQtyTolerance(st.Symbol) {
			st.Note = fmt.Sprintf("发现已有反向仓位 %s，数量与手动仓位不一致，暂不接管", FmtQty(manualHedgeQty(opposite), e.filts[st.Symbol]))
			st.RetryAt = time.Now().Add(10 * time.Second)
			h.InitialPending = true
			e.saveStateLocked()
			return
		}
		e.completeManualHedgeInitial(st, long, short)
		return
	}
	st.Note = fmt.Sprintf("检测到手动%s仓，等待盈利达到 %.1f%% 后市价开相同数量反向仓", sideName(st.Side), manualHedgeReverseTriggerPct)
	st.RetryAt = time.Time{}
	e.logf("[%s] 检测到手动%s仓，等待其盈利达到 %.1f%% 后再市价开相同数量反向%s", st.Symbol, sideName(st.Side), manualHedgeReverseTriggerPct, sideName(-st.Side))
	e.saveStateLocked()
}

func (e *Engine) completeManualHedgeInitial(st *SymState, long, short *PositionRisk) {
	if st == nil || st.Hedge == nil || long == nil || short == nil {
		return
	}
	lt, stt := manualHedgeQty(long), manualHedgeQty(short)
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	if lt <= tol || stt <= tol || math.Abs(lt-stt) > tol {
		return
	}
	h := st.Hedge
	h.InitialPending = false
	h.InitialQty = math.Min(lt, stt)
	h.LongQty, h.ShortQty = lt, stt
	h.LongEntry, h.ShortEntry = long.Entry(), short.Entry()
	h.InitialNotional = lt*long.Entry() + stt*short.Entry()
	h.LongInitialNotional = lt * long.Entry()
	h.ShortInitialNotional = stt * short.Entry()
	h.BasePrice = long.Entry()
	h.Anchor = long.Entry()
	h.Fees = h.InitialNotional * e.cfg.GridOpenFeePct / 100
	h.LongFees = h.LongInitialNotional * e.cfg.GridOpenFeePct / 100
	h.ShortFees = h.ShortInitialNotional * e.cfg.GridOpenFeePct / 100
	h.RealizedPnl = 0
	h.LongRealizedPnl = 0
	h.ShortRealizedPnl = 0
	// 双向仓已确认时才开始本轮盈亏窗口，避免将此前手动加减仓的
	// realizedPnl/手续费带入。初始反向仓则按精确 orderId 单独查询。
	resetManualHedgePnlWindow(h)
	h.PnlInitialOrderID = h.InitialOrderID
	// 原始手动腿没有可可靠取得的订单号，先以配置费率作为基线；程序创建的
	// 反向腿会由 PnlInitialOrderID 精确读取实际手续费，不能重复估算。
	e.seedManualHedgeOpeningFeeBaseline(h)
	e.captureManualHedgePnlBoundary(st)
	h.Steps = 0
	h.ProfitExpandHighWater = 0
	h.ProfitExpandMargin = 0
	h.ProfitExpandRounds = 0
	h.ProfitExpandLongAnchor = 0
	h.ProfitExpandShortAnchor = 0
	h.LongGridStopped = false
	h.ShortGridStopped = false
	h.LongLevels = e.buildManualHedgeGridLevels(st.Symbol, 1, h.LongEntry, h.LongQty)
	h.ShortLevels = e.buildManualHedgeGridLevels(st.Symbol, -1, h.ShortEntry, h.ShortQty)
	h.GridInitialized = len(h.LongLevels) > 0 && len(h.ShortLevels) > 0
	if h.GridInitialized {
		st.Note = fmt.Sprintf("双向下移一格回补（赚取价差）已建立：多 %s / 空 %s，已准备上下两套独立限价网格", FmtQty(lt, e.filts[st.Symbol]), FmtQty(stt, e.filts[st.Symbol]))
	} else {
		st.Note = "双向仓已建立，但当前数量/价格精度不足以建立两套网格"
	}
	st.RetryAt = time.Time{}
	e.logf("[%s] 双向下移一格回补（赚取价差）已建立：多 %s@%s，空 %s@%s", st.Symbol, FmtQty(lt, e.filts[st.Symbol]), FmtPrice(long.Entry(), e.filts[st.Symbol]), FmtQty(stt, e.filts[st.Symbol]), FmtPrice(short.Entry(), e.filts[st.Symbol]))
	e.saveStateLocked()
}

// abandonManualHedgeInitial 保留用户原有仓位并停止本币种的双向策略。
// 初始反向开仓被保证金、风控或交易所拒绝时，绝不能为了“凑齐双向仓”
// 去市价平掉用户原本的手动仓位；用户可补足保证金后再手动打开监控。
func (e *Engine) abandonManualHedgeInitial(st *SymState, reason string) {
	if st == nil {
		return
	}
	if h := st.Hedge; h != nil && h.LeaderSide != 0 {
		childKey := sideKey(st.Symbol, -h.LeaderSide)
		if child := e.syms[childKey]; child != nil && child.HedgeChild && child.HedgeLeaderKey == e.stateKey(st) {
			child.HedgeChild = false
			child.HedgeLeaderKey = ""
			child.Enabled = false
			child.ManualOff = false
			child.Hedge = nil
			child.Phase = PhaseWaitPos
			child.Note = "双向策略未建立，未接管此方向仓位"
		}
	}
	st.Hedge = nil
	st.Phase = PhaseWaitPos
	st.Enabled = false
	st.ManualOff = true
	st.Note = reason + "；已停止该币双向策略，保留原手动仓位"
	st.RetryAt = time.Time{}
	e.logf("[%s] %s", st.Symbol, st.Note)
	e.saveStateLocked()
}

func (e *Engine) reconcileManualHedgeInitial(st *SymState, orders []Order, price float64) {
	if st == nil || st.Hedge == nil {
		return
	}
	if !st.RetryAt.IsZero() && time.Now().Before(st.RetryAt) {
		return
	}
	h := st.Hedge
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	if long != nil && short != nil && manualHedgeQty(long) > tol && manualHedgeQty(short) > tol {
		if math.Abs(manualHedgeQty(long)-manualHedgeQty(short)) <= tol {
			e.completeManualHedgeInitial(st, long, short)
			return
		}
		e.abandonManualHedgeInitial(st, "初始反向仓数量不一致，未自动平仓")
		return
	}
	resetInitial := func(note string) {
		st.Hedge = nil
		st.Phase = PhaseWaitPos
		st.Note = note
		st.RetryAt = time.Now().Add(5 * time.Second)
		e.saveStateLocked()
	}
	if h.InitialTriggerPending {
		leader := long
		if h.LeaderSide == -1 {
			leader = short
		}
		if leader == nil || manualHedgeQty(leader) <= tol {
			if long == nil && short == nil {
				resetInitial("手动仓位已平，等待新的手动持仓")
			} else {
				resetInitial("等待反向开仓期间主仓位已消失，已放弃本轮双向下移一格回补")
			}
			return
		}
		// 等待盈利期间如果用户手动加仓/减仓，以最新数量和均价为触发基准。
		if math.Abs(manualHedgeQty(leader)-h.InitialQty) > tol || math.Abs(leader.Entry()-h.BasePrice) > math.Max(1e-9, h.BasePrice*0.0002) {
			h.InitialQty = manualHedgeQty(leader)
			h.BasePrice = leader.Entry()
			h.Anchor = leader.Entry()
			st.QtyStr = FmtQty(h.InitialQty, e.filts[st.Symbol])
			st.Entry = leader.Entry()
			st.LastEntry = leader.Entry()
		}
		profitPct := manualHedgeInitialProfitPct(leader, price)
		if profitPct+1e-9 < manualHedgeReverseTriggerPct {
			st.Note = fmt.Sprintf("等待手动%s仓盈利 %.1f%% 后开反向仓（当前 %+.2f%%）", sideName(h.LeaderSide), manualHedgeReverseTriggerPct, profitPct)
			return
		}
		st.Note = fmt.Sprintf("手动%s仓已盈利 %+.2f%%，正在市价开相同数量反向仓", sideName(h.LeaderSide), profitPct)
		e.logf("[%s] 手动%s仓盈利 %+.2f%%，达到 %.1f%%触发值，准备市价开相同数量反向%s", st.Symbol, sideName(h.LeaderSide), profitPct, manualHedgeReverseTriggerPct, sideName(-h.LeaderSide))
		e.submitManualHedgeInitial(st, leader)
		return
	}
	// 必须先核对反向市价单的最终状态，再处理“当前仓位快照为空”。
	// 下单成功后的短暂同步窗口内，两个仓位都可能暂时读不到；如果此时
	// 直接清理状态，下一轮会再次开反向仓，造成重复对冲。
	if h.InitialOrderID <= 0 && h.InitialClientID == "" {
		if long == nil && short == nil {
			resetInitial("双向下移一格回补初始反向仓未形成，等待新的手动持仓")
		} else {
			leader := long
			if h.LeaderSide == -1 {
				leader = short
			}
			if leader == nil || manualHedgeQty(leader) <= tol {
				e.abandonManualHedgeInitial(st, "反向开仓订单引用丢失，无法确认对冲结果")
				return
			}
			// 明确拒单或状态保存失败后没有可查询的订单引用，保留
			// 手动仓位并重试，不能误走“人工撤单停止”分支。
			profitPct := manualHedgeInitialProfitPct(leader, price)
			if profitPct+1e-9 < manualHedgeReverseTriggerPct {
				h.InitialTriggerPending = true
				st.Note = fmt.Sprintf("等待手动%s仓盈利 %.1f%% 后重试开反向仓（当前 %+.2f%%）", sideName(h.LeaderSide), manualHedgeReverseTriggerPct, profitPct)
				return
			}
			e.submitManualHedgeInitial(st, leader)
		}
		return
	}
	pending := ManualHedgeOrder{OrderID: h.InitialOrderID, ClientID: h.InitialClientID, Qty: h.InitialQty}
	latest, err := e.lookupManualHedgeOrder(st, pending, orders)
	if err != nil {
		if isOrderNotFound(err) {
			if long == nil && short == nil {
				resetInitial("反向开仓订单已不存在，准备重试")
			} else {
				// 初始反向市价单没有查到且仍只有手动主仓时，优先
				// 认为是交易所拒单/订单引用过期，清除旧引用后自动重试。
				h.InitialOrderID = 0
				h.InitialClientID = ""
				h.InitialTriggerPending = true
				st.Note = "反向开仓订单未被确认，保留手动仓位，稍后自动重试"
				st.RetryAt = time.Now().Add(5 * time.Second)
				e.saveStateLocked()
			}
			return
		}
		st.Note = "反向开仓订单状态未知，暂停自动操作"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	status := strings.ToUpper(strings.TrimSpace(latest.Status))
	if status == "CANCELED" || status == "EXPIRED" || status == "REJECTED" {
		if long == nil && short == nil {
			resetInitial(fmt.Sprintf("反向开仓订单%s，准备重试", status))
		} else {
			h.InitialOrderID = 0
			h.InitialClientID = ""
			h.InitialTriggerPending = true
			st.Note = fmt.Sprintf("反向开仓订单%s，保留手动仓位，稍后自动重试", status)
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.saveStateLocked()
		}
		return
	}
	st.Note = fmt.Sprintf("反向%s订单状态 %s，等待多空仓位确认", sideName(-h.LeaderSide), status)
	st.RetryAt = time.Now().Add(2 * time.Second)
}

// reconcileManualHedgeExternalTP 处理用户在手机/其他端挂出的条件止盈。
// 条件单处于活动状态时不撤销双向网格；条件单真正成交后，双向组合已经
// 失去原来的配对基准，必须撤网格并保护性收口剩余多空仓，避免留下程序
// 创建的裸反向仓。条件单取消且仓位也已经为空时，按人工停止结束本轮。
func (e *Engine) reconcileManualHedgeExternalTP(st *SymState, orders []Order, price float64) bool {
	if st == nil || st.Hedge == nil || orders == nil {
		return true
	}
	h := st.Hedge
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	positionsGone := (long == nil || manualHedgeQty(long) <= e.manualHedgeQtyTolerance(st.Symbol)) &&
		(short == nil || manualHedgeQty(short) <= e.manualHedgeQtyTolerance(st.Symbol))
	leaderSide := h.LeaderSide
	if leaderSide == 0 {
		leaderSide = st.Side
	}
	findExternal := func() *Order {
		if ext := findExistingTP(orders, leaderSide, price, e.hedge); ext != nil {
			return ext
		}
		// 反向腿通常由程序创建，但如果用户也在该方向挂了条件止盈，
		// 同样视为组合外部退出信号，不能只保护主腿。
		return findExistingTP(orders, -leaderSide, price, e.hedge)
	}
	findTerminalExternal := func() *Order {
		if terminal := findTerminalExternalTP(orders, leaderSide, price, e.hedge); terminal != nil {
			return terminal
		}
		return findTerminalExternalTP(orders, -leaderSide, price, e.hedge)
	}

	// 活动中的外部止盈与本程序的配对网格共存，只记录状态，不暂停网格。
	if ext := findExternal(); ext != nil {
		if st.ExtTPOrder != ext.OrderID {
			e.logf("[%s] 检测到外部条件止盈 %s，双向网格继续运行", st.Symbol, describeOrder(ext))
		}
		st.ExtTP = describeOrder(ext)
		st.ExtTPOrder = ext.OrderID
		st.ExtTPFilled = false
		st.ExtTPCanceled = false
		if !h.Closing {
			st.Note = "外部条件止盈已挂，双向网格继续运行"
		}
		return true
	}

	// 订单可能已经从开放订单快照消失；先查终态，不能把它当成手动撤单。
	if st.ExtTPOrder == 0 {
		if terminal := findTerminalExternal(); terminal != nil {
			st.ExtTP = describeOrder(terminal)
			st.ExtTPOrder = terminal.OrderID
		}
	}
	if st.ExtTPOrder == 0 {
		return true
	}

	latest, err := e.getManagedTPOrder(st.Symbol, st.ExtTPOrder)
	if err != nil {
		if isOrderNotFound(err) && positionsGone {
			st.ExtTPCanceled = true
			e.beginManualHedgeClose(st, "外部条件止盈已取消且双向仓位已平，按人工停止结束本轮", true, orders)
			return false
		}
		st.Note = "外部条件止盈状态未知，双向网格暂不新增订单"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	}
	if latest == nil {
		st.Note = "外部条件止盈状态为空，双向网格暂不新增订单"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return false
	}
	status := strings.ToUpper(strings.TrimSpace(latest.Status))
	switch status {
	case "FILLED", "TRIGGERED", "FINISHED":
		st.ExtTPFilled = true
		e.beginManualHedgeClose(st, "外部条件止盈已成交，已撤销双向网格并收口组合", true, orders)
		return false
	case "CANCELED", "EXPIRED", "REJECTED":
		st.ExtTP = ""
		st.ExtTPOrder = 0
		st.ExtTPFilled = false
		st.ExtTPCanceled = true
		if positionsGone {
			e.beginManualHedgeClose(st, "外部条件止盈已取消且双向仓位已平，按人工停止结束本轮", true, orders)
			return false
		}
		st.Note = "外部条件止盈已取消，双向网格继续运行"
		st.RetryAt = time.Time{}
		return true
	default:
		st.Note = fmt.Sprintf("外部条件止盈状态 %s，双向网格继续运行", latest.Status)
		return true
	}
}

// manualHedgeApplyLeg 允许双向网格的两条腿独立记账。用户要求取消“必须
// 等量完整成交”的限制后，一条腿部分成交/撤单不再触发保护性平仓；已成交
// 的数量只记账一次，另一条腿继续按交易所实际状态等待或独立处理。
func manualHedgeApplyLeg(h *ManualHedgeState, item ManualHedgeOrder, qty, fillPrice, openFeePct, closeFeePct float64) bool {
	if h == nil || qty <= 0 || fillPrice <= 0 {
		return false
	}
	switch item.Kind {
	case "reduceLong":
		if h.LongQty <= 0 || qty > h.LongQty+1e-9 || h.LongEntry <= 0 {
			return false
		}
		pnl := qty * (fillPrice - h.LongEntry)
		h.RealizedPnl += pnl
		h.LongRealizedPnl += pnl
		h.LongQty -= qty
		fee := fillPrice * qty * closeFeePct / 100
		h.Fees += fee
		h.LongFees += fee
	case "addShort":
		h.ShortEntry = weighted(h.ShortEntry, h.ShortQty, fillPrice, qty)
		h.ShortQty += qty
		fee := fillPrice * qty * openFeePct / 100
		h.Fees += fee
		h.ShortFees += fee
	case "addLong":
		h.LongEntry = weighted(h.LongEntry, h.LongQty, fillPrice, qty)
		h.LongQty += qty
		fee := fillPrice * qty * openFeePct / 100
		h.Fees += fee
		h.LongFees += fee
	case "reduceShort":
		if h.ShortQty <= 0 || qty > h.ShortQty+1e-9 || h.ShortEntry <= 0 {
			return false
		}
		pnl := qty * (h.ShortEntry - fillPrice)
		h.RealizedPnl += pnl
		h.ShortRealizedPnl += pnl
		h.ShortQty -= qty
		fee := fillPrice * qty * closeFeePct / 100
		h.Fees += fee
		h.ShortFees += fee
	default:
		return false
	}
	if h.LongQty < 1e-12 {
		h.LongQty = 0
	}
	if h.ShortQty < 1e-12 {
		h.ShortQty = 0
	}
	// 成交后尽快刷新币安真实 realizedPnl/commission，避免用旧快照触发组合止盈。
	h.PnlNextSyncAt = time.Time{}
	return true
}

func manualHedgeApplyPair(h *ManualHedgeState, direction int, qty, addPrice, reducePrice, openFeePct, closeFeePct float64) bool {
	if h == nil || qty <= 0 || addPrice <= 0 || reducePrice <= 0 {
		return false
	}
	if direction > 0 {
		if qty > h.LongQty+1e-9 || h.LongQty-qty <= 0 || h.ShortQty+qty <= 0 {
			return false
		}
		pnl := qty * (reducePrice - h.LongEntry)
		h.RealizedPnl += pnl
		h.LongRealizedPnl += pnl
		h.LongQty -= qty
		h.ShortEntry = weighted(h.ShortEntry, h.ShortQty, addPrice, qty)
		h.ShortQty += qty
		longFee := reducePrice * qty * closeFeePct / 100
		shortFee := addPrice * qty * openFeePct / 100
		h.LongFees += longFee
		h.ShortFees += shortFee
	} else {
		if qty > h.ShortQty+1e-9 || h.ShortQty-qty <= 0 || h.LongQty+qty <= 0 {
			return false
		}
		pnl := qty * (h.ShortEntry - reducePrice)
		h.RealizedPnl += pnl
		h.ShortRealizedPnl += pnl
		h.ShortQty -= qty
		h.LongEntry = weighted(h.LongEntry, h.LongQty, addPrice, qty)
		h.LongQty += qty
		shortFee := reducePrice * qty * closeFeePct / 100
		longFee := addPrice * qty * openFeePct / 100
		h.ShortFees += shortFee
		h.LongFees += longFee
	}
	if h.LongQty < 1e-12 {
		h.LongQty = 0
	}
	if h.ShortQty < 1e-12 {
		h.ShortQty = 0
	}
	h.Fees += addPrice*qty*openFeePct/100 + reducePrice*qty*closeFeePct/100
	h.Steps++
	h.PnlNextSyncAt = time.Time{}
	return true
}

func (e *Engine) manualHedgePairAllowed(h *ManualHedgeState, direction int, qty float64) bool {
	if h == nil || qty <= e.manualHedgeQtyTolerance("") {
		return false
	}
	longQty, shortQty := h.LongQty, h.ShortQty
	if direction > 0 {
		longQty -= qty
		shortQty += qty
	} else {
		longQty += qty
		shortQty -= qty
	}
	tol := 1e-9
	if longQty <= tol || shortQty <= tol {
		return false
	}
	ratio := longQty / shortQty
	if ratio < 1 {
		ratio = 1 / ratio
	}
	return ratio <= manualHedgeMaxSideRatio+1e-9
}

func (e *Engine) manualHedgeStepQty(st *SymState) float64 {
	if st == nil || st.Hedge == nil {
		return 0
	}
	levels := e.cfg.ManualGridLevels
	if levels < 1 {
		levels = 1
	}
	qty := st.Hedge.InitialQty / float64(levels+1)
	return e.roundManualGridQty(st.Symbol, qty)
}

func (e *Engine) manualHedgePairSpecs(st *SymState, direction int, price float64, qty float64) []ManualHedgeOrder {
	if direction > 0 {
		return []ManualHedgeOrder{
			{Direction: 1, Kind: "reduceLong", Side: "SELL", PositionSide: "LONG", Qty: qty, Price: price},
			{Direction: 1, Kind: "addShort", Side: "SELL", PositionSide: "SHORT", Qty: qty, Price: price},
		}
	}
	return []ManualHedgeOrder{
		{Direction: -1, Kind: "addLong", Side: "BUY", PositionSide: "LONG", Qty: qty, Price: price},
		{Direction: -1, Kind: "reduceShort", Side: "BUY", PositionSide: "SHORT", Qty: qty, Price: price},
	}
}

func manualHedgeReduceLeg(kind string) bool {
	return kind == "reduceLong" || kind == "reduceShort"
}

func manualHedgeLevelsForSide(h *ManualHedgeState, side int) *[]ManualGridLevel {
	if h == nil {
		return nil
	}
	if side > 0 {
		return &h.LongLevels
	}
	return &h.ShortLevels
}

func (e *Engine) manualHedgeLevelOrder(side int, level *ManualGridLevel) ManualHedgeOrder {
	if level == nil {
		return ManualHedgeOrder{}
	}
	item := ManualHedgeOrder{
		Direction:  side,
		Qty:        level.Qty,
		Price:      level.Price,
		OrderID:    level.OrderID,
		ClientID:   level.ClientOrderID,
		AppliedQty: level.AppliedQty,
	}
	if side > 0 {
		item.Kind, item.Side, item.PositionSide = "reduceLong", "SELL", "LONG"
		if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
			item.Kind, item.Side = "addLong", "BUY"
		}
	} else {
		item.Kind, item.Side, item.PositionSide = "reduceShort", "BUY", "SHORT"
		if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
			item.Kind, item.Side = "addShort", "SELL"
		}
	}
	return item
}

// buildManualHedgeGridLevels 为一侧仓位建立独立的动态减仓/回补档。
// 首次减仓后反向隔两格回补，回补后在盈利方向一格减仓。多仓下移，
// 空仓上移，每档固定间隔持久化保存。两边互不配对，
// 因此一边被手动撤销或平仓时不会误撤另一边。
func (e *Engine) buildManualHedgeGridLevels(symbol string, side int, entry, qty float64) []ManualGridLevel {
	if entry <= 0 || qty <= 0 || side == 0 || e.cfg.ManualGridRangePct <= 0 {
		return nil
	}
	count := e.cfg.ManualGridLevels
	if count < 1 {
		count = 1
	}
	for candidate := count; candidate >= 1; candidate-- {
		chunk := e.roundManualGridQty(symbol, qty/float64(candidate))
		if chunk <= e.qtyTolerance(symbol) {
			continue
		}
		levels := make([]ManualGridLevel, 0, candidate)
		priceIndex := map[string]int{}
		previousPrice := e.roundManualGridReplenishPrice(symbol, side, entry)
		for i := 1; i <= candidate; i++ {
			levelQty := chunk
			if i == candidate {
				levelQty = e.roundManualGridQty(symbol, qty-chunk*float64(candidate-1))
			}
			if levelQty <= e.qtyTolerance(symbol) {
				continue
			}
			price := entry * (1 + float64(side)*e.cfg.ManualGridRangePct/100*float64(i)/float64(candidate))
			price = e.roundManualGridPrice(symbol, side, price)
			if price <= 0 {
				continue
			}
			key := e.manualGridPriceKey(symbol, price)
			if previous, ok := priceIndex[key]; ok {
				levels[previous].Qty = e.roundManualGridQty(symbol, levels[previous].Qty+levelQty)
				previousPrice = price
				continue
			}
			priceIndex[key] = len(levels)
			level := ManualGridLevel{
				Price:          price,
				ClosePrice:     price,
				ReplenishPrice: previousPrice,
				DynamicStep:    e.dynamicGridStep(symbol, side, entry*e.cfg.ManualGridRangePct/100/float64(candidate)),
				Qty:            levelQty,
				Role:           "close",
			}
			e.updateDynamicReplenishPrice(symbol, side, &level)
			if level.ReplenishPrice <= 0 {
				levels = nil
				break
			}
			levels = append(levels, level)
			previousPrice = price
		}
		if len(levels) == 0 {
			continue
		}
		valid := true
		for _, level := range levels {
			if level.Qty+e.qtyTolerance(symbol) < e.manualGridMinQty(symbol, level.ClosePrice) ||
				level.Qty+e.qtyTolerance(symbol) < e.manualGridMinQty(symbol, level.ReplenishPrice) {
				valid = false
				break
			}
		}
		if valid {
			return levels
		}
	}
	return nil
}

const (
	// 组合新增净盈利的一半进入扩展保证金池，再由多、空各平分一次。
	// 每个方向实际可挂名义价值 = 新增净盈利 × 50% × 50% × 方向杠杆。
	manualHedgeProfitExpandPoolShare = 0.50
	manualHedgeProfitExpandSideShare = 0.50
)

// manualHedgeExpansionAnchor 返回双向网格现有的外边界。做空扩展从多仓
// 顶部减仓边界向上开始，做多扩展从空仓底部减仓边界向下开始。
func (e *Engine) manualHedgeExpansionAnchor(h *ManualHedgeState, side int) float64 {
	if h == nil {
		return 0
	}
	if side > 0 && h.ProfitExpandLongAnchor > 0 {
		return h.ProfitExpandLongAnchor
	}
	if side < 0 && h.ProfitExpandShortAnchor > 0 {
		return h.ProfitExpandShortAnchor
	}
	levels := h.ShortLevels
	if side < 0 {
		levels = h.LongLevels
	}
	anchor := 0.0
	for _, level := range levels {
		price := level.ClosePrice
		if price <= 0 {
			price = level.Price
		}
		if price <= 0 {
			continue
		}
		if anchor <= 0 || (side > 0 && price < anchor) || (side < 0 && price > anchor) {
			anchor = price
		}
	}
	return anchor
}

// manualHedgeProfitExpansionBase 将扩展基准移动到当前价格的安全外侧。
// 这样即使行情已经越过原边界，也不会把“限价扩展单”提交成可立即成交的单。
func (e *Engine) manualHedgeProfitExpansionBase(symbol string, side int, anchor, mark float64) float64 {
	if anchor <= 0 {
		return 0
	}
	if mark <= 0 {
		return anchor
	}
	if side < 0 && anchor <= mark { // 新开空单必须挂在当前价上方
		return e.roundManualGridPrice(symbol, 1, mark)
	}
	if side > 0 && anchor >= mark { // 新开多单必须挂在当前价下方
		return e.roundManualGridPrice(symbol, -1, mark)
	}
	return anchor
}

// buildManualHedgeProfitExpansionLevels 创建一批网格外侧的“开仓 + 相邻一格减仓”档。
// short: 在顶部之上预挂 SELL/SHORT，成交后在下一格下方 BUY/SHORT 减仓；
// long:  在底部之下预挂 BUY/LONG，成交后在下一格上方 SELL/LONG 减仓。
// 全部仍是 LIMIT + GTC，由既有的 Role=open/close 回补状态机续接。
func (e *Engine) buildManualHedgeProfitExpansionLevels(symbol string, side int, anchor, quoteNotional float64) []ManualGridLevel {
	if side == 0 || anchor <= 0 || quoteNotional <= 0 || e.cfg.ManualGridRangePct <= 0 {
		return nil
	}
	count := e.cfg.ManualGridLevels
	if count < 1 {
		count = 1
	}
	for candidate := count; candidate >= 1; candidate-- {
		perLevelNotional := quoteNotional / float64(candidate)
		previousPrice := anchor
		levels := make([]ManualGridLevel, 0, candidate)
		seen := map[string]bool{}
		valid := true
		for i := 1; i <= candidate; i++ {
			// side=SHORT 时向上，side=LONG 时向下；首档位于边界之外一格，
			// 因而始终是普通、非市价化的 GTC 限价开仓单。
			rawPrice := anchor * (1 - float64(side)*e.cfg.ManualGridRangePct/100*float64(i)/float64(candidate))
			price := e.roundManualGridPrice(symbol, -side, rawPrice)
			if price <= 0 || (side < 0 && price <= previousPrice) || (side > 0 && price >= previousPrice) {
				valid = false
				break
			}
			key := e.manualGridPriceKey(symbol, price)
			if seen[key] {
				valid = false
				break
			}
			seen[key] = true
			qty := e.roundManualGridQty(symbol, perLevelNotional/price)
			if qty <= e.qtyTolerance(symbol) ||
				qty+e.qtyTolerance(symbol) < e.manualGridMinQty(symbol, price) ||
				qty+e.qtyTolerance(symbol) < e.manualGridMinQty(symbol, previousPrice) {
				valid = false
				break
			}
			levels = append(levels, ManualGridLevel{
				Price:          price,
				ClosePrice:     previousPrice,
				ReplenishPrice: price,
				DynamicStep:    e.dynamicGridStep(symbol, side, math.Abs(previousPrice-price)),
				Qty:            qty,
				Role:           "open",
				Expansion:      true,
			})
			previousPrice = price
		}
		if valid && len(levels) == candidate {
			return levels
		}
	}
	return nil
}

func manualHedgePositionLeverage(pos *PositionRisk) (float64, bool) {
	if pos == nil {
		return 0, false
	}
	leverage, ok := parsePositionNumber(pos.Leverage)
	return leverage, ok && leverage > 0
}

// maybeExpandManualHedgeProfitGrid 把“新增组合净盈利”的一半作为保证金池，
// 多空各分一半后按各自杠杆转换成名义价值，预挂在网格外侧。
// 同一段盈利仅在两个方向都能通过交易精度/最小名义价值校验后才会记入高水位。
func (e *Engine) maybeExpandManualHedgeProfitGrid(st *SymState, long, short *PositionRisk, mark, net float64, pnlSynced bool) bool {
	if e == nil || st == nil || st.Hedge == nil || !e.cfg.ManualGridProfitExpand || !pnlSynced || net <= 0 {
		return false
	}
	h := st.Hedge
	if h.LongGridStopped || h.ShortGridStopped || h.Closing || net <= h.ProfitExpandHighWater+1e-8 {
		return false
	}
	longLeverage, longOK := manualHedgePositionLeverage(long)
	shortLeverage, shortOK := manualHedgePositionLeverage(short)
	if !longOK || !shortOK {
		st.Note = "盈利扩展等待读取多空两边杠杆"
		return false
	}
	newProfit := net - h.ProfitExpandHighWater
	marginPool := newProfit * manualHedgeProfitExpandPoolShare
	longNotional := marginPool * manualHedgeProfitExpandSideShare * longLeverage
	shortNotional := marginPool * manualHedgeProfitExpandSideShare * shortLeverage
	longBase := e.manualHedgeProfitExpansionBase(st.Symbol, 1, e.manualHedgeExpansionAnchor(h, 1), mark)
	shortBase := e.manualHedgeProfitExpansionBase(st.Symbol, -1, e.manualHedgeExpansionAnchor(h, -1), mark)
	longLevels := e.buildManualHedgeProfitExpansionLevels(st.Symbol, 1, longBase, longNotional)
	shortLevels := e.buildManualHedgeProfitExpansionLevels(st.Symbol, -1, shortBase, shortNotional)
	if len(longLevels) == 0 || len(shortLevels) == 0 {
		// 不推进高水位；等净盈利增大到足够覆盖交易所最小数量后再重试。
		return false
	}
	if len(h.LongLevels)+len(longLevels) > manualHedgeMaxLevelsPerSide || len(h.ShortLevels)+len(shortLevels) > manualHedgeMaxLevelsPerSide {
		st.Note = fmt.Sprintf("盈利扩展已达到每方向最多 %d 档的安全上限，保留现有网格，不再追加挂单", manualHedgeMaxLevelsPerSide)
		return false
	}
	h.LongLevels = append(h.LongLevels, longLevels...)
	h.ShortLevels = append(h.ShortLevels, shortLevels...)
	h.ProfitExpandLongAnchor = longLevels[len(longLevels)-1].Price
	h.ProfitExpandShortAnchor = shortLevels[len(shortLevels)-1].Price
	h.ProfitExpandHighWater = net
	h.ProfitExpandMargin += marginPool
	h.ProfitExpandRounds++
	st.Note = fmt.Sprintf("盈利扩展第%d轮：新增净盈利 %.4f USDT，保证金池 %.4f；多仓外侧预挂 %d 档、空仓外侧预挂 %d 档", h.ProfitExpandRounds, newProfit, marginPool, len(longLevels), len(shortLevels))
	e.logf("[%s] %s", st.Symbol, st.Note)
	return true
}

func (e *Engine) repriceManualHedgeExpansionLevel(st *SymState, side int, level *ManualGridLevel, mark float64) bool {
	if st == nil || level == nil || !level.Expansion || mark <= 0 {
		return false
	}
	if (side > 0 && level.Price < mark) || (side < 0 && level.Price > mark) {
		return true
	}
	count := e.cfg.ManualGridLevels
	if count < 1 {
		count = 1
	}
	spacing := e.cfg.ManualGridRangePct / 100 / float64(count)
	raw := mark * (1 - float64(side)*spacing)
	price := e.roundManualGridPrice(st.Symbol, -side, raw)
	closePrice := e.roundManualGridPrice(st.Symbol, side, mark)
	if price <= 0 || closePrice <= 0 || (side > 0 && price >= mark) || (side < 0 && price <= mark) {
		return false
	}
	level.Price = price
	level.ReplenishPrice = price
	level.ClosePrice = closePrice
	level.DynamicStep = e.dynamicGridStep(st.Symbol, side, math.Abs(closePrice-price))
	if side > 0 {
		if st.Hedge.ProfitExpandLongAnchor <= 0 || price < st.Hedge.ProfitExpandLongAnchor {
			st.Hedge.ProfitExpandLongAnchor = price
		}
	} else if st.Hedge.ProfitExpandShortAnchor <= 0 || price > st.Hedge.ProfitExpandShortAnchor {
		st.Hedge.ProfitExpandShortAnchor = price
	}
	return true
}

// 当组合已不再盈利时，撤销尚未有任何成交的扩展开仓单。已部分成交或已经
// 切换为减仓的档位继续保留，避免新增仓位失去对应退出订单。
func (e *Engine) trimUnfundedManualHedgeExpansion(st *SymState, orders []Order, net float64) bool {
	if st == nil || st.Hedge == nil || !e.cfg.ManualGridProfitExpand || net > 0 {
		return true
	}
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	items := make([]ManualHedgeOrder, 0)
	collect := func(side int, levels []ManualGridLevel) {
		for i := range levels {
			level := &levels[i]
			if level.Expansion && strings.EqualFold(level.Role, "open") && level.AppliedQty <= tol && manualHedgeLevelHasOrder(*level) {
				items = append(items, e.manualHedgeLevelOrder(side, level))
			}
		}
	}
	collect(1, st.Hedge.LongLevels)
	collect(-1, st.Hedge.ShortLevels)
	if len(items) > 0 && !e.cancelManualHedgeOrderList(st, items) {
		return false
	}
	filter := func(levels []ManualGridLevel) []ManualGridLevel {
		out := levels[:0]
		for _, level := range levels {
			if level.Expansion && strings.EqualFold(level.Role, "open") && level.AppliedQty <= tol {
				continue
			}
			out = append(out, level)
		}
		return out
	}
	before := len(st.Hedge.LongLevels) + len(st.Hedge.ShortLevels)
	st.Hedge.LongLevels = filter(st.Hedge.LongLevels)
	st.Hedge.ShortLevels = filter(st.Hedge.ShortLevels)
	if len(st.Hedge.LongLevels)+len(st.Hedge.ShortLevels) != before {
		st.Note = "组合净盈利已回落至零，已撤销尚未成交的盈利扩展开仓单"
		st.RetryAt = time.Now().Add(time.Second)
		e.logf("[%s] %s", st.Symbol, st.Note)
		e.saveStateLocked()
		return false
	}
	return true
}

// manualHedgeTargetReached 仅用于未开启盈利扩展的双向网格。开启扩展后，
// 组合目标不再自动双平，策略会持续使用后续新增盈利向网格外侧挂限价单。
func (e *Engine) manualHedgeTargetReached(h *ManualHedgeState, net float64, pnlSynced bool) bool {
	if e == nil || h == nil || e.cfg.ManualGridProfitExpand || !pnlSynced {
		return false
	}
	target := h.InitialNotional * e.cfg.ManualGridRangePct / 100
	return target > 0 && net >= target
}

func manualHedgeLevelHasOrder(level ManualGridLevel) bool {
	return level.OrderID > 0 || strings.TrimSpace(level.ClientOrderID) != ""
}

func manualHedgeSideHasReentry(e *Engine, h *ManualHedgeState, side int) bool {
	levels := manualHedgeLevelsForSide(h, side)
	if levels == nil {
		return false
	}
	tol := e.manualHedgeQtyTolerance("")
	for _, level := range *levels {
		if strings.EqualFold(strings.TrimSpace(level.Role), "open") && level.Qty > tol && level.Price > 0 {
			return true
		}
	}
	return false
}

// placeManualHedgeLimitOrder 统一双向网格/回补的下单入口。
// 这里明确使用手开网格的 LIMIT + GTC 接口，避免后续调整双向策略时
// 不小心把回补逻辑改成市价单。对冲模式下 positionSide 也必须保留，
// 否则多空两腿会被币安合并或误开到错误的一侧。
func (e *Engine) placeManualHedgeLimitOrder(st *SymState, item ManualHedgeOrder) (*Order, error) {
	if e == nil || e.cli == nil || st == nil {
		return nil, fmt.Errorf("缺少交易客户端或币种状态")
	}
	if item.Qty <= 0 || item.Price <= 0 || item.Side == "" || item.PositionSide == "" {
		return nil, fmt.Errorf("双向网格限价单参数无效")
	}
	return e.cli.PlaceManualGridLimitWithClientOrderID(
		st.Symbol,
		item.Side,
		FmtQty(item.Qty, e.filts[st.Symbol]),
		FmtPrice(item.Price, e.filts[st.Symbol]),
		item.ClientID,
		e.hedge,
		item.PositionSide,
		manualHedgeReduceLeg(item.Kind),
	)
}

func manualHedgePositionSide(side int) string {
	if side > 0 {
		return "LONG"
	}
	return "SHORT"
}

// cancelManualHedgeSideOrders 只撤销指定 positionSide 的双向独立网格订单。
// 不会因为多仓方向被用户撤单/平仓而误撤空仓方向的网格。
func (e *Engine) cancelManualHedgeSideOrders(st *SymState, side int, orders []Order) bool {
	if st == nil || st.Hedge == nil {
		return true
	}
	items := make([]ManualHedgeOrder, 0)
	if levels := manualHedgeLevelsForSide(st.Hedge, side); levels != nil {
		for _, level := range *levels {
			if manualHedgeLevelHasOrder(level) {
				items = append(items, e.manualHedgeLevelOrder(side, &level))
			}
		}
	}
	for _, o := range orders {
		if !isManagedManualHedgeID(o.ClientOrderID) || !strings.EqualFold(o.Symbol, st.Symbol) {
			continue
		}
		if strings.EqualFold(strings.TrimSpace(o.PositionSide), manualHedgePositionSide(side)) {
			items = append(items, ManualHedgeOrder{OrderID: o.OrderID, ClientID: o.ClientOrderID})
		}
	}
	return e.cancelManualHedgeOrderList(st, items)
}

// stopManualHedgeDirection 结束一侧的独立网格，但保留另一侧策略和仓位。
// 这是“手动撤单/手动平仓”的方向级处理，不会自动把另一侧保护性平掉。
func (e *Engine) stopManualHedgeDirection(st *SymState, side int, orders []Order, reason string) bool {
	if st == nil || st.Hedge == nil {
		return true
	}
	h := st.Hedge
	if len(h.Pending) > 0 {
		// 兼容旧版“配对订单”状态：旧状态无法安全拆成独立方向，
		// 先撤掉旧配对引用，下一轮按当前多空仓位重建新网格。
		if !e.cancelManualHedgeOrders(st, orders) {
			return false
		}
		h.Pending = nil
	}
	if !e.cancelManualHedgeSideOrders(st, side, orders) {
		return false
	}
	if levels := manualHedgeLevelsForSide(h, side); levels != nil {
		*levels = nil
	}
	if side > 0 {
		h.LongGridStopped = true
		if pos := e.positionForHedgeSideLocked(st.Symbol, side); pos == nil || manualHedgeQty(pos) <= e.manualHedgeQtyTolerance(st.Symbol) {
			h.LongQty = 0
		} else {
			h.LongQty, h.LongEntry = manualHedgeQty(pos), pos.Entry()
		}
	} else {
		h.ShortGridStopped = true
		if pos := e.positionForHedgeSideLocked(st.Symbol, side); pos == nil || manualHedgeQty(pos) <= e.manualHedgeQtyTolerance(st.Symbol) {
			h.ShortQty = 0
		} else {
			h.ShortQty, h.ShortEntry = manualHedgeQty(pos), pos.Entry()
		}
	}
	st.Note = reason
	e.logf("[%s] %s；仅撤销%s方向双向网格订单，另一方向继续", st.Symbol, reason, sideName(side))
	e.saveStateLocked()
	return true
}

func (e *Engine) positionForHedgeSideLocked(symbol string, side int) *PositionRisk {
	if e == nil || e.posMap == nil {
		return nil
	}
	return e.posMap[sideKey(symbol, side)]
}

// placeManualHedgeGridSide 预挂一侧全部减仓档；回补档在对应减仓成交后
// 立即切换到相邻价格，并仍然通过同一个 LIMIT + GTC 入口提交。
func (e *Engine) placeManualHedgeGridSide(st *SymState, side int, currentQty float64) bool {
	if st == nil || st.Hedge == nil || e.cli == nil {
		return false
	}
	if !st.RetryAt.IsZero() && time.Now().Before(st.RetryAt) {
		return false
	}
	h := st.Hedge
	if (side > 0 && h.LongGridStopped) || (side < 0 && h.ShortGridStopped) {
		return true
	}
	levels := manualHedgeLevelsForSide(h, side)
	if levels == nil {
		return true
	}
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	reservedClose := 0.0
	for _, level := range *levels {
		if strings.EqualFold(strings.TrimSpace(level.Role), "close") && manualHedgeLevelHasOrder(level) {
			remaining := level.Qty - level.AppliedQty
			if remaining <= tol {
				remaining = level.Qty
			}
			reservedClose += remaining
		}
	}
	hadError := false
	for i := range *levels {
		level := &(*levels)[i]
		e.ensureDynamicGridLevel(st.Symbol, side, 0, level)
		if level.RetryAfterMS > time.Now().UnixMilli() {
			hadError = true
			continue
		}
		if level.Filled || level.Qty <= tol || manualHedgeLevelHasOrder(*level) {
			continue
		}
		role := strings.ToLower(strings.TrimSpace(level.Role))
		if role == "" {
			role = "close"
			level.Role = role
		}
		if role == "open" && level.Expansion {
			mark := e.prices[st.Symbol]
			if !e.repriceManualHedgeExpansionLevel(st, side, level, mark) {
				st.Note = fmt.Sprintf("双向%s方向盈利扩展单已越过当前价，等待重新定位到安全外侧", sideName(side))
				st.RetryAt = time.Now().Add(time.Second)
				return false
			}
		}
		submittedQty := level.Qty
		if level.Price <= 0 {
			st.Note = "动态双向网格价格已到非正数边界，保留仓位并暂停该档"
			hadError = true
			continue
		}
		reduceOnly := role != "open"
		if reduceOnly {
			available := currentQty - reservedClose
			if available <= tol {
				continue
			}
			if submittedQty > available {
				submittedQty = e.roundManualGridQty(st.Symbol, available)
				if submittedQty <= tol {
					continue
				}
				level.Qty = submittedQty
			}
		}
		if submittedQty+tol < e.manualGridMinQty(st.Symbol, level.Price) {
			continue
		}
		if !e.reserveManualHedgeOrderSlot(st) {
			return false
		}
		item := e.manualHedgeLevelOrder(side, level)
		item.Qty = submittedQty
		item.ClientID = manualHedgeOrderPrefix + "grid" + strconv.FormatInt(time.Now().UnixNano(), 36)
		level.ClientOrderID = item.ClientID
		level.OrderID = 0
		level.AppliedQty = 0
		// 先落盘“准备提交”的客户端订单号。网络超时或进程退出后可据此
		// 精确查询交易所结果，不能把同一档再提交一次。
		if !e.saveStateLocked() {
			clearManualGridOrder(level)
			st.Note = fmt.Sprintf("双向%s方向第%d档下单前状态保存失败，已暂停提交", sideName(side), i+1)
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		o, err := e.placeManualHedgeLimitOrder(st, item)
		if err != nil {
			definitelyRejected := manualHedgeOrderRejectedBeforeAcceptance(err)
			if definitelyRejected {
				clearManualGridOrder(level)
				e.saveStateLocked()
			}
			st.Note = fmt.Sprintf("双向%s方向%sGTC限价单下单失败：%v", sideName(side), map[bool]string{true: "减仓", false: "回补"}[reduceOnly], err)
			st.RetryAt = time.Now().Add(10 * time.Second)
			e.logf("[%s] 双向%s方向第%d档%s限价单下单失败：%v —— 10秒后重试", st.Symbol, sideName(side), i+1, map[bool]string{true: "减仓", false: "回补"}[reduceOnly], err)
			if reduceOnly {
				reservedClose += submittedQty
			}
			hadError = true
			if definitelyRejected {
				// -1015 等明确拒单后继续尝试其余档位只会重复触发限流；
				// 等待窗口释放后从本档继续，已经成功挂出的订单保持不动。
				break
			}
			continue
		}
		if o == nil || o.OrderID <= 0 {
			st.Note = fmt.Sprintf("双向%s方向第%d档GTC限价单未返回有效订单号", sideName(side), i+1)
			st.RetryAt = time.Now().Add(10 * time.Second)
			if reduceOnly {
				reservedClose += submittedQty
			}
			hadError = true
			continue
		}
		level.OrderID = o.OrderID
		if o.ClientOrderID != "" {
			level.ClientOrderID = o.ClientOrderID
		}
		if reduceOnly {
			reservedClose += submittedQty
		}
		e.saveStateLocked()
		e.logf("[%s] 已预挂双向%s方向%s第%d/%d档 GTC限价单：数量 %s，价格 %s (订单#%d)", st.Symbol, sideName(side), map[bool]string{true: "减仓", false: "回补"}[reduceOnly], i+1, len(*levels), FmtQty(submittedQty, e.filts[st.Symbol]), FmtPrice(level.Price, e.filts[st.Symbol]), o.OrderID)
	}
	return !hadError
}

func (e *Engine) placeManualHedgePairs(st *SymState, price float64) {
	if st == nil || st.Hedge == nil || e.cli == nil {
		return
	}
	h := st.Hedge
	if len(h.Pending) > 0 || time.Now().Before(h.RetryAt) {
		return
	}
	levels := e.cfg.ManualGridLevels
	if levels < 1 {
		levels = 1
	}
	if h.Steps >= levels {
		st.Note = fmt.Sprintf("双向网格已完成%d/%d组，等待组合净收益达到 %.2f%%", h.Steps, levels, e.cfg.ManualGridRangePct)
		return
	}
	if price <= 0 {
		price = h.Anchor
	}
	spacing := e.cfg.ManualGridRangePct / float64(levels) / 100
	if spacing <= 0 || h.Anchor <= 0 {
		st.Note = "双向网格区间或锚点无效，暂停挂单"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	up := e.roundManualGridPrice(st.Symbol, 1, h.Anchor*(1+spacing))
	down := e.roundManualGridPrice(st.Symbol, -1, h.Anchor*(1-spacing))
	qty := e.manualHedgeStepQty(st)
	if qty <= e.qtyTolerance(st.Symbol) {
		st.Note = "双向网格每档数量低于交易所精度，未挂单"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	choose := make([]struct {
		direction int
		price     float64
	}, 0, 2)
	canUp := price <= 0 || price < up
	canDown := price <= 0 || price > down
	// 双向模式在安全可挂的前提下同时预挂上下两边；只有已经被当前价
	// 越过的方向跳过，避免把过期价位重新挂成可立即成交的市价单。
	if canDown {
		choose = append(choose, struct {
			direction int
			price     float64
		}{-1, down})
	}
	if canUp && h.Steps+len(choose) < levels {
		choose = append(choose, struct {
			direction int
			price     float64
		}{1, up})
	}
	if len(choose) == 0 {
		st.Note = "当前价已越过下一网格价，等待价格回到可挂区间"
		return
	}
	for _, item := range choose {
		if item.price <= 0 || !e.manualHedgePairAllowed(h, item.direction, qty) || qty+e.qtyTolerance(st.Symbol) < e.manualGridMinQty(st.Symbol, item.price) {
			continue
		}
		items := e.manualHedgePairSpecs(st, item.direction, item.price, qty)
		for i := range items {
			items[i].ClientID = manualHedgeOrderPrefix + strconv.FormatInt(time.Now().UnixNano(), 36)
			o, err := e.placeManualHedgeLimitOrder(st, items[i])
			if err != nil {
				// 保留客户端订单号，后续先核对是否已被交易所接受；
				// 任何一条腿失败都不再继续挂下一条，转保护性收口。
				h.Pending = append(h.Pending, items[i])
				st.Note = "双向网格GTC限价配对下单失败，进入保护性收口：" + err.Error()
				e.logf("[%s] 双向网格%s腿下单失败：%v", st.Symbol, items[i].Kind, err)
				e.beginManualHedgeClose(st, "双向网格配对下单失败", true, nil)
				return
			}
			if o != nil {
				items[i].OrderID = o.OrderID
				if o.ClientOrderID != "" {
					items[i].ClientID = o.ClientOrderID
				}
			}
			h.Pending = append(h.Pending, items[i])
		}
		st.Note = fmt.Sprintf("双向网格已预挂%s GTC限价配对单：价格 %s，数量 %s", map[int]string{1: "上方", -1: "下方"}[item.direction], FmtPrice(item.price, e.filts[st.Symbol]), FmtQty(qty, e.filts[st.Symbol]))
		e.logf("[%s] 已预挂双向网格%s GTC限价配对单：价格 %s，数量 %s", st.Symbol, map[int]string{1: "上方", -1: "下方"}[item.direction], FmtPrice(item.price, e.filts[st.Symbol]), FmtQty(qty, e.filts[st.Symbol]))
	}
	e.saveStateLocked()
}

type manualHedgeObservation struct {
	index   int
	pending ManualHedgeOrder
	order   *Order
	status  string
	filled  float64
}

func (e *Engine) reconcileManualHedgePending(st *SymState, orders []Order) {
	if st == nil || st.Hedge == nil || len(st.Hedge.Pending) == 0 {
		return
	}
	h := st.Hedge
	observed := make([]manualHedgeObservation, 0, len(h.Pending))
	for index, pending := range h.Pending {
		latest, err := e.lookupManualHedgeOrder(st, pending, orders)
		if err != nil {
			if isOrderNotFound(err) {
				observed = append(observed, manualHedgeObservation{index: index, pending: pending, status: "CANCELED"})
				continue
			}
			st.Note = fmt.Sprintf("双向网格订单状态未知（%s），暂停自动操作", pending.ClientID)
			st.RetryAt = time.Now().Add(5 * time.Second)
			return
		}
		if latest == nil {
			st.Note = "双向网格订单状态为空，暂停自动操作"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return
		}
		status := strings.ToUpper(strings.TrimSpace(latest.Status))
		observed = append(observed, manualHedgeObservation{index: index, pending: pending, order: latest, status: status, filled: manualHedgeFilledQty(latest, pending.Qty)})
	}
	groups := map[int][]manualHedgeObservation{}
	for _, item := range observed {
		groups[item.pending.Direction] = append(groups[item.pending.Direction], item)
	}
	completed := make([]int, 0, len(groups))
	progress := false
	for direction, group := range groups {
		groupTerminal := true
		groupHadFill := false
		anchorSum, anchorCount := 0.0, 0
		for _, item := range group {
			tol := e.manualHedgeQtyTolerance(st.Symbol)
			filled := math.Min(math.Max(item.filled, 0), item.pending.Qty)
			if filled+tol < item.pending.AppliedQty {
				st.Note = fmt.Sprintf("双向网格订单 %s 成交数量回退，暂停等待重新同步", item.pending.ClientID)
				st.RetryAt = time.Now().Add(5 * time.Second)
				return
			}
			delta := filled - item.pending.AppliedQty
			if delta > tol {
				fillPrice := parseOrderPrice(item.order, item.pending.Price)
				if !manualHedgeApplyLeg(h, item.pending, delta, fillPrice, e.cfg.GridOpenFeePct, e.cfg.GridCloseFeePct) {
					st.Note = fmt.Sprintf("双向网格订单 %s 已成交，但无法按当前仓位记账，暂停等待同步", item.pending.ClientID)
					st.RetryAt = time.Now().Add(5 * time.Second)
					return
				}
				item.pending.AppliedQty = filled
				h.Pending[item.index].AppliedQty = filled
				progress = true
			}
			if item.pending.AppliedQty > tol {
				groupHadFill = true
				fillPrice := parseOrderPrice(item.order, item.pending.Price)
				if fillPrice > 0 {
					anchorSum += fillPrice
					anchorCount++
				}
			}
			if !isTerminalOrderStatus(item.status) {
				groupTerminal = false
			}
		}
		if groupTerminal {
			completed = append(completed, direction)
			if groupHadFill {
				h.Steps++
				if anchorCount > 0 {
					h.Anchor = anchorSum / float64(anchorCount)
				}
				e.logf("[%s] 双向网格%s组已结束：按实际成交腿独立记账，组合已实现 %+f", st.Symbol, map[int]string{1: "上方", -1: "下方"}[direction], h.RealizedPnl)
			}
		}
	}
	if len(completed) == 0 {
		if progress {
			st.Note = "双向网格已有部分成交，按实际成交数量记账，等待剩余订单或撤单"
		} else {
			st.Note = "等待双向网格成交（两条腿可独立成交）"
		}
		e.saveStateLocked()
		return
	}
	// 一组方向的订单全部进入终态后，撤掉另一方向仍未完成的订单；
	// 撤单只是结束本轮挂单，不再因为一条腿未成交而保护性平仓。
	completedSet := map[int]bool{}
	for _, direction := range completed {
		completedSet[direction] = true
	}
	toCancel := make([]ManualHedgeOrder, 0)
	for _, item := range h.Pending {
		if !completedSet[item.Direction] {
			toCancel = append(toCancel, item)
		}
	}
	if len(toCancel) > 0 && !e.cancelManualHedgeOrderList(st, toCancel) {
		return
	}
	// completed 方向的两条腿已经进入终态；未完成方向已成功撤销，
	// 因此本轮挂单引用可以整体清空。
	h.Pending = nil
	h.RetryAt = time.Time{}
	st.Note = fmt.Sprintf("双向网格已结束%d/%d组，按实际成交数量继续，等待下一组或组合止盈", h.Steps, e.cfg.ManualGridLevels)
	e.saveStateLocked()
}

// ensureManualHedgeGridInitialized 为旧版双向状态补建“多仓独立网格 + 空仓独立网格”。
// 旧版状态里的 Pending 是“减一边+加另一边”的配对订单，不能继续混在新模型
// 中使用；有持仓快照时先撤掉旧配对，再按真实多空均价/数量建立两套档位。
func (e *Engine) ensureManualHedgeGridInitialized(st *SymState, long, short *PositionRisk, orders []Order) bool {
	if st == nil || st.Hedge == nil {
		return false
	}
	h := st.Hedge
	if h.GridInitialized {
		return true
	}
	if len(h.Pending) > 0 {
		if orders == nil || !e.cancelManualHedgeOrders(st, orders) {
			st.Note = "正在撤销旧版双向配对单，暂不建立独立多空网格"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		h.Pending = nil
	}
	if !h.LongGridStopped && len(h.LongLevels) == 0 && long != nil && manualHedgeQty(long) > e.manualHedgeQtyTolerance(st.Symbol) {
		h.LongLevels = e.buildManualHedgeGridLevels(st.Symbol, 1, long.Entry(), manualHedgeQty(long))
	}
	if !h.ShortGridStopped && len(h.ShortLevels) == 0 && short != nil && manualHedgeQty(short) > e.manualHedgeQtyTolerance(st.Symbol) {
		h.ShortLevels = e.buildManualHedgeGridLevels(st.Symbol, -1, short.Entry(), manualHedgeQty(short))
	}
	if (!h.LongGridStopped && len(h.LongLevels) == 0) || (!h.ShortGridStopped && len(h.ShortLevels) == 0) {
		st.Note = "双向独立网格参数或交易精度不足，暂未挂单"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return false
	}
	h.GridInitialized = true
	st.Note = "已准备多仓、空仓两套独立网格，等待预挂GTC限价单"
	e.saveStateLocked()
	return true
}

// reconcileManualHedgeGridSide 对一侧的减仓/回补订单独立对账。
// 减仓成交后只把该档反向隔两格回补；回补后在盈利方向一格减仓。
func (e *Engine) reconcileManualHedgeGridSide(st *SymState, side int, orders []Order) (progress, known bool) {
	if st == nil || st.Hedge == nil {
		return false, true
	}
	h := st.Hedge
	if (side > 0 && h.LongGridStopped) || (side < 0 && h.ShortGridStopped) {
		return false, true
	}
	levels := manualHedgeLevelsForSide(h, side)
	if levels == nil {
		return false, true
	}
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	for i := range *levels {
		level := &(*levels)[i]
		e.ensureDynamicGridLevel(st.Symbol, side, 0, level)
		if !manualHedgeLevelHasOrder(*level) {
			continue
		}
		pending := e.manualHedgeLevelOrder(side, level)
		latest, err := e.lookupManualHedgeOrder(st, pending, orders)
		if err != nil {
			if isOrderNotFound(err) {
				if level.OrderID <= 0 {
					// 状态可能恰好在“保存客户端ID”后、真正发送请求前退出。
					// 交易所确认不存在时清掉意图并重试，不能误判为用户撤单。
					clearManualGridOrder(level)
					st.Note = fmt.Sprintf("双向%s方向待提交网格单未被交易所接收，已安全恢复并准备重试", sideName(side))
					st.RetryAt = time.Now().Add(time.Second)
					progress = true
					continue
				}
				if level.ProgramCancelPending || manualHedgeProgramCancelPending(st, pending) {
					// 程序主动撤单后交易所查询不到旧订单属于正常终态；
					// 清掉旧引用并等待当前重建流程继续，不能停止该方向。
					forgetManualHedgeProgramCancel(st, pending)
					clearManualGridOrder(level)
					st.Note = fmt.Sprintf("双向%s方向网格单已由程序主动撤销，等待安全重建", sideName(side))
					st.RetryAt = time.Now().Add(time.Second)
					progress = true
					continue
				}
				if !e.stopManualHedgeDirection(st, side, orders, fmt.Sprintf("检测到%s方向双向网格单已被手动撤销或失效", sideName(side))) {
					return progress, false
				}
				return true, true
			}
			st.Note = fmt.Sprintf("双向%s方向网格订单状态未知，暂停自动操作", sideName(side))
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		if latest == nil {
			st.Note = fmt.Sprintf("双向%s方向网格订单状态为空，暂停自动操作", sideName(side))
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		status := strings.ToUpper(strings.TrimSpace(latest.Status))
		filled := manualHedgeFilledQty(latest, level.Qty)
		if filled > level.Qty {
			filled = level.Qty
		}
		if filled+tol < level.AppliedQty {
			st.Note = fmt.Sprintf("双向%s方向网格订单成交数量回退，暂停重新同步", sideName(side))
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		delta := filled - level.AppliedQty
		if delta > tol {
			item := e.manualHedgeLevelOrder(side, level)
			fillPrice := parseOrderPrice(latest, level.Price)
			if !manualHedgeApplyLeg(h, item, delta, fillPrice, e.cfg.GridOpenFeePct, e.cfg.GridCloseFeePct) {
				st.Note = fmt.Sprintf("双向%s方向网格成交后无法按当前仓位记账，暂停同步", sideName(side))
				st.RetryAt = time.Now().Add(5 * time.Second)
				return progress, false
			}
			level.AppliedQty = filled
			progress = true
		}
		if manualHedgeActiveStatus(status) {
			continue
		}
		if status == "CANCELED" {
			if level.ProgramCancelPending || manualHedgeProgramCancelPending(st, pending) {
				// 这是本程序在重建、清理扩展档或收口时发起的撤单，
				// 不属于用户在手机端撤单。成交数量已在上面先按实际回报记账。
				forgetManualHedgeProgramCancel(st, pending)
				if level.AppliedQty <= tol {
					clearManualGridOrder(level)
					st.Note = fmt.Sprintf("双向%s方向网格单已由程序主动撤销，等待安全重建", sideName(side))
					st.RetryAt = time.Now().Add(time.Second)
					progress = true
					continue
				}
				// 程序撤单与成交竞态：成交部分进入下一阶段，未成交部分
				// 保留原阶段和原价格，不能再次提交整份数量导致超额回补。
				status = "EXPIRED"
			} else {
				if !e.stopManualHedgeDirection(st, side, orders, fmt.Sprintf("检测到%s方向网格单被手动撤销，已停止该方向网格", sideName(side))) {
					return progress, false
				}
				return true, true
			}
		}
		var remainder *ManualGridLevel
		if isManualGridRetryableTerminal(status) {
			if level.AppliedQty <= tol {
				clearManualGridOrder(level)
				st.Note = fmt.Sprintf("双向%s方向网格单由交易所返回 %s，未发现成交，稍后自动重挂", sideName(side), status)
				st.RetryAt = time.Now().Add(5 * time.Second)
				progress = true
				continue
			}
			// 若交易所终止的是部分成交单，只循环实际成交数量，剩余数量
			// 不凭空回补，也不把交易所终态误认为用户撤单。
			if remainingQty := e.roundManualGridQty(st.Symbol, level.Qty-level.AppliedQty); remainingQty > tol {
				remaining := *level
				remaining.Qty = remainingQty
				remaining.AppliedQty = 0
				remaining.ExpectedQty = 0
				clearManualGridOrder(&remaining)
				remaining.RetryAfterMS = time.Now().Add(5 * time.Second).UnixMilli()
				remainder = &remaining
			}
			status = "FILLED"
		}
		if status != "FILLED" && status != "FINISHED" {
			st.Note = fmt.Sprintf("双向%s方向网格订单状态 %s 未确认，暂停自动操作", sideName(side), status)
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		if level.AppliedQty <= tol {
			st.Note = fmt.Sprintf("双向%s方向网格订单已结束但没有可确认成交量，暂停同步", sideName(side))
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
			level.Qty = e.roundManualGridQty(st.Symbol, level.AppliedQty)
			if level.Qty <= tol {
				level.Qty = level.AppliedQty
			}
			e.completeDynamicGridReentry(st.Symbol, side, level)
		} else {
			level.Qty = e.roundManualGridQty(st.Symbol, level.AppliedQty)
			if level.Qty <= tol {
				level.Qty = level.AppliedQty
			}
			level.Role = "open"
			if level.ReplenishPrice <= 0 && level.DynamicStep == 0 {
				level.ReplenishPrice = e.roundManualGridReplenishPrice(st.Symbol, side, level.ClosePrice)
			}
			level.Price = level.ReplenishPrice
			h.Steps++
		}
		level.AppliedQty = 0
		level.ExpectedQty = 0
		clearManualGridOrder(level)
		if remainder != nil {
			*levels = append(*levels, *remainder)
		}
		progress = true
	}
	return progress, true
}

func (e *Engine) reconcileManualHedgeGrid(st *SymState, orders []Order) (progress, known bool) {
	upProgress, upKnown := e.reconcileManualHedgeGridSide(st, 1, orders)
	downProgress, downKnown := e.reconcileManualHedgeGridSide(st, -1, orders)
	return upProgress || downProgress, upKnown && downKnown
}

// reconcileManualHedgePositionDeltaByTrades 是仓位快照先到、订单终态后到时的
// 第二道对账。不能把这种短暂的数量差直接认定为人工加减仓：逐张按本程序
// mhedge 订单号查询 userTrades，只有找不到任何可归因的成交后，调用方才可
// 进入“手动调整仓位”的重建分支。
//
// 返回的 known=false 表示成交明细暂时查询失败。此时必须保留旧网格并稍后重试，
// 绝不能撤单重建，否则会把网络/交易所状态延迟放大成策略误操作。
func (e *Engine) reconcileManualHedgePositionDeltaByTrades(st *SymState, side int, orders []Order) (progress, known bool) {
	if st == nil || st.Hedge == nil || e == nil || e.cli == nil {
		return false, false
	}
	h := st.Hedge
	levels := manualHedgeLevelsForSide(h, side)
	if levels == nil {
		return false, true
	}
	now := time.Now()
	lastReconcileAt := h.GridFillReconcileShortAt
	if side > 0 {
		lastReconcileAt = h.GridFillReconcileLongAt
	}
	if !lastReconcileAt.IsZero() && now.Sub(lastReconcileAt) < time.Second {
		st.Note = fmt.Sprintf("检测到%s仓位变化，正在核对程序网格成交，暂不撤单重建", sideName(side))
		st.RetryAt = lastReconcileAt.Add(time.Second)
		return false, false
	}
	if side > 0 {
		h.GridFillReconcileLongAt = now
	} else {
		h.GridFillReconcileShortAt = now
	}
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	for i := range *levels {
		level := &(*levels)[i]
		if level.OrderID <= 0 || level.Qty <= tol {
			continue
		}
		trades, err := e.cli.UserTradesByOrderID(st.Symbol, level.OrderID)
		if err != nil {
			st.Note = fmt.Sprintf("检测到%s仓位变化，但程序网格成交明细暂不可用，保留旧单等待复核", sideName(side))
			st.RetryAt = time.Now().Add(time.Second)
			e.logf("[%s] %s: %v", st.Symbol, st.Note, err)
			return progress, false
		}
		filled, quote := 0.0, 0.0
		for _, trade := range trades {
			if trade.OrderID != level.OrderID || !strings.EqualFold(strings.TrimSpace(trade.PositionSide), manualHedgePositionSide(side)) {
				continue
			}
			qty, _ := strconv.ParseFloat(strings.TrimSpace(trade.Qty), 64)
			price, _ := strconv.ParseFloat(strings.TrimSpace(trade.Price), 64)
			if qty <= 0 || price <= 0 {
				continue
			}
			filled += qty
			quote += qty * price
		}
		if filled > level.Qty {
			filled = level.Qty
		}
		if filled+tol < level.AppliedQty {
			st.Note = fmt.Sprintf("双向%s方向网格成交数量回退，暂停重新同步", sideName(side))
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		delta := filled - level.AppliedQty
		if delta <= tol {
			// positionRisk 可能先于 userTrades 更新。若对应订单仍处于活动态，
			// 或已经终态但成交明细尚未可见，必须等待下一轮复核，不能马上把
			// 数量差当成人工加仓并撤销整套网格。
			latest, orderErr := e.lookupManualHedgeOrder(st, e.manualHedgeLevelOrder(side, level), orders)
			if orderErr != nil || latest == nil {
				st.Note = fmt.Sprintf("检测到%s仓位变化，程序网格订单状态暂不可确认，保留旧单等待复核", sideName(side))
				st.RetryAt = time.Now().Add(time.Second)
				return progress, false
			}
			status := strings.ToUpper(strings.TrimSpace(latest.Status))
			if manualHedgeActiveStatus(status) || status == "FILLED" || status == "FINISHED" {
				st.Note = fmt.Sprintf("检测到%s仓位变化，等待程序网格成交明细同步，暂不撤单重建", sideName(side))
				st.RetryAt = time.Now().Add(time.Second)
				return progress, false
			}
			if (status == "CANCELED" || status == "EXPIRED" || status == "REJECTED") &&
				(level.ProgramCancelPending || manualHedgeProgramCancelPending(st, e.manualHedgeLevelOrder(side, level))) {
				st.Note = fmt.Sprintf("检测到%s方向程序网格正在撤单，等待终态对账", sideName(side))
				st.RetryAt = time.Now().Add(time.Second)
				return progress, false
			}
			continue
		}
		fillPrice := level.Price
		if quote > 0 && filled > 0 {
			fillPrice = quote / filled
		}
		item := e.manualHedgeLevelOrder(side, level)
		if !manualHedgeApplyLeg(h, item, delta, fillPrice, e.cfg.GridOpenFeePct, e.cfg.GridCloseFeePct) {
			st.Note = fmt.Sprintf("双向%s方向程序网格成交无法按当前持仓记账，暂停同步", sideName(side))
			st.RetryAt = time.Now().Add(5 * time.Second)
			return progress, false
		}
		level.AppliedQty = filled
		progress = true
		if filled+tol < level.Qty {
			continue
		}
		// userTrades 的累计量已达到委托量，说明该 GTC 单已经完整成交；无需
		// 等下一次订单状态刷新，直接把这一档切换为相邻一格回补并清除旧引用。
		level.Qty = e.roundManualGridQty(st.Symbol, filled)
		if level.Qty <= tol {
			level.Qty = filled
		}
		if strings.EqualFold(strings.TrimSpace(level.Role), "open") {
			e.ensureDynamicGridLevel(st.Symbol, side, 0, level)
			e.completeDynamicGridReentry(st.Symbol, side, level)
		} else {
			// 成交明细路径也必须使用同一动态价位规则。
			e.ensureDynamicGridLevel(st.Symbol, side, 0, level)
			level.Role = "open"
			if level.ReplenishPrice <= 0 && level.DynamicStep == 0 {
				level.ReplenishPrice = e.roundManualGridReplenishPrice(st.Symbol, side, level.ClosePrice)
			}
			level.Price = level.ReplenishPrice
			h.Steps++
		}
		level.AppliedQty = 0
		level.ExpectedQty = 0
		clearManualGridOrder(level)
	}
	if progress {
		if side > 0 {
			h.GridFillReconcileLongAt = time.Time{}
		} else {
			h.GridFillReconcileShortAt = time.Time{}
		}
		st.RetryAt = time.Time{}
		st.Note = fmt.Sprintf("已确认%s方向仓位变化来自程序网格成交，按原档位继续回补", sideName(side))
		e.logf("[%s] %s", st.Symbol, st.Note)
	}
	return progress, true
}

func (e *Engine) manualHedgeNetPnl(h *ManualHedgeState, long, short *PositionRisk, price float64, _ bool) float64 {
	if h == nil {
		return 0
	}
	longQty, shortQty := h.LongQty, h.ShortQty
	longEntry, shortEntry := h.LongEntry, h.ShortEntry
	if long != nil {
		longQty = manualHedgeQty(long)
		if long.Entry() > 0 {
			longEntry = long.Entry()
		}
	}
	if short != nil {
		shortQty = manualHedgeQty(short)
		if short.Entry() > 0 {
			shortEntry = short.Entry()
		}
	}
	if price <= 0 {
		if long != nil {
			price = long.Entry()
		} else if short != nil {
			price = short.Entry()
		}
	}
	// 组合收益严格按“已实现净盈亏 + 当前未实现盈亏”计算；
	// 已实现净盈亏来自币安成交 realizedPnl、实际手续费和资金费。
	return manualHedgeRealizedNetPnl(h) +
		manualHedgeUnrealizedPnl(long, longQty, longEntry, 1, price) +
		manualHedgeUnrealizedPnl(short, shortQty, shortEntry, -1, price)
}

func (e *Engine) manualHedgeRebaseSide(st *SymState, side int, pos *PositionRisk, orders []Order) {
	if st == nil || st.Hedge == nil || pos == nil || manualHedgeQty(pos) <= e.manualHedgeQtyTolerance(st.Symbol) || pos.Entry() <= 0 {
		return
	}
	h := st.Hedge
	if !e.cancelManualHedgeSideOrders(st, side, orders) {
		return
	}
	levels := e.buildManualHedgeGridLevels(st.Symbol, side, pos.Entry(), manualHedgeQty(pos))
	if len(levels) == 0 {
		st.Note = fmt.Sprintf("手动调整%s仓位后，当前数量/价格精度不足以重建该方向网格", sideName(side))
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	if side > 0 {
		h.LongQty, h.LongEntry = manualHedgeQty(pos), pos.Entry()
		h.LongLevels = levels
		h.LongGridStopped = false
	} else {
		h.ShortQty, h.ShortEntry = manualHedgeQty(pos), pos.Entry()
		h.ShortLevels = levels
		h.ShortGridStopped = false
	}
	h.InitialQty = math.Min(h.LongQty, h.ShortQty)
	h.InitialNotional = h.LongQty*h.LongEntry + h.ShortQty*h.ShortEntry
	h.LongInitialNotional = h.LongQty * h.LongEntry
	h.ShortInitialNotional = h.ShortQty * h.ShortEntry
	// 手动调整属于本轮组合的一部分：保留原盈亏窗口，下一次立即同步
	// 实际成交/手续费，不能把整轮已实现收益清零。
	h.PnlNextSyncAt = time.Time{}
	h.Steps = 0
	h.GridInitialized = true
	st.Note = fmt.Sprintf("检测到手动调整%s仓位，已按新均价 %s、新数量 %s 重建该方向独立网格", sideName(side), FmtPrice(pos.Entry(), e.filts[st.Symbol]), FmtQty(manualHedgeQty(pos), e.filts[st.Symbol]))
	e.logf("[%s] 手动调整%s仓位 → 撤销该方向旧网格，按新均价 %s、新数量 %s 重建", st.Symbol, sideName(side), FmtPrice(pos.Entry(), e.filts[st.Symbol]), FmtQty(manualHedgeQty(pos), e.filts[st.Symbol]))
	e.saveStateLocked()
}

func (e *Engine) manualHedgeRebase(st *SymState, long, short *PositionRisk, orders []Order) {
	if st == nil || st.Hedge == nil || long == nil || short == nil {
		return
	}
	if len(st.Hedge.Pending) > 0 || len(st.Hedge.LongLevels) > 0 || len(st.Hedge.ShortLevels) > 0 {
		if !e.cancelManualHedgeOrders(st, orders) {
			return
		}
		st.Hedge.Pending = nil
	}
	h := st.Hedge
	h.LongQty, h.ShortQty = manualHedgeQty(long), manualHedgeQty(short)
	h.LongEntry, h.ShortEntry = long.Entry(), short.Entry()
	h.InitialQty = math.Min(h.LongQty, h.ShortQty)
	h.InitialNotional = h.LongQty*h.LongEntry + h.ShortQty*h.ShortEntry
	h.LongInitialNotional = h.LongQty * h.LongEntry
	h.ShortInitialNotional = h.ShortQty * h.ShortEntry
	h.BasePrice = h.LongEntry
	h.Anchor = (h.LongEntry + h.ShortEntry) / 2
	// 双边重建仍属于当前策略轮次，保留真实盈亏累计和成交边界。
	h.PnlNextSyncAt = time.Time{}
	h.Steps = 0
	// 旧扩展挂单已经全部撤销；保留历史高水位，防止同一段利润再次投入。
	h.ProfitExpandMargin = 0
	h.ProfitExpandRounds = 0
	h.ProfitExpandLongAnchor = 0
	h.ProfitExpandShortAnchor = 0
	h.InitialPending = false
	h.Pending = nil
	h.GridInitialized = false
	h.LongLevels = nil
	h.ShortLevels = nil
	if !h.LongGridStopped {
		h.LongLevels = e.buildManualHedgeGridLevels(st.Symbol, 1, h.LongEntry, h.LongQty)
	}
	if !h.ShortGridStopped {
		h.ShortLevels = e.buildManualHedgeGridLevels(st.Symbol, -1, h.ShortEntry, h.ShortQty)
	}
	h.GridInitialized = (h.LongGridStopped || len(h.LongLevels) > 0) && (h.ShortGridStopped || len(h.ShortLevels) > 0)
	st.Note = fmt.Sprintf("检测到手动调整双边仓位，已按多 %s@%s / 空 %s@%s 重建独立网格", FmtQty(h.LongQty, e.filts[st.Symbol]), FmtPrice(h.LongEntry, e.filts[st.Symbol]), FmtQty(h.ShortQty, e.filts[st.Symbol]), FmtPrice(h.ShortEntry, e.filts[st.Symbol]))
	e.logf("[%s] 手动调整双向仓位，撤销旧配对并按当前多空数量/均价重建", st.Symbol)
	e.saveStateLocked()
}

func (e *Engine) beginManualHedgeClose(st *SymState, reason string, disable bool, orders []Order) {
	if st == nil || st.Hedge == nil {
		return
	}
	h := st.Hedge
	h.DisableAfterClose = h.DisableAfterClose || disable
	h.ClosingReason = reason
	// 独立双向网格不再使用 Pending 保存订单；收口前必须同时撤掉
	// LongLevels/ShortLevels 中的当前订单，否则保护性平仓期间仍可能有
	// 网格单成交，造成刚平掉的方向又被重新开回去。
	hasGridRefs := len(h.Pending) > 0
	for _, levels := range [][]ManualGridLevel{h.LongLevels, h.ShortLevels} {
		for _, level := range levels {
			if manualHedgeLevelHasOrder(level) {
				hasGridRefs = true
				break
			}
		}
		if hasGridRefs {
			break
		}
	}
	if hasGridRefs || orders != nil {
		if !e.cancelManualHedgeOrders(st, orders) {
			return
		}
		h.Pending = nil
		for i := range h.LongLevels {
			clearManualGridOrder(&h.LongLevels[i])
		}
		for i := range h.ShortLevels {
			clearManualGridOrder(&h.ShortLevels[i])
		}
	}
	// 只有网格撤单成功后才进入“平仓中”。撤单失败时保留未关闭状态，
	// 下一轮会重试撤单，而不是留下网格单却只重复提交保护性平仓。
	h.Closing = true
	st.Note = reason + "，正在同时平掉多空仓"
	e.logf("[%s] %s", st.Symbol, st.Note)
	e.submitManualHedgeClose(st)
	e.saveStateLocked()
}

func (e *Engine) manualHedgeCloseOrderActive(st *SymState, orderID int64, clientID string) (bool, bool) {
	if orderID <= 0 && clientID == "" {
		return false, true
	}
	pending := ManualHedgeOrder{OrderID: orderID, ClientID: clientID}
	o, err := e.lookupManualHedgeOrder(st, pending, nil)
	if err != nil {
		if isOrderNotFound(err) {
			return false, true
		}
		return true, false
	}
	if o == nil {
		return true, false
	}
	status := strings.ToUpper(strings.TrimSpace(o.Status))
	if manualHedgeActiveStatus(status) {
		return true, true
	}
	if status == "FILLED" || status == "FINISHED" {
		return true, true
	}
	return false, true
}

func (e *Engine) submitManualHedgeClose(st *SymState) {
	if st == nil || st.Hedge == nil || e.cli == nil {
		return
	}
	h := st.Hedge
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	submit := func(pos *PositionRisk, side, positionSide string, id *int64, client *string) bool {
		qty := manualHedgeQty(pos)
		if qty <= e.manualHedgeQtyTolerance(st.Symbol) {
			return true
		}
		active, known := e.manualHedgeCloseOrderActive(st, *id, *client)
		if !known {
			st.Note = "保护性平仓订单状态未知，暂停重试"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		if active {
			return true
		}
		if !e.reserveManualHedgeOrderSlot(st) {
			return false
		}
		clientID := manualHedgeOrderPrefix + "close" + strconv.FormatInt(time.Now().UnixNano(), 36)
		*client = clientID
		*id = 0
		if !e.saveStateLocked() {
			*client = ""
			st.Note = "保护性平仓前无法保存订单引用，已暂停提交以避免重复平仓"
			st.RetryAt = time.Now().Add(5 * time.Second)
			return false
		}
		o, err := e.cli.PlaceMarketReduceOnlyWithClientOrderID(st.Symbol, side, FmtQty(qty, e.filts[st.Symbol]), clientID, e.hedge, positionSide)
		if err != nil {
			if recovered, qerr := e.cli.GetOrderByClientID(st.Symbol, clientID); qerr == nil && recovered != nil {
				o, err = recovered, nil
			}
		}
		if err != nil {
			st.Note = "保护性平仓失败：" + err.Error()
			st.RetryAt = time.Now().Add(5 * time.Second)
			e.logf("[%s] 双向下移一格回补保护性平%s失败: %v", st.Symbol, sideName(map[bool]int{true: 1, false: -1}[positionSide == "LONG"]), err)
			return false
		}
		if o != nil {
			*id = o.OrderID
			if o.ClientOrderID != "" {
				*client = o.ClientOrderID
			}
		}
		e.saveStateLocked()
		e.logf("[%s] 已提交双向下移一格回补%s保护性平仓：数量 %s（客户端订单 %s）", st.Symbol, positionSide, FmtQty(qty, e.filts[st.Symbol]), *client)
		return true
	}
	if !submit(long, "SELL", "LONG", &h.CloseLongOrderID, &h.CloseLongClientID) {
		return
	}
	_ = submit(short, "BUY", "SHORT", &h.CloseShortOrderID, &h.CloseShortClientID)
}

func (e *Engine) finishManualHedge(st *SymState) {
	if st == nil || st.Hedge == nil {
		return
	}
	h := st.Hedge
	disable := h.DisableAfterClose
	childKey := sideKey(st.Symbol, -h.LeaderSide)
	if child := e.syms[childKey]; child != nil {
		child.HedgeChild = false
		child.HedgeLeaderKey = ""
		child.Enabled = false
		child.ManualOff = false
		child.Hedge = nil
		child.Phase = PhaseWaitPos
		child.Note = "等待新的手动持仓"
	}
	st.Hedge = nil
	st.Phase = PhaseWaitPos
	st.TPOrder = 0
	st.SLOrder = 0
	st.ExtTP = ""
	st.ExtTPOrder = 0
	st.ExtTPFilled = false
	st.ExtTPCanceled = false
	st.ReentryOrder = 0
	st.RetryAt = time.Time{}
	if disable {
		st.Enabled = false
		st.ManualOff = true
		st.Note = "双向下移一格回补已停止，等待手动重新启动"
	} else {
		st.Enabled = true
		st.ManualOff = false
		st.Note = "双向下移一格回补本轮已结束，等待新的手动持仓"
	}
	e.saveStateLocked()
	e.logf("[%s] 双向下移一格回补本轮结束：%s", st.Symbol, st.Note)
}

func (e *Engine) reconcileManualHedgeClose(st *SymState) {
	if st == nil || st.Hedge == nil {
		return
	}
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	if (long == nil || manualHedgeQty(long) <= tol) && (short == nil || manualHedgeQty(short) <= tol) {
		e.finishManualHedge(st)
		return
	}
	if time.Now().Before(st.Hedge.RetryAt) {
		return
	}
	e.submitManualHedgeClose(st)
	st.Hedge.RetryAt = time.Now().Add(2 * time.Second)
}

func (e *Engine) stepManualHedge(st *SymState, pos *PositionRisk, orders []Order, price float64) {
	if st == nil || st.HedgeChild {
		return
	}
	if !e.hedge {
		st.Note = "双向下移一格回补（赚取价差）需要币安双向持仓模式，当前账户为单向持仓，未执行"
		st.RetryAt = time.Now().Add(10 * time.Second)
		return
	}
	if st.Hedge == nil {
		if pos != nil && pos.Amt() != 0 && time.Now().After(st.RetryAt) {
			e.startManualHedge(st, pos, orders, price)
		}
		return
	}
	h := st.Hedge
	if h.Closing {
		e.reconcileManualHedgeClose(st)
		return
	}
	if orders != nil && !e.reconcileManualHedgeExternalTP(st, orders, price) {
		return
	}
	if h.InitialPending {
		e.reconcileManualHedgeInitial(st, orders, price)
		return
	}
	if orders == nil {
		st.Note = "双向独立网格挂单状态未知，暂停自动操作"
		st.RetryAt = time.Now().Add(5 * time.Second)
		return
	}
	long, short := e.manualHedgePositionsLocked(st.Symbol)
	if !e.ensureManualHedgeGridInitialized(st, long, short, orders) {
		return
	}
	if !e.reconcileManualHedgeOpenOrders(st, orders) {
		return
	}
	// 先处理本程序独立网格/回补单的成交；否则正常回补造成的仓位变化
	// 会被误判成手动加仓或手动减仓。
	progress, known := e.reconcileManualHedgeGrid(st, orders)
	if !known {
		return
	}
	long, short = e.manualHedgePositionsLocked(st.Symbol)
	if progress {
		_ = e.placeManualHedgeGridSide(st, 1, manualHedgeQty(long))
		_ = e.placeManualHedgeGridSide(st, -1, manualHedgeQty(short))
		e.saveStateLocked()
		return
	}
	tol := e.manualHedgeQtyTolerance(st.Symbol)
	longQty, shortQty := manualHedgeQty(long), manualHedgeQty(short)
	longReentry := manualHedgeSideHasReentry(e, h, 1)
	shortReentry := manualHedgeSideHasReentry(e, h, -1)
	if longQty <= tol && !h.LongGridStopped && h.LongQty > tol {
		if !e.stopManualHedgeDirection(st, 1, orders, "检测到做多仓位被手动平掉，已撤销做多方向全部网格") {
			return
		}
		longReentry = false
	}
	if shortQty <= tol && !h.ShortGridStopped && h.ShortQty > tol {
		if !e.stopManualHedgeDirection(st, -1, orders, "检测到做空仓位被手动平掉，已撤销做空方向全部网格") {
			return
		}
		shortReentry = false
	}
	if longQty <= tol && shortQty <= tol && !longReentry && !shortReentry {
		e.finishManualHedge(st)
		return
	}
	// 数量变化并不必然是人工操作：positionRisk 可能早于订单状态接口更新。
	// 在撤单重建前，必须再按当前 mhedge 订单号核对成交明细；只有无法归因给
	// 程序网格的变化才作为手动加减仓处理。单边手动平仓仍由上面的方向级停止
	// 处理，不会误撤另一方向订单。
	if (!h.LongGridStopped && longQty > tol && math.Abs(longQty-h.LongQty) > tol) ||
		(!h.ShortGridStopped && shortQty > tol && math.Abs(shortQty-h.ShortQty) > tol) {
		longChanged := !h.LongGridStopped && longQty > tol && math.Abs(longQty-h.LongQty) > tol
		shortChanged := !h.ShortGridStopped && shortQty > tol && math.Abs(shortQty-h.ShortQty) > tol
		attributedProgress, attributionKnown := false, true
		if longChanged {
			progress, known := e.reconcileManualHedgePositionDeltaByTrades(st, 1, orders)
			attributedProgress = attributedProgress || progress
			attributionKnown = attributionKnown && known
		}
		if shortChanged {
			progress, known := e.reconcileManualHedgePositionDeltaByTrades(st, -1, orders)
			attributedProgress = attributedProgress || progress
			attributionKnown = attributionKnown && known
		}
		if !attributionKnown {
			return
		}
		if attributedProgress {
			_ = e.placeManualHedgeGridSide(st, 1, manualHedgeQty(long))
			_ = e.placeManualHedgeGridSide(st, -1, manualHedgeQty(short))
			e.saveStateLocked()
			return
		}
		if (longChanged && shortChanged && long != nil && short != nil) || (e.cfg.ManualGridProfitExpand && long != nil && short != nil) {
			// 盈利扩网的锚点和资金高水位属于组合级状态。任一方向手动调整时
			// 必须双边一起撤单重建，不能只重建一边却清空/错配组合扩展状态。
			e.manualHedgeRebase(st, long, short, orders)
		} else if longChanged {
			e.manualHedgeRebaseSide(st, 1, long, orders)
		} else if shortChanged {
			e.manualHedgeRebaseSide(st, -1, short, orders)
		}
		return
	}
	mark := price
	if mark <= 0 {
		if long != nil {
			mark = long.Entry()
		} else if short != nil {
			mark = short.Entry()
		}
	}
	pnlSynced := e.syncManualHedgeExchangePnl(st)
	net := e.manualHedgeNetPnl(h, long, short, mark, true)
	if !e.trimUnfundedManualHedgeExpansion(st, orders, net) {
		return
	}
	// 盈利扩展先写入外侧开仓/相邻减仓档。开启扩展后不会再按旧的
	// 组合目标自动双平；未开启时仍沿用原组合止盈目标。
	_ = e.maybeExpandManualHedgeProfitGrid(st, long, short, mark, net, pnlSynced)
	target := h.InitialNotional * e.cfg.ManualGridRangePct / 100
	if e.manualHedgeTargetReached(h, net, pnlSynced) {
		e.beginManualHedgeClose(st, fmt.Sprintf("双向仓组合净收益 %.4f USDT 已达到目标 %.4f USDT", net, target), false, orders)
		return
	}
	longOK := e.placeManualHedgeGridSide(st, 1, longQty)
	shortOK := e.placeManualHedgeGridSide(st, -1, shortQty)
	if longOK && shortOK {
		st.Note = fmt.Sprintf("双向独立网格运行中：多仓减仓/回补 %d档，空仓减仓/回补 %d档；组合净收益 %+.4f USDT", len(h.LongLevels), len(h.ShortLevels), net)
		if e.cfg.ManualGridProfitExpand {
			st.Note += fmt.Sprintf("；盈利扩展 %d 轮，已投入保证金池 %.4f USDT；已关闭组合目标自动双平", h.ProfitExpandRounds, h.ProfitExpandMargin)
		} else {
			st.Note += fmt.Sprintf(" / 目标 %.4f USDT", target)
		}
		if !pnlSynced {
			st.Note += "；币安真实盈亏暂未同步，不按目标自动平仓"
		}
	}
	e.saveStateLocked()
}

// stopManualHedgeStrategyLocked 用于用户停止策略或引擎退出。停止策略的含义
// 是停止自动操作：仅撤销程序 mhedge 前缀的网格/回补限价单，绝不发送市价或
// 条件平仓单。无论原始手动仓还是程序开出的反向仓，均保留在交易所，交由用户
// 自己决定如何处理。
func (e *Engine) stopManualHedgeStrategyLocked(st *SymState, reason string) bool {
	if st == nil {
		return true
	}
	if st.HedgeChild {
		if leader := e.findManualHedgeLeaderLocked(st.Symbol); leader != nil {
			return e.stopManualHedgeStrategyLocked(leader, reason)
		}
		return true
	}
	if st.Hedge == nil {
		return true
	}
	h := st.Hedge
	if !e.cancelManualHedgeOrders(st, e.ordMap[st.Symbol]) {
		st.Note = reason + "：程序网格撤销失败，仍在保留原策略等待重试"
		e.logf("[%s] %s", st.Symbol, st.Note)
		return false
	}
	// 清除策略状态前先解除子状态；两侧真实仓位不做任何修改，也不会提交平仓单。
	childKey := sideKey(st.Symbol, -h.LeaderSide)
	if child := e.syms[childKey]; child != nil {
		child.HedgeChild = false
		child.HedgeLeaderKey = ""
		child.Hedge = nil
		child.Enabled = false
		child.ManualOff = true
		child.Phase = PhaseWaitPos
		child.Note = "双向策略已手动停止，已撤销程序挂单并保留仓位"
	}
	st.Hedge = nil
	st.Enabled = false
	st.ManualOff = true
	st.AutoRearm = false
	st.Phase = PhaseWaitPos
	st.TPOrder = 0
	st.SLOrder = 0
	st.ReentryOrder = 0
	st.RetryAt = time.Time{}
	st.Note = reason + "：已撤销程序网格/回补挂单，保留现有多空仓"
	e.logf("[%s] %s", st.Symbol, st.Note)
	e.saveStateLocked()
	return true
}
