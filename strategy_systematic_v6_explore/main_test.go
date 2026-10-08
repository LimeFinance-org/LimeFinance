package main

import (
	"math"
	"testing"
)

func syntheticFeatures(count int, step int64) *Features {
	bars := make([]Bar, count)
	for i := range bars {
		open := 100.0
		bars[i] = Bar{
			OpenTime: int64(i) * step, CloseTime: int64(i)*step + step - 1,
			Open: open, High: open + 0.1, Low: open - 0.1, Close: open,
		}
	}
	return &Features{TF: "test", Step: step, Bars: bars}
}

func testConfig(stop, target float64) Config {
	return Config{
		ID: "TEST", TrendTF: "1m", EntryTF: "1m", TrendRule: "STACK", Family: "CROSS",
		ATRMin: 0, SpreadMin: 0, StopPct: stop, TargetPct: target,
		ExitMode: "BRACKET_ONLY", MaxHoldMinutes: 720,
	}
}

func TestRunBacktestUsesNextBarAndRealisticLongFill(t *testing.T) {
	series := syntheticFeatures(warmupBars+5, 60_000)
	series.Bars[warmupBars+2] = Bar{
		OpenTime: int64(warmupBars+2) * 60_000, CloseTime: int64(warmupBars+3)*60_000 - 1,
		Open: 101, High: 103, Low: 100.5, Close: 102.5,
	}
	trend := make([]int8, len(series.Bars))
	for i := range trend {
		trend[i] = 1
	}
	signals := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	signals.Long[warmupBars+1] = true
	config := testConfig(0.01, 0.01)
	metric, trades := runBacktest("TEST", config, series, trend, signals, series.Bars[warmupBars].OpenTime, series.Bars[warmupBars+4].OpenTime, true)
	if metric.Trades != 1 || len(trades) != 1 {
		t.Fatalf("expected one trade, got metric=%d rows=%d", metric.Trades, len(trades))
	}
	trade := trades[0]
	if trade.EntryTime != series.Bars[warmupBars+2].OpenTime {
		t.Fatalf("entry used signal-bar time %d, want next-bar open %d", trade.EntryTime, series.Bars[warmupBars+2].OpenTime)
	}
	if trade.ExitTime != series.Bars[warmupBars+2].CloseTime || trade.Reason != "target" {
		t.Fatalf("expected same completed entry bar target exit, got time=%d reason=%s", trade.ExitTime, trade.Reason)
	}
	if trade.Gross <= 0 || trade.Net <= 0 {
		t.Fatalf("expected profitable long, gross=%f net=%f", trade.Gross, trade.Net)
	}
}

func TestRunBacktestUsesLinearShortReturn(t *testing.T) {
	series := syntheticFeatures(warmupBars+5, 60_000)
	series.Bars[warmupBars+2] = Bar{
		OpenTime: int64(warmupBars+2) * 60_000, CloseTime: int64(warmupBars+3)*60_000 - 1,
		Open: 100, High: 100.1, Low: 80, Close: 90,
	}
	trend := make([]int8, len(series.Bars))
	for i := range trend {
		trend[i] = -1
	}
	signals := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	signals.Short[warmupBars+1] = true
	config := testConfig(0.15, 0.15)
	metric, trades := runBacktest("TEST", config, series, trend, signals, series.Bars[warmupBars].OpenTime, series.Bars[warmupBars+4].OpenTime, true)
	if metric.Trades != 1 || len(trades) != 1 {
		t.Fatalf("expected one short trade, got metric=%d rows=%d", metric.Trades, len(trades))
	}
	trade := trades[0]
	if trade.Reason != "target" || trade.Gross <= 0 {
		t.Fatalf("expected profitable short target, gross=%f reason=%s", trade.Gross, trade.Reason)
	}
	if math.Abs(trade.Gross-0.15) > 0.002 {
		t.Fatalf("short gross return is not linear 15%%: %f", trade.Gross)
	}
}

func TestAlignTrendWaitsForHigherTimeframeClose(t *testing.T) {
	trend := syntheticFeatures(warmupBars+2, 15*60_000)
	entry := syntheticFeatures(15, 60_000)
	trend.TF = "15m"
	entry.TF = "1m"
	start := trend.Bars[warmupBars].OpenTime
	for i := range entry.Bars {
		entry.Bars[i].OpenTime = start + int64(i)*60_000
		entry.Bars[i].CloseTime = entry.Bars[i].OpenTime + 59_999
	}
	source := make([]int8, len(trend.Bars))
	source[warmupBars] = 1
	aligned := alignTrend(trend, entry, source)
	for i := 0; i < len(aligned)-1; i++ {
		if aligned[i] != 0 {
			t.Fatalf("higher timeframe value leaked before close at entry index %d: %d", i, aligned[i])
		}
	}
	if aligned[len(aligned)-1] != 1 {
		t.Fatalf("closed higher timeframe value not visible on its closing entry bar: %d", aligned[len(aligned)-1])
	}
}
