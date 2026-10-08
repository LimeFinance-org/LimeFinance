package main

import (
	"fmt"
	"math"
	"sort"
	"strings"
	"time"
)

// passivePositionPnlLookback 是未启动策略时只读持仓盈亏的最大可验证回溯窗口。
// userTrades 单次最多覆盖 7 天；若当前仓位在窗口开始时已经存在，就不展示
// 不完整的已实现净盈亏，避免把此前的开仓手续费或部分平仓遗漏掉。
const passivePositionPnlLookback = 7 * 24 * time.Hour

// PassivePositionPnl 是未启动策略的单方向当前持仓周期盈亏快照。
// 只有 Known=true 时，RealizedNet 才是完整的“成交盈亏 - 手续费 + 资金费”。
type PassivePositionPnl struct {
	Known       bool
	RealizedNet float64
	Reason      string
}

func passivePositionStateKey(pos *PositionRisk) string {
	if pos == nil {
		return ""
	}
	if side := sideFromPosition(pos); side != 0 && strings.ToUpper(strings.TrimSpace(pos.PositionSide)) != "BOTH" {
		return sideKey(pos.Symbol, side)
	}
	return pos.Symbol
}

func passivePositionSignatures(positions []PositionRisk) map[string]string {
	result := make(map[string]string)
	for i := range positions {
		pos := &positions[i]
		if math.Abs(pos.Amt()) <= 1e-12 {
			continue
		}
		key := passivePositionStateKey(pos)
		if key != "" {
			result[key] = fmt.Sprintf("%s|%s|%s", pos.PositionAmt, pos.EntryPrice, pos.PositionSide)
		}
	}
	return result
}

func samePassivePositionSignatures(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for key, value := range a {
		if b[key] != value {
			return false
		}
	}
	return true
}

func passivePositionTradeDelta(trade FuturesUserTrade, positionSide string) (float64, bool) {
	qty, err := strconvParsePositive(trade.Qty)
	if err != nil {
		return 0, false
	}
	side := strings.ToUpper(strings.TrimSpace(trade.Side))
	if side != "BUY" && side != "SELL" {
		return 0, false
	}
	positionSide = strings.ToUpper(strings.TrimSpace(positionSide))
	if positionSide == "SHORT" {
		if side == "SELL" {
			return -qty, true
		}
		return qty, true
	}
	if side == "BUY" {
		return qty, true
	}
	return -qty, true
}

func strconvParsePositive(raw string) (float64, error) {
	v, err := parseManualHedgePnlValue(raw)
	if err != nil || v <= 0 {
		return 0, fmt.Errorf("无效成交数量 %q", raw)
	}
	return v, nil
}

// currentPositionCycleTrades 从当前持仓倒推到最近一次归零。对冲模式按
// positionSide 分别倒推；单向模式若窗口内发生反手，会因为一笔成交无法精确
// 切开开、平仓手续费而返回未知，而不是显示错误净额。
func currentPositionCycleTrades(pos *PositionRisk, trades []FuturesUserTrade) ([]FuturesUserTrade, bool, string) {
	if pos == nil || math.Abs(pos.Amt()) <= 1e-12 {
		return nil, false, "当前无持仓"
	}
	positionSide := strings.ToUpper(strings.TrimSpace(pos.PositionSide))
	if positionSide == "" {
		positionSide = "BOTH"
	}
	filtered := make([]FuturesUserTrade, 0, len(trades))
	for _, trade := range trades {
		if trade.Symbol != "" && !strings.EqualFold(trade.Symbol, pos.Symbol) {
			continue
		}
		tradePositionSide := strings.ToUpper(strings.TrimSpace(trade.PositionSide))
		if positionSide != "BOTH" && tradePositionSide != positionSide {
			continue
		}
		if positionSide == "BOTH" && tradePositionSide != "" && tradePositionSide != "BOTH" {
			continue
		}
		filtered = append(filtered, trade)
	}
	if len(filtered) == 0 {
		return nil, false, "近7天未找到当前方向的开仓成交"
	}
	sort.Slice(filtered, func(i, j int) bool {
		if filtered[i].Time != filtered[j].Time {
			return filtered[i].Time < filtered[j].Time
		}
		return filtered[i].ID < filtered[j].ID
	})

	current := pos.Amt()
	if positionSide == "SHORT" && current > 0 {
		current = -current
	}
	if positionSide != "SHORT" && positionSide != "BOTH" && current < 0 {
		current = math.Abs(current)
	}
	cycleReverse := make([]FuturesUserTrade, 0, len(filtered))
	for i := len(filtered) - 1; i >= 0; i-- {
		trade := filtered[i]
		delta, ok := passivePositionTradeDelta(trade, positionSide)
		if !ok {
			return nil, false, "当前方向存在无法解析的成交数量"
		}
		before := current - delta
		cycleReverse = append(cycleReverse, trade)
		if math.Abs(before) <= 1e-8 {
			cycle := make([]FuturesUserTrade, len(cycleReverse))
			for j := range cycleReverse {
				cycle[len(cycleReverse)-1-j] = cycleReverse[j]
			}
			return cycle, true, ""
		}
		// 单向持仓反手的一笔成交同时关闭旧仓、打开新仓。其手续费和
		// realizedPnl 不能从 userTrades 安全地拆给当前周期。
		if positionSide == "BOTH" && before*current < -1e-8 {
			return nil, false, "近7天内发生反手，无法精确拆分当前周期手续费"
		}
		current = before
	}
	return nil, false, "当前持仓的开仓早于7天可追溯窗口"
}

func passivePositionPnlForCycle(cli *Client, pos *PositionRisk, now time.Time) PassivePositionPnl {
	if cli == nil || pos == nil {
		return PassivePositionPnl{Reason: "缺少持仓或交易客户端"}
	}
	start := now.Add(-passivePositionPnlLookback).UnixMilli()
	trades, err := cli.UserTradesSince(pos.Symbol, start, now.UnixMilli())
	if err != nil {
		return PassivePositionPnl{Reason: "读取成交失败：" + err.Error()}
	}
	cycle, complete, reason := currentPositionCycleTrades(pos, trades)
	if !complete {
		return PassivePositionPnl{Reason: reason}
	}

	var gross, fees float64
	cycleStart := cycle[0].Time
	for _, trade := range cycle {
		if !manualHedgeUSDTAsset(trade.MarginAsset) || !manualHedgeUSDTAsset(trade.CommissionAsset) {
			return PassivePositionPnl{Reason: "成交保证金或手续费不是 USDT"}
		}
		pnl, parseErr := parseManualHedgePnlValue(trade.RealizedPnl)
		if parseErr != nil {
			return PassivePositionPnl{Reason: "成交 realizedPnl 无法解析"}
		}
		commission, parseErr := parseManualHedgePnlValue(trade.Commission)
		if parseErr != nil {
			return PassivePositionPnl{Reason: "成交手续费无法解析"}
		}
		gross += pnl
		fees += math.Abs(commission)
	}

	funding, err := cli.IncomeHistory(pos.Symbol, "FUNDING_FEE", cycleStart, now.UnixMilli())
	if err != nil {
		return PassivePositionPnl{Reason: "读取资金费失败：" + err.Error()}
	}
	// 币安资金费没有 positionSide。没有资金费时可精确显示；存在资金费时，
	// 对冲仓无法安全分到多或空，因而不使用估算值。
	if len(funding) > 0 {
		return PassivePositionPnl{Reason: "存在资金费，单方向归属无法由币安接口确认"}
	}
	return PassivePositionPnl{Known: true, RealizedNet: gross - fees}
}

// readPassivePositionPnls 只读查询当前持仓的逐方向已实现净盈亏。它不创建
// 策略、不会下单；由 GUI 停止策略后的只读展示缓存每10秒调用一次。
func readPassivePositionPnls(cli *Client, positions []PositionRisk, now time.Time) map[string]PassivePositionPnl {
	result := make(map[string]PassivePositionPnl)
	for i := range positions {
		pos := &positions[i]
		if math.Abs(pos.Amt()) <= 1e-12 {
			continue
		}
		key := passivePositionStateKey(pos)
		if key == "" {
			continue
		}
		result[key] = passivePositionPnlForCycle(cli, pos, now)
	}
	return result
}
