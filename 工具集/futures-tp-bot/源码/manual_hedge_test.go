package main

import (
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestManualHedgeApplyPairKeepsBothLegsAndAccountsPnl(t *testing.T) {
	h := &ManualHedgeState{
		LongQty: 10, ShortQty: 10,
		LongEntry: 100, ShortEntry: 100,
	}
	if !manualHedgeApplyPair(h, 1, 1, 100.5, 100.5, 0, 0) {
		t.Fatal("upward pair should be applicable")
	}
	if h.LongQty != 9 || h.ShortQty != 11 {
		t.Fatalf("unexpected quantities after upward pair: long=%v short=%v", h.LongQty, h.ShortQty)
	}
	if h.RealizedPnl != 0.5 {
		t.Fatalf("unexpected realized pnl after upward pair: %v", h.RealizedPnl)
	}
	if !manualHedgeApplyPair(h, -1, 1, 99.5, 99.5, 0, 0) {
		t.Fatal("downward pair should be applicable")
	}
	if h.LongQty != 10 || h.ShortQty != 10 {
		t.Fatalf("downward pair should restore balanced quantities: long=%v short=%v", h.LongQty, h.ShortQty)
	}
	if h.Steps != 2 || h.RealizedPnl <= 0.5 {
		t.Fatalf("pair accounting did not advance: steps=%d realized=%v", h.Steps, h.RealizedPnl)
	}
}

func TestManualHedgePairSpecsUseOppositePositionSides(t *testing.T) {
	e := &Engine{}
	up := e.manualHedgePairSpecs(&SymState{}, 1, 101, 1)
	if len(up) != 2 || up[0].Kind != "reduceLong" || up[0].Side != "SELL" || up[0].PositionSide != "LONG" || up[1].Kind != "addShort" || up[1].PositionSide != "SHORT" {
		t.Fatalf("unexpected upward pair specs: %#v", up)
	}
	down := e.manualHedgePairSpecs(&SymState{}, -1, 99, 1)
	if len(down) != 2 || down[0].Kind != "addLong" || down[0].Side != "BUY" || down[1].Kind != "reduceShort" || down[1].PositionSide != "SHORT" {
		t.Fatalf("unexpected downward pair specs: %#v", down)
	}
}

func TestManualHedgePairRatioSafety(t *testing.T) {
	cfg := DefaultConfig()
	e := &Engine{cfg: cfg, filts: map[string]*SymbolFilters{}}
	h := &ManualHedgeState{LongQty: 10, ShortQty: 10}
	if !e.manualHedgePairAllowed(h, 1, 1) {
		t.Fatal("first pair should pass ratio safety")
	}
	h.LongQty, h.ShortQty = 2, 14
	if e.manualHedgePairAllowed(h, 1, 1) {
		t.Fatal("unsafe one-sided expansion should be rejected")
	}
}

func TestManualHedgeLegsCanBeAccountedIndependently(t *testing.T) {
	h := &ManualHedgeState{LongQty: 10, ShortQty: 10, LongEntry: 100, ShortEntry: 100}
	if !manualHedgeApplyLeg(h, ManualHedgeOrder{Kind: "reduceLong"}, 0.8, 100.5, 0, 0) {
		t.Fatal("partial long reduction should be accounted")
	}
	if h.LongQty != 9.2 || h.RealizedPnl != 0.4 {
		t.Fatalf("unexpected independent reduction result: long=%v pnl=%v", h.LongQty, h.RealizedPnl)
	}
	if !manualHedgeApplyLeg(h, ManualHedgeOrder{Kind: "addShort"}, 0.3, 100.5, 0, 0) {
		t.Fatal("independent short addition should be accounted")
	}
	if h.ShortQty != 10.3 || h.ShortEntry <= 100 {
		t.Fatalf("unexpected independent addition result: short=%v entry=%v", h.ShortQty, h.ShortEntry)
	}
}

func TestManualHedgeBuildsIndependentLongAndShortGrid(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 10
	cfg.ManualGridLevels = 10
	e := &Engine{cfg: cfg, filts: map[string]*SymbolFilters{}}

	long := e.buildManualHedgeGridLevels("TESTUSDT", 1, 100, 10)
	short := e.buildManualHedgeGridLevels("TESTUSDT", -1, 100, 10)
	if len(long) != 10 || len(short) != 10 {
		t.Fatalf("expected 10 independent levels on both sides, got long=%d short=%d", len(long), len(short))
	}
	if long[0].Price != 101 || long[0].ReplenishPrice != 99 || long[0].Role != "close" {
		t.Fatalf("unexpected long first level: %#v", long[0])
	}
	if short[0].Price != 99 || short[0].ReplenishPrice != 101 || short[0].Role != "close" {
		t.Fatalf("unexpected short first level: %#v", short[0])
	}
	longOrder := e.manualHedgeLevelOrder(1, &long[0])
	shortOrder := e.manualHedgeLevelOrder(-1, &short[0])
	if longOrder.Kind != "reduceLong" || longOrder.Side != "SELL" || longOrder.PositionSide != "LONG" {
		t.Fatalf("unexpected long close order: %#v", longOrder)
	}
	if shortOrder.Kind != "reduceShort" || shortOrder.Side != "BUY" || shortOrder.PositionSide != "SHORT" {
		t.Fatalf("unexpected short close order: %#v", shortOrder)
	}
	long[0].Role = "open"
	short[0].Role = "open"
	if got := e.manualHedgeLevelOrder(1, &long[0]); got.Kind != "addLong" || got.Side != "BUY" {
		t.Fatalf("unexpected long replenish order: %#v", got)
	}
	if got := e.manualHedgeLevelOrder(-1, &short[0]); got.Kind != "addShort" || got.Side != "SELL" {
		t.Fatalf("unexpected short replenish order: %#v", got)
	}
}

func TestManualHedgeInitialProfitTriggerUsesPositionSide(t *testing.T) {
	long := &PositionRisk{PositionAmt: "10", EntryPrice: "100", PositionSide: "LONG"}
	short := &PositionRisk{PositionAmt: "-10", EntryPrice: "100", PositionSide: "SHORT"}
	if got := manualHedgeInitialProfitPct(long, 100.2); math.Abs(got-0.2) > 1e-9 {
		t.Fatalf("long trigger profit = %.8f, want 0.20%%", got)
	}
	if got := manualHedgeInitialProfitPct(short, 99.8); math.Abs(got-0.2) > 1e-9 {
		t.Fatalf("short trigger profit = %.8f, want 0.20%%", got)
	}
	if got := manualHedgeInitialProfitPct(long, 99.7); got >= 0 {
		t.Fatalf("losing long should not satisfy the positive trigger: %.8f", got)
	}
}

func TestManualHedgeWaitsForInitialProfitBeforeReverseMarketOrder(t *testing.T) {
	marketOrders := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/fapi/v1/order" {
			http.Error(w, "unexpected request", http.StatusNotFound)
			return
		}
		marketOrders++
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"orderId":99,"status":"NEW","symbol":"TESTUSDT","side":"SELL","positionSide":"SHORT","origQty":"10"}`))
	}))
	defer server.Close()

	cfg := DefaultConfig()
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.hedge = true
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	st := &SymState{Symbol: "TESTUSDT", StateKey: sideKey("TESTUSDT", 1), Enabled: true}
	pos := &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "10", EntryPrice: "100", PositionSide: "LONG"}
	e.syms[st.StateKey] = st
	e.posMap = map[string]*PositionRisk{st.StateKey: pos}

	e.startManualHedge(st, pos, []Order{}, 100)
	if st.Hedge == nil || !st.Hedge.InitialPending || !st.Hedge.InitialTriggerPending {
		t.Fatalf("new manual hedge must wait for the profit trigger: %+v", st.Hedge)
	}
	if marketOrders != 0 {
		t.Fatalf("reverse market order was submitted before the trigger: %d", marketOrders)
	}

	e.reconcileManualHedgeInitial(st, []Order{}, 100.1)
	if marketOrders != 0 || !st.Hedge.InitialTriggerPending {
		t.Fatalf("sub-threshold price must keep waiting: orders=%d state=%+v", marketOrders, st.Hedge)
	}

	e.reconcileManualHedgeInitial(st, []Order{}, 100.2)
	if marketOrders != 1 || st.Hedge.InitialTriggerPending || st.Hedge.InitialClientID == "" {
		t.Fatalf("trigger price should submit exactly one reverse market order: orders=%d state=%+v", marketOrders, st.Hedge)
	}
}

func TestManualHedgeReductionOrdersUseCorrectSideAndPositionSide(t *testing.T) {
	var requests []map[string]string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/order" || r.Method != http.MethodPost {
			http.Error(w, "unexpected request", http.StatusNotFound)
			return
		}
		if err := r.ParseForm(); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		requests = append(requests, map[string]string{
			"side":         r.Form.Get("side"),
			"positionSide": r.Form.Get("positionSide"),
			"type":         r.Form.Get("type"),
			"timeInForce":  r.Form.Get("timeInForce"),
			"reduceOnly":   r.Form.Get("reduceOnly"),
		})
		_, _ = w.Write([]byte(`{"orderId":123,"clientOrderId":"mhedge-test","status":"NEW"}`))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	e.hedge = true
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		LongLevels:  []ManualGridLevel{{Price: 101, ClosePrice: 101, ReplenishPrice: 100, Qty: 1, Role: "close"}},
		ShortLevels: []ManualGridLevel{{Price: 99, ClosePrice: 99, ReplenishPrice: 100, Qty: 1, Role: "close"}},
	}}
	if !e.placeManualHedgeGridSide(st, 1, 1) || !e.placeManualHedgeGridSide(st, -1, 1) {
		t.Fatalf("expected both reduction orders to be accepted: %s", st.Note)
	}
	if len(requests) != 2 {
		t.Fatalf("expected two requests, got %#v", requests)
	}
	if got := requests[0]; got["side"] != "SELL" || got["positionSide"] != "LONG" || got["type"] != "LIMIT" || got["timeInForce"] != "GTC" || got["reduceOnly"] != "" {
		t.Fatalf("long reduction must be SELL/LONG GTC (hedge mode infers reduction from positionSide), got %#v", got)
	}
	if got := requests[1]; got["side"] != "BUY" || got["positionSide"] != "SHORT" || got["type"] != "LIMIT" || got["timeInForce"] != "GTC" || got["reduceOnly"] != "" {
		t.Fatalf("short reduction must be BUY/SHORT GTC (hedge mode infers reduction from positionSide), got %#v", got)
	}
}

func TestManualHedgeRejectedOrderDoesNotLookLikeManualCancellation(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/order" || r.Method != http.MethodPost {
			http.Error(w, "unexpected request", http.StatusNotFound)
			return
		}
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte(`{"code":-1015,"msg":"Too many new orders"}`))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	e.hedge = true
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		ShortLevels: []ManualGridLevel{{Price: 99, ClosePrice: 99, ReplenishPrice: 100, Qty: 1, Role: "close"}},
	}}
	if e.placeManualHedgeGridSide(st, -1, 1) {
		t.Fatal("rate-limited order placement must not be reported as complete")
	}
	level := st.Hedge.ShortLevels[0]
	if level.OrderID != 0 || level.ClientOrderID != "" {
		t.Fatalf("explicitly rejected order must not retain a fake live-order reference: %#v", level)
	}
	if st.Hedge.ShortGridStopped {
		t.Fatal("exchange rejection must not stop the short grid as if it were manually canceled")
	}
}

func TestManualHedgePositionDeltaAttributesOwnFilledGridBeforeManualRebase(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/userTrades" || r.URL.Query().Get("orderId") != "123" {
			http.Error(w, "unexpected request", http.StatusNotFound)
			return
		}
		// 空头的 99 减仓单实际成交 1 个。positionRisk 可以比订单状态接口
		// 先显示 9 个；此时必须归因给 mhedge 单，而不是按人工调整撤单重建。
		_, _ = w.Write([]byte(`[{"id":1,"orderId":123,"symbol":"TESTUSDT","positionSide":"SHORT","side":"BUY","price":"99","qty":"1"}]`))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		ShortQty:   10,
		ShortEntry: 100,
		ShortLevels: []ManualGridLevel{{
			Price: 99, ClosePrice: 99, ReplenishPrice: 100, Qty: 1,
			OrderID: 123, ClientOrderID: "mhedge-short-close", Role: "close",
		}},
	}}

	progress, known := e.reconcileManualHedgePositionDeltaByTrades(st, -1, nil)
	if !known || !progress {
		t.Fatalf("own grid fill must be attributed before a manual rebase: progress=%v known=%v note=%s", progress, known, st.Note)
	}
	h := st.Hedge
	if h.ShortQty != 9 || math.Abs(h.ShortRealizedPnl-1) > 1e-9 {
		t.Fatalf("filled short reduction was not accounted correctly: %+v", h)
	}
	level := h.ShortLevels[0]
	if level.Role != "open" || level.Price != 101 || level.OrderID != 0 || level.ClientOrderID != "" {
		t.Fatalf("fully filled close level should become an unsubmitted re-entry level: %#v", level)
	}
}

func TestManualHedgeProfitExpansionPreplacesOuterLimitGrid(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 10
	cfg.ManualGridLevels = 10
	cfg.ManualGridProfitExpand = true
	e := &Engine{cfg: cfg, filts: map[string]*SymbolFilters{}}
	h := &ManualHedgeState{
		LongLevels:  e.buildManualHedgeGridLevels("TESTUSDT", 1, 100, 10),
		ShortLevels: e.buildManualHedgeGridLevels("TESTUSDT", -1, 100, 10),
	}
	st := &SymState{Symbol: "TESTUSDT", Hedge: h}
	long := &PositionRisk{Symbol: "TESTUSDT", PositionSide: "LONG", Leverage: "10"}
	short := &PositionRisk{Symbol: "TESTUSDT", PositionSide: "SHORT", Leverage: "10"}

	if !e.maybeExpandManualHedgeProfitGrid(st, long, short, 100, 100, true) {
		t.Fatal("positive synced net PNL should create a profit expansion batch")
	}
	if h.ProfitExpandRounds != 1 || h.ProfitExpandHighWater != 100 || h.ProfitExpandMargin != 50 {
		t.Fatalf("unexpected expansion accounting: %+v", h)
	}
	if len(h.LongLevels) != 20 || len(h.ShortLevels) != 20 {
		t.Fatalf("expected ten original + ten expansion levels per side, long=%d short=%d", len(h.LongLevels), len(h.ShortLevels))
	}
	longOpen := h.LongLevels[10]
	shortOpen := h.ShortLevels[10]
	if longOpen.Role != "open" || math.Abs(longOpen.Price-89.1) > 1e-9 || longOpen.ClosePrice != 90 || math.Abs(longOpen.ReplenishPrice-89.1) > 1e-9 {
		t.Fatalf("long expansion must pre-place BUY/LONG below the short bottom: %#v", longOpen)
	}
	if shortOpen.Role != "open" || math.Abs(shortOpen.Price-111.1) > 1e-9 || math.Abs(shortOpen.ClosePrice-110) > 1e-9 || math.Abs(shortOpen.ReplenishPrice-111.1) > 1e-9 {
		t.Fatalf("short expansion must pre-place SELL/SHORT above the long top: %#v", shortOpen)
	}
	longNotional, shortNotional := 0.0, 0.0
	for _, level := range h.LongLevels[10:] {
		longNotional += level.Qty * level.Price
	}
	for _, level := range h.ShortLevels[10:] {
		shortNotional += level.Qty * level.Price
	}
	// 新增盈利 100 → 保证金池 50 → 多空各 25；各自 10x，
	// 所以每一边的扩展限价单总名义价值应为 250 USDT。
	if math.Abs(longNotional-250) > 1e-9 || math.Abs(shortNotional-250) > 1e-9 {
		t.Fatalf("expected 25 USDT margin × 10x = 250 USDT per side, long=%v short=%v", longNotional, shortNotional)
	}
	if item := e.manualHedgeLevelOrder(1, &longOpen); item.Kind != "addLong" || item.Side != "BUY" || item.PositionSide != "LONG" {
		t.Fatalf("unexpected long expansion order: %#v", item)
	}
	if item := e.manualHedgeLevelOrder(-1, &shortOpen); item.Kind != "addShort" || item.Side != "SELL" || item.PositionSide != "SHORT" {
		t.Fatalf("unexpected short expansion order: %#v", item)
	}
	if e.maybeExpandManualHedgeProfitGrid(st, long, short, 100, 100, true) {
		t.Fatal("the same net-profit high water must not create duplicate expansion orders")
	}
}

func TestManualHedgeTargetUsesCombinedInitialNotional(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 10
	e := &Engine{cfg: cfg}
	h := &ManualHedgeState{
		InitialNotional: 2000,
		LongQty:         0,
		ShortQty:        0,
		RealizedPnl:     201,
	}
	if target := h.InitialNotional * cfg.ManualGridRangePct / 100; target != 200 {
		t.Fatalf("unexpected combined target: %v", target)
	}
	if net := e.manualHedgeNetPnl(h, nil, nil, 100, false); net != 201 {
		t.Fatalf("unexpected realized net pnl: %v", net)
	}
}

func TestManualHedgeProfitExpansionDisablesAutomaticTargetClose(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 10
	e := &Engine{cfg: cfg}
	h := &ManualHedgeState{InitialNotional: 2000}
	if !e.manualHedgeTargetReached(h, 200, true) {
		t.Fatal("ordinary dual grid should close when the combined target is reached")
	}
	cfg.ManualGridProfitExpand = true
	if e.manualHedgeTargetReached(h, 500, true) {
		t.Fatal("profit expansion must disable the automatic combined-target close")
	}
}

func TestManualHedgeExchangePnlUsesTradesFeesAndFunding(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/fapi/v1/userTrades":
			_, _ = w.Write([]byte(`[{"id":1,"symbol":"TESTUSDT","positionSide":"LONG","marginAsset":"USDT","commissionAsset":"USDT","realizedPnl":"4.5","commission":"0.4","time":1700000000000},{"id":2,"symbol":"TESTUSDT","positionSide":"SHORT","marginAsset":"USDT","commissionAsset":"USDT","realizedPnl":"1.5","commission":"0.1","time":1700000000000}]`))
		case "/fapi/v1/income":
			if r.URL.Query().Get("incomeType") != "FUNDING_FEE" {
				t.Fatalf("expected FUNDING_FEE query, got %s", r.URL.Query().Get("incomeType"))
			}
			_, _ = w.Write([]byte(`[{"symbol":"TESTUSDT","incomeType":"FUNDING_FEE","income":"-0.2","asset":"USDT","tranId":9,"time":1700000000000}]`))
		default:
			http.Error(w, "unexpected path", http.StatusNotFound)
		}
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	h := &ManualHedgeState{
		PnlStartTime:         time.Now().Add(-time.Minute).UnixMilli(),
		PnlWindowVersion:     manualHedgePnlWindowV2,
		LongInitialNotional:  1000,
		ShortInitialNotional: 1000,
	}
	st := &SymState{Symbol: "TESTUSDT", Hedge: h}
	if !e.syncManualHedgeExchangePnl(st) {
		t.Fatalf("expected exchange PNL sync to succeed: %s", h.PnlSyncError)
	}
	if !h.PnlFromExchange || h.RealizedPnl != 6 || h.Fees != 0.5 || h.FundingPnl != -0.2 {
		t.Fatalf("unexpected exchange PNL snapshot: %+v", h)
	}
	if got := manualHedgeSideRealizedNetPnl(h, 1); math.Abs(got-4.0) > 1e-9 {
		t.Fatalf("expected long net 4.5-0.4-0.1=4.0, got %v", got)
	}
	if got := manualHedgeSideRealizedNetPnl(h, -1); math.Abs(got-1.3) > 1e-9 {
		t.Fatalf("expected short net 1.5-0.1-0.1=1.3, got %v", got)
	}
	if got := manualHedgeRealizedNetPnl(h); math.Abs(got-5.3) > 1e-9 {
		t.Fatalf("expected combined net 6-0.5-0.2=5.3, got %v", got)
	}
}

func TestManualHedgeExchangePnlIncludesOnlyExactInitialReverseOrder(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/fapi/v1/userTrades":
			if r.URL.Query().Get("orderId") == "77" {
				_, _ = w.Write([]byte(`[{"id":2,"orderId":77,"symbol":"TESTUSDT","positionSide":"SHORT","marginAsset":"USDT","commissionAsset":"USDT","realizedPnl":"0","commission":"0.5","time":1700000000100}]`))
				return
			}
			// 正常窗口内只应有策略启动后的网格成交；旧的手动成交不会由
			// 这个查询的起点带入。
			_, _ = w.Write([]byte(`[{"id":3,"orderId":88,"symbol":"TESTUSDT","positionSide":"LONG","marginAsset":"USDT","commissionAsset":"USDT","realizedPnl":"1","commission":"0.1","time":1700000000200}]`))
		case "/fapi/v1/income":
			_, _ = w.Write([]byte(`[]`))
		default:
			http.Error(w, "unexpected path", http.StatusNotFound)
		}
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	h := &ManualHedgeState{
		PnlStartTime:         time.Now().Add(-time.Minute).UnixMilli(),
		PnlInitialOrderID:    77,
		PnlWindowVersion:     manualHedgePnlWindowV2,
		LongInitialNotional:  1000,
		ShortInitialNotional: 1000,
		PnlBaseFees:          0.4,
		PnlBaseLongFees:      0.4,
	}
	st := &SymState{Symbol: "TESTUSDT", Hedge: h}
	if !e.syncManualHedgeExchangePnl(st) {
		t.Fatalf("expected exchange PNL sync to succeed: %s", h.PnlSyncError)
	}
	if h.RealizedPnl != 1 || math.Abs(h.Fees-1.0) > 1e-9 || h.PnlTradeCount != 2 {
		t.Fatalf("expected manual opening-fee baseline plus grid trade and exact reverse-order fee, got %+v", h)
	}
	if got := manualHedgeRealizedNetPnl(h); math.Abs(got) > 1e-9 {
		t.Fatalf("expected net 1-0.4-0.1-0.5=0, got %v", got)
	}
}

func TestCancelManualHedgeOrderUsesOneIdentifier(t *testing.T) {
	requests := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/order" || r.Method != http.MethodDelete {
			http.Error(w, "unexpected request", http.StatusNotFound)
			return
		}
		requests++
		_, _ = w.Write([]byte(`{"orderId":123,"status":"CANCELED"}`))
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	st := &SymState{Symbol: "TESTUSDT"}
	if !e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{{OrderID: 123, ClientID: "mhedgegrid-123"}}) {
		t.Fatalf("cancel failed: %s", st.Note)
	}
	if requests != 1 {
		t.Fatalf("the same order must be canceled once, got %d requests", requests)
	}
}

func TestReconcileManualHedgeOpenOrdersAdoptsMatchingOrder(t *testing.T) {
	e := NewEngine(&Client{}, DefaultConfig(), nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.1"}}
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		LongLevels: []ManualGridLevel{{Price: 101, ClosePrice: 101, ReplenishPrice: 100, Qty: 1, Role: "close", OrderID: 66, ClientOrderID: "mhedgegrid-stale"}},
	}}
	orders := []Order{{OrderID: 77, ClientOrderID: "mhedgegrid-new", Symbol: "TESTUSDT", Status: "NEW", Side: "SELL", PositionSide: "LONG", Price: "101", OrigQty: "1"}}
	if !e.reconcileManualHedgeOpenOrders(st, orders) {
		t.Fatalf("matching restart order should be adopted: %s", st.Note)
	}
	if got := st.Hedge.LongLevels[0]; got.OrderID != 77 || got.ClientOrderID != "mhedgegrid-new" {
		t.Fatalf("order was not adopted: %#v", got)
	}
}

func TestManualHedgeRebasePreservesPnlWindowAndProfitHighWater(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 10
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{}
	start := time.Now().Add(-time.Hour).UnixMilli()
	h := &ManualHedgeState{
		LongQty: 10, ShortQty: 10, LongEntry: 100, ShortEntry: 100,
		RealizedPnl: 12, Fees: 2, PnlStartTime: start, PnlWindowVersion: manualHedgePnlWindowV2,
		ProfitExpandHighWater: 20, ProfitExpandMargin: 10, ProfitExpandRounds: 2,
	}
	st := &SymState{Symbol: "TESTUSDT", Hedge: h}
	long := &PositionRisk{Symbol: "TESTUSDT", PositionSide: "LONG", PositionAmt: "12", EntryPrice: "99"}
	short := &PositionRisk{Symbol: "TESTUSDT", PositionSide: "SHORT", PositionAmt: "10", EntryPrice: "100"}
	e.manualHedgeRebase(st, long, short, []Order{})
	if h.RealizedPnl != 12 || h.Fees != 2 || h.PnlStartTime != start {
		t.Fatalf("manual rebase must preserve the current-cycle PNL window: %+v", h)
	}
	if h.ProfitExpandHighWater != 20 {
		t.Fatalf("manual rebase must preserve consumed-profit high water: %+v", h)
	}
	if h.ProfitExpandMargin != 0 || h.ProfitExpandRounds != 0 {
		t.Fatalf("canceled pending expansion batches should be cleared without reusing their profit: %+v", h)
	}
}

func TestManualHedgeExpansionOrderRepricesOutsideCurrentMark(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 10
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{}
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{}}
	long := ManualGridLevel{Price: 90, ClosePrice: 90.5, ReplenishPrice: 90, Qty: 1, Role: "open", Expansion: true}
	if !e.repriceManualHedgeExpansionLevel(st, 1, &long, 89) || long.Price >= 89 || long.ClosePrice < 89 {
		t.Fatalf("long expansion order must move below the latest mark: %#v", long)
	}
	short := ManualGridLevel{Price: 110, ClosePrice: 109.5, ReplenishPrice: 110, Qty: 1, Role: "open", Expansion: true}
	if !e.repriceManualHedgeExpansionLevel(st, -1, &short, 111) || short.Price <= 111 || short.ClosePrice > 111 {
		t.Fatalf("short expansion order must move above the latest mark: %#v", short)
	}
}

func TestStopManualHedgeStrategyCancelsOrdersWithoutClosingPositions(t *testing.T) {
	posts, deletes := 0, 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/order" {
			http.Error(w, "unexpected path", http.StatusNotFound)
			return
		}
		switch r.Method {
		case http.MethodDelete:
			deletes++
			_, _ = w.Write([]byte(`{"orderId":55,"status":"CANCELED"}`))
		case http.MethodPost:
			posts++
			_, _ = w.Write([]byte(`{"orderId":99,"status":"FILLED"}`))
		default:
			http.Error(w, "unexpected method", http.StatusMethodNotAllowed)
		}
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	e.hedge = true
	long := &PositionRisk{Symbol: "TESTUSDT", PositionSide: "LONG", PositionAmt: "10", EntryPrice: "100"}
	short := &PositionRisk{Symbol: "TESTUSDT", PositionSide: "SHORT", PositionAmt: "10", EntryPrice: "100"}
	e.posMap = map[string]*PositionRisk{sideKey("TESTUSDT", 1): long, sideKey("TESTUSDT", -1): short}
	st := &SymState{Symbol: "TESTUSDT", StateKey: sideKey("TESTUSDT", 1), Enabled: true, Side: 1, Hedge: &ManualHedgeState{
		LeaderSide: 1,
		LongLevels: []ManualGridLevel{{Price: 101, Qty: 1, Role: "close", OrderID: 55, ClientOrderID: "mhedgegrid-stop"}},
	}}
	e.syms = map[string]*SymState{st.StateKey: st}
	e.ordMap = map[string][]Order{"TESTUSDT": {{OrderID: 55, ClientOrderID: "mhedgegrid-stop", Symbol: "TESTUSDT", Status: "NEW"}}}

	if !e.stopManualHedgeStrategyLocked(st, "test stop") {
		t.Fatalf("stop failed: %s", st.Note)
	}
	if posts != 0 || deletes != 1 {
		t.Fatalf("stop must only cancel the grid order, posts=%d deletes=%d", posts, deletes)
	}
	if long.PositionAmt != "10" || short.PositionAmt != "10" {
		t.Fatalf("stop must leave both exchange-position snapshots untouched: long=%s short=%s", long.PositionAmt, short.PositionAmt)
	}
	if st.Hedge != nil || st.Enabled {
		t.Fatalf("strategy state should be disabled after cancel confirmation: %+v", st)
	}
}

func TestManualHedgeLegacyPnlWindowMigratesFromInitialReverseTrade(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/fapi/v1/userTrades":
			if r.URL.Query().Get("orderId") != "77" {
				http.Error(w, "expected initial order lookup", http.StatusBadRequest)
				return
			}
			_, _ = w.Write([]byte(`[{"id":7,"orderId":77,"symbol":"TESTUSDT","positionSide":"SHORT","marginAsset":"USDT","commissionAsset":"USDT","realizedPnl":"0","commission":"0.5","time":1700000000123}]`))
		default:
			http.Error(w, "unexpected path", http.StatusNotFound)
		}
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	h := &ManualHedgeState{InitialOrderID: 77, PnlStartTime: time.Now().Add(-30 * time.Second).UnixMilli()}
	st := &SymState{Symbol: "TESTUSDT", Hedge: h}
	if !e.migrateLegacyManualHedgePnlWindow(st) {
		t.Fatalf("expected migration to succeed: %s", h.PnlSyncError)
	}
	if h.PnlWindowVersion != manualHedgePnlWindowV2 || h.PnlInitialOrderID != 77 || h.PnlStartTime != 1700000000124 || h.PnlStartTradeID != 7 {
		t.Fatalf("unexpected migrated PNL window: %+v", h)
	}
}

func TestManualHedgeV1MigrationDoesNotPreserveContaminatedProfit(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/userTrades" || r.URL.Query().Get("orderId") != "77" {
			http.Error(w, "expected initial order lookup", http.StatusBadRequest)
			return
		}
		_, _ = w.Write([]byte(`[{"id":7,"orderId":77,"symbol":"TESTUSDT","positionSide":"SHORT","marginAsset":"USDT","commissionAsset":"USDT","realizedPnl":"0","commission":"0.5","time":1700000000123}]`))
	}))
	defer server.Close()

	cfg := DefaultConfig()
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	h := &ManualHedgeState{
		LeaderSide: 1, InitialOrderID: 77, PnlWindowVersion: manualHedgePnlWindowV1,
		RealizedPnl: 999, Fees: 1, LongRealizedPnl: 999,
		LongInitialNotional: 1000, ShortInitialNotional: 1000,
	}
	st := &SymState{Symbol: "TESTUSDT", Hedge: h}
	if !e.migrateLegacyManualHedgePnlWindow(st) {
		t.Fatalf("migration failed: %s", h.PnlSyncError)
	}
	if h.RealizedPnl != 999 { // 当前展示值要等下一次真实同步覆盖，不能在迁移中触发下单。
		t.Fatalf("migration should not mutate the displayed snapshot before sync: %+v", h)
	}
	if h.PnlBaseRealizedPnl != 0 || h.PnlBaseLongRealized != 0 || h.PnlBaseFees <= 0 {
		t.Fatalf("contaminated realized profit must not become the v2 baseline: %+v", h)
	}
}

func TestBuildRowsShowsHedgePnlPerPositionSide(t *testing.T) {
	symbol := "TESTUSDT"
	longKey := sideKey(symbol, 1)
	shortKey := sideKey(symbol, -1)
	h := &ManualHedgeState{
		InitialNotional:  2000,
		PnlFromExchange:  true,
		LongRealizedPnl:  4,
		LongFees:         1,
		LongFundingPnl:   0.1,
		ShortRealizedPnl: 8,
		ShortFees:        2,
		ShortFundingPnl:  -0.2,
	}
	e := &Engine{
		cfg:    DefaultConfig(),
		filts:  map[string]*SymbolFilters{},
		prices: map[string]float64{symbol: 100},
		posMap: map[string]*PositionRisk{
			longKey:  {Symbol: symbol, PositionAmt: "10", EntryPrice: "100", MarkPrice: "101", UnRealizedProfit: "10", PositionSide: "LONG"},
			shortKey: {Symbol: symbol, PositionAmt: "10", EntryPrice: "100", MarkPrice: "99", UnRealizedProfit: "10", PositionSide: "SHORT"},
		},
		syms: map[string]*SymState{
			longKey:  {Symbol: symbol, StateKey: longKey, Enabled: true, Phase: PhaseTP, Side: 1, Hedge: h},
			shortKey: {Symbol: symbol, StateKey: shortKey, Enabled: true, Phase: PhaseWaitPos, HedgeChild: true, HedgeLeaderKey: longKey, Side: -1},
		},
	}
	h.LongLevels = []ManualGridLevel{{Price: 101, Role: "close"}}
	h.ShortLevels = []ManualGridLevel{{Price: 99, Role: "close"}}

	rows := buildRowsLocked(e)
	if len(rows) != 2 {
		t.Fatalf("expected long and short rows, got %d", len(rows))
	}
	bySide := make(map[string]*RowDisplay, len(rows))
	for _, row := range rows {
		bySide[row.Side] = row
	}
	if got := bySide["多"].RealizedPnl; got != "+3.1000 USDT" {
		t.Fatalf("unexpected long realized net pnl: %s", got)
	}
	if got := bySide["多"].NetPnl; got != "+13.1000 USDT" {
		t.Fatalf("unexpected long net pnl: %s", got)
	}
	if got := bySide["空"].RealizedPnl; got != "+5.8000 USDT" {
		t.Fatalf("unexpected short realized net pnl: %s", got)
	}
	if got := bySide["空"].NetPnl; got != "+15.8000 USDT" {
		t.Fatalf("unexpected short net pnl: %s", got)
	}
	if bySide["多"].Pnl != "+10.0000 USDT" || bySide["空"].Pnl != "+10.0000 USDT" {
		t.Fatalf("unrealized pnl must stay per position, got long=%s short=%s", bySide["多"].Pnl, bySide["空"].Pnl)
	}
	wantStatus := "双向独立网格（多1档/空1档）"
	if bySide["多"].Status != wantStatus || bySide["空"].Status != wantStatus {
		t.Fatalf("both position rows must show the shared hedge-grid status, got long=%q short=%q", bySide["多"].Status, bySide["空"].Status)
	}
}

func TestManualHedgeChildRemainsEnabledAcrossPositionSync(t *testing.T) {
	symbol := "TESTUSDT"
	leaderKey := sideKey(symbol, 1)
	childKey := sideKey(symbol, -1)
	leader := &SymState{
		Symbol:   symbol,
		StateKey: leaderKey,
		Side:     1,
		Hedge:    &ManualHedgeState{LeaderSide: 1},
		Enabled:  true,
	}
	child := &SymState{
		Symbol:   symbol,
		StateKey: childKey,
		Side:     -1,
		Enabled:  false,
	}
	e := &Engine{syms: map[string]*SymState{leaderKey: leader, childKey: child}}

	if !e.syncManualHedgeChildrenLocked() {
		t.Fatal("creating the hedge child display state should be reported as a change")
	}
	if !child.Enabled || child.ManualOff || !child.HedgeChild || child.HedgeLeaderKey != leaderKey {
		t.Fatalf("hedge child must remain an active display row: %+v", child)
	}
	if e.syncManualHedgeChildrenLocked() {
		t.Fatal("a stable hedge child should not be reported as changed on every refresh")
	}
}

func TestManualHedgeProgramCanceledGridDoesNotStopSide(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/order" {
			http.Error(w, "unexpected path", http.StatusNotFound)
			return
		}
		if r.Method == http.MethodDelete {
			_, _ = w.Write([]byte(`{"orderId":77,"status":"CANCELED"}`))
			return
		}
		if r.Method == http.MethodGet {
			_, _ = w.Write([]byte(`{"orderId":77,"clientOrderId":"mhedgegrid-test","symbol":"TESTUSDT","status":"CANCELED","side":"SELL","positionSide":"LONG","origQty":"1","executedQty":"0","price":"101"}`))
			return
		}
		http.Error(w, "unexpected method", http.StatusMethodNotAllowed)
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		LongLevels: []ManualGridLevel{{Price: 101, ClosePrice: 101, Qty: 1, Role: "close", OrderID: 77, ClientOrderID: "mhedgegrid-test"}},
	}}

	if !e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{{OrderID: 77, ClientID: "mhedgegrid-test"}}) {
		t.Fatalf("program cancellation failed: %s", st.Note)
	}
	if !st.Hedge.LongLevels[0].ProgramCancelPending {
		t.Fatal("successful program cancellation must be marked before the terminal status is observed")
	}
	progress, known := e.reconcileManualHedgeGridSide(st, 1, nil)
	if !known || !progress {
		t.Fatalf("program-canceled order should be reconciled safely, progress=%v known=%v note=%s", progress, known, st.Note)
	}
	if st.Hedge.LongGridStopped {
		t.Fatal("program cancellation must not stop the long grid")
	}
	if manualHedgeLevelHasOrder(st.Hedge.LongLevels[0]) {
		t.Fatalf("program-canceled order reference must be cleared: %#v", st.Hedge.LongLevels[0])
	}
}

func TestManualHedgeProgramCancelSurvivesGridRebase(t *testing.T) {
	deletes := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/order" || r.Method != http.MethodDelete {
			http.Error(w, "unexpected request", http.StatusNotFound)
			return
		}
		deletes++
		_, _ = w.Write([]byte(`{"orderId":77,"status":"CANCELED"}`))
	}))
	defer server.Close()

	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 1
	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.1", StepSize: "1", PricePrec: 1, QtyPrec: 0}}
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		LongLevels:  []ManualGridLevel{{Price: 105, ClosePrice: 105, ReplenishPrice: 100, Qty: 10, Role: "close", OrderID: 77, ClientOrderID: "mhedgegrid-old-long"}},
		ShortLevels: []ManualGridLevel{{Price: 95, ClosePrice: 95, ReplenishPrice: 100, Qty: 10, Role: "close", OrderID: 88, ClientOrderID: "mhedgegrid-old-short"}},
	}}
	orders := []Order{
		{OrderID: 77, ClientOrderID: "mhedgegrid-old-long", Symbol: "TESTUSDT", Status: "NEW", Side: "SELL", PositionSide: "LONG", OrigQty: "10", Price: "105"},
		{OrderID: 88, ClientOrderID: "mhedgegrid-old-short", Symbol: "TESTUSDT", Status: "NEW", Side: "BUY", PositionSide: "SHORT", OrigQty: "10", Price: "95"},
	}
	long := &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "10", EntryPrice: "100", PositionSide: "LONG"}
	short := &PositionRisk{Symbol: "TESTUSDT", PositionAmt: "-10", EntryPrice: "100", PositionSide: "SHORT"}
	e.manualHedgeRebase(st, long, short, orders)
	if deletes != 2 || len(st.Hedge.ProgramCancelOrders) != 2 {
		t.Fatalf("rebase must retain both program-cancel identities, deletes=%d markers=%#v", deletes, st.Hedge.ProgramCancelOrders)
	}

	// 撤单请求已经发出，但下一次活动订单快照仍短暂返回旧单；重建逻辑
	// 可能按同价重新认领它们，终态到达时仍必须识别为程序撤单。
	active := []Order{
		{OrderID: 77, ClientOrderID: "mhedgegrid-old-long", Symbol: "TESTUSDT", Status: "NEW", Side: "SELL", PositionSide: "LONG", OrigQty: "10", Price: "105"},
		{OrderID: 88, ClientOrderID: "mhedgegrid-old-short", Symbol: "TESTUSDT", Status: "NEW", Side: "BUY", PositionSide: "SHORT", OrigQty: "10", Price: "95"},
	}
	if !e.reconcileManualHedgeOpenOrders(st, active) {
		t.Fatalf("active old orders should be safely adopted during cancellation window: %s", st.Note)
	}
	canceledLong := []Order{{OrderID: 77, ClientOrderID: "mhedgegrid-old-long", Symbol: "TESTUSDT", Status: "CANCELED", Side: "SELL", PositionSide: "LONG", OrigQty: "10", Price: "105"}}
	canceledShort := []Order{{OrderID: 88, ClientOrderID: "mhedgegrid-old-short", Symbol: "TESTUSDT", Status: "CANCELED", Side: "BUY", PositionSide: "SHORT", OrigQty: "10", Price: "95"}}
	if progress, known := e.reconcileManualHedgeGridSide(st, 1, canceledLong); !known || !progress || st.Hedge.LongGridStopped {
		t.Fatalf("program-canceled long order must not stop the long grid: progress=%v known=%v note=%s", progress, known, st.Note)
	}
	if progress, known := e.reconcileManualHedgeGridSide(st, -1, canceledShort); !known || !progress || st.Hedge.ShortGridStopped {
		t.Fatalf("program-canceled short order must not stop the short grid: progress=%v known=%v note=%s", progress, known, st.Note)
	}
	if len(st.Hedge.ProgramCancelOrders) != 0 {
		t.Fatalf("consumed program-cancel identities must be cleared: %#v", st.Hedge.ProgramCancelOrders)
	}
}

func TestManualHedgePositionDeltaWaitsForTradeVisibility(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/fapi/v1/userTrades":
			_, _ = w.Write([]byte(`[]`))
		case "/fapi/v1/order":
			_, _ = w.Write([]byte(`{"orderId":123,"clientOrderId":"mhedgegrid-lag","symbol":"TESTUSDT","status":"NEW","side":"BUY","positionSide":"SHORT","origQty":"1","executedQty":"0","price":"99"}`))
		default:
			http.Error(w, "unexpected request", http.StatusNotFound)
		}
	}))
	defer server.Close()

	e := NewEngine(&Client{base: server.URL, hc: server.Client()}, DefaultConfig(), nil, nil)
	st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{
		ShortQty:    10,
		ShortEntry:  100,
		ShortLevels: []ManualGridLevel{{Price: 99, ClosePrice: 99, ReplenishPrice: 100, Qty: 1, Role: "close", OrderID: 123, ClientOrderID: "mhedgegrid-lag"}},
	}}
	progress, known := e.reconcileManualHedgePositionDeltaByTrades(st, -1, nil)
	if progress || known {
		t.Fatalf("missing user trade while the order is still active must wait for another reconciliation: progress=%v known=%v note=%s", progress, known, st.Note)
	}
	if st.Hedge.ShortQty != 10 || st.Hedge.ShortLevels[0].OrderID != 123 {
		t.Fatalf("the waiting path must preserve the old grid state: %+v", st.Hedge)
	}
}
