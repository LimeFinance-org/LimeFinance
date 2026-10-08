package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestGridSimulationHonorsSixFillCap(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, MaxFills: 6, OrderMode: "quote", OrderValue: 20, OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 30}
	c := &gridCycle{Base: 100, LongEntry: 100, ShortEntry: 100, LongQty: 0.2, ShortQty: 0.2, Fills: 2}
	from := 100.0
	for _, price := range []float64{99.5, 99, 98.5, 98} {
		simSegment(c, from, price, cfg)
		from = price
	}
	if c.Fills != 6 {
		t.Fatalf("expected six total fills, got %d", c.Fills)
	}
	if c.LongAdds != 4 || c.ShortAdds != 0 {
		t.Fatalf("unexpected side additions: long=%d short=%d", c.LongAdds, c.ShortAdds)
	}
	simSegment(c, 90, 120, cfg)
	if c.Fills != 6 {
		t.Fatalf("fill cap was exceeded after direction change: %d", c.Fills)
	}
}

func TestGridTrendModeHonorsTenAggregateFillCap(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, MaxFills: 10, AddMode: "trend", OrderMode: "quote", OrderValue: 20, OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 30}
	c := &gridCycle{Base: 100, LongEntry: 100, ShortEntry: 100, LongQty: 0.2, ShortQty: 0.2, Fills: 2}
	from := 100.0
	for _, price := range []float64{100.5, 101, 101.5, 102, 102.5, 103, 103.5, 104} {
		simSegment(c, from, price, cfg)
		from = price
	}
	if c.Fills != 10 || c.LongAdds != 8 || c.ShortAdds != 0 {
		t.Fatalf("unexpected trend fills: total=%d longAdds=%d shortAdds=%d", c.Fills, c.LongAdds, c.ShortAdds)
	}
	simSegment(c, 104.5, 95, cfg)
	if c.Fills != 10 {
		t.Fatalf("ten-fill cap was exceeded after direction change: %d", c.Fills)
	}
}

func TestGridProfitCheckFreezesFurtherAdds(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, MaxFills: 6, OrderMode: "quote", OrderValue: 20, OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 30}
	c := &gridCycle{Base: 100, InitialNotional: 40, LongEntry: 100, ShortEntry: 100, LongQty: 0.2, ShortQty: 0.2, Fills: 2}
	from := 100.0
	for _, price := range []float64{99.5, 99} {
		simSegment(c, from, price, cfg)
		from = price
	}
	if c.Fills != 4 {
		t.Fatalf("expected two additions after a 1.4%% move, got %d", c.Fills)
	}
	simSegment(c, 99, 98.5, cfg)
	simSegment(c, 98.5, 98, cfg)
	if c.Fills != 6 {
		t.Fatalf("expected the sixth aggregate fill, got %d", c.Fills)
	}
	if reason := simExit(c, 97.9, cfg, 1); reason != "" {
		t.Fatalf("sixth-fill check should wait for profit or protection, got %q", reason)
	}
	if !c.AddsFrozen || !c.ProfitCheckReached {
		t.Fatal("sixth-fill profit check did not freeze further additions")
	}
	simSegment(c, 96, 110, cfg)
	if c.Fills != 6 {
		t.Fatalf("fills increased after profit-check freeze: %d", c.Fills)
	}
}

func TestGridProfitCheckClosesAfterSixFillsTurnPositive(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 0.05, MaxLossPct: 50, MaxFills: 6, OrderMode: "quote", OrderValue: 20, OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 30}
	c := &gridCycle{Base: 100, InitialNotional: 40, LongEntry: 100, ShortEntry: 100, LongQty: 0.2, ShortQty: 0.2, Fills: 2}
	from := 100.0
	for _, price := range []float64{99.5, 99, 98.5, 98} {
		simSegment(c, from, price, cfg)
		from = price
	}
	_ = simExit(c, 98.0, cfg, 1)
	if c.Fills != 6 || !c.ProfitCheckReached || c.ProfitCheckPositive {
		t.Fatalf("expected a negative six-fill check before reversal: fills=%d checked=%v positive=%v", c.Fills, c.ProfitCheckReached, c.ProfitCheckPositive)
	}
	if reason := simExit(c, 100, cfg, 1); reason != gridCloseTarget {
		t.Fatalf("expected both sides to close after reversal becomes net positive, got %q", reason)
	}
}

func TestGridTrendBacktestUsesObservedPriceForLateLimitFill(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, MaxFills: 3, AddMode: "trend", OrderMode: "quantity", OrderValue: 1, OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 30}
	c := &gridCycle{Base: 100, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	simSegment(c, 100, 105, cfg)
	if c.Fills != 3 {
		t.Fatalf("expected one aggregate trend addition, got %d", c.Fills)
	}
	if c.LongEntry <= 100.5 {
		t.Fatalf("trend addition used stale trigger level instead of observed price: entry=%v", c.LongEntry)
	}
}

func TestGridReversalEntryRejectsStrongDirectionalWindow(t *testing.T) {
	if gridEntryAllowedMetrics(100, 103, 3, "reversal", 0, 2, 0.5) {
		t.Fatal("strong directional window should be rejected by reversal efficiency cap")
	}
	if !gridEntryAllowedMetrics(100, 100.5, 2, "reversal", 0, 2, 0.5) {
		t.Fatal("low-efficiency window should pass reversal efficiency cap")
	}
}

func TestGridEntryPathFilterRejectsDeadWindow(t *testing.T) {
	if gridEntryAllowedMetricsWithPath(100, 100.2, 0.2, "reversal", 0, 1, 0.8, 0.5) {
		t.Fatal("a window whose total movement is below the configured hurdle should be rejected")
	}
	if !gridEntryAllowedMetricsWithPath(100, 100.2, 1.0, "reversal", 0, 1, 0.8, 0.5) {
		t.Fatal("a sufficiently active low-efficiency window should pass the path filter")
	}
}

func TestGridEntryPathFilterHonorsUpperBound(t *testing.T) {
	if !gridEntryAllowedMetricsWithPathRange(100, 100.2, 5, "reversal", 0, 1, 0.8, 1, 5) {
		t.Fatal("a path inside the configured lower and upper bounds should pass")
	}
	if gridEntryAllowedMetricsWithPathRange(100, 100.2, 5.01, "reversal", 0, 1, 0.8, 1, 5) {
		t.Fatal("a path above the configured upper bound should be rejected")
	}
	if !gridEntryAllowedMetricsWithPathRange(100, 100.2, 5.01, "reversal", 0, 1, 0.8, 0, 0) {
		t.Fatal("zero lower and upper bounds should disable path bounds")
	}
}

func TestGridEntryTurnCountAndMinimumFilter(t *testing.T) {
	history := []Kline{
		{Close: 100},
		{Close: 101},
		{Close: 100},
		{Close: 102},
		{Close: 101},
	}
	if got := gridEntryTurnCount(history, 101); got != 3 {
		t.Fatalf("expected three direction turns, got %d", got)
	}
	if got := gridEntryTurnCount(history, 102); got != 4 {
		t.Fatalf("expected the current price move to count as a fourth turn, got %d", got)
	}
	bars := append(append([]Kline(nil), history...), Kline{Open: 101, Close: 101, High: 102, Low: 100})
	cfg := gridSimConfig{EntryLookbackMin: 5, EntryMinTurns: 3, AddMode: "rebalance"}
	if !gridEntryAllowedAtWithPath(bars, 5, cfg, 0) {
		t.Fatal("a window meeting the minimum turn count should pass")
	}
	cfg.EntryMinTurns = 4
	if gridEntryAllowedAtWithPath(bars, 5, cfg, 0) {
		t.Fatal("a window below the minimum turn count should be rejected")
	}
}

func TestGridEntrySnapshotMatchesDirectCalculation(t *testing.T) {
	bars := []Kline{
		{Open: 100, High: 101, Low: 99, Close: 100.5},
		{Open: 100.5, High: 102, Low: 100, Close: 101.5},
		{Open: 101.5, High: 102, Low: 100, Close: 100.5},
		{Open: 100.5, High: 101, Low: 99, Close: 99.5},
		{Open: 99.5, High: 101, Low: 99, Close: 100.5},
		{Open: 100.5, High: 102, Low: 100, Close: 101},
		{Open: 101, High: 103, Low: 100, Close: 102},
		{Open: 102, High: 103, Low: 100.5, Close: 101},
	}
	direct := gridSimConfig{EntryLookbackMin: 4, AddMode: "rebalance", EntryMinMovePct: 0, EntryMaxMovePct: 10, EntryEfficiency: 0, EntryMinPathPct: 0.1, EntryMaxPathPct: 20, EntryEdgeMinPct: 0, EntryEdgeMaxPct: 0, EntryMinTurns: 1}
	cached := direct
	cached.EntryCache = buildGridEntrySnapshots(bars, direct.EntryLookbackMin)
	for i := direct.EntryLookbackMin; i < len(bars); i++ {
		want := gridEntryAllowedAtWithPath(bars, i, direct, direct.EntryMinPathPct)
		got := gridEntryAllowedAtWithPath(bars, i, cached, cached.EntryMinPathPct)
		if got != want {
			t.Fatalf("cached entry decision differs at bar %d: direct=%v cached=%v", i, want, got)
		}
	}
}

func TestGridEntryRangeEdgeFilterUsesOnlyPriorRange(t *testing.T) {
	history := []Kline{
		{High: 110, Low: 90},
		{High: 108, Low: 92},
	}
	if !gridEntryRangeEdgeAllowed(history, 91, 10) {
		t.Fatal("a price near the lower edge of the prior range should pass")
	}
	if gridEntryRangeEdgeAllowed(history, 100, 10) {
		t.Fatal("a price in the middle of the prior range should be rejected")
	}
	if gridEntryRangeEdgeAllowed(history, 111, 10) {
		t.Fatal("a breakout above the prior range should be rejected")
	}
	if !gridEntryRangeEdgeAllowed(history, 100, 0) {
		t.Fatal("zero edge threshold should disable the filter")
	}
}

func TestGridEntryRangeEdgeFilterHonorsMinimumDistance(t *testing.T) {
	history := []Kline{{High: 110, Low: 90}, {High: 108, Low: 92}}
	if !gridEntryRangeAllowed(history, 100, 10, 0) {
		t.Fatal("a price in the middle of the prior range should pass the minimum edge distance")
	}
	if gridEntryRangeAllowed(history, 91, 10, 0) {
		t.Fatal("a price too close to the lower edge should be rejected")
	}
	if gridEntryRangeAllowed(history, 109, 10, 0) {
		t.Fatal("a price too close to the upper edge should be rejected")
	}
	if !gridEntryRangeAllowed(history, 100, 10, 50) {
		t.Fatal("a price satisfying both edge bounds should pass")
	}
	if gridEntryRangeAllowed(history, 100, 10, 40) {
		t.Fatal("a price beyond the maximum edge distance should be rejected")
	}
}

func TestGridSideRatioCapsDirectionalAdds(t *testing.T) {
	if !gridSideRatioAllowed(1, 1, 4, true, 6) {
		t.Fatal("a long side within the ratio cap should be allowed")
	}
	if gridSideRatioAllowed(1, 1, 6, true, 6) {
		t.Fatal("a long side exceeding the ratio cap should be rejected")
	}
	if gridSideRatioAllowed(1, 0, 1, true, 6) {
		t.Fatal("adding with a missing hedge side should be rejected")
	}
}

func TestGridSimulationFreezesAtSideRatio(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, MaxFills: 10, AddMode: "trend", OrderMode: "quantity", OrderValue: 1, MaxSideRatio: 6}
	c := &gridCycle{Base: 100, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	from := 100.0
	for _, price := range []float64{100.5, 101, 101.5, 102, 102.5, 103} {
		simSegment(c, from, price, cfg)
		from = price
	}
	if c.LongQty > 6*c.ShortQty+1e-9 {
		t.Fatalf("long side exceeded ratio cap: long=%v short=%v", c.LongQty, c.ShortQty)
	}
	if !c.AddsFrozen {
		t.Fatal("side ratio cap should freeze further additions")
	}
	fills := c.Fills
	simSegment(c, 110, 120, cfg)
	if c.Fills != fills {
		t.Fatalf("fills increased after side ratio freeze: before=%d after=%d", fills, c.Fills)
	}
}

func TestGridSimulationDoesNotSkipPreferredBoundaryOnLargeJump(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, PreferredFills: 6, MaxFills: 10, AddMode: "trend", OrderMode: "quantity", OrderValue: 1}
	c := &gridCycle{Base: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	simSegment(c, 100, 110, cfg)
	if c.Fills != 3 {
		t.Fatalf("a large one-minute jump must add only one aggregate fill, got %d", c.Fills)
	}
	if c.PreferredCheckReached {
		t.Fatal("preferred boundary must not be marked before the sixth aggregate fill")
	}
}

func TestGridRebalanceMovesBothSidesAndBooksRealizedPnl(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 1, TargetPct: 10, MaxLossPct: 50, PreferredFills: 6, MaxFills: 10, AddMode: "rebalance", OrderMode: "quantity", OrderValue: 1, RebalanceFraction: 0.25, OpenFeePct: 0, CloseFeePct: 0, MaxSideRatio: 6}
	c := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	if !applyGridRebalancePair(c, true, 99, 99, 99, 0.25, cfg.OpenFeePct, cfg.CloseFeePct) {
		t.Fatal("downward rebalance pair should be applied")
	}
	if c.Fills != 4 || c.LongQty != 1.25 || c.ShortQty != 0.75 {
		t.Fatalf("downward rebalance did not adjust both sides: fills=%d long=%v short=%v", c.Fills, c.LongQty, c.ShortQty)
	}
	if c.RealizedPnl <= 0 {
		t.Fatalf("short reduction should book positive realized pnl, got %v", c.RealizedPnl)
	}
	if !applyGridRebalancePair(c, false, 100.5, 100.5, 100.5, 0.25, cfg.OpenFeePct, cfg.CloseFeePct) {
		t.Fatal("upward rebalance pair should be applied")
	}
	if c.Fills != 6 || c.LongQty != 1 || c.ShortQty != 1 {
		t.Fatalf("upward rebalance did not restore both sides: fills=%d long=%v short=%v", c.Fills, c.LongQty, c.ShortQty)
	}
	if c.RealizedPnl <= 0 {
		t.Fatalf("cumulative realized pnl should remain available after the direction changes: got %v", c.RealizedPnl)
	}
}

func TestGridRebalancePairIsAtomicWhenSecondLegCannotApply(t *testing.T) {
	c := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	before := *c
	if applyGridRebalancePair(c, true, 99, 99, 0, 0.2, 0, 0) {
		t.Fatal("a pair with an invalid second leg must fail")
	}
	if *c != before {
		t.Fatalf("failed pair partially mutated the cycle: before=%+v after=%+v", before, *c)
	}
}

func TestGridRebalanceStopsAtAggregateFillLimit(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, PreferredFills: 6, MaxFills: 6, AddMode: "rebalance", OrderMode: "quantity", OrderValue: 1, RebalanceFraction: 0.1, OpenFeePct: 0.1, CloseFeePct: 0.1, MaxSideRatio: 100}
	c := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	// 每个价格段只允许一组配对成交；两次轮询/重挂后才到第6单。
	simRebalanceSegment(c, 100, 99.4, cfg)
	simRebalanceSegment(c, 99.4, 98.8, cfg)
	if c.Fills != 6 {
		t.Fatalf("rebalance exceeded preferred aggregate limit: got %d", c.Fills)
	}
	if !c.ProfitCheckReached || !c.AddsFrozen {
		t.Fatal("rebalance did not freeze at the hard aggregate limit")
	}
	simRebalanceSegment(c, 95, 110, cfg)
	if c.Fills != 6 {
		t.Fatalf("rebalance added after hard aggregate limit: got %d", c.Fills)
	}
}

func TestGridRebalanceStopsImmediatelyWhenNetPositive(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 1, TargetPct: 10, MaxLossPct: 50, PreferredFills: 6, MaxFills: 10, AddMode: "rebalance", OrderMode: "quantity", OrderValue: 1, RebalanceFraction: 0.25, OpenFeePct: 0, CloseFeePct: 0, MaxSideRatio: 6}
	c := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2}
	if !applyGridRebalancePair(c, true, 99, 99, 99, 0.25, cfg.OpenFeePct, cfg.CloseFeePct) {
		t.Fatal("downward rebalance pair should be applied")
	}
	simRebalanceSegment(c, 99, 100.5, cfg)
	if c.Fills != 6 || !c.AddsFrozen {
		t.Fatalf("positive rebalance should freeze immediately after the profitable pair: fills=%d frozen=%v", c.Fills, c.AddsFrozen)
	}
	if reason := simExit(c, 100.5, cfg, 1); reason != gridCloseTarget {
		t.Fatalf("positive rebalance should close immediately, got %q", reason)
	}
}

func TestGridStrictPreferredBoundaryStopsNewExposureAtSixFills(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 1, TargetPct: 10, MaxLossPct: 50, PreferredFills: 6, MaxFills: 10, RequireProfitByPreferred: true, AddMode: "rebalance", OrderMode: "quantity", OrderValue: 1, RebalanceFraction: 0.25, OpenFeePct: 0.1, CloseFeePct: 0.1, MaxSideRatio: 6}
	c := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2, lastRebalanceBar: -1}
	simRebalanceSegment(c, 100, 99, cfg)
	cfg.RebalanceBarID = 1
	simRebalanceSegment(c, 99, 98, cfg)
	if c.Fills != 6 {
		t.Fatalf("strict preferred boundary should stop after six aggregate fills, got %d", c.Fills)
	}
	if !c.PreferredCheckReached || c.PreferredCheckPositive || !c.AddsFrozen {
		t.Fatalf("strict six-fill state is wrong: reached=%v positive=%v frozen=%v", c.PreferredCheckReached, c.PreferredCheckPositive, c.AddsFrozen)
	}
	before := c.Fills
	simRebalanceSegment(c, 98, 95, cfg)
	if c.Fills != before {
		t.Fatalf("strict preferred boundary allowed additional exposure: before=%d after=%d", before, c.Fills)
	}
}

func TestGridAdditionLimitCanBeRelaxedExplicitly(t *testing.T) {
	strict := gridSimConfig{PreferredFills: 6, MaxFills: 10, RequireProfitByPreferred: true}
	if got := gridAdditionLimit(strict); got != 6 {
		t.Fatalf("strict preferred boundary should limit additions to six fills, got %d", got)
	}
	legacy := strict
	legacy.RequireProfitByPreferred = false
	if got := gridAdditionLimit(legacy); got != 10 {
		t.Fatalf("explicitly relaxed boundary should use hard cap, got %d", got)
	}
}

func TestGridLivePreferredBoundaryFreezesUnprofitableCycle(t *testing.T) {
	engine := &GridEngine{cfg: &Config{GridSymbol: "LTCUSDT", GridPreferredFills: 6, GridMaxFills: 10, GridRequireProfitByPreferred: true}, logf: func(string, ...interface{}) {}}
	c := &gridCycle{Fills: 6}
	engine.checkPreferredBoundary(c, -1)
	if !c.PreferredCheckReached || c.PreferredCheckPositive || !c.AddsFrozen {
		t.Fatalf("live strict preferred boundary did not freeze: reached=%v positive=%v frozen=%v", c.PreferredCheckReached, c.PreferredCheckPositive, c.AddsFrozen)
	}
}

func TestGridFrozenCycleCancelsStillPendingOrders(t *testing.T) {
	var mu sync.Mutex
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodDelete {
			t.Fatalf("frozen cycle should only cancel pending orders, got %s %s", r.Method, r.URL.String())
		}
		mu.Lock()
		deleteCount++
		mu.Unlock()
		_, _ = w.Write([]byte(`{}`))
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 100,
		cfg:   &Config{GridLive: true, GridSymbol: "LTCUSDT", GridPairTargetPct: 10, GridMaxLossPct: 50, GridCycleTimeoutMin: 30, GridPreferredFills: 6, GridMaxFills: 10},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2, AddsFrozen: true, StartedAt: time.Now().UnixMilli()}
	engine.cycle = cycle
	engine.rebalancePending = &gridRebalancePair{Orders: []*gridPendingOrder{
		{OrderID: 1, Kind: "addLong", Qty: 0.25, Price: 99},
		{OrderID: 2, Kind: "reduceShort", Qty: 0.25, Price: 99},
	}}

	if err := engine.moveRebalanceCycle(100, 100, time.Now().UnixMilli()); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	deletes := deleteCount
	mu.Unlock()
	if deletes != 2 || engine.rebalancePending != nil {
		t.Fatalf("frozen cycle left pending orders: deletes=%d pending=%v", deletes, engine.rebalancePending)
	}
}

func TestGridRebalanceCapsPairsPerOneMinuteBar(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 1, TargetPct: 10, MaxLossPct: 50, MaxFills: 10, AddMode: "rebalance", OrderMode: "quantity", OrderValue: 1, RebalanceFraction: 0.25, MaxRebalancesPerBar: 1, RebalanceBarID: 7}
	c := &gridCycle{Base: 100, Anchor: 100, InitialNotional: 200, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, Fills: 2, lastRebalanceBar: -1}
	simSegment(c, 100, 102, cfg)
	if c.Fills != 4 {
		t.Fatalf("expected the first intrabar pair to fill, got %d aggregate fills", c.Fills)
	}
	simSegment(c, 102, 98, cfg)
	if c.Fills != 4 {
		t.Fatalf("a second pair in the same 1m bar must be rejected, got %d aggregate fills", c.Fills)
	}
	cfg.RebalanceBarID = 8
	simSegment(c, 102, 98, cfg)
	if c.Fills != 6 {
		t.Fatalf("a new 1m bar should allow the next pair, got %d aggregate fills", c.Fills)
	}
}

func TestGridRebalanceProtectsTheRemainingHedge(t *testing.T) {
	if gridRebalanceAllowed(1, 0.2, 0.2, true, 6) {
		t.Fatal("rebalance must not remove the entire hedge side")
	}
	if gridRebalanceAllowed(1, 1, 1, true, 6) {
		t.Fatal("rebalance must not reduce the opposite side to zero")
	}
	if gridRebalanceAllowed(1, 1, 1, true, 1.5) {
		t.Fatal("rebalance must honor the maximum side ratio")
	}
	if !gridRebalanceAllowed(1, 1, 0.25, true, 6) || !gridRebalanceAllowed(1, 1, 0.25, false, 6) {
		t.Fatal("balanced paired adjustment should be allowed")
	}
}

func TestGridNetIncludesRealizedPnlFromPriorRebalances(t *testing.T) {
	cfg := gridSimConfig{CloseFeePct: 0.1}
	c := &gridCycle{LongQty: 1, ShortQty: 0.75, LongEntry: 100, ShortEntry: 100, RealizedPnl: 0.2, Fees: 0}
	if got := simNet(c, 100, cfg, false); got <= 0 {
		t.Fatalf("realized pnl should be included in current net pnl, got %v", got)
	}
	e := &GridEngine{cfg: &Config{GridCloseFeePct: 0.1}}
	if got := e.netPnl(c, 100, false); got <= 0 {
		t.Fatalf("live net pnl should include realized pnl, got %v", got)
	}
}

func TestGridDisplayedNetPnlIncludesCloseFee(t *testing.T) {
	cfg := &Config{GridOpenFeePct: 0.1, GridCloseFeePct: 0.1}
	e := &GridEngine{cfg: cfg}
	c := &gridCycle{LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100, Fees: 0}
	withoutCloseFee := e.netPnl(c, 100, false)
	withCloseFee := e.netPnl(c, 100, true)
	if withoutCloseFee != 0 {
		t.Fatalf("same-price hedge should have no gross pnl, got %v", withoutCloseFee)
	}
	if withCloseFee >= 0 {
		t.Fatalf("displayed close-now net pnl must include close fee, got %v", withCloseFee)
	}
}

func TestGridCloseCycleCapturesPreCloseNet(t *testing.T) {
	var logs []string
	e := &GridEngine{
		cfg:  &Config{GridLive: false, GridOpenFeePct: 0.1, GridCloseFeePct: 0.1, GridCooldownSecs: 0},
		logf: func(format string, args ...interface{}) { logs = append(logs, fmt.Sprintf(format, args...)) },
	}
	c := &gridCycle{LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100, RealizedPnl: 1}
	if err := e.closeCycle(c, 100, gridCloseTarget); err != nil {
		t.Fatal(err)
	}
	if len(logs) != 1 || !strings.Contains(logs[0], "净收益 0.8000 USDT") {
		t.Fatalf("close log should include the pre-close net pnl, logs=%v", logs)
	}
}

func TestGridLossCooldownOnlyAppliesAfterRiskExit(t *testing.T) {
	if got := gridCooldownSeconds(gridCloseTarget, 10, 600); got != 10 {
		t.Fatalf("profitable cycle should use normal cooldown, got %d", got)
	}
	for _, reason := range []gridCloseReason{gridCloseStop, gridCloseTimeout} {
		if got := gridCooldownSeconds(reason, 10, 600); got != 600 {
			t.Fatalf("%s should use loss cooldown, got %d", reason, got)
		}
	}
}

func TestGridLossRearmCountsDistinctBars(t *testing.T) {
	required, observed, last := gridLossRearmStep(true, 0, 3, -1, 100, false)
	if !required || observed != 1 || last != 100 {
		t.Fatalf("first invalid bar was not counted: required=%v observed=%d last=%d", required, observed, last)
	}
	required, observed, last = gridLossRearmStep(required, observed, 3, last, 100, false)
	if !required || observed != 1 || last != 100 {
		t.Fatalf("same bar was counted twice: required=%v observed=%d last=%d", required, observed, last)
	}
	required, observed, last = gridLossRearmStep(required, observed, 3, last, 101, false)
	if !required || observed != 2 || last != 101 {
		t.Fatalf("second invalid bar was not counted: required=%v observed=%d last=%d", required, observed, last)
	}
	required, observed, last = gridLossRearmStep(required, observed, 3, last, 102, true)
	if !required || observed != 0 || last != 102 {
		t.Fatalf("valid bar should reset the consecutive count: required=%v observed=%d last=%d", required, observed, last)
	}
	required, observed, last = gridLossRearmStep(required, observed, 3, last, 103, false)
	required, observed, last = gridLossRearmStep(required, observed, 3, last, 104, false)
	required, observed, last = gridLossRearmStep(required, observed, 3, last, 105, false)
	if required || observed != 0 || last != 0 {
		t.Fatalf("threshold should release the rearm lock: required=%v observed=%d last=%d", required, observed, last)
	}
}

func TestGridRearmsAfterCooldownWhenEntryFilterIsDisabled(t *testing.T) {
	bars := make([]Kline, 8)
	for i := range bars {
		openTime := int64(i) * 60_000
		bars[i] = Kline{OpenTime: openTime, Open: 100, High: 100, Low: 100, Close: 100, CloseTime: openTime + 59_999}
	}
	cfg := gridSimConfig{
		MaxFills: 6, PreferredFills: 6, RequireProfitByPreferred: true,
		AddMode: "rebalance", OrderMode: "quantity", OrderValue: 1,
		OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 1,
		Cooldown: 0, LossCooldown: 0, LossRearmRequired: true,
		EntryLookbackMin: 0, MaxSideRatio: 6, RebalanceFraction: 0.25,
		MaxRebalancesPerBar: 1,
	}
	m := runGridRangePath(bars, cfg, true)
	if m.Cycles < 2 {
		t.Fatalf("disabling entry filter must not permanently block new cycles after a timeout: cycles=%d", m.Cycles)
	}
}

func TestGridPreferredSixAllowsFiniteContinuationToTen(t *testing.T) {
	cfg := gridSimConfig{SpacingPct: 0.5, TargetPct: 10, MaxLossPct: 50, PreferredFills: 6, MaxFills: 10, OrderMode: "quote", OrderValue: 20, OpenFeePct: 0.1, CloseFeePct: 0.1, TimeoutMin: 30}
	c := &gridCycle{Base: 100, InitialNotional: 40, LongEntry: 100, ShortEntry: 100, LongQty: 0.2, ShortQty: 0.2, Fills: 2}
	from := 100.0
	for _, price := range []float64{99.5, 99, 98.5, 98} {
		simSegment(c, from, price, cfg)
		from = price
	}
	if c.Fills != 6 {
		t.Fatalf("expected preferred six-fill checkpoint, got %d", c.Fills)
	}
	if reason := simExit(c, 98, cfg, 1); reason != "" {
		t.Fatalf("negative preferred checkpoint should not close, got %q", reason)
	}
	if !c.PreferredCheckReached || c.PreferredCheckPositive || c.AddsFrozen {
		t.Fatalf("preferred checkpoint state is wrong: reached=%v positive=%v frozen=%v", c.PreferredCheckReached, c.PreferredCheckPositive, c.AddsFrozen)
	}
	simSegment(c, 98, 97.5, cfg)
	simSegment(c, 97.5, 97, cfg)
	simSegment(c, 97, 96.5, cfg)
	simSegment(c, 96.5, 96, cfg)
	if c.Fills != 10 {
		t.Fatalf("expected finite continuation to ten aggregate fills, got %d", c.Fills)
	}
	if reason := simExit(c, 96, cfg, 1); reason != "" {
		t.Fatalf("negative hard checkpoint should wait, got %q", reason)
	}
	if !c.ProfitCheckReached || !c.AddsFrozen {
		t.Fatalf("hard checkpoint did not freeze additions: reached=%v frozen=%v", c.ProfitCheckReached, c.AddsFrozen)
	}
	simSegment(c, 96, 110, cfg)
	if c.Fills != 10 {
		t.Fatalf("fills increased after hard cap: %d", c.Fills)
	}
}

func TestRemainingQtyUsesActualCloseFill(t *testing.T) {
	if got := remainingQty(10, &Order{ExecutedQty: "10"}); got != 0 {
		t.Fatalf("expected fully closed quantity, got %v", got)
	}
	if got := remainingQty(10, &Order{ExecutedQty: "4.25"}); got != 5.75 {
		t.Fatalf("expected partial close remainder, got %v", got)
	}
	if got := remainingQty(10, nil); got != 0 {
		t.Fatalf("missing execution quantity should be treated as successful market close, got %v", got)
	}
	if got := remainingQty(10, &Order{Status: "CANCELED"}); got != 10 {
		t.Fatalf("explicitly canceled market close must retain the position, got %v", got)
	}
	if got := remainingQty(10, &Order{Status: "REJECTED", ExecutedQty: ""}); got != 10 {
		t.Fatalf("explicitly rejected market close must retain the position, got %v", got)
	}
	if got := remainingQty(10, &Order{Status: "FILLED"}); got != 0 {
		t.Fatalf("filled market close without quantity should be treated as complete, got %v", got)
	}
	if got := remainingLimitQty(10, &Order{Status: "EXPIRED", ExecutedQty: "0"}); got != 10 {
		t.Fatalf("unfilled IOC limit must retain the position, got %v", got)
	}
	if got := remainingLimitQty(10, &Order{Status: "PARTIALLY_FILLED", ExecutedQty: "4"}); got != 6 {
		t.Fatalf("partial IOC limit remainder is wrong, got %v", got)
	}
}

func TestGridLimitFillRecoversAcceptedOrderAfterPlacementError(t *testing.T) {
	var clientOrderID string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			if r.URL.Query().Get("type") != "LIMIT" || r.URL.Query().Get("timeInForce") != "GTC" || r.URL.Query().Get("positionSide") != "LONG" {
				t.Fatalf("unexpected opening limit params: %s", r.URL.RawQuery)
			}
			clientOrderID = r.URL.Query().Get("newClientOrderId")
			if !strings.HasPrefix(clientOrderID, "grid") {
				t.Fatalf("expected grid client order id, got %q", clientOrderID)
			}
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"code":-1000,"msg":"response lost after exchange acceptance"}`))
		case http.MethodGet:
			if r.URL.Query().Get("origClientOrderId") != clientOrderID {
				t.Fatalf("expected recovery by client order id, got %s", r.URL.RawQuery)
			}
			_, _ = w.Write([]byte(`{"orderId":77,"status":"FILLED","executedQty":"1","avgPrice":"100","price":"100"}`))
		default:
			t.Fatalf("an accepted filled order must not be canceled or protected, got %s %s", r.Method, r.URL.RawQuery)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT"}}
	o, err := engine.placeLimitFill("BUY", "LONG", 1, 100)
	if err != nil {
		t.Fatalf("accepted order should be recovered after placement error: %v", err)
	}
	if o == nil || o.OrderID != 77 || !strings.EqualFold(o.Status, "FILLED") {
		t.Fatalf("unexpected recovered order: %+v", o)
	}
}

func TestGridCloseLimitRecoversAcceptedOrderAfterPlacementError(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			q := r.URL.Query()
			if q.Get("type") != "LIMIT" || q.Get("timeInForce") != "IOC" || q.Get("positionSide") != "LONG" || q.Get("reduceOnly") != "" {
				t.Fatalf("unexpected hedge IOC close params: %s", r.URL.RawQuery)
			}
			if !strings.HasPrefix(q.Get("newClientOrderId"), "gridClose") {
				t.Fatalf("expected traceable grid close client id, got %q", q.Get("newClientOrderId"))
			}
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"code":-1000,"msg":"response lost after exchange acceptance"}`))
		case http.MethodGet:
			if r.URL.Query().Get("origClientOrderId") == "" {
				t.Fatalf("expected recovery lookup by client order id: %s", r.URL.RawQuery)
			}
			_, _ = w.Write([]byte(`{"orderId":501,"status":"FILLED","executedQty":"1","avgPrice":"110","price":"110"}`))
		default:
			t.Fatalf("an accepted close order must not be canceled or retried: %s %s", r.Method, r.URL.RawQuery)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT", GridCloseFeePct: 0.1}}
	qty := 1.0
	gross, fee, err := engine.closeLiveSide(&qty, 100, "SELL", "LONG", 110)
	if err != nil {
		t.Fatalf("accepted IOC close should be recovered: %v", err)
	}
	if qty != 0 || mathAbs(gross-10) > 1e-9 || mathAbs(fee-0.11) > 1e-9 {
		t.Fatalf("unexpected recovered close accounting: qty=%v gross=%v fee=%v", qty, gross, fee)
	}
}

func TestGridCloseMarketDoesNotDuplicateLostResponse(t *testing.T) {
	marketPosts := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPost && r.URL.Query().Get("type") == "LIMIT":
			_, _ = w.Write([]byte(`{"orderId":601,"status":"EXPIRED","executedQty":"0","price":"100"}`))
		case r.Method == http.MethodPost && r.URL.Query().Get("type") == "MARKET":
			marketPosts++
			if marketPosts != 1 {
				t.Fatalf("lost market response must not cause a duplicate close order")
			}
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"code":-1000,"msg":"response lost after exchange acceptance"}`))
		case r.Method == http.MethodGet && r.URL.Path == "/fapi/v1/order":
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"code":-2011,"msg":"Unknown order sent."}`))
		case r.Method == http.MethodGet && r.URL.Path == "/fapi/v2/positionRisk":
			_, _ = w.Write([]byte(`[{"symbol":"LSKUSDT","positionAmt":"0","entryPrice":"100","positionSide":"LONG"}]`))
		default:
			t.Fatalf("unexpected request: %s %s", r.Method, r.URL.String())
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT", GridCloseFeePct: 0.1}}
	qty := 1.0
	gross, fee, err := engine.closeLiveSide(&qty, 100, "SELL", "LONG", 110)
	if err != nil {
		t.Fatalf("account-confirmed accepted market close should complete: %v", err)
	}
	if qty != 0 || marketPosts != 1 || mathAbs(gross-10) > 1e-9 || mathAbs(fee-0.11) > 1e-9 {
		t.Fatalf("unexpected lost-response close result: qty=%v marketPosts=%d gross=%v fee=%v", qty, marketPosts, gross, fee)
	}
}

func TestGridMoveRebalanceHonorsCooldownWhenCycleWasClosedDuringReconcile(t *testing.T) {
	engine := &GridEngine{
		last: time.Now().Add(time.Minute),
		cfg:  &Config{GridLive: true, GridSymbol: "LSKUSDT", GridAddMode: "rebalance"},
	}
	if err := engine.moveRebalanceCycle(100, 100, time.Now().UnixMilli()); err != nil {
		t.Fatalf("cooldown should be handled without an error: %v", err)
	}
	if engine.cycle != nil {
		t.Fatal("a cycle must not restart during the protective-close cooldown")
	}
}

func TestGridAutoAndRebalanceShareRuntimeMode(t *testing.T) {
	if gridRuntimeMode("auto") != "rebalance" || gridRuntimeMode("auto") != gridRuntimeMode("rebalance") {
		t.Fatal("auto must use the same runtime strategy as explicit rebalance")
	}
	if gridRuntimeMode("auto") == gridRuntimeMode("trend") {
		t.Fatal("auto must not match trend mode")
	}
}

func TestGridNewCycleRefusesResidualPosition(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/fapi/v2/positionRisk" {
			t.Fatalf("expected a flat-position check, got %s %s", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`[{"symbol":"LSKUSDT","positionAmt":"0.1","entryPrice":"100","positionSide":"LONG"}]`))
	}))
	defer server.Close()
	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT"}, logf: func(string, ...interface{}) {}}
	if err := engine.startCycle(100); err == nil {
		t.Fatal("a new live cycle must refuse to layer onto a residual position")
	}
	if engine.cycle != nil {
		t.Fatal("residual-position rejection must not create a cycle")
	}
}

func TestGridInitialHedgePairPlacesBothBeforeReconcile(t *testing.T) {
	postCount := 0
	getCount := 0
	allInitialPlaced := false
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			if r.URL.Query().Get("type") != "LIMIT" || r.URL.Query().Get("timeInForce") != "GTC" {
				t.Fatalf("expected initial GTC limit order, got %s", r.URL.RawQuery)
			}
			postCount++
			if postCount == 2 {
				allInitialPlaced = true
			}
			fmt.Fprintf(w, `{"orderId":%d,"status":"NEW","executedQty":"0","price":"100"}`, postCount)
		case http.MethodGet:
			if !allInitialPlaced {
				t.Fatalf("initial order status was queried before both legs were submitted")
			}
			getCount++
			fmt.Fprintf(w, `{"orderId":%s,"status":"FILLED","executedQty":"1","avgPrice":"100","price":"100"}`, r.URL.Query().Get("orderId"))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}
	}))
	defer server.Close()
	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 100,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOrderMode: "quantity", GridOrderValue: 1, GridOpenFeePct: 0.1, GridInitialFillTimeoutSecs: 15},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, StartedAt: time.Now().UnixMilli()}
	pair, err := engine.placeInitialHedgePair(1, 100)
	if err != nil || pair == nil || len(pair.Orders) != 2 {
		t.Fatalf("initial pair placement failed: pair=%+v err=%v", pair, err)
	}
	engine.cycle, engine.initialPending = cycle, pair
	ready, err := engine.reconcileInitialPair()
	if err != nil || !ready {
		t.Fatalf("initial hedge should reconcile as a complete pair: ready=%v err=%v", ready, err)
	}
	if postCount != 2 || getCount != 2 || engine.initialPending != nil || cycle.Fills != 2 || cycle.LongQty != 1 || cycle.ShortQty != 1 || cycle.LongEntry != 100 || cycle.ShortEntry != 100 {
		t.Fatalf("unexpected initial hedge state: posts=%d gets=%d pending=%v cycle=%+v", postCount, getCount, engine.initialPending != nil, *cycle)
	}
}

func TestGridRebalancePairSubmitsBothLegsBeforeStateReconcile(t *testing.T) {
	var mu sync.Mutex
	postCount := 0
	getBeforeAllPosts := false
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			mu.Lock()
			postCount++
			orderID := postCount
			mu.Unlock()
			fmt.Fprintf(w, `{"orderId":%d,"status":"NEW","executedQty":"0","price":"100"}`, orderID)
		case http.MethodGet:
			mu.Lock()
			if postCount < 4 {
				getBeforeAllPosts = true
			}
			mu.Unlock()
			_, _ = w.Write([]byte(`{"status":"NEW","executedQty":"0","price":"100"}`))
		case http.MethodDelete:
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 0,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOrderMode: "quantity", GridOrderValue: 1, GridSpacingPct: 1, GridRebalanceFraction: 0.25, GridMaxFills: 10, GridMaxSideRatio: 6},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100, InitialNotional: 200, Fills: 2}
	if err := engine.placeRebalancePair(cycle); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	posts := postCount
	getEarly := getBeforeAllPosts
	mu.Unlock()
	if posts != 4 || getEarly {
		t.Fatalf("both eligible rebalance pairs must be submitted before reconciliation: posts=%d getEarly=%v", posts, getEarly)
	}
	engine.cancelRebalanceOrders()
}

func TestGridRebalancePairRespectsRemainingPairCapacity(t *testing.T) {
	var mu sync.Mutex
	postCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			mu.Lock()
			postCount++
			orderID := postCount
			mu.Unlock()
			fmt.Fprintf(w, `{"orderId":%d,"status":"NEW","executedQty":"0","price":"100"}`, orderID)
		case http.MethodDelete:
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 100.2,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOrderMode: "quantity", GridOrderValue: 1, GridSpacingPct: 1, GridRebalanceFraction: 0.25, GridMaxFills: 10, GridMaxSideRatio: 6},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, LongQty: 2, ShortQty: 2, LongEntry: 100, ShortEntry: 100, InitialNotional: 400, Fills: 8}
	if err := engine.placeRebalancePair(cycle); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	posts := postCount
	mu.Unlock()
	if posts != 2 || engine.rebalancePending == nil || len(engine.rebalancePending.Orders) != 2 {
		t.Fatalf("only one pair should be posted when two fill slots remain: posts=%d pending=%v", posts, engine.rebalancePending)
	}
	for _, pending := range engine.rebalancePending.Orders {
		if pending.Group != gridRebalanceUp {
			t.Fatalf("price above anchor should select only the upward pair, got group %d", pending.Group)
		}
	}
	engine.cancelRebalanceOrders()
}

func TestGridRebalanceFilledOrderWithoutExecutedQtyUsesSubmittedQty(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet {
			if r.URL.Query().Get("orderId") == "1" || r.URL.Query().Get("orderId") == "2" {
				// 某些响应代理会省略 executedQty；FILLED 仍然是明确的
				// 终态，生产代码应使用提交量完成安全对账。
				_, _ = w.Write([]byte(`{"status":"FILLED","price":"99"}`))
				return
			}
			t.Fatalf("unexpected order lookup: %s", r.URL.RawQuery)
		}
		if r.Method == http.MethodDelete {
			_, _ = w.Write([]byte(`{}`))
			return
		}
		t.Fatalf("unexpected request: %s %s", r.Method, r.URL.String())
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 100,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOpenFeePct: 0, GridCloseFeePct: 0, GridMaxFills: 10, GridMaxSideRatio: 6},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, LongEntry: 100, ShortEntry: 100, LongQty: 2, ShortQty: 2, InitialNotional: 400, Fills: 2}
	engine.cycle = cycle
	engine.rebalancePending = &gridRebalancePair{Orders: []*gridPendingOrder{
		{OrderID: 1, Group: gridRebalanceDown, Kind: "addLong", Side: "BUY", PositionSide: "LONG", Qty: 0.5, Price: 99},
		{OrderID: 2, Group: gridRebalanceDown, Kind: "reduceShort", Side: "BUY", PositionSide: "SHORT", Qty: 0.5, Price: 99},
	}}

	if err := engine.reconcileRebalanceOrders(); err != nil {
		t.Fatal(err)
	}
	if engine.rebalancePending != nil {
		t.Fatal("reconciled pair must not remain pending")
	}
	if cycle.Fills != 4 || mathAbs(cycle.LongQty-2.5) > 1e-9 || mathAbs(cycle.ShortQty-1.5) > 1e-9 || mathAbs(cycle.Anchor-99) > 1e-9 {
		t.Fatalf("FILLED pair with omitted executedQty was not accounted using submitted qty: cycle=%+v", *cycle)
	}
}

func TestGridRebalanceManualCancelFreezesAfterOtherPairFills(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet {
			var body string
			switch r.URL.Query().Get("orderId") {
			case "1", "2":
				body = `{"status":"FILLED","executedQty":"0.5","price":"99"}`
			case "3":
				body = `{"status":"CANCELED","executedQty":"0","price":"101"}`
			case "4":
				body = `{"status":"NEW","executedQty":"0","price":"101"}`
			default:
				t.Fatalf("unexpected order lookup: %s", r.URL.RawQuery)
			}
			_, _ = w.Write([]byte(body))
			return
		}
		if r.Method == http.MethodDelete {
			_, _ = w.Write([]byte(`{}`))
			return
		}
		t.Fatalf("unexpected request: %s %s", r.Method, r.URL.String())
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 100,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOpenFeePct: 0, GridCloseFeePct: 0, GridMaxFills: 10, GridMaxSideRatio: 6},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, LongEntry: 100, ShortEntry: 100, LongQty: 2, ShortQty: 2, InitialNotional: 400, Fills: 2}
	engine.cycle = cycle
	engine.rebalancePending = &gridRebalancePair{Orders: []*gridPendingOrder{
		{OrderID: 1, Group: gridRebalanceDown, Kind: "addLong", Side: "BUY", PositionSide: "LONG", Qty: 0.5, Price: 99},
		{OrderID: 2, Group: gridRebalanceDown, Kind: "reduceShort", Side: "BUY", PositionSide: "SHORT", Qty: 0.5, Price: 99},
		{OrderID: 3, Group: gridRebalanceUp, Kind: "reduceLong", Side: "SELL", PositionSide: "LONG", Qty: 0.5, Price: 101},
		{OrderID: 4, Group: gridRebalanceUp, Kind: "addShort", Side: "SELL", PositionSide: "SHORT", Qty: 0.5, Price: 101},
	}}

	if err := engine.reconcileRebalanceOrders(); err != nil {
		t.Fatal(err)
	}
	if engine.rebalancePending != nil {
		t.Fatal("all remaining orders must be canceled after a manual cancellation")
	}
	if !cycle.AddsFrozen {
		t.Fatal("a manually canceled opposite direction must freeze the current cycle")
	}
	if cycle.Fills != 4 || mathAbs(cycle.LongQty-2.5) > 1e-9 || mathAbs(cycle.ShortQty-1.5) > 1e-9 {
		t.Fatalf("the completed pair must still be accounted before freezing: cycle=%+v", *cycle)
	}
}

func TestGridStartupClearsOnlyStaleGridOrders(t *testing.T) {
	var mu sync.Mutex
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodGet:
			if r.URL.Path != "/fapi/v1/openOrders" {
				t.Fatalf("unexpected GET path: %s", r.URL.Path)
			}
			_, _ = w.Write([]byte(`[
				{"orderId":101,"clientOrderId":"gridInit-old","status":"NEW"},
				{"orderId":102,"clientOrderId":"manual-limit","status":"NEW"}
			]`))
		case http.MethodDelete:
			if r.URL.Query().Get("orderId") != "101" {
				t.Fatalf("startup cleanup touched a non-grid or unexpected order: %s", r.URL.RawQuery)
			}
			mu.Lock()
			deleteCount++
			mu.Unlock()
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT"}, logf: func(string, ...interface{}) {}}
	if err := engine.cancelStaleGridOrders(); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	deletes := deleteCount
	mu.Unlock()
	if deletes != 1 {
		t.Fatalf("expected exactly one stale grid order to be cleared, got %d", deletes)
	}
}

func TestGridInitialHedgeMismatchProtectivelyClosesFilledLeg(t *testing.T) {
	postCount := 0
	deleteCount := 0
	closeCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			if r.URL.Query().Get("type") == "LIMIT" && postCount < 2 {
				postCount++
				fmt.Fprintf(w, `{"orderId":%d,"status":"NEW","executedQty":"0","price":"100"}`, postCount)
				return
			}
			if r.URL.Query().Get("type") == "LIMIT" {
				closeCount++
				_, _ = w.Write([]byte(`{"orderId":3,"status":"FILLED","executedQty":"1","avgPrice":"100"}`))
				return
			}
			t.Fatalf("unexpected POST query: %s", r.URL.RawQuery)
		case http.MethodGet:
			if r.URL.Query().Get("orderId") == "1" {
				_, _ = w.Write([]byte(`{"orderId":1,"status":"FILLED","executedQty":"1","avgPrice":"100","price":"100"}`))
				return
			}
			_, _ = w.Write([]byte(`{"orderId":2,"status":"CANCELED","executedQty":"0","price":"100"}`))
		case http.MethodDelete:
			deleteCount++
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}
	}))
	defer server.Close()
	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 100,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOrderMode: "quantity", GridOrderValue: 1, GridOpenFeePct: 0.1, GridCloseFeePct: 0.1, GridInitialFillTimeoutSecs: 15},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, StartedAt: time.Now().UnixMilli()}
	pair, err := engine.placeInitialHedgePair(1, 100)
	if err != nil {
		t.Fatal(err)
	}
	engine.cycle, engine.initialPending = cycle, pair
	ready, err := engine.reconcileInitialPair()
	if err == nil || ready {
		t.Fatalf("mismatched initial legs must fail and protectively close: ready=%v err=%v", ready, err)
	}
	if engine.cycle != nil || engine.initialPending != nil || deleteCount < 2 || closeCount != 1 {
		t.Fatalf("initial mismatch was not cleaned up: cycle=%v pending=%v deletes=%d closes=%d", engine.cycle, engine.initialPending, deleteCount, closeCount)
	}
}

func TestGridRebalanceDoesNotChaseAlreadyCrossedLevel(t *testing.T) {
	var mu sync.Mutex
	postCount := 0
	deleteCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			mu.Lock()
			postCount++
			orderID := postCount
			mu.Unlock()
			fmt.Fprintf(w, `{"orderId":%d,"status":"NEW","executedQty":"0","price":"101"}`, orderID)
		case http.MethodDelete:
			mu.Lock()
			deleteCount++
			mu.Unlock()
			_, _ = w.Write([]byte(`{}`))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}
	}))
	defer server.Close()
	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:   client,
		price: 98,
		cfg:   &Config{GridLive: true, GridSymbol: "LSKUSDT", GridOrderMode: "quantity", GridOrderValue: 1, GridSpacingPct: 1, GridRebalanceFraction: 0.25, GridMaxFills: 10, GridMaxSideRatio: 6},
		logf:  func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100, InitialNotional: 200, Fills: 2}
	if err := engine.placeRebalancePair(cycle); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	posts := postCount
	mu.Unlock()
	if posts != 2 || engine.rebalancePending == nil || len(engine.rebalancePending.Orders) != 2 {
		t.Fatalf("only the still-ahead direction should be pre-hung: posts=%d pending=%+v", posts, engine.rebalancePending)
	}
	for _, order := range engine.rebalancePending.Orders {
		if order.Group != gridRebalanceUp {
			t.Fatalf("already-crossed down level was chased: %+v", order)
		}
	}
	engine.cancelRebalanceOrders()
	mu.Lock()
	deletes := deleteCount
	mu.Unlock()
	if deletes != 2 {
		t.Fatalf("expected both remaining upper orders to be canceled, got %d", deletes)
	}
}

func TestGridLiveCloseUsesActualExecutionAndProtectsUnfilled(t *testing.T) {
	t.Run("filled IOC limit", func(t *testing.T) {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/fapi/v1/order" || r.URL.Query().Get("type") != "LIMIT" {
				t.Fatalf("expected IOC limit close, got %s %s", r.Method, r.URL.RawQuery)
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"orderId":1,"status":"FILLED","executedQty":"1","avgPrice":"110"}`))
		}))
		defer server.Close()
		client := NewClient("key", "secret", false)
		client.base, client.hc = server.URL, server.Client()
		engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT", GridCloseFeePct: 0.1}}
		qty := 1.0
		gross, fee, err := engine.closeLiveSide(&qty, 100, "SELL", "LONG", 110)
		if err != nil || qty != 0 {
			t.Fatalf("filled limit close failed: gross=%v fee=%v qty=%v err=%v", gross, fee, qty, err)
		}
		if mathAbs((gross-fee)-9.89) > 1e-9 {
			t.Fatalf("actual close net should include execution price and fee, got gross=%v fee=%v", gross, fee)
		}
	})

	t.Run("rejected market fallback retains position", func(t *testing.T) {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if r.URL.Query().Get("type") == "LIMIT" {
				_, _ = w.Write([]byte(`{"orderId":2,"status":"CANCELED","executedQty":"0"}`))
				return
			}
			_, _ = w.Write([]byte(`{"orderId":3,"status":"REJECTED","executedQty":""}`))
		}))
		defer server.Close()
		client := NewClient("key", "secret", false)
		client.base, client.hc = server.URL, server.Client()
		engine := &GridEngine{cli: client, cfg: &Config{GridLive: true, GridSymbol: "LSKUSDT", GridCloseFeePct: 0.1}}
		qty := 1.0
		_, _, err := engine.closeLiveSide(&qty, 100, "SELL", "LONG", 110)
		if err == nil || qty != 1 {
			t.Fatalf("rejected fallback must retain the position: qty=%v err=%v", qty, err)
		}
	})
}

func TestGridRebalancePlacementFailureReconcilesKnownOrders(t *testing.T) {
	postCount := 0
	clientLookupCount := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/fapi/v1/order" {
			t.Fatalf("unexpected grid order path: %s", r.URL.Path)
		}
		switch r.Method {
		case http.MethodPost:
			postCount++
			if postCount == 1 {
				_, _ = w.Write([]byte(`{"orderId":1,"status":"NEW","executedQty":"0","price":"99"}`))
				return
			}
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"code":-1000,"msg":"simulated placement failure"}`))
		case http.MethodDelete:
			_, _ = w.Write([]byte(`{}`))
		case http.MethodGet:
			if r.URL.Query().Get("orderId") == "1" {
				_, _ = w.Write([]byte(`{"orderId":1,"status":"CANCELED","executedQty":"0","price":"99"}`))
				return
			}
			clientID := r.URL.Query().Get("origClientOrderId")
			if !strings.HasPrefix(clientID, "grid") {
				t.Fatalf("expected reconciliation by the failed attempt client id, query=%s", r.URL.RawQuery)
			}
			clientLookupCount++
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"code":-2013,"msg":"Order does not exist."}`))
		default:
			t.Fatalf("unexpected order method: %s", r.Method)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli: client,
		cfg: &Config{
			GridLive:              true,
			GridSymbol:            "LSKUSDT",
			GridOrderMode:         "quantity",
			GridOrderValue:        1,
			GridSpacingPct:        1,
			GridRebalanceFraction: 0.25,
			GridMaxFills:          10,
			GridMaxSideRatio:      6,
		},
		logf: func(string, ...interface{}) {},
	}
	cycle := &gridCycle{
		Base:            100,
		Anchor:          100,
		LongEntry:       100,
		ShortEntry:      100,
		LongQty:         1,
		ShortQty:        1,
		InitialNotional: 200,
		Fills:           2,
	}
	engine.cycle = cycle

	if err := engine.placeRebalancePair(cycle); err == nil {
		t.Fatal("a failed second leg must be returned to the caller")
	}
	if postCount != 2 {
		t.Fatalf("expected exactly two placement attempts, got %d", postCount)
	}
	if clientLookupCount != 1 {
		t.Fatalf("expected the failed attempt to be queried by client id, got %d lookups", clientLookupCount)
	}
	if engine.rebalancePending != nil {
		t.Fatal("known orders must not remain pending after placement recovery")
	}
	if !cycle.AddsFrozen {
		t.Fatal("placement failure must freeze the current round")
	}
}

func TestGridRebalancePlacementFailureRecoversAcceptedPair(t *testing.T) {
	postCount := 0
	clientLookupCount := 0
	var failedClientID string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/fapi/v1/order" {
			t.Fatalf("unexpected grid order path: %s", r.URL.Path)
		}
		switch r.Method {
		case http.MethodPost:
			postCount++
			if postCount == 1 {
				_, _ = w.Write([]byte(`{"orderId":11,"status":"NEW","executedQty":"0","price":"99"}`))
				return
			}
			failedClientID = r.URL.Query().Get("newClientOrderId")
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = w.Write([]byte(`{"code":-1000,"msg":"response lost after exchange acceptance"}`))
		case http.MethodDelete:
			if r.URL.Query().Get("origClientOrderId") != "" {
				w.WriteHeader(http.StatusBadRequest)
				_, _ = w.Write([]byte(`{"code":-2011,"msg":"Unknown order sent."}`))
				return
			}
			_, _ = w.Write([]byte(`{}`))
		case http.MethodGet:
			if r.URL.Query().Get("orderId") == "11" {
				_, _ = w.Write([]byte(`{"orderId":11,"status":"FILLED","executedQty":"0.25","avgPrice":"99","price":"99"}`))
				return
			}
			if failedClientID == "" || r.URL.Query().Get("origClientOrderId") != failedClientID {
				t.Fatalf("expected lookup of the failed client order id, query=%s", r.URL.RawQuery)
			}
			clientLookupCount++
			_, _ = w.Write([]byte(`{"orderId":12,"status":"FILLED","executedQty":"0.25","avgPrice":"99","price":"99"}`))
		default:
			t.Fatalf("unexpected order method: %s", r.Method)
		}
	}))
	defer server.Close()

	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli: client,
		cfg: &Config{
			GridLive:              true,
			GridSymbol:            "LSKUSDT",
			GridOrderMode:         "quantity",
			GridOrderValue:        1,
			GridSpacingPct:        1,
			GridRebalanceFraction: 0.25,
			GridMaxFills:          10,
			GridMaxSideRatio:      6,
		},
		logf: func(string, ...interface{}) {},
	}
	cycle := &gridCycle{Base: 100, Anchor: 100, LongEntry: 100, ShortEntry: 100, LongQty: 1, ShortQty: 1, InitialNotional: 200, Fills: 2}
	engine.cycle = cycle

	if err := engine.placeRebalancePair(cycle); err == nil {
		t.Fatal("the original placement error must still be returned")
	}
	if clientLookupCount != 1 {
		t.Fatalf("expected one failed-order client-id lookup, got %d", clientLookupCount)
	}
	if engine.rebalancePending != nil {
		t.Fatal("recovered pair must not leave stale pending orders")
	}
	if cycle.Fills != 4 || mathAbs(cycle.LongQty-1.25) > 1e-9 || mathAbs(cycle.ShortQty-0.75) > 1e-9 || mathAbs(cycle.Anchor-99) > 1e-9 {
		t.Fatalf("accepted pair was not reconciled: fills=%d long=%v short=%v anchor=%v", cycle.Fills, cycle.LongQty, cycle.ShortQty, cycle.Anchor)
	}
}

func TestGridCloseCycleKeepsPartialCloseAccounting(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Query().Get("type") {
		case "LIMIT":
			if r.URL.Query().Get("positionSide") == "LONG" {
				_, _ = w.Write([]byte(`{"orderId":11,"status":"FILLED","executedQty":"1","avgPrice":"110"}`))
				return
			}
			_, _ = w.Write([]byte(`{"orderId":12,"status":"CANCELED","executedQty":"0"}`))
		case "MARKET":
			_, _ = w.Write([]byte(`{"orderId":13,"status":"REJECTED","executedQty":""}`))
		default:
			t.Fatalf("unexpected order type: %s", r.URL.Query().Get("type"))
		}
	}))
	defer server.Close()
	client := NewClient("key", "secret", false)
	client.base, client.hc = server.URL, server.Client()
	engine := &GridEngine{
		cli:  client,
		cfg:  &Config{GridLive: true, GridSymbol: "LSKUSDT", GridCloseFeePct: 0.1},
		logf: func(string, ...interface{}) {},
	}
	cycle := &gridCycle{LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100, InitialNotional: 200}
	if err := engine.closeCycle(cycle, 110, gridCloseTarget); err == nil {
		t.Fatal("incomplete protective close should return an error")
	}
	if cycle.LongQty != 0 || cycle.ShortQty != 1 {
		t.Fatalf("unexpected remaining quantities after partial close: long=%v short=%v", cycle.LongQty, cycle.ShortQty)
	}
	if mathAbs(cycle.RealizedPnl-10) > 1e-9 || mathAbs(cycle.Fees-0.11) > 1e-9 {
		t.Fatalf("successful leg accounting was not persisted: realized=%v fees=%v", cycle.RealizedPnl, cycle.Fees)
	}
	if mathAbs(engine.netPnl(cycle, 100, false)-9.89) > 1e-9 {
		t.Fatalf("remaining-cycle net pnl lost the successful close leg: %v", engine.netPnl(cycle, 100, false))
	}
}

func mathAbs(v float64) float64 {
	if v < 0 {
		return -v
	}
	return v
}

func TestGridBacktestRejectsNilConfig(t *testing.T) {
	if _, err := RunGridBacktest(nil); err == nil {
		t.Fatal("expected nil grid config to be rejected")
	}
}

func TestValidateGridBarsRejectsGapsAndDuplicates(t *testing.T) {
	continuous := []Kline{{OpenTime: 1_000}, {OpenTime: 61_000}, {OpenTime: 121_000}}
	if err := validateGridBars(continuous); err != nil {
		t.Fatalf("continuous one-minute bars should pass: %v", err)
	}
	if err := validateGridBars([]Kline{{OpenTime: 1_000}, {OpenTime: 121_000}}); err == nil {
		t.Fatal("a missing one-minute bar should fail strict validation")
	}
	if err := validateGridBars([]Kline{{OpenTime: 1_000}, {OpenTime: 1_000}}); err == nil {
		t.Fatal("duplicate bars should fail strict validation")
	}
}

func TestGridCandidateSkipsImpossibleEntryRanges(t *testing.T) {
	if validGridEntryRange(2, 1) {
		t.Fatal("minimum move above maximum move must be rejected")
	}
	if !validGridEntryRange(0, 1) || !validGridEntryRange(2, 0) || !validGridEntryRange(1, 1) {
		t.Fatal("valid entry ranges were rejected")
	}
}

func TestGridRebalanceRejectsFeeNegativeSpacing(t *testing.T) {
	if gridRebalanceEconomicallyViable(0.35, 0.25, 0.1, 0.1) {
		t.Fatal("a 0.35% grid with 25% step cannot cover two-sided fees")
	}
	if gridRebalanceEconomicallyViable(0.8, 0.25, 0.1, 0.1) {
		t.Fatal("a 0.8% grid with a 25% step cannot cover the complete down-then-up close loop")
	}
	if gridRebalanceEconomicallyViable(0.8, 0.35, 0.2, 0.2) {
		t.Fatal("higher fees must be reflected in the economic hurdle")
	}
	if !gridRebalanceEconomicallyViable(1.2, 0.5, 0.1, 0.1) {
		t.Fatal("a 1.2% grid with a 50% step should have positive room after 0.1% two-sided fees")
	}
	if !gridRebalanceEconomicallyViable(1.5, 0.5, 0.1, 0.1) {
		t.Fatal("a wider 1.5% grid with a 50% step should clear the conservative fee hurdle")
	}
	if gridRebalanceEconomicallyViableWithMargin(0.5, 0.7, 0.1, 0.1, 0.05) {
		t.Fatal("a thin 0.5% grid should fail a 0.05% minimum theoretical net margin")
	}
	if !gridRebalanceEconomicallyViableWithMargin(1.2, 0.5, 0.1, 0.1, 0.05) {
		t.Fatal("a 1.2% grid with a 50% step should clear a 0.05% theoretical net margin")
	}
}

func TestGridSafetyGateRequiresPreferredAndHardChecks(t *testing.T) {
	metrics := GridBacktestMetrics{PreferredChecks: 10, PreferredWinRatePct: 90, ProfitChecks: 3, ProfitCheckWinRatePct: 66}
	if ok, _ := gridSafetyGate(metrics, 6, 10, 80, 3); ok {
		t.Fatal("hard-limit failures must not pass the safety gate")
	}
	metrics.ProfitCheckWinRatePct = 100
	if ok, _ := gridSafetyGate(metrics, 6, 10, 80, 3); !ok {
		t.Fatal("both preferred and hard checks should pass the safety gate")
	}
	metrics.PreferredChecks = 0
	if ok, _ := gridSafetyGate(metrics, 6, 10, 80, 3); ok {
		t.Fatal("missing preferred-check samples must not pass the safety gate")
	}
	metrics = GridBacktestMetrics{PreferredChecks: 10, PreferredWinRatePct: 90, UnresolvedCycles: 1}
	if ok, _ := gridSafetyGate(metrics, 6, 10, 80, 3); ok {
		t.Fatal("unresolved data-tail cycles must not pass the safety gate")
	}
}

func TestGridRoundProfitGateRejectsAnyNonPositiveRound(t *testing.T) {
	metrics := GridBacktestMetrics{Cycles: 5, PositiveCycles: 5, LosingCycles: 0}
	if ok, _ := gridRoundProfitGate(metrics); !ok {
		t.Fatal("all positive rounds should pass the strict round gate")
	}
	metrics.PositiveCycles = 4
	metrics.LosingCycles = 1
	metrics.WorstCycleNetUSDT = -0.1
	if ok, _ := gridRoundProfitGate(metrics); ok {
		t.Fatal("a single non-positive round must fail the strict round gate")
	}
	metrics = GridBacktestMetrics{Cycles: 5, PositiveCycles: 5, UnresolvedCycles: 1}
	if ok, _ := gridRoundProfitGate(metrics); ok {
		t.Fatal("a data-tail unresolved round must fail the strict round gate")
	}
}

func TestGridWaitProfitModeFreezesAtRiskWithoutClosing(t *testing.T) {
	baseCycle := func() *gridCycle {
		return &gridCycle{InitialNotional: 200, LongQty: 1, ShortQty: 1, LongEntry: 100, ShortEntry: 100, StartedAt: 0}
	}
	wait := gridSimConfig{TargetPct: 0.1, MaxLossPct: 50, MaxFills: 10, PreferredFills: 6, TimeoutMin: 30, UnprofitableExitMode: "wait_profit"}
	c := baseCycle()
	if reason := simExit(c, 100, wait, 30*60_000); reason != "" || !c.AddsFrozen || !c.UnprofitableExitHeld {
		t.Fatalf("wait-profit timeout should freeze without closing: reason=%q cycle=%+v", reason, c)
	}
	protect := wait
	protect.UnprofitableExitMode = "protect"
	if reason := simExit(baseCycle(), 100, protect, 30*60_000); reason != gridCloseTimeout {
		t.Fatalf("protect mode should close on timeout, got %q", reason)
	}
	loss := baseCycle()
	loss.RealizedPnl = -3
	stopWait := wait
	stopWait.MaxLossPct = 1
	if reason := simExit(loss, 98.5, stopWait, 1); reason != "" || !loss.UnprofitableExitHeld {
		t.Fatalf("wait-profit stop should freeze without closing: reason=%q cycle=%+v", reason, loss)
	}
	loss.RealizedPnl = 1
	if reason := simExit(loss, 100, wait, 2); reason != gridCloseTarget {
		t.Fatalf("a held cycle should close as soon as net value turns positive, got %q", reason)
	}
}

func TestGridCandidateSelectionPrefersEvidenceAndRoundProfit(t *testing.T) {
	weak := gridCandidateEvaluation{score: 100, evidence: true, observedCycles: 40, losingCycles: 3}
	safe := gridCandidateEvaluation{score: 1, evidence: true, roundPositive: true, observedCycles: 8}
	if !betterGridCandidate(safe, weak) {
		t.Fatal("a candidate with positive rounds should outrank a higher-scoring candidate with losses")
	}
	noEvidence := gridCandidateEvaluation{score: 1000, roundPositive: true}
	if betterGridCandidate(noEvidence, weak) {
		t.Fatal("a zero-evidence candidate must not outrank an evidenced candidate")
	}
	robust := gridCandidateEvaluation{score: -10, robust: true, evidence: true, roundPositive: true, observedCycles: 2}
	if !betterGridCandidate(robust, safe) {
		t.Fatal("a candidate passing the complete robust gate should have the highest priority")
	}
	sparse := gridCandidateEvaluation{score: 1000, observedCycles: 5, losingCycles: 0}
	broader := gridCandidateEvaluation{score: -1000, observedCycles: 20, losingCycles: 1}
	if betterGridCandidate(sparse, broader) {
		t.Fatal("a 0/5 low-sample result must not outrank a broader 1/20 result")
	}
	barelySparse := gridCandidateEvaluation{score: 1000, observedCycles: 9, losingCycles: 0}
	meaningful := gridCandidateEvaluation{score: -1000, observedCycles: 20, losingCycles: 1}
	if betterGridCandidate(barelySparse, meaningful) {
		t.Fatal("a 0/9 low-sample result must not outrank a broader 1/20 result")
	}
}

func TestGridCandidateSelectionRequiresMeaningfulSamples(t *testing.T) {
	walk := gridWalkForwardMetrics{Total: 4, Cycles: 4, MinWindowCycles: 3}
	if gridCandidateHasSelectionEvidence(GridBacktestMetrics{Cycles: 3}, GridBacktestMetrics{Cycles: 2}, walk, 20, 4, 3) {
		t.Fatal("two validation cycles should not count as meaningful selection evidence")
	}
	if !gridCandidateHasSelectionEvidence(GridBacktestMetrics{Cycles: 10}, GridBacktestMetrics{Cycles: 10}, walk, 20, 4, 3) {
		t.Fatal("ten cycles in both train and validation should meet the fallback evidence floor")
	}
	if gridCandidateHasSelectionEvidence(GridBacktestMetrics{Cycles: 9}, GridBacktestMetrics{Cycles: 9}, walk, 20, 4, 3) {
		t.Fatal("nine cycles should remain below the minimum selection evidence floor")
	}
	walk.MinWindowCycles = 2
	if gridCandidateHasSelectionEvidence(GridBacktestMetrics{Cycles: 10}, GridBacktestMetrics{Cycles: 10}, walk, 20, 4, 3) {
		t.Fatal("a sparse forward window should not count as meaningful selection evidence")
	}
}

func TestGridCycleWinRateLowerBoundPenalizesLowSample(t *testing.T) {
	single := gridCycleWinRateLowerBoundPct(GridBacktestMetrics{Cycles: 1, PositiveCycles: 1})
	many := gridCycleWinRateLowerBoundPct(GridBacktestMetrics{Cycles: 20, PositiveCycles: 20})
	if single >= many {
		t.Fatalf("low-sample 1/1 result should have a lower confidence bound than 20/20: single=%v many=%v", single, many)
	}
	if got := gridCycleWinRateLowerBoundPct(GridBacktestMetrics{Cycles: 20, PositiveCycles: 0}); got != 0 {
		t.Fatalf("zero positive cycles should have a zero lower bound, got %v", got)
	}
}

func TestGridCycleLossUpperBoundPenalizesLowSample(t *testing.T) {
	if gridCycleLossUpperBoundPct(5, 0) <= gridCycleLossUpperBoundPct(20, 1) {
		t.Fatal("the loss upper bound should be more conservative for 0/5 than for 1/20")
	}
	if got := gridCycleLossUpperBoundPct(0, 0); got != 100 {
		t.Fatalf("zero observed cycles should carry maximum uncertainty, got %v", got)
	}
}

func TestGridBacktestUsesWorstIntrabarScenario(t *testing.T) {
	optimistic := GridBacktestMetrics{NetUSDT: 1, PositiveCycles: 4, LosingCycles: 0, CycleWinRatePct: 100}
	ambiguous := GridBacktestMetrics{NetUSDT: -0.1, PositiveCycles: 3, LosingCycles: 1, WorstCycleNetUSDT: -0.1, CycleWinRatePct: 75}
	got := worseGridScenario(optimistic, ambiguous)
	if got.NetUSDT != ambiguous.NetUSDT || got.LosingCycles != ambiguous.LosingCycles {
		t.Fatalf("backtest should retain the losing intrabar scenario: got %+v", got)
	}
	if got := worseGridScenario(GridBacktestMetrics{NetUSDT: 1}, GridBacktestMetrics{NetUSDT: 2}); got.NetUSDT != 1 {
		t.Fatalf("when both scenarios have no losses, lower net scenario should win: got %v", got.NetUSDT)
	}
}

func TestGridBacktestSignatureTracksRiskInputs(t *testing.T) {
	base := DefaultConfig()
	same := *base
	same.GridAddMode = "reversal"
	same.GridSpacingPct = 0.4
	same.GridPairTargetPct = 0.08
	same.GridOrderValue = 10
	if gridBacktestSignature(base) != gridBacktestSignature(&same) {
		t.Fatal("selected recommendation fields should not invalidate the source backtest signature")
	}
	changed := *base
	changed.GridMaxLossPct += 0.1
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("risk parameter change should invalidate the backtest signature")
	}
	changed = *base
	changed.GridTargetCandidates = append([]float64(nil), base.GridTargetCandidates...)
	changed.GridTargetCandidates[0] += 0.01
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("candidate set change should invalidate the backtest signature")
	}
	changed = *base
	changed.GridEntryMinPathPct += 0.1
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("entry movement hurdle change should invalidate the source backtest signature")
	}
	changed = *base
	changed.GridEntryMaxPathPct = 4
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("entry path upper bound change should invalidate the source backtest signature")
	}
	changed = *base
	changed.GridEntryEdgeMinPct = 10
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("entry minimum edge distance change should invalidate the source backtest signature")
	}
	changed = *base
	changed.GridBacktestMaxRebalancesPerBar = 2
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("intrabar rebalance limit change should invalidate the source backtest signature")
	}
	changed = *base
	changed.GridUnprofitableExitMode = "wait_profit"
	if gridBacktestSignature(base) == gridBacktestSignature(&changed) {
		t.Fatal("unprofitable exit mode change should invalidate the source backtest signature")
	}
}

func TestValidGridSymbolRejectsPathTraversal(t *testing.T) {
	for _, symbol := range []string{"../LSKUSDT", "LSKUSDT/..", "LSKUSD", ""} {
		if validGridSymbol(symbol) {
			t.Fatalf("symbol should be rejected: %q", symbol)
		}
	}
	if !validGridSymbol("LSKUSDT") {
		t.Fatal("valid symbol was rejected")
	}
}
