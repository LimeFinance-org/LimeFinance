package main

import (
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func testRTConfig() *Config {
	return &Config{Activation: 1.5, Callback: 0.5, PollMs: 200}
}

func TestIsOwnTPScopesOrder(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.hedge = true
	st := &SymState{Symbol: "BTCUSDT", Side: 1, QtyStr: "0.010", Act: 101.5}
	base := Order{
		OrderID:       10,
		ClientOrderID: "tptgabc",
		Symbol:        "BTCUSDT",
		Type:          "TRAILING_STOP_MARKET",
		Side:          "SELL",
		OrigQty:       "0.010",
		ActivatePrice: "101.5",
		PriceRate:     "0.5",
		PositionSide:  "LONG",
	}

	if !e.isOwnTP(st, base) {
		t.Fatal("expected matching trailing TP to be accepted")
	}

	cases := []struct {
		name string
		edit func(*Order)
	}{
		{"wrong side", func(o *Order) { o.Side = "BUY" }},
		{"wrong hedge side", func(o *Order) { o.PositionSide = "SHORT" }},
		{"wrong quantity", func(o *Order) { o.OrigQty = "0.020" }},
		{"wrong activation", func(o *Order) { o.ActivatePrice = "102.0" }},
		{"wrong callback", func(o *Order) { o.PriceRate = "1.0" }},
		{"not trailing", func(o *Order) { o.Type = "LIMIT" }},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			o := base
			tc.edit(&o)
			if e.isOwnTP(st, o) {
				t.Fatalf("expected %s to be rejected", tc.name)
			}
		})
	}
}

func TestMergedProtectionRecognizesLegacyTSTrailingOrder(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.hedge = true
	st := &SymState{Symbol: "BTCUSDT", Side: 1, QtyStr: "0.010", Act: 101.5}
	o := Order{
		OrderID:       11,
		ClientOrderID: "tsTp-legacy",
		Symbol:        "BTCUSDT",
		Type:          "TRAILING_STOP_MARKET",
		Side:          "SELL",
		OrigQty:       "0.010",
		ActivatePrice: "101.5",
		PriceRate:     "0.5",
		PositionSide:  "LONG",
	}
	if !e.isOwnTP(st, o) {
		t.Fatal("merged protection must recognize the legacy tsTp order")
	}
}

func TestMergedProtectionUsesOneTPParameterSet(t *testing.T) {
	cfg := testRTConfig()
	cfg.TSActivate = 3
	cfg.TSCallback = 1
	e := NewEngine(&Client{}, cfg, nil, nil)
	act, cb := e.protectionTPParams("LSKUSDT")
	if act != cfg.Activation || cb != cfg.Callback {
		t.Fatalf("merged protection must use unified TP params, got %.2f/%.2f", act, cb)
	}
}

func TestExternalTakeProfitReplacesOwnTrailingProtection(t *testing.T) {
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			deleteCount++
			_, _ = w.Write([]byte(`{"code":200}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "trailing"
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"BTCUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "BTCUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "1.000", Entry: 100, Act: 101.5,
		TPOrder: 42, TPPlacedAt: time.Now().Add(-time.Minute),
	}
	pos := &PositionRisk{Symbol: "BTCUSDT", PositionAmt: "1", EntryPrice: "100"}
	orders := []Order{
		{OrderID: 42, ClientOrderID: "tptg-owned", Symbol: "BTCUSDT", Status: "NEW", Type: "TRAILING_STOP_MARKET", Side: "SELL", OrigQty: "1", ActivatePrice: "101.5", PriceRate: "0.5"},
		{OrderID: 43, ClientOrderID: "mobile-tp", Symbol: "BTCUSDT", Status: "NEW", Type: "TAKE_PROFIT_MARKET", Side: "SELL", OrigQty: "1", StopPrice: "105"},
	}
	e.stepSym(st, pos, orders, 100)
	if deleteCount != 1 {
		t.Fatalf("expected one cancellation of the bot TP, got %d", deleteCount)
	}
	if !st.Enabled || st.TPOrder != 0 || st.ExtTPOrder != 43 || st.ExtTP == "" {
		t.Fatalf("external TP should remain the active protection without disabling the symbol: %+v", st)
	}
}

func TestExternalTakeProfitFillDoesNotDisableStrategy(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"algoId":43,"algoStatus":"FILLED","orderType":"TAKE_PROFIT_MARKET","symbol":"BTCUSDT","side":"SELL","positionSide":"BOTH","quantity":"1","avgPrice":"105"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, testRTConfig(), nil, nil)
	st := &SymState{
		Symbol: "BTCUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "1", Entry: 100, LastEntry: 100,
		ExtTP: "止盈市价@105", ExtTPOrder: 43,
	}
	e.onPositionGone(st, []Order{})
	if !st.Enabled || st.ManualOff || st.Phase != PhaseReentryWait || st.ExtTPOrder != 0 {
		t.Fatalf("external TP fill must continue the symbol strategy: %+v", st)
	}
}

func TestGridExternalTakeProfitKeepsGridRunning(t *testing.T) {
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			deleteCount++
			_, _ = w.Write([]byte(`{}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"BTCUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "BTCUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "1", Entry: 100, GridEntry: 100, GridQty: 1,
		GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 105, ClosePrice: 105, Qty: 1, Role: "close", OrderID: 7, ClientOrderID: "mgrid-close"}},
	}
	pos := &PositionRisk{Symbol: "BTCUSDT", PositionAmt: "1", EntryPrice: "100"}
	orders := []Order{
		{OrderID: 7, ClientOrderID: "mgrid-close", Symbol: "BTCUSDT", Status: "NEW", Type: "LIMIT", Side: "SELL", OrigQty: "1", Price: "105"},
		{OrderID: 43, ClientOrderID: "mobile-tp", Symbol: "BTCUSDT", Status: "NEW", Type: "TAKE_PROFIT_MARKET", Side: "SELL", OrigQty: "1", StopPrice: "105"},
	}
	e.stepManualGrid(st, pos, orders, 100)
	if deleteCount != 0 || !st.Enabled || st.ExtTPOrder != 43 || len(st.GridLevels) != 1 || st.ExtTPFilled {
		t.Fatalf("active external TP should keep the grid and strategy running: deletes=%d state=%+v", deleteCount, st)
	}
}

func TestGridExternalTakeProfitFillEndsCycleWithoutDisablingSymbol(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"algoId":43,"algoStatus":"FILLED","orderType":"TAKE_PROFIT_MARKET","symbol":"BTCUSDT","side":"SELL","positionSide":"BOTH","quantity":"1","avgPrice":"105"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	st := &SymState{
		Symbol: "BTCUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "1", Entry: 100, LastEntry: 100,
		ExtTP: "止盈市价@105", ExtTPOrder: 43,
	}
	e.stepSym(st, nil, []Order{}, 100)
	if !st.Enabled || st.ManualOff || st.Phase != PhaseWaitPos || st.ExtTPOrder != 0 {
		t.Fatalf("filled external TP should end the grid cycle but keep symbol enabled: %+v", st)
	}
}

func TestGridExternalTakeProfitCanceledWithFlatPositionDisablesRoundtrip(t *testing.T) {
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			deleteCount++
			_, _ = w.Write([]byte(`{}`))
			return
		}
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"algoId":43,"algoStatus":"CANCELED","orderType":"TAKE_PROFIT_MARKET","symbol":"BTCUSDT","side":"SELL","positionSide":"BOTH","quantity":"1"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"BTCUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "BTCUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "1", Entry: 100, ExtTP: "止盈市价@105", ExtTPOrder: 43,
		GridEntry: 100, GridLevels: []ManualGridLevel{{OrderID: 7, ClientOrderID: "mgrid-close", Price: 105, Qty: 1, Role: "close"}},
	}
	e.stepSym(st, nil, []Order{}, 100)
	if st.Enabled || !st.ManualOff || !st.AutoRearm || st.ExtTPOrder != 0 || deleteCount == 0 {
		t.Fatalf("flat position plus canceled external TP should stop only this round: deletes=%d state=%+v", deleteCount, st)
	}
}

func TestGridExternalTakeProfitCanceledWithPositionKeepsGridUntilFlat(t *testing.T) {
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			deleteCount++
			_, _ = w.Write([]byte(`{}`))
			return
		}
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"algoId":43,"algoStatus":"CANCELED","orderType":"TAKE_PROFIT_MARKET","symbol":"BTCUSDT","side":"SELL","positionSide":"BOTH","quantity":"1"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"BTCUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "BTCUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "1", Entry: 100, ExtTP: "止盈市价@105", ExtTPOrder: 43,
		GridEntry: 100, GridQty: 1, GridRangePct: 5, GridLevelCount: 1,
		GridReplenishMode: manualGridReplenishNone,
		GridLevels:        []ManualGridLevel{{OrderID: 7, ClientOrderID: "mgrid-close", Price: 105, Qty: 1, Role: "close"}},
	}
	pos := &PositionRisk{Symbol: "BTCUSDT", PositionAmt: "1", EntryPrice: "100"}
	orders := []Order{{OrderID: 7, ClientOrderID: "mgrid-close", Symbol: "BTCUSDT", Status: "NEW", Type: "LIMIT", Side: "SELL", OrigQty: "1", Price: "105"}}
	e.stepManualGrid(st, pos, orders, 100)
	if !st.Enabled || !st.ExtTPCanceled || st.ExtTPOrder != 0 || deleteCount != 0 {
		t.Fatalf("canceled external TP with an active position must keep the grid running: deletes=%d state=%+v", deleteCount, st)
	}
	e.stepSym(st, nil, orders, 100)
	if st.Enabled || !st.ManualOff || !st.AutoRearm || deleteCount == 0 {
		t.Fatalf("once the position is flat, the canceled external TP must stop this round: deletes=%d state=%+v", deleteCount, st)
	}
}

func TestZeroStopLossDisablesProtection(t *testing.T) {
	cfg := testRTConfig()
	cfg.TSStopLoss = 0
	e := NewEngine(&Client{}, cfg, nil, nil)
	if got := e.protectionStopLossPct("ETHUSDT"); got != 0 {
		t.Fatalf("zero stop loss should disable protection, got %.2f", got)
	}
}

func TestBuildRowsShowsPositionRiskDetails(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.posMap = map[string]*PositionRisk{
		"BTCUSDT": {
			Symbol:           "BTCUSDT",
			PositionAmt:      "10",
			EntryPrice:       "100",
			MarkPrice:        "101",
			UnRealizedProfit: "2.5",
			Leverage:         "10",
		},
	}
	e.prices = map[string]float64{"BTCUSDT": 101}
	e.filts = map[string]*SymbolFilters{"BTCUSDT": {PricePrec: 2, QtyPrec: 3}}

	rows := buildRowsLocked(e)
	if len(rows) != 1 {
		t.Fatalf("expected one position row, got %d", len(rows))
	}
	row := rows[0]
	if row.Pnl != "+2.5000 USDT" {
		t.Fatalf("row PNL = %q, want +2.5000 USDT", row.Pnl)
	}
	if row.PnlRate != "+1.00%" {
		t.Fatalf("row price change = %q, want +1.00%%", row.PnlRate)
	}
	if row.Leverage != "10x" || row.Notional != "1010.00 USDT" {
		t.Fatalf("row position details = leverage %q, notional %q", row.Leverage, row.Notional)
	}
}

func TestBuildPassivePositionRowsShowsPositionsWithoutStrategy(t *testing.T) {
	rows := buildPassivePositionRows([]PositionRisk{{
		Symbol:           "ETHUSDT",
		PositionAmt:      "2",
		EntryPrice:       "100",
		MarkPrice:        "102",
		UnRealizedProfit: "4",
		Leverage:         "5",
	}})
	if len(rows) != 1 {
		t.Fatalf("expected one passive position row, got %d", len(rows))
	}
	if rows[0].Status != "策略未启动" || rows[0].Pnl != "+4.0000 USDT" {
		t.Fatalf("passive row = status %q, pnl %q", rows[0].Status, rows[0].Pnl)
	}
}

func TestManualGridBuildsEqualProfitLevels(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 5
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridEntry: 100, GridQty: 10, GridRangePct: 5}
	levels := e.buildManualGridLevels(st)
	if len(levels) != 5 {
		t.Fatalf("expected 5 grid levels, got %d", len(levels))
	}
	for i, level := range levels {
		wantPrice := float64(101 + i)
		if level.Price != wantPrice || level.Qty != 2 || level.Role != "close" {
			t.Fatalf("level %d = price %.2f qty %.3f, want %.2f/2", i+1, level.Price, level.Qty, wantPrice)
		}
	}
	st.Side = -1
	levels = e.buildManualGridLevels(st)
	if levels[0].Price != 99 || levels[4].Price != 95 {
		t.Fatalf("short grid prices = %.2f..%.2f, want 99..95", levels[0].Price, levels[4].Price)
	}
}

func TestManualGridStepReplenishMovesEachCycle(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 5
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridEntry: 100, GridQty: 10, GridRangePct: 5, GridLevelCount: 5}
	levels := e.buildManualGridLevels(st)
	if levels[0].Price != 101 || levels[0].ReplenishPrice != 99 || levels[1].ReplenishPrice != 100 {
		t.Fatalf("unexpected previous-grid prices: %+v", levels[:2])
	}

	level := levels[0]
	e.markManualGridCloseFilled(&level, 2)
	if level.Role != "open" || level.Price != 99 || level.ClosePrice != 101 {
		t.Fatalf("step replenish should buy at 99: %+v", level)
	}
	e.completeDynamicGridReentry(st.Symbol, st.Side, &level)
	if level.Role != "close" || level.Price != 100 || level.ReplenishPrice != 98 {
		t.Fatalf("step replenish should move next close to 100 and next open to 98: %+v", level)
	}

	st.Side = -1
	levels = e.buildManualGridLevels(st)
	if levels[0].Price != 99 || levels[0].ReplenishPrice != 101 {
		t.Fatalf("short step replenish should buy back at the next higher grid price: %+v", levels[0])
	}
}

func TestManualGridKeepsAnchorWhenReentryChangesAveragePrice(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 5
	e := NewEngine(nil, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol:         "TESTUSDT",
		Enabled:        true,
		Phase:          PhaseTP,
		Side:           1,
		QtyStr:         "10",
		Entry:          100,
		Act:            101.5,
		GridEntry:      100,
		GridQty:        10,
		GridRangePct:   5,
		GridLevelCount: 5,
	}
	pos := &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "10", EntryPrice: "102"}
	e.stepSym(st, pos, []Order{}, 102)
	if st.Entry != 100 || st.GridEntry != 100 {
		t.Fatalf("grid reentry average-price drift must not rebuild the anchor: entry=%.2f gridEntry=%.2f", st.Entry, st.GridEntry)
	}
}

func TestManualGridMergesRoundedPricesAndHonorsMinNotional(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 1
	cfg.ManualGridLevels = 5
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "1", StepSize: "1", PricePrec: 0, QtyPrec: 0}}
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridEntry: 100, GridQty: 10}
	levels := e.buildManualGridLevels(st)
	if len(levels) != 1 || levels[0].Price != 101 || levels[0].Qty != 10 {
		t.Fatalf("rounded duplicate levels should merge into one valid level: %+v", levels)
	}

	e.filts["TESTUSDT"] = &SymbolFilters{TickSize: "0.01", StepSize: "0.001", MinQty: "0.001", MinNotional: "2", PricePrec: 2, QtyPrec: 3}
	st.GridQty = 0.05
	levels = e.buildManualGridLevels(st)
	if len(levels) != 2 || levels[0].Qty != 0.025 || levels[1].Qty != 0.025 {
		t.Fatalf("grid should reduce the configured level count until every order meets min notional: %+v", levels)
	}
}

func TestManualGridStepKeepsARealPriceGapAtCoarseTick(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 0.3
	cfg.ManualGridLevels = 1
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "1", StepSize: "0.001", PricePrec: 0, QtyPrec: 3}}

	for _, tc := range []struct {
		name  string
		side  int
		entry float64
		close float64
		open  float64
	}{
		{name: "long", side: 1, entry: 100.2, close: 101, open: 99},
		{name: "short", side: -1, entry: 100.8, close: 100, open: 102},
	} {
		t.Run(tc.name, func(t *testing.T) {
			st := &SymState{Symbol: "TESTUSDT", Side: tc.side, GridEntry: tc.entry, GridQty: 1, GridRangePct: 0.3, GridLevelCount: 1}
			levels := e.buildManualGridLevels(st)
			if len(levels) != 1 || levels[0].ClosePrice != tc.close || levels[0].ReplenishPrice != tc.open {
				t.Fatalf("coarse tick pair = %+v, want close=%v/open=%v", levels, tc.close, tc.open)
			}
		})
	}
}

func TestManualGridStepChecksMinimumNotionalAtBothPrices(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 2
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", MinNotional: "5", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridEntry: 100, GridQty: 0.099, GridRangePct: 5, GridLevelCount: 2}
	levels := e.buildManualGridLevels(st)
	if len(levels) != 1 || levels[0].Qty != 0.099 {
		t.Fatalf("invalid two-level grid should fall back to one legal level: %+v", levels)
	}
	if levels[0].Qty*levels[0].ClosePrice < 5 || levels[0].Qty*levels[0].ReplenishPrice < 5 {
		t.Fatalf("level is below minimum notional at one of its prices: %+v", levels[0])
	}
}

func TestManualGridReservesActiveOrderMissingFromSnapshot(t *testing.T) {
	posts := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":7,"status":"NEW","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-old","side":"SELL","price":"102.5","origQty":"2","executedQty":"0"}`))
			return
		}
		if r.Method == http.MethodPost {
			posts++
			_, _ = w.Write([]byte(`{"orderId":8,"status":"NEW"}`))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 2
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "4", Entry: 100, GridEntry: 100, GridQty: 4, GridRangePct: 5, GridLevelCount: 2, GridReplenishMode: manualGridReplenishStep, GridLevels: []ManualGridLevel{
		{Price: 102.5, ClosePrice: 102.5, ReplenishPrice: 100, Qty: 2, Role: "close", OrderID: 7, ClientOrderID: "mgrid-old"},
		{Price: 105, ClosePrice: 105, ReplenishPrice: 102.5, Qty: 2, Role: "close"},
	}}
	e.stepManualGrid(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "2", EntryPrice: "100"}, []Order{}, 100)
	if posts != 0 {
		t.Fatalf("active missing-snapshot order already reserves the 2-unit position, but %d extra order(s) were submitted", posts)
	}
}

func TestCancelAllManualGridOrdersRetriesAfterFailure(t *testing.T) {
	attempts := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			attempts++
			if attempts == 1 {
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"code":-1000,"msg":"temporary error"}`))
				return
			}
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, testRTConfig(), nil, nil)
	e.syms["TESTUSDT"] = &SymState{
		Symbol: "TESTUSDT", Side: 1, GridEntry: 100,
		GridLevels: []ManualGridLevel{{Price: 101, Qty: 1, Role: "close", OrderID: 7}},
	}
	if e.cancelAllManualGridOrders() {
		t.Fatal("a failed cancellation must keep the engine in cleanup state")
	}
	if e.cancelAllManualGridOrders() == false || attempts != 2 {
		t.Fatalf("second cleanup attempt should succeed: attempts=%d state=%+v", attempts, e.syms["TESTUSDT"])
	}
	if len(e.syms["TESTUSDT"].GridLevels) != 0 || e.syms["TESTUSDT"].GridEntry != 0 {
		t.Fatalf("successful cleanup must clear the local grid state: %+v", e.syms["TESTUSDT"])
	}
}

func TestManualGridDoesNotReuseOneOrderForTwoLevels(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001"}}
	st := &SymState{
		Symbol:     "TESTUSDT",
		Side:       1,
		GridLevels: []ManualGridLevel{{Price: 101, Qty: 1}, {Price: 101, Qty: 1}},
	}
	orders := []Order{{OrderID: 7, ClientOrderID: "mgrid-one", Symbol: "TESTUSDT", Type: "LIMIT", Status: "NEW", Side: "SELL", Price: "101", PositionSide: "BOTH"}}
	e.matchManualGridOrders(st, orders)
	if st.GridLevels[0].OrderID != 7 || st.GridLevels[1].OrderID != 0 {
		t.Fatalf("one exchange order must be matched to at most one grid level: %+v", st.GridLevels)
	}
}

func TestManualGridPartialClosePreservesRemainderAndReplenish(t *testing.T) {
	cfg := testRTConfig()
	cfg.ManualGridReplenish = true
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", GridLevels: []ManualGridLevel{{Price: 101, Qty: 2, OrderID: 7, Role: "close"}}}
	latest := &Order{OrderID: 7, OrigQty: "2", ExecutedQty: "0.75", Status: "CANCELED"}
	e.handleManualGridCloseCanceled(st, 0, latest)
	if len(st.GridLevels) != 2 || st.GridLevels[0].Role != "close" || st.GridLevels[0].Qty != 1.25 || st.GridLevels[1].Role != "open" || st.GridLevels[1].Qty != 0.75 {
		t.Fatalf("partial close must retain remainder and create matching replenish quantity: %+v", st.GridLevels)
	}
}

func TestManualGridStepPartialCloseUsesPreviousGridPrice(t *testing.T) {
	cfg := testRTConfig()
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridEntry: 100, GridRangePct: 5, GridLevelCount: 5, GridLevels: []ManualGridLevel{{Price: 101, ClosePrice: 101, ReplenishPrice: 100, Qty: 2, OrderID: 7, Role: "close"}}}
	latest := &Order{OrderID: 7, OrigQty: "2", ExecutedQty: "0.75", Status: "CANCELED"}
	e.handleManualGridCloseCanceled(st, 0, latest)
	if len(st.GridLevels) != 2 || st.GridLevels[0].Price != 101 || st.GridLevels[0].Qty != 1.25 || st.GridLevels[1].Role != "open" || st.GridLevels[1].Price != 99 || st.GridLevels[1].Qty != 0.75 {
		t.Fatalf("step partial close should keep remainder at 101 and replenish filled quantity at 99: %+v", st.GridLevels)
	}
}

func TestManualGridPartialReentryPreservesUnboughtRemainder(t *testing.T) {
	cfg := testRTConfig()
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridLevels: []ManualGridLevel{{Price: 100, ClosePrice: 101, ReplenishPrice: 100, Qty: 2, OrderID: 8, Role: "open"}}}
	latest := &Order{OrderID: 8, OrigQty: "2", ExecutedQty: "0.75", Status: "CANCELED"}
	e.handleManualGridReentryCanceled(st, 0, latest)
	if len(st.GridLevels) != 2 || st.GridLevels[0].Role != "close" || st.GridLevels[0].Price != 101 || st.GridLevels[0].Qty != 0.75 || st.GridLevels[1].Role != "open" || st.GridLevels[1].Price != 100 || st.GridLevels[1].Qty != 1.25 {
		t.Fatalf("partial reentry should restore bought quantity and keep remainder at 100: %+v", st.GridLevels)
	}
}

func TestManualGridPartialCloseRehangsRemainderWithoutReplenish(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", GridLevels: []ManualGridLevel{{Price: 101, Qty: 2, OrderID: 7, Role: "close"}}}
	latest := &Order{OrderID: 7, OrigQty: "2", ExecutedQty: "0.75", Status: "CANCELED"}
	e.handleManualGridCloseCanceled(st, 0, latest)
	if len(st.GridLevels) != 1 || st.GridLevels[0].Role != "close" || st.GridLevels[0].Qty != 1.25 || st.GridLevels[0].Filled || st.GridLevels[0].OrderID != 0 {
		t.Fatalf("one-shot partial close must rehang only the unfilled quantity: %+v", st.GridLevels)
	}
}

func TestManualGridMissingOrderIDDoesNotDuplicate(t *testing.T) {
	postCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			postCount++
			_, _ = w.Write([]byte(`{}`))
		case http.MethodGet:
			fmt.Fprintf(w, `{"orderId":100,"clientOrderId":%q,"status":"NEW","type":"LIMIT","symbol":"TESTUSDT","side":"SELL","origQty":"1","price":"105"}`, r.URL.Query().Get("origClientOrderId"))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "1", Entry: 100, Act: 101}
	pos := &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "1", EntryPrice: "100"}
	e.stepManualGrid(st, pos, []Order{}, 100)
	if postCount != 1 || st.GridLevels[0].ClientOrderID == "" || st.GridLevels[0].OrderID != 0 {
		t.Fatalf("missing orderId response must retain one client order reference: posts=%d levels=%+v", postCount, st.GridLevels)
	}
	st.RetryAt = time.Time{}
	e.stepManualGrid(st, pos, []Order{}, 100)
	if postCount != 1 || st.GridLevels[0].OrderID != 100 {
		t.Fatalf("client-order reconciliation should recover the accepted order without a duplicate: posts=%d levels=%+v", postCount, st.GridLevels)
	}
}

func TestCancelManualGridOrdersCancelsPendingClientOrder(t *testing.T) {
	canceledID := ""
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			canceledID = r.URL.Query().Get("origClientOrderId")
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()

	cfg := testRTConfig()
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridLevels: []ManualGridLevel{{Price: 101, Qty: 1, ClientOrderID: "mgrid-pending", Role: "close"}}}
	if !e.cancelManualGridOrders(st, nil) || canceledID != "mgrid-pending" {
		t.Fatalf("pending client order must be canceled by client id: canceled=%q state=%+v", canceledID, st)
	}
}

func TestManualGridReplenishLevelTransitions(t *testing.T) {
	cfg := testRTConfig()
	cfg.ManualGridReplenish = true
	e := NewEngine(&Client{}, cfg, nil, nil)
	level := &ManualGridLevel{Price: 101, Qty: 2, Role: "close", OrderID: 11, ClientOrderID: "mgrid-close"}
	e.markManualGridCloseFilled(level, 2)
	if level.Role != "open" || level.Filled || level.OrderID != 0 || level.ClientOrderID != "" {
		t.Fatalf("close fill should switch to an open/replenish order: %+v", *level)
	}
	markManualGridReentryFilled(level)
	if level.Role != "close" || level.Filled || level.OrderID != 0 {
		t.Fatalf("reentry fill should restore the close order stage: %+v", *level)
	}
	cfg.ManualGridReplenish = false
	e.markManualGridCloseFilled(level, 2)
	if !level.Filled || level.Role != "close" {
		t.Fatalf("one-shot grid should keep a filled level completed: %+v", *level)
	}
}

func TestManualGridCanceledOrderDisablesSymbol(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":7,"status":"CANCELED","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-close","side":"SELL","origQty":"1","executedQty":"0","price":"105"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "1", Entry: 100,
		GridEntry: 100, GridQty: 1, GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 105, ClosePrice: 105, ReplenishPrice: 100, Qty: 1, Role: "close", OrderID: 7, ClientOrderID: "mgrid-close"}},
	}
	e.stepManualGrid(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "1", EntryPrice: "100"}, []Order{}, 100)
	if st.Enabled || !st.ManualOff || len(st.GridLevels) != 0 {
		t.Fatalf("manual cancellation must disable the whole symbol strategy: %+v", st)
	}
}

func TestManualGridCanceledReentryDisablesFlatSymbol(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":8,"status":"CANCELED","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-reentry","side":"BUY","origQty":"1","executedQty":"0","price":"100"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseGridReentryWait, Side: 1, Entry: 100,
		GridEntry: 100, GridQty: 1, GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 100, ClosePrice: 105, ReplenishPrice: 100, Qty: 1, Role: "open", OrderID: 8, ClientOrderID: "mgrid-reentry"}},
	}
	e.stepManualGridReentryWait(st, []Order{})
	if st.Enabled || !st.ManualOff || len(st.GridLevels) != 0 {
		t.Fatalf("canceling the flat-symbol reentry must disable and clean all grid orders: %+v", st)
	}
}

func TestManualGridProgramCanceledOrderDoesNotStopDuringRebase(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":7,"status":"CANCELED","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-close","side":"SELL","origQty":"2","executedQty":"0.75","price":"105"}`))
			return
		}
		if r.Method == http.MethodPost {
			_, _ = w.Write([]byte(`{"orderId":100,"status":"NEW","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-new"}`))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "2", Entry: 100,
		GridEntry: 100, GridQty: 2, GridExpectedQty: 2, GridExpectedQtySet: true, GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 105, ClosePrice: 105, ReplenishPrice: 100, Qty: 2, Role: "close", OrderID: 7, ClientOrderID: "mgrid-close"}},
	}
	st.GridRebasePending = true
	markManualGridProgramCancel(st, ManualGridOrderRef{OrderID: 7, ClientOrderID: "mgrid-close"}, time.Now().UnixMilli())
	e.stepSym(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "1.25", EntryPrice: "100"}, []Order{}, 100)
	if !st.Enabled || st.ManualOff || !st.GridRebasePending {
		t.Fatalf("program cancellation must not stop the strategy before safe rebase: enabled=%v manualOff=%v pending=%v note=%s", st.Enabled, st.ManualOff, st.GridRebasePending, st.Note)
	}
	if st.GridExpectedQty != 1.25 || len(st.GridProgramCancelOrders) != 0 || st.GridProgramCancelSettleUntilMS <= time.Now().UnixMilli() {
		t.Fatalf("partial execution during program cancellation must be accounted and allowed to sync: %+v", st)
	}
}

func TestManualGridWaitsForPositionSyncAfterReentryFill(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseGridReentryWait, Side: 1, Entry: 100,
		GridEntry: 100, GridQty: 2, GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{
			{Price: 105, ClosePrice: 105, Qty: 0.75, Role: "close", PositionSyncPending: true, PositionSyncPendingAt: time.Now().UnixMilli()},
			{Price: 100, ClosePrice: 105, ReplenishPrice: 100, Qty: 1.25, Role: "open", OrderID: 8, ClientOrderID: "mgrid-reentry"},
		},
	}
	e.stepManualGridReentryWait(st, []Order{{OrderID: 8, ClientOrderID: "mgrid-reentry", Symbol: "TESTUSDT", Type: "LIMIT", Status: "NEW", Side: "BUY", Price: "100", OrigQty: "1.25"}})
	if !st.Enabled || st.ManualOff || st.Note != "回补成交已确认，等待持仓快照同步" {
		t.Fatalf("a just-filled reentry must wait for the position snapshot instead of stopping: enabled=%v manualOff=%v note=%q", st.Enabled, st.ManualOff, st.Note)
	}
}

func TestManualGridSubmitRateLimitLeavesRoomForOtherOrders(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	for i := 0; i < manualGridSubmitLimit; i++ {
		if ok, _ := e.reserveManualGridSubmitSlot(); !ok {
			t.Fatalf("slot %d should be available", i+1)
		}
	}
	if ok, wait := e.reserveManualGridSubmitSlot(); ok || wait <= 0 {
		t.Fatalf("the next grid order must wait for the 10-second window: ok=%v wait=%s", ok, wait)
	}
}

func TestManualGridKeepsReentryWhenPositionReachesZero(t *testing.T) {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "2", Entry: 100,
		GridEntry: 100, GridQty: 2, GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 100, ClosePrice: 105, ReplenishPrice: 100, Qty: 2, Role: "open", OrderID: 8, ClientOrderID: "mgrid-reentry"}},
	}
	orders := []Order{{OrderID: 8, ClientOrderID: "mgrid-reentry", Symbol: "TESTUSDT", Type: "LIMIT", Status: "NEW", Side: "BUY", Price: "100", OrigQty: "2"}}
	e.stepSym(st, nil, orders, 100)
	if st.Phase != PhaseGridReentryWait || !st.Enabled || st.GridLevels[0].Role != "open" || st.GridLevels[0].OrderID != 8 {
		t.Fatalf("zero position must preserve the active grid reentry order: phase=%d enabled=%v levels=%+v", st.Phase, st.Enabled, st.GridLevels)
	}
}

func TestManualGridManualAddDuringReentryRebuildsFromNewPosition(t *testing.T) {
	cancelCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			cancelCount++
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 5
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseGridReentryWait, Side: 1,
		QtyStr: "10", Entry: 100, GridEntry: 100, GridQty: 10,
		GridRangePct: 5, GridLevelCount: 5, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{
			{Price: 100, ClosePrice: 101, ReplenishPrice: 100, Qty: 2, Role: "open", OrderID: 8, ClientOrderID: "mgrid-reentry"},
		},
	}
	orders := []Order{{OrderID: 8, ClientOrderID: "mgrid-reentry", Symbol: "TESTUSDT", Type: "LIMIT", Status: "NEW", Side: "BUY", Price: "100", OrigQty: "2", ExecutedQty: "0"}}
	e.stepSym(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "9", EntryPrice: "100.2"}, orders, 100.2)
	if cancelCount < 1 {
		t.Fatalf("manual add during reentry must cancel the old grid order, got %d cancellation request(s)", cancelCount)
	}
	if st.Phase != PhaseTP || !st.GridRebasePending || st.Entry != 100 || st.QtyStr != "10" {
		t.Fatalf("manual add should wait for old-order terminal confirmation before adopting the new basis: %+v", st)
	}
}

func TestManualGridManualAddInvalidatesStaleOrderSnapshot(t *testing.T) {
	cancelCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			cancelCount++
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 5
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1,
		QtyStr: "10", Entry: 100, GridEntry: 100, GridQty: 10,
		GridRangePct: 5, GridLevelCount: 5, GridReplenishMode: manualGridReplenishNone,
		GridLevels: []ManualGridLevel{{Price: 105, ClosePrice: 105, Qty: 2, Role: "close", OrderID: 7, ClientOrderID: "old-grid"}},
	}
	staleOrders := []Order{{OrderID: 7, ClientOrderID: "old-grid", Symbol: "TESTUSDT", Type: "LIMIT", Status: "NEW", Side: "SELL", Price: "105", OrigQty: "2"}}
	e.ordMap[st.Symbol] = staleOrders

	// 模拟手动加仓：旧基准是 10 个、100 元，新持仓变成 12 个、101 元。
	e.stepSym(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "12", EntryPrice: "101"}, staleOrders, 101)

	if cancelCount == 0 {
		t.Fatal("manual add must cancel the old grid order")
	}
	if _, ok := e.ordMap[st.Symbol]; ok {
		t.Fatal("manual add must invalidate the stale order snapshot before rebuilding")
	}
	if !st.GridRebasePending || st.Entry != 100 || st.QtyStr != "10" || len(st.GridLevels) != 1 {
		t.Fatalf("manual add must stage a safe rebase and not adopt a stale position snapshot: %+v", st)
	}
}

func TestManualGridDetectsAddSmallerThanOriginalAfterReduction(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":8,"status":"CANCELED","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-open","side":"BUY","origQty":"2","executedQty":"0","price":"99"}`))
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "10", Entry: 100,
		GridEntry: 100, GridQty: 10, GridExpectedQty: 8, GridExpectedQtySet: true,
		GridRangePct: 5, GridLevelCount: 5, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 99, ClosePrice: 101, ReplenishPrice: 99, Qty: 2, Role: "open", OrderID: 8, ClientOrderID: "mgrid-open"}},
	}
	orders := []Order{{OrderID: 8, ClientOrderID: "mgrid-open", Symbol: "TESTUSDT", Type: "LIMIT", Status: "NEW", Side: "BUY", Price: "99", OrigQty: "2", ExecutedQty: "0"}}
	e.stepSym(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "8.5", EntryPrice: "100.5"}, orders, 100.5)
	if !st.GridRebasePending || st.ManualOff || len(st.GridProgramCancelOrders) != 1 {
		t.Fatalf("an 0.5 add after reducing 2 from the original 10 must trigger protected rebase: %+v", st)
	}
	e.stepSym(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "8.5", EntryPrice: "100.5"}, []Order{}, 100.5)
	if st.GridRebasePending || st.ManualOff || st.Entry != 100.5 || st.QtyStr != "8.500" || len(st.GridProgramCancelOrders) != 0 {
		t.Fatalf("after program cancellation is confirmed, the strategy must adopt the latest average and qty without stopping: %+v", st)
	}
}

func TestManualGridDetectsSmallAddAfterOneTimeReduction(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Side: 1, GridQty: 10, GridExpectedQty: 8, GridExpectedQtySet: true,
		GridLevels: []ManualGridLevel{{Qty: 2, Role: "close", Filled: true}},
	}
	added, known := e.manualGridPositionAdded(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "8"}, []Order{})
	if !known || added {
		t.Fatalf("the one-time reduction leaves an expected position of 8, got known=%v added=%v", known, added)
	}
	added, known = e.manualGridPositionAdded(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "8.5"}, []Order{})
	if !known || !added {
		t.Fatalf("an external 0.5 add must be detected even though the total remains below the original 10: known=%v added=%v", known, added)
	}
}

func TestManualGridExpectedQtyTracksPartialFillsBeforeAddDetection(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {StepSize: "0.001", QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Side: 1, GridQty: 10, GridExpectedQty: 10, GridExpectedQtySet: true,
		GridLevels: []ManualGridLevel{{Qty: 2, Role: "close", OrderID: 7, ClientOrderID: "mgrid-close"}},
	}
	orders := []Order{{OrderID: 7, ClientOrderID: "mgrid-close", Status: "PARTIALLY_FILLED", ExecutedQty: "0.8", OrigQty: "2"}}
	added, known := e.manualGridPositionAdded(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "9.2"}, orders)
	if !known || added || math.Abs(st.GridExpectedQty-9.2) > 1e-9 || math.Abs(st.GridLevels[0].AppliedQty-0.8) > 1e-9 {
		t.Fatalf("partial program close must update expected position without being mistaken for manual add: known=%v added=%v state=%+v", known, added, st)
	}
	added, known = e.manualGridPositionAdded(st, &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "9.7"}, orders)
	if !known || !added {
		t.Fatalf("manual add after a partial close must be detected against the remaining expected qty: known=%v added=%v state=%+v", known, added, st)
	}
}

func TestManualGridRecreatesReentryAfterFlatFill(t *testing.T) {
	posts := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":7,"status":"FILLED","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-close","side":"SELL","origQty":"1","executedQty":"1","price":"105","avgPrice":"105"}`))
			return
		}
		if r.Method == http.MethodPost {
			posts++
			_, _ = fmt.Fprintf(w, `{"orderId":8,"status":"NEW","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":%q,"side":"BUY","origQty":"1","price":"100"}`, r.URL.Query().Get("newClientOrderId"))
			return
		}
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{
		Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: 1, QtyStr: "1", Entry: 100,
		GridEntry: 100, GridQty: 1, GridRangePct: 5, GridLevelCount: 1, GridReplenishMode: manualGridReplenishStep,
		GridLevels: []ManualGridLevel{{Price: 105, ClosePrice: 105, ReplenishPrice: 100, Qty: 1, Role: "close", OrderID: 7, ClientOrderID: "mgrid-close"}},
	}
	e.stepSym(st, nil, []Order{}, 100)
	if posts != 1 || st.Phase != PhaseGridReentryWait || len(st.GridLevels) != 1 || st.GridLevels[0].Role != "open" || st.GridLevels[0].OrderID != 8 {
		t.Fatalf("flat filled grid must create a new reentry order: posts=%d phase=%d levels=%+v", posts, st.Phase, st.GridLevels)
	}
}

func TestManualGridRecognizesBothCycleSides(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	st := &SymState{Symbol: "BTCUSDT", Side: 1}
	close := Order{OrderID: 1, ClientOrderID: "mgrid-close", Symbol: "BTCUSDT", Type: "LIMIT", Side: "SELL", PositionSide: "BOTH"}
	open := close
	open.OrderID = 2
	open.ClientOrderID = "mgrid-open"
	open.Side = "BUY"
	if !e.isManualGridOrderFor(st, close) || !e.isManualGridOrderFor(st, open) || !e.isManualGridCloseOrderFor(st, close) {
		t.Fatal("long grid should recognize both sides and classify the close side")
	}
	if e.isManualGridCloseOrderFor(st, open) {
		t.Fatal("long grid replenish BUY must not be classified as a close order")
	}
	st.Side = -1
	close.Side = "BUY"
	open.Side = "SELL"
	if !e.isManualGridOrderFor(st, close) || !e.isManualGridOrderFor(st, open) {
		t.Fatal("short grid should recognize both sides")
	}
}

func TestFindExistingTPLimitRequiresReduceOnlyInOneWay(t *testing.T) {
	orders := []Order{{
		OrderID: 1,
		Type:    "LIMIT",
		Side:    "SELL",
	}}
	if got := findExistingTP(orders, 1, 100, false); got != nil {
		t.Fatal("ordinary one-way LIMIT opening order must not suppress protective TP")
	}
	orders[0].ReduceOnly = true
	if got := findExistingTP(orders, 1, 100, false); got == nil {
		t.Fatal("reduce-only LIMIT close order should be recognized")
	}
}

func TestIsTerminalOrderStatus(t *testing.T) {
	for _, status := range []string{"FILLED", "CANCELED", "EXPIRED", "REJECTED", "FINISHED"} {
		if !isTerminalOrderStatus(status) {
			t.Fatalf("%s should be terminal", status)
		}
	}
	for _, status := range []string{"NEW", "PARTIALLY_FILLED", "PENDING_CANCEL"} {
		if isTerminalOrderStatus(status) {
			t.Fatalf("%s should not be terminal", status)
		}
	}
}

func TestIsOrderNotFound(t *testing.T) {
	if !isOrderNotFound(&APIError{Code: -2011, Msg: "Unknown order sent."}) {
		t.Fatal("-2011 should be treated as an already missing order")
	}
	if !isOrderNotFound(&APIError{Code: -2013, Msg: "Order does not exist."}) {
		t.Fatal("-2013 should be treated as an already missing order")
	}
	if isOrderNotFound(&APIError{Code: -1021, Msg: "Timestamp for this request is outside of the recvWindow."}) {
		t.Fatal("timestamp errors must remain retryable")
	}
}

func TestRetryAtBlocksTPPlacement(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	e.filts = map[string]*SymbolFilters{}
	e.filts["BTCUSDT"] = &SymbolFilters{}
	st := &SymState{
		Symbol:  "BTCUSDT",
		Enabled: true,
		Phase:   PhaseTP,
		Side:    1,
		QtyStr:  "1",
		Entry:   100,
		Act:     101.5,
		RetryAt: time.Now().Add(time.Minute),
	}
	pos := &PositionRisk{Symbol: "BTCUSDT", PositionAmt: "1", EntryPrice: "100"}
	e.stepSym(st, pos, []Order{}, 100)
	if st.TPOrder != 0 {
		t.Fatal("TP placement must be blocked during retry backoff")
	}
}

func TestDisableRoundtripOnCanceledTP(t *testing.T) {
	e := NewEngine(&Client{}, testRTConfig(), nil, nil)
	st := &SymState{
		Symbol:     "BTCUSDT",
		Enabled:    true,
		Phase:      PhaseTP,
		TPOrder:    42,
		ExtTPOrder: 43,
		Trailing:   true,
		Peak:       105,
	}
	e.disableRoundtrip(st, "移动止盈已撤销")
	if st.Enabled || !st.ManualOff || !st.AutoRearm || st.TPOrder != 0 || st.ExtTPOrder != 0 || st.Trailing || st.Peak != 0 {
		t.Fatal("canceled TP must disable and clear roundtrip state")
	}
}

func TestRefreshPositionsAutoEnablesUnmanagedPosition(t *testing.T) {
	server := httptest.NewServer(httpHandler(`[{"symbol":"BTCUSDT","positionAmt":"1","entryPrice":"100","positionSide":"BOTH"}]`))
	defer server.Close()

	client := &Client{base: server.URL, hc: server.Client()}
	e := NewEngine(client, testRTConfig(), nil, nil)
	e.refreshPositions()
	if st := e.syms["BTCUSDT"]; st == nil || !st.Enabled || st.ManualOff {
		t.Fatal("a detected unmanaged position should be auto-enabled")
	}
}

func TestRefreshPositionsKeepsManualOff(t *testing.T) {
	server := httptest.NewServer(httpHandler(`[{"symbol":"BTCUSDT","positionAmt":"1","entryPrice":"100","positionSide":"BOTH"}]`))
	defer server.Close()

	client := &Client{base: server.URL, hc: server.Client()}
	e := NewEngine(client, testRTConfig(), nil, nil)
	e.syms["BTCUSDT"] = &SymState{Symbol: "BTCUSDT", ManualOff: true}
	e.refreshPositions()
	if st := e.syms["BTCUSDT"]; st == nil || st.Enabled || !st.ManualOff {
		t.Fatal("a manually disabled position must stay disabled")
	}
}

func TestRefreshPositionsReenablesManualOffForNewPositionAfterFlat(t *testing.T) {
	body := `[ {"symbol":"BTCUSDT","positionAmt":"1","entryPrice":"100","positionSide":"BOTH"} ]`
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, testRTConfig(), nil, nil)
	e.syms["BTCUSDT"] = &SymState{Symbol: "BTCUSDT", ManualOff: true}
	// 已存在的持仓仍尊重用户手动关闭。
	e.refreshPositions()
	if st := e.syms["BTCUSDT"]; st.Enabled || !st.ManualOff {
		t.Fatalf("existing manually disabled position must stay off: %+v", st)
	}

	body = `[]`
	e.refreshPositions()
	body = `[ {"symbol":"BTCUSDT","positionAmt":"1","entryPrice":"100","positionSide":"BOTH"} ]`
	e.refreshPositions()
	if st := e.syms["BTCUSDT"]; !st.Enabled || st.ManualOff {
		t.Fatalf("a new manual position after flat must auto-enable: %+v", st)
	}
}

func TestAutoDisabledPositionRearmsAfterFullClose(t *testing.T) {
	body := `[ {"symbol":"LSKUSDT","positionAmt":"4376","entryPrice":"0.61442","positionSide":"LONG"} ]`
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	}))
	defer server.Close()

	client := &Client{base: server.URL, hc: server.Client()}
	e := NewEngine(client, testRTConfig(), nil, nil)
	e.syms["LSKUSDT"] = &SymState{Symbol: "LSKUSDT", ManualOff: true, AutoRearm: true}

	// 当前持仓仍在时，手动撤销触发的关闭状态不能被重新打开。
	e.refreshPositions()
	if st := e.syms["LSKUSDT"]; st.Enabled || !st.ManualOff || !st.AutoRearm {
		t.Fatal("auto-disabled position must stay off while the position remains")
	}

	// 完全平仓后解除自动关闭标记。
	body = `[]`
	e.refreshPositions()
	if st := e.syms["LSKUSDT"]; st.ManualOff || st.AutoRearm {
		t.Fatal("auto-rearm marker must clear after the position is fully closed")
	}

	// 下一次手动开仓时自动纳入监控。
	body = `[ {"symbol":"LSKUSDT","positionAmt":"4376","entryPrice":"0.61442","positionSide":"LONG"} ]`
	e.refreshPositions()
	if st := e.syms["LSKUSDT"]; !st.Enabled || st.ManualOff {
		t.Fatal("next manual position should be auto-enabled")
	}
}

func TestRefreshPositionsTracksHedgeSidesIndependently(t *testing.T) {
	server := httptest.NewServer(httpHandler(`[
		{"symbol":"BTCUSDT","positionAmt":"2","entryPrice":"100","markPrice":"101","positionSide":"LONG","unRealizedProfit":"2"},
		{"symbol":"BTCUSDT","positionAmt":"-3","entryPrice":"110","markPrice":"109","positionSide":"SHORT","unRealizedProfit":"3"}
	]`))
	defer server.Close()

	cfg := testRTConfig()
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.hedge = true
	e.filts = map[string]*SymbolFilters{"BTCUSDT": {PricePrec: 2, QtyPrec: 3}}
	e.refreshPositions()
	if len(e.posMap) != 2 || e.posMap["BTCUSDT|LONG"] == nil || e.posMap["BTCUSDT|SHORT"] == nil {
		t.Fatalf("hedge positions should be stored independently: %#v", e.posMap)
	}
	if len(e.posConflict) != 0 {
		t.Fatalf("hedge long/short must not create a conflict pause: %#v", e.posConflict)
	}
	rows := buildRowsLocked(e)
	if len(rows) != 2 || rows[0].Side == rows[1].Side {
		t.Fatalf("expected separate long and short rows, got %+v", rows)
	}
}

func httpHandler(body string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	})
}
