package main

import (
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func dynamicTestEngine(mode string) *Engine {
	cfg := testRTConfig()
	cfg.ProtectionMode = "grid"
	cfg.ManualGridRangePct = 10
	cfg.ManualGridLevels = 10
	cfg.ManualGridReplenishMode = mode
	e := NewEngine(&Client{}, cfg, nil, nil)
	e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
	return e
}

func TestDynamicGridMultipleCyclesAndRestart(t *testing.T) {
	for _, mode := range []string{manualGridReplenishStep, manualGridReplenishHedge} {
		for _, side := range []int{1, -1} {
			t.Run(fmt.Sprintf("%s/%d", mode, side), func(t *testing.T) {
				e := dynamicTestEngine(mode)
				st := &SymState{Symbol: "TESTUSDT", Side: side, GridEntry: 100, GridQty: 10, GridRangePct: 10, GridLevelCount: 10}
				levels := e.buildManualGridLevels(st)
				if mode == manualGridReplenishHedge {
					levels = e.buildManualHedgeGridLevels(st.Symbol, side, 100, 10)
				}
				level := levels[0]
				for cycle := 0; cycle < 4; cycle++ {
					wantClose := 100 + float64(side)*(1-float64(cycle))
					wantOpen := wantClose - 2*float64(side)
					if level.Price != wantClose || level.ReplenishPrice != wantOpen || level.Qty != 1 {
						t.Fatalf("cycle %d close: %+v, want close=%v/open=%v", cycle, level, wantClose, wantOpen)
					}
					if mode == manualGridReplenishStep {
						e.markManualGridCloseFilledForSymbol(st.Symbol, &level, 1)
					} else {
						// 用真实双向订单终态入口检查成交归因和数量记账。
						st.Hedge = &ManualHedgeState{LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100}
						level.OrderID = int64(cycle + 1)
						*manualHedgeLevelsForSide(st.Hedge, side) = []ManualGridLevel{level}
						order := Order{OrderID: level.OrderID, Status: "FILLED", OrigQty: "1", ExecutedQty: "1", Price: fmt.Sprint(wantClose), AvgPrice: fmt.Sprint(wantClose)}
						progress, known := e.reconcileManualHedgeGridSide(st, side, []Order{order})
						if !progress || !known {
							t.Fatalf("close reconcile failed: %s", st.Note)
						}
						level = (*manualHedgeLevelsForSide(st.Hedge, side))[0]
					}
					if level.Price != wantOpen || level.Role != "open" {
						t.Fatalf("cycle %d open: %+v", cycle, level)
					}
					// 每轮模拟序列化/恢复，间隔和循环价位必须保留。
					encoded, err := json.Marshal(level)
					if err != nil {
						t.Fatal(err)
					}
					var restored ManualGridLevel
					if err := json.Unmarshal(encoded, &restored); err != nil {
						t.Fatal(err)
					}
					level = restored
					if mode == manualGridReplenishStep {
						e.completeDynamicGridReentry(st.Symbol, side, &level)
					} else {
						level.OrderID = int64(cycle + 101)
						*manualHedgeLevelsForSide(st.Hedge, side) = []ManualGridLevel{level}
						order := Order{OrderID: level.OrderID, Status: "FILLED", OrigQty: "1", ExecutedQty: "1", Price: fmt.Sprint(wantOpen), AvgPrice: fmt.Sprint(wantOpen)}
						progress, known := e.reconcileManualHedgeGridSide(st, side, []Order{order})
						if !progress || !known {
							t.Fatalf("open reconcile failed: %s", st.Note)
						}
						level = (*manualHedgeLevelsForSide(st.Hedge, side))[0]
					}
				}
			})
		}
	}
}

func TestDynamicPartialReentryMovesOnlyBoughtQuantity(t *testing.T) {
	e := dynamicTestEngine(manualGridReplenishStep)
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridLevels: []ManualGridLevel{{Price: 99, ClosePrice: 101, ReplenishPrice: 99, DynamicStep: 1, Qty: 2, Role: "open", OrderID: 8}}}
	e.handleManualGridReentryCanceled(st, 0, &Order{OrderID: 8, OrigQty: "2", ExecutedQty: "0.8", Status: "EXPIRED"})
	if len(st.GridLevels) != 2 {
		t.Fatalf("lost remainder: %+v", st.GridLevels)
	}
	close, open := st.GridLevels[0], st.GridLevels[1]
	if close.Price != 100 || close.Qty != 0.8 || close.ReplenishPrice != 98 || open.Price != 99 || open.Qty != 1.2 || open.DynamicStep != 1 {
		t.Fatalf("partial refill must sell 0.8 at 100, keep 1.2 buying at 99: %+v", st.GridLevels)
	}
}

func TestDynamicHedgePartialTerminalPreservesBothQuantities(t *testing.T) {
	for _, side := range []int{1, -1} {
		for _, role := range []string{"open", "close"} {
			t.Run(fmt.Sprintf("%d/%s", side, role), func(t *testing.T) {
				e := dynamicTestEngine(manualGridReplenishHedge)
				st := &SymState{Symbol: "TESTUSDT", Hedge: &ManualHedgeState{LongQty: 2, ShortQty: 2, LongEntry: 100, ShortEntry: 100}}
				price := 100 + float64(side)
				if role == "open" {
					price = 100 - float64(side)
				}
				level := ManualGridLevel{Price: price, ClosePrice: 100 + float64(side), ReplenishPrice: 100 - float64(side), DynamicStep: float64(side), Qty: 2, Role: role, OrderID: 8}
				levels := manualHedgeLevelsForSide(st.Hedge, side)
				*levels = []ManualGridLevel{level}
				order := Order{OrderID: 8, Status: "EXPIRED_IN_MATCH", OrigQty: "2", ExecutedQty: "0.8", Price: fmt.Sprint(price), AvgPrice: fmt.Sprint(price)}
				progress, known := e.reconcileManualHedgeGridSide(st, side, []Order{order})
				if !known || !progress || len(*levels) != 2 {
					t.Fatalf("partial reconcile: %+v, %s", *levels, st.Note)
				}
				filled, rest := (*levels)[0], (*levels)[1]
				want := price - 2*float64(side)
				if role == "open" {
					want = price + float64(side)
				}
				if math.Abs(filled.Qty-0.8) > 1e-9 || filled.Price != want || rest.Price != price || math.Abs(rest.Qty-1.2) > 1e-9 || rest.Role != role || rest.OrderID != 0 {
					t.Fatalf("partial fill moved the unfilled remainder or lost quantity: %+v", *levels)
				}
				if st.Hedge.LongGridStopped || st.Hedge.ShortGridStopped {
					t.Fatal("exchange terminal must not stop either side")
				}
			})
		}
	}
}

func TestDynamicLegacyPendingReentryKeepsExistingOrder(t *testing.T) {
	e := dynamicTestEngine(manualGridReplenishStep)
	st := &SymState{Symbol: "TESTUSDT", Side: 1, GridEntry: 100, GridRangePct: 10, GridLevelCount: 10}
	level := ManualGridLevel{Price: 100, ClosePrice: 101, ReplenishPrice: 100, Qty: 1, Role: "open", OrderID: 7}
	e.ensureManualGridLevelPrices(st, &level)
	if level.Price != 100 || level.OrderID != 7 || level.DynamicStep != 1 {
		t.Fatalf("legacy order was moved: %+v", level)
	}
	e.completeDynamicGridReentry(st.Symbol, st.Side, &level)
	if level.Price != 101 || level.ReplenishPrice != 99 {
		t.Fatalf("legacy order did not enter new rule: %+v", level)
	}
}

func TestDynamicStateUsesActualSaveAndLoadPaths(t *testing.T) {
	// 仅在 go test 临时可执行文件目录写状态，绝不触及成品目录。
	if !strings.HasSuffix(strings.ToLower(os.Args[0]), ".test.exe") {
		t.Skip("requires go test executable")
	}
	e := dynamicTestEngine(manualGridReplenishStep)
	level := ManualGridLevel{Price: 98, ClosePrice: 100, ReplenishPrice: 98, DynamicStep: 1, Qty: 1, Role: "open", OrderID: 7}
	e.syms["TESTUSDT"] = &SymState{Symbol: "TESTUSDT", Side: 1, GridLevels: []ManualGridLevel{level}, Hedge: &ManualHedgeState{ShortLevels: []ManualGridLevel{{Price: 102, ClosePrice: 100, ReplenishPrice: 102, DynamicStep: -1, Role: "open", Qty: 1, OrderID: 8}}}}
	if !e.saveStateLocked() {
		t.Fatal("saving test state failed")
	}
	restored := dynamicTestEngine(manualGridReplenishStep)
	restored.LoadState()
	st := restored.syms["TESTUSDT"]
	if st == nil || len(st.GridLevels) != 1 || st.GridLevels[0].DynamicStep != 1 || st.GridLevels[0].OrderID != 7 || st.Hedge == nil || st.Hedge.ShortLevels[0].DynamicStep != -1 {
		t.Fatalf("restart lost grid spacing or order reference: %+v", st)
	}
	restored.completeDynamicGridReentry("TESTUSDT", 1, &st.GridLevels[0])
	if st.GridLevels[0].Price != 99 || st.GridLevels[0].ReplenishPrice != 97 {
		t.Fatalf("restart reverted to old anchor: %+v", st.GridLevels[0])
	}
}

func TestDynamicFlatPositionPreplacesReentryLimit(t *testing.T) {
	for _, side := range []int{1, -1} {
		t.Run(fmt.Sprint(side), func(t *testing.T) {
			posts, deletes := 0, 0
			closePrice, openPrice := 100+float64(side), 100-float64(side)
			closeSide, openSide, positionSide := "SELL", "BUY", "LONG"
			if side < 0 {
				closeSide, openSide, positionSide = "BUY", "SELL", "SHORT"
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.Method {
				case http.MethodGet:
					_, _ = fmt.Fprintf(w, `{"orderId":7,"status":"FILLED","symbol":"TESTUSDT","type":"LIMIT","clientOrderId":"mgrid-close","side":%q,"positionSide":%q,"origQty":"1","executedQty":"1","price":%q,"avgPrice":%q}`, closeSide, positionSide, fmt.Sprint(closePrice), fmt.Sprint(closePrice))
				case http.MethodPost:
					posts++
					q := r.URL.Query()
					if q.Get("side") != openSide || q.Get("type") != "LIMIT" || q.Get("timeInForce") != "GTC" || q.Get("price") != fmt.Sprintf("%.2f", openPrice) || q.Get("quantity") != "1.000" || q.Get("positionSide") != positionSide {
						t.Errorf("wrong refill request (safe fields only): side=%s/type=%s/tif=%s/price=%s/qty=%s/positionSide=%s", q.Get("side"), q.Get("type"), q.Get("timeInForce"), q.Get("price"), q.Get("quantity"), q.Get("positionSide"))
					}
					_, _ = fmt.Fprintf(w, `{"orderId":8,"status":"NEW","clientOrderId":%q}`, q.Get("newClientOrderId"))
				case http.MethodDelete:
					deletes++
					_, _ = w.Write([]byte(`{}`))
				}
			}))
			defer server.Close()
			e := dynamicTestEngine(manualGridReplenishStep)
			e.cli = &Client{base: server.URL, hc: server.Client()}
			e.hedge = true
			st := &SymState{Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: side, Entry: 100, GridEntry: 100, GridQty: 1, GridExpectedQty: 1, GridExpectedQtySet: true, GridRangePct: 10, GridLevelCount: 10, GridReplenishMode: manualGridReplenishStep,
				GridLevels: []ManualGridLevel{{Price: closePrice, ClosePrice: closePrice, ReplenishPrice: openPrice, DynamicStep: float64(side), Qty: 1, Role: "close", OrderID: 7, ClientOrderID: "mgrid-close"}}}
			e.stepSym(st, nil, []Order{}, 100)
			if posts != 1 || deletes != 0 || st.GridLevels[0].Price != openPrice || st.GridLevels[0].OrderID != 8 || !st.Enabled {
				t.Fatalf("flat fill should keep strategy and place exactly one refill: posts=%d deletes=%d state=%+v", posts, deletes, st)
			}
		})
	}
}

func TestDynamicNonpositivePriceDoesNotRecycleAtOldPrice(t *testing.T) {
	e := dynamicTestEngine(manualGridReplenishStep)
	st := &SymState{Symbol: "TESTUSDT", Side: 1}
	level := ManualGridLevel{Price: 1, ClosePrice: 1, DynamicStep: 1, Qty: 1, Role: "close"}
	e.updateDynamicReplenishPrice(st.Symbol, st.Side, &level)
	e.ensureManualGridLevelPrices(st, &level)
	if e.manualGridReplenishPrice(st, &level) != 0 {
		t.Fatalf("invalid refill reverted to old close: %+v", level)
	}
	e.markManualGridCloseFilledForSymbol(st.Symbol, &level, 1)
	if level.Price != 0 {
		t.Fatalf("invalid refill price must stay blocked: %+v", level)
	}
	short := ManualGridLevel{Price: 1, DynamicStep: -1, Qty: 1, Role: "open"}
	e.completeDynamicGridReentry(st.Symbol, -1, &short)
	if short.Price != 0 {
		t.Fatalf("invalid short reduction must not reuse open price: %+v", short)
	}
}
