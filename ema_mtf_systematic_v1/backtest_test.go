package main

import (
	"encoding/csv"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func syntheticSeries(count int, step int64, price float64) *Series {
	bars := make([]Bar, count)
	values := make([]float64, count)
	for index := range bars {
		openTime := int64(index) * step
		bars[index] = Bar{
			OpenTime: openTime, CloseTime: openTime + step - 1,
			Open: price, High: price, Low: price, Close: price,
		}
		values[index] = price
	}
	return &Series{
		TF: "1m", StepMS: step, Bars: bars,
		EMA34: append([]float64(nil), values...), EMA60: append([]float64(nil), values...),
		EMA80: append([]float64(nil), values...), EMA200: append([]float64(nil), values...),
	}
}

func testConfig() Config {
	return Config{
		ID: "TEST", TrendTF: "1m", EntryTF: "1m",
		TrendRule: "T1_34_60", EntryRule: "E1_close_cross_34",
		StopPct: 0.01, TargetPct: 0.01,
	}
}

func TestSignalFillsNextBarAndSameBarBothHitIsStop(t *testing.T) {
	series := syntheticSeries(604, 60_000, 100)
	trend := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trigger := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trend.Long[600] = true
	trigger.Long[600] = true
	series.Bars[601].High = 102
	series.Bars[601].Low = 98
	metric, trades := runBacktest("TESTUSDT", testConfig(), series, trend, trigger, series.Bars[600].OpenTime, series.Bars[604-1].CloseTime+1, true)
	if metric.Trades != 1 || len(trades) != 1 {
		t.Fatalf("expected one trade, metric=%d capture=%d", metric.Trades, len(trades))
	}
	trade := trades[0]
	if trade.EntryTime != series.Bars[601].OpenTime {
		t.Fatalf("signal at bar 600 filled at %d, expected next bar %d", trade.EntryTime, series.Bars[601].OpenTime)
	}
	if trade.Reason != "stop" {
		t.Fatalf("same-bar dual touch must stop first, got %s", trade.Reason)
	}
}

func TestTrendAlignmentWaitsForHigherTimeframeClose(t *testing.T) {
	trendSeries := syntheticSeries(601, 900_000, 100)
	trendSeries.TF = "15m"
	entry := syntheticSeries(2, 60_000, 100)
	entry.TF = "1m"
	closeTime := trendSeries.Bars[600].CloseTime
	entry.Bars[0].OpenTime = closeTime - 60_000
	entry.Bars[0].CloseTime = closeTime - 1
	entry.Bars[1].OpenTime = closeTime - 59_999
	entry.Bars[1].CloseTime = closeTime
	source := Signals{Long: make([]bool, len(trendSeries.Bars)), Short: make([]bool, len(trendSeries.Bars))}
	source.Long[600] = true
	aligned := alignTrend(trendSeries, entry, source)
	if aligned.Long[0] {
		t.Fatal("higher-timeframe state leaked before its close_time")
	}
	if !aligned.Long[1] {
		t.Fatal("higher-timeframe state was not visible once close_time completed")
	}
}

func TestGapForcesExitAtPriorClose(t *testing.T) {
	series := syntheticSeries(604, 60_000, 100)
	trend := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trigger := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trend.Long[600] = true
	trend.Long[601] = true
	trigger.Long[600] = true
	series.Bars[602].OpenTime += 60_000
	series.Bars[602].CloseTime += 60_000
	series.Bars[603].OpenTime += 60_000
	series.Bars[603].CloseTime += 60_000
	metric, trades := runBacktest("TESTUSDT", testConfig(), series, trend, trigger, series.Bars[600].OpenTime, series.Bars[603].CloseTime+1, true)
	if metric.Trades != 1 || trades[0].Reason != "data_gap" {
		t.Fatalf("expected gap exit, got %+v", trades)
	}
	if trades[0].ExitTime != series.Bars[601].CloseTime {
		t.Fatalf("gap exit used %d, expected prior close %d", trades[0].ExitTime, series.Bars[601].CloseTime)
	}
}

func TestFlatMarketRoundTripCostsTwelveBasisPoints(t *testing.T) {
	series := syntheticSeries(604, 60_000, 100)
	trend := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trigger := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trend.Long[600] = true
	trigger.Long[600] = true
	metric, trades := runBacktest("TESTUSDT", testConfig(), series, trend, trigger, series.Bars[600].OpenTime, series.Bars[603].CloseTime+1, true)
	if metric.Trades != 1 || trades[0].Reason != "trend_invalidation" {
		t.Fatalf("expected trend exit, got %+v", trades)
	}
	entryFill := 100 * (1 + slipPerSide)
	exitFill := 100 * (1 - slipPerSide)
	execution := (exitFill - entryFill) / entryFill
	expected := execution - feePerSide*(1+exitFill/entryFill)
	if math.Abs(trades[0].Net-expected) > 1e-12 {
		t.Fatalf("net=%0.12f expected=%0.12f", trades[0].Net, expected)
	}
	if math.Abs(trades[0].Net+0.0012) > 1e-6 {
		t.Fatalf("flat round trip should be approximately -12bp, got %.8f", trades[0].Net)
	}
}

func TestFlatShortRoundTripUsesActualFillNotional(t *testing.T) {
	series := syntheticSeries(604, 60_000, 100)
	trend := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trigger := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trend.Short[600] = true
	trigger.Short[600] = true
	metric, trades := runBacktest("TESTUSDT", testConfig(), series, trend, trigger, series.Bars[600].OpenTime, series.Bars[603].CloseTime+1, true)
	if metric.Trades != 1 || trades[0].Reason != "trend_invalidation" {
		t.Fatalf("expected one short trend exit, got %+v", trades)
	}
	entryFill := 100 * (1 - slipPerSide)
	exitFill := 100 * (1 + slipPerSide)
	execution := (exitFill - entryFill) / entryFill * -1
	fees := feePerSide * (1 + exitFill/entryFill)
	if math.Abs(trades[0].Execution-execution) > 1e-12 || math.Abs(trades[0].Fees-fees) > 1e-12 {
		t.Fatalf("short execution/fees mismatch: %+v", trades[0])
	}
	if math.Abs(trades[0].Net-(execution-fees)) > 1e-12 {
		t.Fatalf("short net=%0.12f expected=%0.12f", trades[0].Net, execution-fees)
	}
}

func TestOpenBeyondTargetUsesTargetBeforeSignalExit(t *testing.T) {
	series := syntheticSeries(604, 60_000, 100)
	trend := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trigger := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trend.Long[600] = true
	trigger.Long[600] = true
	series.Bars[602].Open = 105
	series.Bars[602].High = 105
	series.Bars[602].Low = 105
	series.Bars[602].Close = 105
	metric, trades := runBacktest("TESTUSDT", testConfig(), series, trend, trigger, series.Bars[600].OpenTime, series.Bars[603].CloseTime+1, true)
	if metric.Trades != 1 || len(trades) != 1 {
		t.Fatalf("expected one trade, got %+v", trades)
	}
	trade := trades[0]
	expectedTarget := 100 * (1 + slipPerSide) * 1.01
	if trade.Reason != "target" || trade.ExitTime != series.Bars[602].OpenTime {
		t.Fatalf("open bracket must precede signal exit, got %+v", trade)
	}
	if math.Abs(trade.ExitRaw-expectedTarget) > 1e-12 {
		t.Fatalf("favorable gap collected beyond target: exit=%f target=%f", trade.ExitRaw, expectedTarget)
	}
	expectedGross := (expectedTarget - 100) / 100
	if math.Abs(trade.Gross-expectedGross) > 1e-12 {
		t.Fatalf("raw gross=%f expected=%f", trade.Gross, expectedGross)
	}
}

func TestHigherTimeframeGapInvalidatesAtBoundary(t *testing.T) {
	trendSeries := syntheticSeries(602, 900_000, 100)
	trendSeries.TF = "15m"
	trendSeries.Bars[601].OpenTime += 900_000
	trendSeries.Bars[601].CloseTime += 900_000
	gapStart := trendSeries.Bars[600].OpenTime + trendSeries.StepMS
	entry := syntheticSeries(5, 60_000, 100)
	entry.TF = "1m"
	for index := range entry.Bars {
		entry.Bars[index].OpenTime = gapStart - 2*entry.StepMS + int64(index)*entry.StepMS
		entry.Bars[index].CloseTime = entry.Bars[index].OpenTime + entry.StepMS - 1
	}
	source := Signals{Long: make([]bool, len(trendSeries.Bars)), Short: make([]bool, len(trendSeries.Bars))}
	source.Long[600] = true
	aligned := alignTrend(trendSeries, entry, source)
	if !aligned.Long[1] {
		t.Fatal("last completed higher-timeframe state should remain valid before the gap boundary")
	}
	if !aligned.GapOpen[2] {
		t.Fatal("first execution open at the higher-timeframe gap was not marked")
	}
	if aligned.Long[2] {
		t.Fatal("stale higher-timeframe state remained tradable after the gap began")
	}
}

func TestHigherTimeframeGapClosesAtExecutionOpenAndBlocksReentry(t *testing.T) {
	series := syntheticSeries(605, 60_000, 100)
	trend := Signals{
		Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars)),
		GapOpen: make([]bool, len(series.Bars)),
	}
	trigger := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	trend.Long[600] = true
	trend.Long[601] = true
	trigger.Long[600] = true
	trigger.Long[601] = true
	trend.GapOpen[602] = true
	metric, trades := runBacktest("TESTUSDT", testConfig(), series, trend, trigger, series.Bars[600].OpenTime, series.Bars[604].CloseTime+1, true)
	if metric.Trades != 1 || len(trades) != 1 {
		t.Fatalf("gap should close once and block same-open reentry, got %+v", trades)
	}
	if trades[0].Reason != "data_gap" || trades[0].ExitTime != series.Bars[602].OpenTime {
		t.Fatalf("higher-timeframe gap exit mismatch: %+v", trades[0])
	}
}

func writeSeriesFixture(t *testing.T, path string, invalidCloseIndex int) {
	t.Helper()
	handle, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	writer := csv.NewWriter(handle)
	if err := writer.Write([]string{"open_time", "close_time", "open", "high", "low", "close"}); err != nil {
		t.Fatal(err)
	}
	for index := 0; index < warmupBars+2; index++ {
		openTime := int64(index) * 60_000
		closeTime := openTime + 60_000 - 1
		if index == invalidCloseIndex {
			closeTime++
		}
		row := []string{
			strconv.FormatInt(openTime, 10), strconv.FormatInt(closeTime, 10),
			"100", "101", "99", "100",
		}
		if err := writer.Write(row); err != nil {
			t.Fatal(err)
		}
	}
	writer.Flush()
	if err := writer.Error(); err != nil {
		t.Fatal(err)
	}
	if err := handle.Close(); err != nil {
		t.Fatal(err)
	}
}

func TestLoadSeriesRejectsNonCausalCloseTime(t *testing.T) {
	path := filepath.Join(t.TempDir(), "BAD_1m.csv")
	writeSeriesFixture(t, path, 600)
	_, err := loadSeries(path, "1m")
	if err == nil || !strings.Contains(err.Error(), "close_time") {
		t.Fatalf("expected close_time validation error, got %v", err)
	}
}

func TestCSVWritersFlushAndZeroTradesReplaceOldFile(t *testing.T) {
	directory := t.TempDir()
	metricsPath := filepath.Join(directory, "metrics.csv")
	metric := Metric{Config: testConfig(), Symbol: "TESTUSDT"}
	if err := writeMetrics(metricsPath, []Metric{metric}); err != nil {
		t.Fatal(err)
	}
	rows, err := countCSVDataRows(metricsPath)
	if err != nil || rows != 1 {
		t.Fatalf("metrics were not fully persisted: rows=%d err=%v", rows, err)
	}

	tradesPath := filepath.Join(directory, "trades.csv")
	oldTrade := Trade{ConfigID: "OLD", Symbol: "OLDUSDT", Side: 1, EntryRaw: 100, EntryFill: 100, ExitRaw: 100, ExitFill: 100}
	if err := writeTrades(tradesPath, []Trade{oldTrade}); err != nil {
		t.Fatal(err)
	}
	if err := writeTrades(tradesPath, nil); err != nil {
		t.Fatal(err)
	}
	rows, err = countCSVDataRows(tradesPath)
	if err != nil || rows != 0 {
		t.Fatalf("zero-trade run retained stale rows: rows=%d err=%v", rows, err)
	}
}
