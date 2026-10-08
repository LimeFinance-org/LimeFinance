package main

import (
	"strings"
	"time"
)

// 撤单意图必须属于将被持久化的真实状态，不能只保存在游离的局部对象里。
func (e *Engine) persistCancelIntentLocked(st *SymState) bool {
	if e == nil || st == nil || st.Symbol == "" {
		return false
	}
	registered := false
	for _, current := range e.syms {
		if current == st {
			registered = true
			break
		}
	}
	if !registered {
		key := e.stateKey(st)
		if key == "" {
			key = st.Symbol
		}
		if existing := e.syms[key]; existing != nil && existing != st {
			return false
		}
		if e.syms == nil {
			e.syms = map[string]*SymState{}
		}
		e.syms[key] = st
	}
	return e.saveStateLocked()
}

func manualHedgeUncertainCancel(st *SymState, item ManualHedgeOrder) (ManualHedgeOrder, bool) {
	if st.Hedge != nil {
		for _, pending := range st.Hedge.ProgramCancelOrders {
			if manualHedgeOrderRefsEqual(pending, item) {
				return pending, pending.CancelUncertain
			}
		}
	} else {
		for _, ref := range st.GridProgramCancelOrders {
			if manualGridOrderRefMatches(ref, ManualGridOrderRef{OrderID: item.OrderID, ClientOrderID: item.ClientID}) {
				item.CancelAttemptMS = ref.LastAttemptAtMS
				return item, true
			}
		}
	}
	return ManualHedgeOrder{}, false
}

// 撤单超时后的查询不得复用可能过期的活动订单快照。
func (e *Engine) lookupManualHedgeCancelFresh(st *SymState, item ManualHedgeOrder) (*Order, error) {
	if item.OrderID > 0 {
		order, err := e.cli.GetOrder(st.Symbol, item.OrderID)
		if err == nil || !isOrderNotFound(err) || item.ClientID == "" {
			return order, err
		}
	}
	return e.cli.GetOrderByClientID(st.Symbol, item.ClientID)
}

func (e *Engine) waitManualHedgeCancel(st *SymState, note string) {
	st.Note = note
	st.RetryAt = time.Now().Add(5 * time.Second)
	e.logf("[%s] %s", st.Symbol, note)
}

// 保留撤单身份供延迟 CANCELED 回报识别；只清除“请求结果不确定”。
func (e *Engine) confirmManualHedgeCancelReceipt(st *SymState, item ManualHedgeOrder) bool {
	if st.Hedge != nil {
		for i := range st.Hedge.ProgramCancelOrders {
			if manualHedgeOrderRefsEqual(st.Hedge.ProgramCancelOrders[i], item) {
				st.Hedge.ProgramCancelOrders[i].CancelUncertain = false
			}
		}
	} else {
		forgetManualGridProgramCancel(st, ManualGridOrderRef{OrderID: item.OrderID, ClientOrderID: item.ClientID})
	}
	if !e.persistCancelIntentLocked(st) {
		e.waitManualHedgeCancel(st, "程序撤单结果保存失败，暂停自动操作等待恢复")
		return false
	}
	return true
}

func (e *Engine) resolveManualHedgeCancelQuery(st *SymState, item ManualHedgeOrder, latest *Order, err error) (resolved, proceed bool) {
	if isOrderNotFound(err) {
		return true, e.confirmManualHedgeCancelReceipt(st, item)
	}
	if err != nil || latest == nil {
		return false, false
	}
	status := strings.ToUpper(strings.TrimSpace(latest.Status))
	switch status {
	case "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED", "FILLED", "FINISHED":
		if !e.confirmManualHedgeCancelReceipt(st, item) {
			return true, false
		}
		if manualHedgeFilledQty(latest, 0) > e.manualHedgeQtyTolerance(st.Symbol) || status == "FILLED" || status == "FINISHED" {
			e.waitManualHedgeCancel(st, "程序撤单期间检测到成交，等待成交记账和持仓同步后再继续")
			return true, false
		}
		return true, true
	}
	return false, false
}

// 重启也先恢复未确认撤单，不能把它们丢弃后继续认领/新挂网格。
func (e *Engine) resumeManualHedgeUncertainCancels(st *SymState) bool {
	items := []ManualHedgeOrder{}
	for _, item := range st.Hedge.ProgramCancelOrders {
		if item.CancelUncertain {
			items = append(items, item)
		}
	}
	if len(items) == 0 {
		return true
	}
	return e.cancelManualHedgeOrderList(st, items)
}
