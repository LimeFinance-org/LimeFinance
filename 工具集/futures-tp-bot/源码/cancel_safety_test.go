package main

import (
	"context"
	"fmt"
	"io"
	"math"
	"net/http"
	"strings"
	"testing"
	"time"
)

type cancelSafetyTransport func(*http.Request) (*http.Response, error)

func (f cancelSafetyTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
func cancelSafetyResponse(body string) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusOK, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(body))}, nil
}

func cancelSafetyFixture() (*Engine, *SymState, ManualHedgeOrder) {
	e := dynamicTestEngine(manualGridReplenishHedge)
	st := &SymState{Symbol: "TESTUSDT", Enabled: true, Side: 1, Hedge: &ManualHedgeState{LeaderSide: 1, LongQty: 1, LongEntry: 100,
		LongLevels: []ManualGridLevel{{Price: 101, ClosePrice: 101, ReplenishPrice: 99, DynamicStep: 1, Qty: 1, Role: "close", OrderID: 77, ClientOrderID: "mhedgegrid-cancel"}}}}
	return e, st, ManualHedgeOrder{OrderID: 77, ClientID: "mhedgegrid-cancel"}
}

func TestCancelSafetyHedgeIntentIsDurableBeforeTimeout(t *testing.T) {
	for _, clientOnly := range []bool{false, true} {
		t.Run(fmt.Sprint(clientOnly), func(t *testing.T) {
			e, st, item := cancelSafetyFixture()
			if clientOnly {
				item.OrderID = 0
				st.Hedge.LongLevels[0].OrderID = 0
			}
			deletes, gets := 0, 0
			e.cli = &Client{base: "https://cancel-test.invalid", hc: &http.Client{Transport: cancelSafetyTransport(func(r *http.Request) (*http.Response, error) {
				switch r.Method {
				case http.MethodDelete:
					deletes++
					saved := LoadSavedState(false).Symbols["TESTUSDT"]
					if saved == nil || saved.Hedge == nil || len(saved.Hedge.ProgramCancelOrders) != 1 || !saved.Hedge.ProgramCancelOrders[0].CancelUncertain || !saved.Hedge.LongLevels[0].ProgramCancelPending {
						t.Error("DELETE started before its cancellation intent was persisted")
					}
					// 交易所已执行，但客户端收到真正的超时错误。
					return nil, context.DeadlineExceeded
				case http.MethodGet:
					gets++
					return cancelSafetyResponse(`{"orderId":77,"clientOrderId":"mhedgegrid-cancel","status":"CANCELED","origQty":"1","executedQty":"0"}`)
				default:
					t.Error("cancel recovery must not open or close positions")
					return nil, context.DeadlineExceeded
				}
			})}}
			if !e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{item}) || deletes != 1 || gets != 1 {
				t.Fatalf("timeout must query without duplicate DELETE: deletes=%d gets=%d note=%s", deletes, gets, st.Note)
			}
			if !manualHedgeProgramCancelPending(st, item) || st.Hedge.ProgramCancelOrders[0].CancelUncertain {
				t.Fatal("identity must remain but uncertainty must clear after confirmation")
			}
			progress, known := e.reconcileManualHedgeGridSide(st, 1, nil)
			if !known || !progress || st.Hedge.LongGridStopped || !st.Enabled {
				t.Fatalf("program cancellation stopped the grid: %+v", st)
			}
		})
	}
}

func TestCancelSafetyUnknownQuerySurvivesRestart(t *testing.T) {
	e, st, item := cancelSafetyFixture()
	deletes, gets, recovered := 0, 0, false
	e.cli = &Client{base: "https://cancel-test.invalid", hc: &http.Client{Transport: cancelSafetyTransport(func(r *http.Request) (*http.Response, error) {
		if r.Method == http.MethodDelete {
			deletes++
			return nil, context.DeadlineExceeded
		}
		gets++
		if !recovered {
			return nil, context.DeadlineExceeded
		}
		return cancelSafetyResponse(`{"orderId":77,"clientOrderId":"mhedgegrid-cancel","status":"CANCELED","origQty":"1","executedQty":"0"}`)
	})}}
	if e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{item}) {
		t.Fatal("unknown result must block cleanup/rebuild")
	}
	restored := dynamicTestEngine(manualGridReplenishHedge)
	restored.cli = e.cli
	restored.LoadState()
	st = restored.syms["TESTUSDT"]
	if st == nil || !st.Hedge.ProgramCancelOrders[0].CancelUncertain {
		t.Fatal("restart lost uncertain cancel")
	}
	// 活动订单快照为空不能清掉未确认标记。
	pruneManualHedgeProgramCancelOrders(st, []Order{})
	if len(st.Hedge.ProgramCancelOrders) != 1 {
		t.Fatal("empty snapshot erased uncertain intent")
	}
	recovered = true
	if !restored.resumeManualHedgeUncertainCancels(st) || deletes != 1 || gets != 2 {
		t.Fatalf("restart should GET before DELETE: deletes=%d gets=%d note=%s", deletes, gets, st.Note)
	}
	if progress, known := restored.reconcileManualHedgeGridSide(st, 1, nil); !known || !progress || st.Hedge.LongGridStopped {
		t.Fatal("restarted cancel was treated as manual")
	}
}

func TestCancelSafetyActiveOrderIsQueriedBeforeRetry(t *testing.T) {
	e, st, item := cancelSafetyFixture()
	sequence := []string{}
	e.cli = &Client{base: "https://cancel-test.invalid", hc: &http.Client{Transport: cancelSafetyTransport(func(r *http.Request) (*http.Response, error) {
		sequence = append(sequence, r.Method)
		if len(sequence) == 1 {
			return nil, context.DeadlineExceeded
		}
		if r.Method == http.MethodGet {
			return cancelSafetyResponse(`{"orderId":77,"status":"NEW"}`)
		}
		return cancelSafetyResponse(`{"orderId":77,"status":"CANCELED"}`)
	})}}
	if e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{item}) {
		t.Fatal("active order after timeout must remain uncertain")
	}
	st.Hedge.ProgramCancelOrders[0].CancelAttemptMS = time.Now().Add(-2 * time.Second).UnixMilli()
	if !e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{item}) {
		t.Fatalf("confirmed active order should permit retry: %s", st.Note)
	}
	if strings.Join(sequence, ",") != "DELETE,GET,GET,DELETE" {
		t.Fatalf("retry did not query first: %v", sequence)
	}
}

func TestCancelSafetySaveFailureBlocksBothModes(t *testing.T) {
	for _, hedge := range []bool{false, true} {
		t.Run(fmt.Sprint(hedge), func(t *testing.T) {
			e, st, item := cancelSafetyFixture()
			st.Entry = math.NaN() // 确定性模拟状态无法保存，不改真实文件权限。
			deletes := 0
			e.cli = &Client{base: "https://cancel-test.invalid", hc: &http.Client{Transport: cancelSafetyTransport(func(r *http.Request) (*http.Response, error) { deletes++; return cancelSafetyResponse(`{}`) })}}
			ok := false
			if hedge {
				ok = e.cancelManualHedgeOrderList(st, []ManualHedgeOrder{item})
			} else {
				st.Hedge = nil
				st.GridLevels = []ManualGridLevel{{OrderID: 77, ClientOrderID: "mgrid-cancel", Role: "close", Qty: 1, Price: 101}}
				ok = e.cancelManualGridOrders(st, nil)
			}
			if ok || deletes != 0 || !strings.Contains(st.Note, "保存失败") {
				t.Fatalf("save failure sent cancellation: ok=%v requests=%d note=%s", ok, deletes, st.Note)
			}
		})
	}
}

func TestCancelSafetyPartialFillIsNotReplenishedTwice(t *testing.T) {
	e, st, item := cancelSafetyFixture()
	st.Hedge.LongQty = 0
	level := &st.Hedge.LongLevels[0]
	level.Role, level.Price = "open", 99
	markManualHedgeProgramCancel(st, item)
	order := Order{OrderID: 77, ClientOrderID: item.ClientID, Status: "CANCELED", OrigQty: "1", ExecutedQty: "0.8", Price: "99", AvgPrice: "99"}
	progress, known := e.reconcileManualHedgeGridSide(st, 1, []Order{order})
	levels := st.Hedge.LongLevels
	if !known || !progress || len(levels) != 2 || levels[0].Role != "close" || levels[0].Price != 100 || math.Abs(levels[0].Qty-0.8) > 1e-9 || levels[1].Role != "open" || levels[1].Price != 99 || math.Abs(levels[1].Qty-0.2) > 1e-9 || math.Abs(st.Hedge.LongQty-0.8) > 1e-9 || st.Hedge.LongGridStopped {
		t.Fatalf("cancel partial fill lost or duplicated quantity: levels=%+v qty=%v note=%s", levels, st.Hedge.LongQty, st.Note)
	}
}

func TestCancelSafetyWithoutMarkerStillStopsManualSide(t *testing.T) {
	e, st, item := cancelSafetyFixture()
	e.cli = &Client{base: "https://cancel-test.invalid", hc: &http.Client{Transport: cancelSafetyTransport(func(r *http.Request) (*http.Response, error) { return cancelSafetyResponse(`{"status":"CANCELED"}`) })}}
	order := Order{OrderID: 77, ClientOrderID: item.ClientID, Status: "CANCELED", OrigQty: "1", ExecutedQty: "0"}
	_, known := e.reconcileManualHedgeGridSide(st, 1, []Order{order})
	if !known || !st.Hedge.LongGridStopped || st.Hedge.ShortGridStopped {
		t.Fatal("actual manual cancellation must still stop only that side")
	}
}
