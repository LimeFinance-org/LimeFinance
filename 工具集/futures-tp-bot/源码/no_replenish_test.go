package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestOneTimeGridNeverReplenishesAfterReductionOrFlat(t *testing.T) {
	for _, side := range []int{1, -1} {
		t.Run(sideName(side), func(t *testing.T) {
			posts, deletes := 0, 0
			closeSide, posSide, amount := "SELL", "LONG", "9"
			if side < 0 {
				closeSide, posSide, amount = "BUY", "SHORT", "-9"
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.Method {
				case http.MethodGet:
					qty := "1"
					if r.URL.Query().Get("orderId") == "8" {
						qty = "9"
					}
					_, _ = fmt.Fprintf(w, `{"orderId":%s,"status":"FILLED","symbol":"TESTUSDT","type":"LIMIT","side":%q,"positionSide":%q,"origQty":%q,"executedQty":%q}`, r.URL.Query().Get("orderId"), closeSide, posSide, qty, qty)
				case http.MethodPost:
					posts++
					_, _ = w.Write([]byte(`{"orderId":99,"status":"NEW"}`))
				case http.MethodDelete:
					deletes++
					_, _ = w.Write([]byte(`{"status":"CANCELED"}`))
				}
			}))
			defer server.Close()
			cfg := DefaultConfig()
			cfg.ProtectionMode, cfg.ManualGridReplenishMode = "grid", manualGridReplenishNone
			// The explicit mode must override legacy booleans, including auto reentry.
			cfg.ManualGridReplenish, cfg.AutoReentry = true, true
			cfg.ManualGridRangePct, cfg.ManualGridLevels = 5, 2
			e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
			e.hedge = true
			e.filts = map[string]*SymbolFilters{"TESTUSDT": {TickSize: "0.01", StepSize: "0.001", PricePrec: 2, QtyPrec: 3}}
			st := &SymState{
				Symbol: "TESTUSDT", Enabled: true, Phase: PhaseTP, Side: side, Entry: 100, QtyStr: "10",
				GridEntry: 100, GridQty: 10, GridExpectedQty: 10, GridExpectedQtySet: true,
				GridRangePct: 5, GridLevelCount: 2, GridReplenishMode: manualGridReplenishNone,
				GridLevels: []ManualGridLevel{
					{Price: 100 + 2.5*float64(side), ClosePrice: 100 + 2.5*float64(side), Qty: 1, Role: "close", OrderID: 7, ClientOrderID: "mgrid-first"},
					{Price: 100 + 5*float64(side), ClosePrice: 100 + 5*float64(side), Qty: 9, Role: "close", OrderID: 8, ClientOrderID: "mgrid-last"},
				},
			}
			orders := []Order{{OrderID: 8, ClientOrderID: "mgrid-last", Symbol: st.Symbol, Type: "LIMIT", Status: "NEW", Side: closeSide, PositionSide: posSide, OrigQty: "9"}}
			pos := &PositionRisk{Symbol: st.Symbol, PositionSide: posSide, PositionAmt: amount, EntryPrice: "100"}
			e.stepSym(st, pos, orders, 100)
			e.stepSym(st, pos, orders, 100)
			if posts != 0 || deletes != 0 || !st.GridLevels[0].Filled || st.GridLevels[0].Role != "close" {
				t.Fatalf("a completed level must stay completed, preserving other reduce orders: posts=%d deletes=%d levels=%+v", posts, deletes, st.GridLevels)
			}
			e.stepSym(st, nil, []Order{}, 100)
			if posts != 0 || st.Phase != PhaseWaitPos || !st.Enabled || st.ReentryOrder != 0 {
				t.Fatalf("flat one-time grid must wait for a manual position without any new orders: posts=%d state=%+v", posts, st)
			}
		})
	}
}

func TestOneTimeGridClearsLegacyTrailingReentryWithoutOpening(t *testing.T) {
	for _, oldOrder := range []bool{false, true} {
		t.Run(fmt.Sprint(oldOrder), func(t *testing.T) {
			posts, deletes := 0, 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					posts++
				}
				if r.Method == http.MethodDelete {
					deletes++
				}
				_, _ = w.Write([]byte(`{"orderId":7,"status":"CANCELED"}`))
			}))
			defer server.Close()
			cfg := DefaultConfig()
			cfg.ProtectionMode, cfg.ManualGridReplenishMode = "grid", manualGridReplenishNone
			cfg.AutoReentry = true
			e := NewEngine(&Client{base: server.URL, hc: server.Client()}, cfg, nil, nil)
			st := &SymState{Symbol: "TESTUSDT", Enabled: true, Phase: PhaseReentryWait, Side: 1, QtyStr: "10", LastEntry: 100, Reentry: 100}
			if oldOrder {
				st.ReentryOrder = 7
			}
			e.stepSym(st, nil, []Order{}, 100)
			e.placeReentryLimit(st)
			wantDeletes := 0
			if oldOrder {
				wantDeletes = 1
			}
			if posts != 0 || deletes != wantDeletes || st.Phase != PhaseWaitPos || st.ReentryOrder != 0 || !st.Enabled {
				t.Fatalf("legacy trailing state must never reopen in one-time grid mode: posts=%d deletes=%d state=%+v", posts, deletes, st)
			}
		})
	}
}
