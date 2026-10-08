package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestCancelAlgoOrderIsScopedToOneID(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/algoOrder" {
			t.Fatalf("unexpected path: %s", r.URL.Path)
		}
		if got := r.URL.Query().Get("symbol"); got != "BTCUSDT" {
			t.Fatalf("unexpected symbol: %s", got)
		}
		if got := r.URL.Query().Get("algoId"); got != "42" {
			t.Fatalf("unexpected algo id: %s", got)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"complete":true,"code":"200","msg":"success"}`))
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base = server.URL
	client.hc = server.Client()
	if err := client.CancelAlgoOrder("BTCUSDT", 42); err != nil {
		t.Fatalf("CancelAlgoOrder failed: %v", err)
	}
}

func TestGetAlgoOrderRejectsJSONErrorCode(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/fapi/v1/algoOrder" {
			t.Fatalf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"code":-2011,"msg":"Unknown order sent."}`))
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base = server.URL
	client.hc = server.Client()
	_, err := client.GetAlgoOrder("BTCUSDT", 42)
	if apiErr, ok := err.(*APIError); !ok || apiErr.Code != -2011 {
		t.Fatalf("expected JSON API error -2011, got %v", err)
	}
}

func TestPlaceAlgoTrailingUsesCurrentActivatePrice(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/algoOrder" {
			t.Fatalf("unexpected path: %s", r.URL.Path)
		}
		q := r.URL.Query()
		if got := q.Get("activatePrice"); got != "101.25" {
			t.Fatalf("unexpected activatePrice: %s", got)
		}
		if got := q.Get("activateprice"); got != "" {
			t.Fatalf("legacy lowercase activateprice must not be sent: %s", got)
		}
		if got := q.Get("algoType"); got != "CONDITIONAL" {
			t.Fatalf("unexpected algoType: %s", got)
		}
		if got := q.Get("type"); got != "TRAILING_STOP_MARKET" {
			t.Fatalf("unexpected type: %s", got)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"algoId":123,"clientAlgoId":"tsTp-test","algoStatus":"NEW"}`))
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base = server.URL
	client.hc = server.Client()
	if _, err := client.PlaceAlgoTrailing("BTCUSDT", "SELL", "BOTH", "0.01", "101.25", "0.5"); err != nil {
		t.Fatalf("PlaceAlgoTrailing failed: %v", err)
	}
}

func TestPlaceRoundtripTrailingUsesAlgoEndpoint(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/fapi/v1/algoOrder" {
			t.Fatalf("roundtrip TP must use Algo endpoint, got: %s", r.URL.Path)
		}
		q := r.URL.Query()
		if got := q.Get("clientAlgoId"); len(got) < 4 || got[:4] != "tptg" {
			t.Fatalf("unexpected roundtrip clientAlgoId: %s", got)
		}
		if got := q.Get("positionSide"); got != "LONG" {
			t.Fatalf("unexpected hedge position side: %s", got)
		}
		if got := q.Get("reduceOnly"); got != "" {
			t.Fatalf("reduceOnly must not be sent in hedge mode: %s", got)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"algoId":456,"clientAlgoId":"tptg-test","algoType":"CONDITIONAL","orderType":"TRAILING_STOP_MARKET","symbol":"LSKUSDT","side":"SELL","positionSide":"LONG","quantity":"4376","algoStatus":"NEW","activatePrice":"0.6236","callbackRate":"0.5"}`))
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base = server.URL
	client.hc = server.Client()
	o, err := client.PlaceTrailingTP("LSKUSDT", "SELL", "4376", "0.6236", "0.5", true, "LONG")
	if err != nil {
		t.Fatalf("PlaceTrailingTP failed: %v", err)
	}
	if o.OrderID != 456 || o.ClientOrderID != "tptg-test" || o.Type != "TRAILING_STOP_MARKET" {
		t.Fatalf("unexpected converted order: %+v", o)
	}
}

func TestPlaceLimitUsesGTCOpeningOrder(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/fapi/v1/order" {
			t.Fatalf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		q := r.URL.Query()
		if q.Get("type") != "LIMIT" || q.Get("timeInForce") != "GTC" || q.Get("side") != "BUY" {
			t.Fatalf("unexpected limit params: %v", q)
		}
		if q.Get("positionSide") != "LONG" || q.Get("reduceOnly") != "" {
			t.Fatalf("unexpected hedge opening params: %v", q)
		}
		if len(q.Get("newClientOrderId")) < 4 || q.Get("newClientOrderId")[:4] != "rtRe" {
			t.Fatalf("unexpected reentry client id: %s", q.Get("newClientOrderId"))
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"orderId":789,"clientOrderId":"rtRe-test","status":"NEW","type":"LIMIT"}`))
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base = server.URL
	client.hc = server.Client()
	o, err := client.PlaceLimit("BTCUSDT", "BUY", "1", "100", true, "LONG")
	if err != nil {
		t.Fatalf("PlaceLimit failed: %v", err)
	}
	if o.OrderID != 789 || o.Type != "LIMIT" {
		t.Fatalf("unexpected limit order: %+v", o)
	}
}

func TestReconcileAlgoCacheOnlyAdoptsOwnedOrders(t *testing.T) {
	cfg := DefaultConfig()
	engine := NewTSEngine(nil, cfg, nil, nil)
	position := &TSPosition{Symbol: "BTCUSDT", PositionSide: "BOTH", Side: 1, Amt: 0.01, Entry: 100}
	orders := []AlgoOrder{
		{AlgoID: 1, ClientAlgoID: "manual", OrderType: "TRAILING_STOP_MARKET", Side: "SELL", PositionSide: "BOTH", AlgoStatus: "NEW"},
		{AlgoID: 2, ClientAlgoID: "tsTp123", OrderType: "TRAILING_STOP_MARKET", Side: "SELL", PositionSide: "BOTH", AlgoStatus: "NEW", ActivatePrice: "100.5", CallbackRate: "0.1"},
		{AlgoID: 3, ClientAlgoID: "tsSl123", OrderType: "STOP_MARKET", Side: "SELL", PositionSide: "BOTH", AlgoStatus: "NEW", TriggerPrice: "99"},
	}
	engine.reconcileAlgoCache(position, tsKey(position.Symbol, position.PositionSide), orders)
	c := engine.cache[tsKey(position.Symbol, position.PositionSide)]
	if c == nil || c.TrailingAlgoID != 2 || c.StopAlgoID != 3 {
		t.Fatalf("unexpected cache: %+v", c)
	}
}
