package main

import "math"

// dynamicGridStep 固定每档的绝对价格间隔，向上对齐交易所 tick。
// 不按回补后的新成本重算百分比，避免价格间隔逐轮缩小。
func (e *Engine) dynamicGridStep(symbol string, side int, spacing float64) float64 {
	if side == 0 || spacing <= 0 || math.IsNaN(spacing) || math.IsInf(spacing, 0) {
		return 0
	}
	return float64(side) * e.roundManualGridPrice(symbol, 1, spacing)
}

func (e *Engine) updateDynamicReplenishPrice(symbol string, side int, level *ManualGridLevel) {
	level.ReplenishPrice = e.roundManualGridReplenishPrice(symbol, side, level.ClosePrice-2*level.DynamicStep)
}

// 兼容旧状态：不撤销已经在交易所等待的回补单；该单成交后进入新循环。
// 尚未减仓的档位只更新未来回补价，不影响当前减仓订单。
func (e *Engine) ensureDynamicGridLevel(symbol string, side int, spacing float64, level *ManualGridLevel) {
	if level == nil || side == 0 || level.DynamicStep != 0 {
		return
	}
	if level.ClosePrice <= 0 {
		level.ClosePrice = level.Price
	}
	if level.ReplenishPrice > 0 && level.ClosePrice != level.ReplenishPrice {
		spacing = math.Abs(level.ClosePrice - level.ReplenishPrice)
	}
	level.DynamicStep = e.dynamicGridStep(symbol, side, spacing)
	if level.DynamicStep == 0 {
		return
	}
	if level.Role == "open" {
		level.ReplenishPrice = level.Price
	} else {
		e.updateDynamicReplenishPrice(symbol, side, level)
	}
}

// 回补成交后，多仓由回补价向上一格减仓，空仓向下一格减仓。
// 下一次回补位于新减仓价的反方向两格，因而每轮净移动一格。
func (e *Engine) completeDynamicGridReentry(symbol string, side int, level *ManualGridLevel) {
	if level.DynamicStep != 0 {
		level.ClosePrice = e.roundManualGridPrice(symbol, side, level.Price+level.DynamicStep)
		e.updateDynamicReplenishPrice(symbol, side, level)
		level.Price = level.ClosePrice
		// 盈利扩展单只在首次开仓前重新定位；成交后是普通循环档。
		level.Expansion = false
	}
	markManualGridReentryFilled(level)
}
