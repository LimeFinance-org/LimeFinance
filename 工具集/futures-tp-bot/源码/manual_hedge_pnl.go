package main

import (
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// 账户盈亏接口不是行情接口，不能按200ms轮询；10秒足够及时，也避免因
// userTrades(权重5)和income(权重30)过度消耗币安请求额度。
const (
	manualHedgePnlSyncInterval = 10 * time.Second
	manualHedgePnlWindowV1     = 1
	manualHedgePnlWindowV2     = 2
)

func manualHedgePnlStartTime() int64 {
	return time.Now().UnixMilli()
}

// resetManualHedgePnlWindow 开始一轮新的双向组合盈亏统计。
// RealizedPnl/Fees 由调用方先写入本地估算值作为接口失败时的安全回退；
// 成功同步后会被币安真实成交数据覆盖。
func resetManualHedgePnlWindow(h *ManualHedgeState) {
	if h == nil {
		return
	}
	h.FundingPnl = 0
	h.LongFundingPnl = 0
	h.ShortFundingPnl = 0
	h.PnlFromExchange = false
	h.SideFundingEstimated = false
	h.PnlStartTime = manualHedgePnlStartTime()
	h.PnlWindowVersion = manualHedgePnlWindowV2
	h.PnlStartTradeID = 0
	h.PnlBaseRealizedPnl = 0
	h.PnlBaseFees = 0
	h.PnlBaseFundingPnl = 0
	h.PnlBaseLongRealized = 0
	h.PnlBaseShortRealized = 0
	h.PnlBaseLongFees = 0
	h.PnlBaseShortFees = 0
	h.PnlBaseLongFunding = 0
	h.PnlBaseShortFunding = 0
	h.PnlSyncedAt = 0
	h.PnlTradeCount = 0
	h.PnlFundingCount = 0
	h.PnlSyncError = ""
	h.PnlNextSyncAt = time.Time{}
}

func (e *Engine) seedManualHedgeOpeningFeeBaseline(h *ManualHedgeState) {
	if e == nil || e.cfg == nil || h == nil {
		return
	}
	manualFeePct := e.cfg.GridOpenFeePct / 100
	if h.InitialOrderID > 0 {
		if h.LeaderSide > 0 {
			h.PnlBaseLongFees = h.LongInitialNotional * manualFeePct
		} else {
			h.PnlBaseShortFees = h.ShortInitialNotional * manualFeePct
		}
	} else {
		h.PnlBaseLongFees = h.LongInitialNotional * manualFeePct
		h.PnlBaseShortFees = h.ShortInitialNotional * manualFeePct
	}
	h.PnlBaseFees = h.PnlBaseLongFees + h.PnlBaseShortFees
}

// captureManualHedgePnlBoundary 记录策略启动前最后一笔成交ID。只依赖毫秒
// startTime 会在本地/交易所时钟边界处混入旧成交；成交ID边界用于二次过滤。
func (e *Engine) captureManualHedgePnlBoundary(st *SymState) {
	if e == nil || e.cli == nil || st == nil || st.Hedge == nil {
		return
	}
	h := st.Hedge
	now := time.Now().UnixMilli()
	trades, err := e.cli.UserTradesSince(st.Symbol, now-24*60*60*1000, now)
	if err != nil {
		e.logf("[%s] 记录双向盈亏成交边界失败，将仅使用时间边界: %v", st.Symbol, err)
		h.PnlStartTime = now + 1
		h.PnlStartTradeID = 0
		h.PnlWindowVersion = manualHedgePnlWindowV2
		return
	}
	var maxID int64
	for _, trade := range trades {
		if trade.ID > maxID {
			maxID = trade.ID
		}
	}
	h.PnlStartTime = now + 1
	h.PnlStartTradeID = maxID
	h.PnlWindowVersion = manualHedgePnlWindowV2
}

// migrateLegacyManualHedgePnlWindow 将旧版本保存的“向前回看”窗口，收窄为
// 程序初始反向单的首笔成交时间。这样升级后不需要停止现有双向组合，也不会把
// 手动开仓前的历史成交、手续费混入该次策略的盈亏。
func (e *Engine) migrateLegacyManualHedgePnlWindow(st *SymState) bool {
	if e == nil || e.cli == nil || st == nil || st.Hedge == nil {
		return false
	}
	h := st.Hedge
	if h.PnlWindowVersion >= manualHedgePnlWindowV2 {
		return true
	}
	if h.InitialOrderID <= 0 {
		// 没有可验证的程序初始单时，不能安全猜测历史窗口；从现在开始
		// 重新统计，宁可不让旧版污染过的历史盈利触发自动双平。
		resetManualHedgePnlWindow(h)
		e.seedManualHedgeOpeningFeeBaseline(h)
		e.captureManualHedgePnlBoundary(st)
		h.PnlInitialOrderID = 0
		h.PnlNextSyncAt = time.Time{}
		e.logf("[%s] 旧双向策略缺少初始反向单号，已从当前时刻开始重新统计真实盈亏", st.Symbol)
		return true
	}
	initialTrades, err := e.cli.UserTradesByOrderID(st.Symbol, h.InitialOrderID)
	if err != nil {
		return e.manualHedgePnlSyncFailed(st, fmt.Errorf("迁移旧盈亏窗口时读取初始反向仓成交失败：%w", err))
	}
	if len(initialTrades) == 0 {
		return e.manualHedgePnlSyncFailed(st, fmt.Errorf("迁移旧盈亏窗口时未找到初始反向仓订单 %d 的成交", h.InitialOrderID))
	}
	start := initialTrades[0].Time
	var boundaryID int64
	for _, trade := range initialTrades {
		if trade.Time > start {
			start = trade.Time
		}
		if trade.ID > boundaryID {
			boundaryID = trade.ID
		}
	}
	if start <= 0 {
		return e.manualHedgePnlSyncFailed(st, fmt.Errorf("迁移旧盈亏窗口时初始反向仓订单 %d 缺少成交时间", h.InitialOrderID))
	}
	// 初始反向单按精确订单号单独补入；普通时间窗口从其最后一笔成交
	// 的下一毫秒开始，彻底排除同一秒内的旧手动成交。
	resetManualHedgePnlWindow(h)
	e.seedManualHedgeOpeningFeeBaseline(h)
	h.PnlStartTime = start + 1
	h.PnlStartTradeID = boundaryID
	h.PnlInitialOrderID = h.InitialOrderID
	h.PnlWindowVersion = manualHedgePnlWindowV2
	h.PnlNextSyncAt = time.Time{}
	e.logf("[%s] 已从初始反向单 %d 的最后一笔成交后重新计算双向策略真实盈亏，已排除旧版污染历史", st.Symbol, h.InitialOrderID)
	return true
}

func ensureManualHedgePnlWindow(h *ManualHedgeState) {
	if h == nil || h.PnlStartTime > 0 {
		return
	}
	h.PnlStartTime = manualHedgePnlStartTime()
	h.PnlNextSyncAt = time.Time{}
}

func parseManualHedgePnlValue(raw string) (float64, error) {
	v, err := strconv.ParseFloat(strings.TrimSpace(raw), 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
		return 0, fmt.Errorf("无效金额 %q", raw)
	}
	return v, nil
}

func manualHedgeUSDTAsset(asset string) bool {
	asset = strings.ToUpper(strings.TrimSpace(asset))
	return asset == "" || asset == "USDT"
}

// syncManualHedgeExchangePnl 用币安账户真实成交/资金流水刷新本轮统计：
//
//	realizedNet = sum(userTrades.realizedPnl)
//	             - sum(userTrades.commission)
//	             + sum(income[FUNDING_FEE].income)
//
// userTrades 的 commission 是正数成本，income 的 FUNDING_FEE 已带正负号。
// 只处理 USDT 计价的 USDⓈ-M 记录；其他资产无法直接与 USDT 目标比较，
// 此时保留上次有效快照并暂停按目标自动平仓。
func (e *Engine) syncManualHedgeExchangePnl(st *SymState) bool {
	if e == nil || e.cli == nil || st == nil || st.Hedge == nil {
		return false
	}
	h := st.Hedge
	if !e.migrateLegacyManualHedgePnlWindow(st) {
		return false
	}
	ensureManualHedgePnlWindow(h)
	now := time.Now()
	if !h.PnlNextSyncAt.IsZero() && now.Before(h.PnlNextSyncAt) {
		return h.PnlFromExchange
	}
	h.PnlNextSyncAt = now.Add(manualHedgePnlSyncInterval)
	start := h.PnlStartTime
	if start <= 0 {
		start = manualHedgePnlStartTime()
		h.PnlStartTime = start
	}
	end := now.UnixMilli()

	trades, err := e.cli.UserTradesSince(st.Symbol, start, end)
	if err != nil {
		return e.manualHedgePnlSyncFailed(st, fmt.Errorf("读取成交 realizedPnl/commission 失败：%w", err))
	}
	// 初始反向仓发生在 PnlStartTime 之前的极短窗口内。只按它的精确
	// 订单号补入成交/手续费，避免旧的“向前回看30秒”把用户手动历史带入。
	if h.PnlInitialOrderID > 0 {
		initialTrades, initialErr := e.cli.UserTradesByOrderID(st.Symbol, h.PnlInitialOrderID)
		if initialErr != nil {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("读取初始反向仓成交/手续费失败：%w", initialErr))
		}
		trades = dedupeFuturesUserTrades(append(trades, initialTrades...))
	}
	funding, err := e.cli.IncomeHistory(st.Symbol, "FUNDING_FEE", start, end)
	if err != nil {
		return e.manualHedgePnlSyncFailed(st, fmt.Errorf("读取资金费 FUNDING_FEE 失败：%w", err))
	}

	gross, fees := h.PnlBaseRealizedPnl, h.PnlBaseFees
	longGross, shortGross := h.PnlBaseLongRealized, h.PnlBaseShortRealized
	longFees, shortFees := h.PnlBaseLongFees, h.PnlBaseShortFees
	var unclassifiedGross, unclassifiedFees float64
	includedTrades := 0
	for _, trade := range trades {
		if trade.Symbol != "" && !strings.EqualFold(trade.Symbol, st.Symbol) {
			continue
		}
		if h.PnlStartTradeID > 0 && trade.ID > 0 && trade.ID <= h.PnlStartTradeID && trade.OrderID != h.PnlInitialOrderID {
			continue
		}
		if !manualHedgeUSDTAsset(trade.MarginAsset) {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("成交 %d 的保证金资产为 %s，不能直接换算为 USDT", trade.ID, trade.MarginAsset))
		}
		if !manualHedgeUSDTAsset(trade.CommissionAsset) {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("成交 %d 的手续费资产为 %s，不能直接换算为 USDT", trade.ID, trade.CommissionAsset))
		}
		pnl, parseErr := parseManualHedgePnlValue(trade.RealizedPnl)
		if parseErr != nil {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("成交 %d 的 realizedPnl %w", trade.ID, parseErr))
		}
		commission, parseErr := parseManualHedgePnlValue(trade.Commission)
		if parseErr != nil {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("成交 %d 的 commission %w", trade.ID, parseErr))
		}
		includedTrades++
		gross += pnl
		// 币安成交明细中的 commission 通常为正数；用绝对值处理兼容
		// 极少数返回负号的返佣/折扣表示，保证“手续费”字段始终是成本。
		fee := math.Abs(commission)
		fees += fee
		switch strings.ToUpper(strings.TrimSpace(trade.PositionSide)) {
		case "LONG":
			longGross += pnl
			longFees += fee
		case "SHORT":
			shortGross += pnl
			shortFees += fee
		default:
			// 对冲模式的成交通常会带 positionSide。若历史记录或接口返回
			// BOTH/空值，则先计入总额，再按本轮多空初始名义价值分摊，
			// 避免把无法识别的成交错误地只归到某一边。
			unclassifiedGross += pnl
			unclassifiedFees += fee
		}
	}
	longShare, shortShare := manualHedgeSideShares(h)
	longGross += unclassifiedGross * longShare
	shortGross += unclassifiedGross * shortShare
	longFees += unclassifiedFees * longShare
	shortFees += unclassifiedFees * shortShare

	fundingPnl := h.PnlBaseFundingPnl
	for _, item := range funding {
		if item.Symbol != "" && !strings.EqualFold(item.Symbol, st.Symbol) {
			continue
		}
		if !manualHedgeUSDTAsset(item.Asset) {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("资金费记录 %d 的资产为 %s，不能直接换算为 USDT", item.TranID, item.Asset))
		}
		value, parseErr := parseManualHedgePnlValue(item.Income)
		if parseErr != nil {
			return e.manualHedgePnlSyncFailed(st, fmt.Errorf("资金费记录 %d 的金额 %w", item.TranID, parseErr))
		}
		fundingPnl += value
	}
	newFunding := fundingPnl - h.PnlBaseFundingPnl
	longFunding := h.PnlBaseLongFunding + newFunding*longShare
	shortFunding := h.PnlBaseShortFunding + newFunding*shortShare
	sideFundingEstimated := len(funding) > 0 && longShare > 0 && shortShare > 0

	changed := !h.PnlFromExchange || math.Abs(h.RealizedPnl-gross) > 1e-9 ||
		math.Abs(h.Fees-fees) > 1e-9 || math.Abs(h.FundingPnl-fundingPnl) > 1e-9 ||
		math.Abs(h.LongRealizedPnl-longGross) > 1e-9 || math.Abs(h.ShortRealizedPnl-shortGross) > 1e-9 ||
		math.Abs(h.LongFees-longFees) > 1e-9 || math.Abs(h.ShortFees-shortFees) > 1e-9 ||
		math.Abs(h.LongFundingPnl-longFunding) > 1e-9 || math.Abs(h.ShortFundingPnl-shortFunding) > 1e-9 ||
		h.SideFundingEstimated != sideFundingEstimated
	h.RealizedPnl = gross
	h.Fees = fees
	h.FundingPnl = fundingPnl
	h.LongRealizedPnl = longGross
	h.ShortRealizedPnl = shortGross
	h.LongFees = longFees
	h.ShortFees = shortFees
	h.LongFundingPnl = longFunding
	h.ShortFundingPnl = shortFunding
	h.SideFundingEstimated = sideFundingEstimated
	h.PnlFromExchange = true
	h.PnlSyncedAt = end
	h.PnlTradeCount = includedTrades
	h.PnlFundingCount = len(funding)
	h.PnlSyncError = ""
	if changed {
		e.logf("[%s] 已同步币安真实盈亏：多 %+.6f、空 %+.6f；合计 realizedPnl %+.6f - 手续费 %.6f + 资金费 %+.6f = 已实现净盈亏 %+.6f USDT（%d笔成交/%d笔资金费）", st.Symbol, manualHedgeSideRealizedNetPnl(h, 1), manualHedgeSideRealizedNetPnl(h, -1), gross, fees, fundingPnl, manualHedgeRealizedNetPnl(h), includedTrades, len(funding))
	}
	return true
}

func (e *Engine) manualHedgePnlSyncFailed(st *SymState, err error) bool {
	if st == nil || st.Hedge == nil {
		return false
	}
	h := st.Hedge
	message := err.Error()
	h.PnlSyncError = message
	if e != nil {
		e.logf("[%s] %s；本轮暂不按盈亏目标自动平仓", st.Symbol, message)
	}
	return false
}

func manualHedgeRealizedNetPnl(h *ManualHedgeState) float64 {
	if h == nil {
		return 0
	}
	if !h.PnlFromExchange {
		// 兼容旧状态/接口暂不可用时的本地估算；不会被用于新的
		// 自动组合止盈触发，只用于状态展示和故障期间的连续性。
		return h.RealizedPnl - h.Fees
	}
	return h.RealizedPnl - h.Fees + h.FundingPnl
}

// manualHedgeSideShares 返回本轮资金费在多空两边的展示分摊比例。
// 币安 FUNDING_FEE 收入流水没有 positionSide，因而无法从该接口精确区分
// 资金费属于多仓还是空仓；使用本轮两边初始名义价值比例分摊，同时保证
// 多空两边相加仍等于币安返回的资金费总额。正常等量对冲时就是各 50%。
func manualHedgeSideShares(h *ManualHedgeState) (long, short float64) {
	if h == nil {
		return 0.5, 0.5
	}
	total := h.LongInitialNotional + h.ShortInitialNotional
	if total <= 0 || math.IsNaN(total) || math.IsInf(total, 0) {
		return 0.5, 0.5
	}
	long = h.LongInitialNotional / total
	short = 1 - long
	return long, short
}

// manualHedgeSideRealizedNetPnl 是单个方向的已实现净盈亏：
// 该方向成交 realizedPnl - 该方向手续费 + 该方向分摊的资金费。
func manualHedgeSideRealizedNetPnl(h *ManualHedgeState, side int) float64 {
	if h == nil {
		return 0
	}
	if side > 0 {
		return h.LongRealizedPnl - h.LongFees + h.LongFundingPnl
	}
	return h.ShortRealizedPnl - h.ShortFees + h.ShortFundingPnl
}

func manualHedgeUnrealizedPnl(pos *PositionRisk, qty, entry float64, side int, price float64) float64 {
	if pos != nil {
		if value, err := parseManualHedgePnlValue(pos.UnRealizedProfit); err == nil {
			return value
		}
	}
	if qty <= 0 || entry <= 0 || price <= 0 {
		return 0
	}
	if side > 0 {
		return qty * (price - entry)
	}
	return qty * (entry - price)
}
