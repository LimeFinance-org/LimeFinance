package main

import (
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestPassivePositionPnlUsesCurrentCycleTradesAndFees(t *testing.T) {
	now := time.Now()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/fapi/v1/userTrades":
			_, _ = fmt.Fprintf(w, `[{"id":1,"symbol":"UNIUSDT","positionSide":"LONG","side":"BUY","qty":"400","price":"8.80","realizedPnl":"0","commission":"1.56","commissionAsset":"USDT","marginAsset":"USDT","time":%d},{"id":2,"symbol":"UNIUSDT","positionSide":"LONG","side":"SELL","qty":"49","price":"8.92","realizedPnl":"5.73","commission":"0.52","commissionAsset":"USDT","marginAsset":"USDT","time":%d}]`, now.Add(-2*time.Minute).UnixMilli(), now.Add(-time.Minute).UnixMilli())
		case "/fapi/v1/income":
			_, _ = w.Write([]byte(`[]`))
		default:
			http.Error(w, "unexpected path", http.StatusNotFound)
		}
	}))
	defer server.Close()

	cli := &Client{base: server.URL, hc: server.Client()}
	pos := &PositionRisk{Symbol: "UNIUSDT", PositionSide: "LONG", PositionAmt: "351"}
	pnl := passivePositionPnlForCycle(cli, pos, now)
	if !pnl.Known || math.Abs(pnl.RealizedNet-3.65) > 1e-9 {
		t.Fatalf("expected 5.73 - 1.56 - 0.52 = 3.65, got %+v", pnl)
	}
}

func TestPassivePositionPnlRefusesIncompleteCycle(t *testing.T) {
	pos := &PositionRisk{Symbol: "UNIUSDT", PositionSide: "LONG", PositionAmt: "351"}
	trades := []FuturesUserTrade{{ID: 1, Symbol: "UNIUSDT", PositionSide: "LONG", Side: "SELL", Qty: "10", Time: time.Now().UnixMilli()}}
	if _, complete, _ := currentPositionCycleTrades(pos, trades); complete {
		t.Fatal("a position whose opening trade predates the query window must not receive a guessed realized PNL")
	}
}

func TestPassiveRowsShowKnownPnlWithoutStartingStrategy(t *testing.T) {
	rows := buildPassivePositionRowsWithPnl([]PositionRisk{{
		Symbol: "UNIUSDT", PositionSide: "LONG", PositionAmt: "351", EntryPrice: "8.8084", MarkPrice: "8.9013", UnRealizedProfit: "32.6342", Leverage: "20",
	}}, map[string]PassivePositionPnl{
		sideKey("UNIUSDT", 1): {Known: true, RealizedNet: 3.65},
	})
	if len(rows) != 1 || rows[0].RealizedPnl != "+3.6500 USDT" || rows[0].NetPnl != "+36.2842 USDT" {
		t.Fatalf("passive row did not show per-side realized and net PNL: %#v", rows)
	}
	if rows[0].Status != "策略未启动" {
		t.Fatalf("passive PNL display must not enable strategy: %#v", rows[0])
	}
}
