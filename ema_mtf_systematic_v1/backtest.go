package main

import (
	"bufio"
	"crypto/sha256"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	engineVersion = "ema_mtf_strict_engine_2"
	warmupBars    = 600
	dayMS         = int64(86_400_000)
	maxHoldMS     = int64(24 * 60 * 60 * 1000)
	feePerSide    = 5.0 / 10_000.0
	slipPerSide   = 1.0 / 10_000.0
)

var tfStep = map[string]int64{
	"1m":  60_000,
	"3m":  180_000,
	"5m":  300_000,
	"15m": 900_000,
}

type Audit struct {
	Version         string   `json:"version"`
	Status          string   `json:"status"`
	StudyStartMS    int64    `json:"study_start_ms"`
	DevEndMS        int64    `json:"development_end_exclusive_ms"`
	OOSStartMS      int64    `json:"oos_start_inclusive_ms"`
	StudyEndMS      int64    `json:"study_end_exclusive_ms"`
	Screening       []string `json:"screening_symbols"`
	UniverseSHA256  string   `json:"universe_sha256"`
	ConfigsSHA256   string   `json:"configs_sha256"`
	ProtocolSHA256  string   `json:"protocol_sha256"`
	ArtifactsSHA256 string   `json:"source_artifacts_sha256"`
}

type SelectionManifest struct {
	Status                       string `json:"status"`
	OOSOutcomesRead              bool   `json:"oos_outcomes_read"`
	SelectionUsesDevelopmentOnly bool   `json:"selection_uses_development_only"`
	CandidateCount               int    `json:"candidate_count"`
	OOSConfigsHash               string `json:"oos_configs_sha256"`
	GridConfigsHash              string `json:"grid_configs_sha256"`
	EngineHash                   string `json:"engine_sha256"`
	EngineBinary                 string `json:"engine_binary_sha256"`
	EngineTestsHash              string `json:"engine_tests_sha256"`
	SelectorHash                 string `json:"selector_sha256"`
	PreparerHash                 string `json:"preparer_sha256"`
	GoModHash                    string `json:"go_mod_sha256"`
	ProtocolHash                 string `json:"protocol_sha256"`
	DataAuditHash                string `json:"data_audit_sha256"`
	UniverseHash                 string `json:"universe_sha256"`
	SourceArtifacts              string `json:"source_artifacts_sha256"`
	DevelopmentMetricsHash       string `json:"development_metrics_sha256"`
	DevelopmentSummaryHash       string `json:"development_summary_sha256"`
	DevelopmentRunHash           string `json:"development_run_sha256"`
	ScreenMetricsHash            string `json:"screen_metrics_sha256"`
	ScreenSummaryHash            string `json:"screen_summary_sha256"`
	ScreenRunHash                string `json:"screen_run_sha256"`
}

type Config struct {
	ID        string
	TrendTF   string
	EntryTF   string
	TrendRule string
	EntryRule string
	StopPct   float64
	TargetPct float64
}

type Bar struct {
	OpenTime  int64
	CloseTime int64
	Open      float64
	High      float64
	Low       float64
	Close     float64
}

type Series struct {
	TF     string
	StepMS int64
	Bars   []Bar
	EMA34  []float64
	EMA60  []float64
	EMA80  []float64
	EMA200 []float64
}

type Signals struct {
	Long    []bool
	Short   []bool
	GapOpen []bool
}

type Trade struct {
	ConfigID  string
	Symbol    string
	Side      int
	EntryTime int64
	ExitTime  int64
	EntryRaw  float64
	EntryFill float64
	ExitRaw   float64
	ExitFill  float64
	Gross     float64
	Execution float64
	Fees      float64
	Net       float64
	R         float64
	Reason    string
	Fold      int
}

type Metric struct {
	Config             Config
	Symbol             string
	Trades             int
	Wins               int
	GrossSum           float64
	ExecutionSum       float64
	FeeSum             float64
	NetSum             float64
	NetRSum            float64
	PositiveNet        float64
	NegativeNetAbs     float64
	WinSum             float64
	LossAbsSum         float64
	FoldTrades         [4]int
	FoldWins           [4]int
	FoldNet            [4]float64
	FoldR              [4]float64
	ExitTarget         int
	ExitStop           int
	ExitSignal         int
	ExitTrend          int
	ExitTimeout        int
	ExitGap            int
	ExitPhaseEnd       int
	AvailablePhaseBars int
	ExpectedPhaseBars  int
}

type SymbolResult struct {
	Symbol  string
	Metrics []Metric
	Trades  []Trade
	Err     error
}

type RunReport struct {
	Version              string   `json:"version"`
	Status               string   `json:"status"`
	Phase                string   `json:"phase"`
	CreatedAt            string   `json:"created_at"`
	StartedAtMS          int64    `json:"started_at_ms"`
	FinishedAtMS         int64    `json:"finished_at_ms"`
	ElapsedSeconds       float64  `json:"elapsed_seconds"`
	Symbols              int      `json:"symbols"`
	Configs              int      `json:"configs"`
	MetricRows           int      `json:"metric_rows"`
	TradeRows            int      `json:"trade_rows"`
	PhaseStartMS         int64    `json:"phase_start_ms"`
	PhaseEndExclusiveMS  int64    `json:"phase_end_exclusive_ms"`
	Workers              int      `json:"workers"`
	ConfigFile           string   `json:"config_file"`
	ConfigFileSHA256     string   `json:"config_file_sha256"`
	DataAuditSHA256      string   `json:"data_audit_sha256"`
	EngineSHA256         string   `json:"engine_sha256"`
	ProtocolSHA256       string   `json:"protocol_sha256"`
	SelectionManifest    string   `json:"selection_manifest,omitempty"`
	SelectionSHA256      string   `json:"selection_manifest_sha256,omitempty"`
	RealOrdersAllowed    bool     `json:"real_orders_allowed"`
	ExecutionAssumptions []string `json:"execution_assumptions"`
}

func mustReadJSON(path string, value any) error {
	payload, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(payload, value)
}

func fileSHA256(path string) (string, error) {
	handle, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer handle.Close()
	digest := sha256.New()
	if _, err := io.Copy(digest, handle); err != nil {
		return "", err
	}
	return hex.EncodeToString(digest.Sum(nil)), nil
}

func headerMap(header []string) map[string]int {
	result := make(map[string]int, len(header))
	for index, name := range header {
		result[strings.TrimSpace(name)] = index
	}
	return result
}

func requiredIndex(columns map[string]int, name string) (int, error) {
	index, ok := columns[name]
	if !ok {
		return 0, fmt.Errorf("missing CSV column %q", name)
	}
	return index, nil
}

func loadUniverse(path string) ([]string, error) {
	handle, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer handle.Close()
	reader := csv.NewReader(bufio.NewReaderSize(handle, 1<<20))
	header, err := reader.Read()
	if err != nil {
		return nil, err
	}
	columns := headerMap(header)
	symbolIndex, err := requiredIndex(columns, "symbol")
	if err != nil {
		return nil, err
	}
	rankIndex, err := requiredIndex(columns, "universe_rank")
	if err != nil {
		return nil, err
	}
	type item struct {
		symbol string
		rank   int
	}
	items := []item{}
	for {
		row, readErr := reader.Read()
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return nil, readErr
		}
		rank, parseErr := strconv.Atoi(row[rankIndex])
		if parseErr != nil {
			return nil, parseErr
		}
		items = append(items, item{symbol: row[symbolIndex], rank: rank})
	}
	sort.Slice(items, func(i, j int) bool { return items[i].rank < items[j].rank })
	result := make([]string, len(items))
	for index, item := range items {
		result[index] = item.symbol
	}
	return result, nil
}

func loadConfigs(path string) ([]Config, error) {
	handle, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer handle.Close()
	reader := csv.NewReader(bufio.NewReaderSize(handle, 1<<20))
	header, err := reader.Read()
	if err != nil {
		return nil, err
	}
	columns := headerMap(header)
	names := []string{"config_id", "trend_tf", "entry_tf", "trend_rule", "entry_rule", "stop_pct", "target_pct"}
	indices := map[string]int{}
	for _, name := range names {
		index, indexErr := requiredIndex(columns, name)
		if indexErr != nil {
			return nil, indexErr
		}
		indices[name] = index
	}
	configs := []Config{}
	seen := map[string]bool{}
	for {
		row, readErr := reader.Read()
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return nil, readErr
		}
		stop, parseErr := strconv.ParseFloat(row[indices["stop_pct"]], 64)
		if parseErr != nil {
			return nil, parseErr
		}
		target, parseErr := strconv.ParseFloat(row[indices["target_pct"]], 64)
		if parseErr != nil {
			return nil, parseErr
		}
		config := Config{
			ID:        row[indices["config_id"]],
			TrendTF:   row[indices["trend_tf"]],
			EntryTF:   row[indices["entry_tf"]],
			TrendRule: row[indices["trend_rule"]],
			EntryRule: row[indices["entry_rule"]],
			StopPct:   stop / 100.0,
			TargetPct: target / 100.0,
		}
		if seen[config.ID] {
			return nil, fmt.Errorf("duplicate config id %s", config.ID)
		}
		seen[config.ID] = true
		if config.StopPct != config.TargetPct {
			return nil, fmt.Errorf("config %s is not 1:1", config.ID)
		}
		if _, ok := tfStep[config.TrendTF]; !ok {
			return nil, fmt.Errorf("unknown trend timeframe %s", config.TrendTF)
		}
		if _, ok := tfStep[config.EntryTF]; !ok {
			return nil, fmt.Errorf("unknown entry timeframe %s", config.EntryTF)
		}
		if tfStep[config.TrendTF] < tfStep[config.EntryTF] {
			return nil, fmt.Errorf("trend timeframe below entry timeframe for %s", config.ID)
		}
		configs = append(configs, config)
	}
	sort.Slice(configs, func(i, j int) bool { return configs[i].ID < configs[j].ID })
	return configs, nil
}

func parseInt64(value string) (int64, error) {
	parsed, err := strconv.ParseInt(value, 10, 64)
	if err != nil {
		return 0, err
	}
	return parsed, nil
}

func parseFloat(value string) (float64, error) {
	parsed, err := strconv.ParseFloat(value, 64)
	if err != nil || math.IsNaN(parsed) || math.IsInf(parsed, 0) {
		return 0, fmt.Errorf("invalid float %q", value)
	}
	return parsed, nil
}

func ema(close []float64, length int) []float64 {
	result := make([]float64, len(close))
	if len(close) == 0 {
		return result
	}
	alpha := 2.0 / float64(length+1)
	result[0] = close[0]
	for index := 1; index < len(close); index++ {
		result[index] = alpha*close[index] + (1.0-alpha)*result[index-1]
	}
	return result
}

func loadSeries(path, timeframe string) (*Series, error) {
	step, ok := tfStep[timeframe]
	if !ok {
		return nil, fmt.Errorf("unknown timeframe %q", timeframe)
	}
	handle, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer handle.Close()
	reader := csv.NewReader(bufio.NewReaderSize(handle, 4<<20))
	header, err := reader.Read()
	if err != nil {
		return nil, err
	}
	columns := headerMap(header)
	names := []string{"open_time", "close_time", "open", "high", "low", "close"}
	indices := map[string]int{}
	for _, name := range names {
		index, indexErr := requiredIndex(columns, name)
		if indexErr != nil {
			return nil, fmt.Errorf("%s: %w", path, indexErr)
		}
		indices[name] = index
	}
	bars := []Bar{}
	closeValues := []float64{}
	for line := 2; ; line++ {
		row, readErr := reader.Read()
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return nil, fmt.Errorf("%s line %d: %w", path, line, readErr)
		}
		openTime, parseErr := parseInt64(row[indices["open_time"]])
		if parseErr != nil {
			return nil, fmt.Errorf("%s line %d open_time: %w", path, line, parseErr)
		}
		closeTime, parseErr := parseInt64(row[indices["close_time"]])
		if parseErr != nil {
			return nil, fmt.Errorf("%s line %d close_time: %w", path, line, parseErr)
		}
		openValue, parseErr := parseFloat(row[indices["open"]])
		if parseErr != nil {
			return nil, fmt.Errorf("%s line %d open: %w", path, line, parseErr)
		}
		high, parseErr := parseFloat(row[indices["high"]])
		if parseErr != nil {
			return nil, fmt.Errorf("%s line %d high: %w", path, line, parseErr)
		}
		low, parseErr := parseFloat(row[indices["low"]])
		if parseErr != nil {
			return nil, fmt.Errorf("%s line %d low: %w", path, line, parseErr)
		}
		closeValue, parseErr := parseFloat(row[indices["close"]])
		if parseErr != nil {
			return nil, fmt.Errorf("%s line %d close: %w", path, line, parseErr)
		}
		if openValue <= 0 || high <= 0 || low <= 0 || closeValue <= 0 ||
			high < math.Max(openValue, closeValue) || low > math.Min(openValue, closeValue) || high < low {
			return nil, fmt.Errorf("%s line %d invalid OHLC", path, line)
		}
		if openTime%step != 0 {
			return nil, fmt.Errorf("%s line %d open_time is off the %s grid", path, line, timeframe)
		}
		if closeTime != openTime+step-1 {
			return nil, fmt.Errorf(
				"%s line %d close_time=%d, expected %d for %s",
				path, line, closeTime, openTime+step-1, timeframe,
			)
		}
		if len(bars) > 0 {
			previous := bars[len(bars)-1]
			if openTime <= previous.OpenTime || closeTime <= previous.CloseTime {
				return nil, fmt.Errorf("%s line %d timestamps not strictly increasing", path, line)
			}
			if previous.CloseTime >= openTime {
				return nil, fmt.Errorf("%s line %d overlaps the previous bar", path, line)
			}
		}
		bars = append(bars, Bar{OpenTime: openTime, CloseTime: closeTime, Open: openValue, High: high, Low: low, Close: closeValue})
		closeValues = append(closeValues, closeValue)
	}
	if len(bars) < warmupBars+2 {
		return nil, fmt.Errorf("%s has only %d bars", path, len(bars))
	}
	return &Series{
		TF: timeframe, StepMS: step, Bars: bars,
		EMA34: ema(closeValues, 34), EMA60: ema(closeValues, 60),
		EMA80: ema(closeValues, 80), EMA200: ema(closeValues, 200),
	}, nil
}

func trendState(series *Series, rule string) Signals {
	result := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	for index := warmupBars - 1; index < len(series.Bars); index++ {
		closeValue := series.Bars[index].Close
		e34, e60, e80, e200 := series.EMA34[index], series.EMA60[index], series.EMA80[index], series.EMA200[index]
		switch rule {
		case "T1_34_60":
			result.Long[index] = closeValue > e60 && e34 > e60
			result.Short[index] = closeValue < e60 && e34 < e60
		case "T2_34_80":
			result.Long[index] = closeValue > e80 && e34 > e80
			result.Short[index] = closeValue < e80 && e34 < e80
		case "T3_34_200":
			result.Long[index] = closeValue > e200 && e34 > e200
			result.Short[index] = closeValue < e200 && e34 < e200
		case "T4_34_60_80":
			result.Long[index] = closeValue > e34 && e34 > e60 && e60 > e80
			result.Short[index] = closeValue < e34 && e34 < e60 && e60 < e80
		case "T5_full_stack":
			result.Long[index] = closeValue > e34 && e34 > e60 && e60 > e80 && e80 > e200
			result.Short[index] = closeValue < e34 && e34 < e60 && e60 < e80 && e80 < e200
		default:
			panic("unknown trend rule " + rule)
		}
	}
	return result
}

func alignTrend(trend *Series, entry *Series, source Signals) Signals {
	if trend.TF == entry.TF {
		return source
	}
	result := Signals{
		Long: make([]bool, len(entry.Bars)), Short: make([]bool, len(entry.Bars)),
		GapOpen: make([]bool, len(entry.Bars)),
	}
	for index := warmupBars - 1; index < len(trend.Bars); index++ {
		nextContiguous := index+1 < len(trend.Bars) &&
			trend.Bars[index+1].OpenTime-trend.Bars[index].OpenTime == trend.StepMS
		if nextContiguous {
			continue
		}
		gapStart := trend.Bars[index].OpenTime + trend.StepMS
		entryIndex := sort.Search(len(entry.Bars), func(candidate int) bool {
			return entry.Bars[candidate].OpenTime >= gapStart
		})
		if entryIndex < len(entry.Bars) {
			result.GapOpen[entryIndex] = true
		}
	}
	trendIndex := -1
	for entryIndex, bar := range entry.Bars {
		for trendIndex+1 < len(trend.Bars) && trend.Bars[trendIndex+1].CloseTime <= bar.CloseTime {
			trendIndex++
		}
		if trendIndex < warmupBars-1 {
			continue
		}
		currentTrend := trend.Bars[trendIndex]
		nextContiguous := trendIndex+1 < len(trend.Bars) &&
			trend.Bars[trendIndex+1].OpenTime-currentTrend.OpenTime == trend.StepMS
		if !nextContiguous && bar.CloseTime >= currentTrend.OpenTime+trend.StepMS {
			continue
		}
		age := bar.CloseTime - currentTrend.CloseTime
		if age < 0 || age >= trend.StepMS {
			continue
		}
		result.Long[entryIndex] = source.Long[trendIndex]
		result.Short[entryIndex] = source.Short[trendIndex]
	}
	return result
}

func entrySignals(series *Series, rule string) Signals {
	result := Signals{Long: make([]bool, len(series.Bars)), Short: make([]bool, len(series.Bars))}
	for index := warmupBars; index < len(series.Bars); index++ {
		if series.Bars[index].OpenTime-series.Bars[index-1].OpenTime != series.StepMS {
			continue
		}
		closeNow, closePrev := series.Bars[index].Close, series.Bars[index-1].Close
		e34, p34 := series.EMA34[index], series.EMA34[index-1]
		e60, p60 := series.EMA60[index], series.EMA60[index-1]
		e80, p80 := series.EMA80[index], series.EMA80[index-1]
		switch rule {
		case "E1_close_cross_34":
			result.Long[index] = closePrev <= p34 && closeNow > e34
			result.Short[index] = closePrev >= p34 && closeNow < e34
		case "E2_ema34_cross_60":
			result.Long[index] = p34 <= p60 && e34 > e60
			result.Short[index] = p34 >= p60 && e34 < e60
		case "E3_ema34_cross_80":
			result.Long[index] = p34 <= p80 && e34 > e80
			result.Short[index] = p34 >= p80 && e34 < e80
		case "E4_stack_activation":
			longNow := closeNow > e34 && e34 > e60 && e60 > e80
			longPrev := closePrev > p34 && p34 > p60 && p60 > p80
			shortNow := closeNow < e34 && e34 < e60 && e60 < e80
			shortPrev := closePrev < p34 && p34 < p60 && p60 < p80
			result.Long[index] = longNow && !longPrev
			result.Short[index] = shortNow && !shortPrev
		default:
			panic("unknown entry rule " + rule)
		}
	}
	return result
}

func reversal(series *Series, index, side int) bool {
	if index < warmupBars-1 {
		return false
	}
	if side == 1 {
		return series.Bars[index].Close < series.EMA34[index] && series.EMA34[index] < series.EMA60[index]
	}
	return series.Bars[index].Close > series.EMA34[index] && series.EMA34[index] > series.EMA60[index]
}

func foldFor(entryTime, start, end int64) int {
	if entryTime <= start {
		return 0
	}
	span := end - start
	fold := int((entryTime - start) * 4 / span)
	if fold < 0 {
		return 0
	}
	if fold > 3 {
		return 3
	}
	return fold
}

func firstBarAtOrAfter(bars []Bar, timestamp int64) int {
	return sort.Search(len(bars), func(index int) bool { return bars[index].OpenTime >= timestamp })
}

func firstBarAtOrAfterEnd(bars []Bar, timestamp int64) int {
	return sort.Search(len(bars), func(index int) bool { return bars[index].OpenTime >= timestamp })
}

func runBacktest(symbol string, config Config, entry *Series, trend Signals, trigger Signals, startMS, endMS int64, capture bool) (Metric, []Trade) {
	metric := Metric{Config: config, Symbol: symbol}
	first := firstBarAtOrAfter(entry.Bars, startMS)
	afterLast := firstBarAtOrAfterEnd(entry.Bars, endMS)
	if first >= afterLast || first >= len(entry.Bars) {
		return metric, nil
	}
	last := afterLast - 1
	metric.AvailablePhaseBars = last - first + 1
	metric.ExpectedPhaseBars = int((endMS - startMS) / entry.StepMS)

	position := 0
	entryTime := int64(0)
	entryRaw, entryFill := 0.0, 0.0
	stopPrice, targetPrice := 0.0, 0.0
	trades := []Trade{}

	closePosition := func(exitTime int64, rawExit float64, reason string) {
		exitFill := rawExit * (1.0 - slipPerSide*float64(position))
		gross := (rawExit - entryRaw) / entryRaw * float64(position)
		execution := (exitFill - entryFill) / entryFill * float64(position)
		fees := feePerSide * (1.0 + exitFill/entryFill)
		net := execution - fees
		risk := config.StopPct
		fold := foldFor(entryTime, startMS, endMS)
		trade := Trade{
			ConfigID: config.ID, Symbol: symbol, Side: position,
			EntryTime: entryTime, ExitTime: exitTime,
			EntryRaw: entryRaw, EntryFill: entryFill, ExitRaw: rawExit, ExitFill: exitFill,
			Gross: gross, Execution: execution, Fees: fees,
			Net: net, R: net / risk, Reason: reason, Fold: fold,
		}
		metric.Trades++
		metric.GrossSum += gross
		metric.ExecutionSum += execution
		metric.FeeSum += fees
		metric.NetSum += net
		metric.NetRSum += trade.R
		metric.FoldTrades[fold]++
		metric.FoldNet[fold] += net
		metric.FoldR[fold] += trade.R
		if net > 0 {
			metric.Wins++
			metric.PositiveNet += net
			metric.WinSum += net
			metric.FoldWins[fold]++
		} else {
			metric.NegativeNetAbs += -net
			metric.LossAbsSum += -net
		}
		switch reason {
		case "target":
			metric.ExitTarget++
		case "stop":
			metric.ExitStop++
		case "signal_reversal":
			metric.ExitSignal++
		case "trend_invalidation":
			metric.ExitTrend++
		case "timeout":
			metric.ExitTimeout++
		case "data_gap":
			metric.ExitGap++
		case "phase_end":
			metric.ExitPhaseEnd++
		}
		if capture {
			trades = append(trades, trade)
		}
		position = 0
	}

	for index := first; index <= last; index++ {
		bar := entry.Bars[index]
		previousContiguous := index > 0 && bar.OpenTime-entry.Bars[index-1].OpenTime == entry.StepMS
		previousDecisionInPhase := previousContiguous && entry.Bars[index-1].CloseTime >= startMS

		// A carried position's bracket has priority at the open. This prevents a
		// signal, timeout, or data-quality exit from collecting a favorable gap
		// beyond the configured take-profit limit.
		if position != 0 {
			stopAtOpen := (position == 1 && bar.Open <= stopPrice) ||
				(position == -1 && bar.Open >= stopPrice)
			targetAtOpen := (position == 1 && bar.Open >= targetPrice) ||
				(position == -1 && bar.Open <= targetPrice)
			if stopAtOpen {
				closePosition(bar.OpenTime, bar.Open, "stop")
			} else if targetAtOpen {
				closePosition(bar.OpenTime, targetPrice, "target")
			}
		}

		if position != 0 && index < len(trend.GapOpen) && trend.GapOpen[index] {
			closePosition(bar.OpenTime, bar.Open, "data_gap")
		}

		if position != 0 {
			reason := ""
			if bar.OpenTime-entryTime >= maxHoldMS {
				reason = "timeout"
			} else if previousDecisionInPhase {
				if (position == 1 && !trend.Long[index-1]) || (position == -1 && !trend.Short[index-1]) {
					reason = "trend_invalidation"
				} else if reversal(entry, index-1, position) {
					reason = "signal_reversal"
				}
			}
			if reason != "" {
				closePosition(bar.OpenTime, bar.Open, reason)
			}
		}

		trendGapAtOpen := index < len(trend.GapOpen) && trend.GapOpen[index]
		if position == 0 && previousDecisionInPhase && !trendGapAtOpen {
			longEntry := trigger.Long[index-1] && trend.Long[index-1]
			shortEntry := trigger.Short[index-1] && trend.Short[index-1]
			if longEntry != shortEntry {
				if longEntry {
					position = 1
				} else {
					position = -1
				}
				entryTime = bar.OpenTime
				entryRaw = bar.Open
				entryFill = entryRaw * (1.0 + slipPerSide*float64(position))
				stopPrice = entryFill * (1.0 - config.StopPct*float64(position))
				targetPrice = entryFill * (1.0 + config.TargetPct*float64(position))
			}
		}

		if position != 0 {
			stopHit, targetHit := false, false
			if position == 1 {
				stopHit = bar.Low <= stopPrice
				targetHit = bar.High >= targetPrice
			} else {
				stopHit = bar.High >= stopPrice
				targetHit = bar.Low <= targetPrice
			}
			if stopHit {
				rawExit := stopPrice
				if position == 1 && bar.Open < rawExit {
					rawExit = bar.Open
				}
				if position == -1 && bar.Open > rawExit {
					rawExit = bar.Open
				}
				closePosition(bar.CloseTime, rawExit, "stop")
			} else if targetHit {
				closePosition(bar.CloseTime, targetPrice, "target")
			}
		}

		if position != 0 {
			nextContiguous := index < last && entry.Bars[index+1].OpenTime-bar.OpenTime == entry.StepMS
			if index == last {
				reason := "phase_end"
				if bar.OpenTime+entry.StepMS < endMS {
					reason = "data_gap"
				}
				closePosition(bar.CloseTime, bar.Close, reason)
			} else if !nextContiguous {
				closePosition(bar.CloseTime, bar.Close, "data_gap")
			}
		}
	}
	return metric, trades
}

func processSymbol(symbol, dataRoot string, configs []Config, startMS, endMS int64, capture bool) SymbolResult {
	series := map[string]*Series{}
	for _, timeframe := range []string{"1m", "3m", "5m", "15m"} {
		path := filepath.Join(dataRoot, timeframe, fmt.Sprintf("%s_%s.csv", symbol, timeframe))
		loaded, err := loadSeries(path, timeframe)
		if err != nil {
			return SymbolResult{Symbol: symbol, Err: err}
		}
		series[timeframe] = loaded
	}

	entryCache := map[string]Signals{}
	trendBase := map[string]Signals{}
	trendAligned := map[string]Signals{}
	for _, config := range configs {
		entryKey := config.EntryTF + "|" + config.EntryRule
		if _, ok := entryCache[entryKey]; !ok {
			entryCache[entryKey] = entrySignals(series[config.EntryTF], config.EntryRule)
		}
		baseKey := config.TrendTF + "|" + config.TrendRule
		base, ok := trendBase[baseKey]
		if !ok {
			base = trendState(series[config.TrendTF], config.TrendRule)
			trendBase[baseKey] = base
		}
		alignedKey := config.TrendTF + "|" + config.EntryTF + "|" + config.TrendRule
		if _, ok := trendAligned[alignedKey]; !ok {
			trendAligned[alignedKey] = alignTrend(series[config.TrendTF], series[config.EntryTF], base)
		}
	}

	metrics := make([]Metric, 0, len(configs))
	allTrades := []Trade{}
	for _, config := range configs {
		entryKey := config.EntryTF + "|" + config.EntryRule
		trendKey := config.TrendTF + "|" + config.EntryTF + "|" + config.TrendRule
		metric, trades := runBacktest(
			symbol, config, series[config.EntryTF], trendAligned[trendKey], entryCache[entryKey], startMS, endMS, capture,
		)
		metrics = append(metrics, metric)
		allTrades = append(allTrades, trades...)
	}
	return SymbolResult{Symbol: symbol, Metrics: metrics, Trades: allTrades}
}

func formatFloat(value float64) string {
	return strconv.FormatFloat(value, 'g', 12, 64)
}

func countCSVDataRows(path string) (int, error) {
	handle, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer handle.Close()
	reader := csv.NewReader(bufio.NewReaderSize(handle, 1<<20))
	if _, err := reader.Read(); err != nil {
		return 0, fmt.Errorf("read CSV header: %w", err)
	}
	rows := 0
	for {
		_, err := reader.Read()
		if errors.Is(err, io.EOF) {
			return rows, nil
		}
		if err != nil {
			return 0, fmt.Errorf("read CSV row %d: %w", rows+2, err)
		}
		rows++
	}
}

func writeCSVAtomically(path string, header []string, expectedRows int, writeRows func(*csv.Writer) error) (resultErr error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	temporary := path + ".tmp"
	handle, err := os.Create(temporary)
	if err != nil {
		return err
	}
	closed := false
	committed := false
	defer func() {
		if !closed {
			_ = handle.Close()
		}
		if !committed {
			_ = os.Remove(temporary)
		}
	}()
	buffer := bufio.NewWriterSize(handle, 4<<20)
	writer := csv.NewWriter(buffer)
	if err := writer.Write(header); err != nil {
		return err
	}
	if err := writeRows(writer); err != nil {
		return err
	}
	writer.Flush()
	if err := writer.Error(); err != nil {
		return err
	}
	if err := buffer.Flush(); err != nil {
		return err
	}
	if err := handle.Sync(); err != nil {
		return err
	}
	if err := handle.Close(); err != nil {
		return err
	}
	closed = true
	actualRows, err := countCSVDataRows(temporary)
	if err != nil {
		return err
	}
	if actualRows != expectedRows {
		return fmt.Errorf("CSV row verification failed for %s: expected=%d actual=%d", path, expectedRows, actualRows)
	}
	if err := os.Rename(temporary, path); err != nil {
		return err
	}
	committed = true
	return nil
}

func writeMetrics(path string, metrics []Metric) error {
	header := []string{
		"config_id", "symbol", "trend_tf", "entry_tf", "trend_rule", "entry_rule", "stop_pct", "target_pct",
		"trades", "wins", "losses", "winrate_pct", "gross_sum_pct", "execution_sum_pct", "fee_sum_pct", "net_sum_pct", "net_r_sum",
		"positive_net_sum_pct", "negative_net_abs_sum_pct", "avg_win_pct", "avg_loss_abs_pct", "payoff_ratio", "profit_factor",
		"fold1_trades", "fold1_wins", "fold1_net_pct", "fold1_r",
		"fold2_trades", "fold2_wins", "fold2_net_pct", "fold2_r",
		"fold3_trades", "fold3_wins", "fold3_net_pct", "fold3_r",
		"fold4_trades", "fold4_wins", "fold4_net_pct", "fold4_r",
		"exit_target", "exit_stop", "exit_signal", "exit_trend", "exit_timeout", "exit_gap", "exit_phase_end",
		"available_phase_bars", "expected_phase_bars",
	}
	return writeCSVAtomically(path, header, len(metrics), func(writer *csv.Writer) error {
		for _, metric := range metrics {
			losses := metric.Trades - metric.Wins
			winRate, avgWin, avgLoss, payoff, pf := 0.0, 0.0, 0.0, 0.0, 0.0
			if metric.Trades > 0 {
				winRate = float64(metric.Wins) / float64(metric.Trades) * 100.0
			}
			if metric.Wins > 0 {
				avgWin = metric.WinSum / float64(metric.Wins) * 100.0
			}
			if losses > 0 {
				avgLoss = metric.LossAbsSum / float64(losses) * 100.0
			}
			if avgLoss > 0 {
				payoff = avgWin / avgLoss
			}
			if metric.NegativeNetAbs > 0 {
				pf = metric.PositiveNet / metric.NegativeNetAbs
			} else if metric.PositiveNet > 0 {
				pf = math.Inf(1)
			}
			row := []string{
				metric.Config.ID, metric.Symbol, metric.Config.TrendTF, metric.Config.EntryTF,
				metric.Config.TrendRule, metric.Config.EntryRule,
				formatFloat(metric.Config.StopPct * 100), formatFloat(metric.Config.TargetPct * 100),
				strconv.Itoa(metric.Trades), strconv.Itoa(metric.Wins), strconv.Itoa(losses), formatFloat(winRate),
				formatFloat(metric.GrossSum * 100), formatFloat(metric.ExecutionSum * 100), formatFloat(metric.FeeSum * 100),
				formatFloat(metric.NetSum * 100), formatFloat(metric.NetRSum),
				formatFloat(metric.PositiveNet * 100), formatFloat(metric.NegativeNetAbs * 100),
				formatFloat(avgWin), formatFloat(avgLoss), formatFloat(payoff), formatFloat(pf),
			}
			for fold := 0; fold < 4; fold++ {
				row = append(row,
					strconv.Itoa(metric.FoldTrades[fold]), strconv.Itoa(metric.FoldWins[fold]),
					formatFloat(metric.FoldNet[fold]*100), formatFloat(metric.FoldR[fold]),
				)
			}
			row = append(row,
				strconv.Itoa(metric.ExitTarget), strconv.Itoa(metric.ExitStop), strconv.Itoa(metric.ExitSignal),
				strconv.Itoa(metric.ExitTrend), strconv.Itoa(metric.ExitTimeout), strconv.Itoa(metric.ExitGap),
				strconv.Itoa(metric.ExitPhaseEnd), strconv.Itoa(metric.AvailablePhaseBars), strconv.Itoa(metric.ExpectedPhaseBars),
			)
			if err := writer.Write(row); err != nil {
				return err
			}
		}
		return nil
	})
}

func writeTrades(path string, trades []Trade) error {
	header := []string{
		"config_id", "symbol", "side", "entry_time_ms", "exit_time_ms", "entry_raw", "entry_fill",
		"exit_raw", "exit_fill", "gross_return_pct", "execution_return_pct", "fees_pct", "net_return_pct", "net_r", "exit_reason", "fold",
	}
	return writeCSVAtomically(path, header, len(trades), func(writer *csv.Writer) error {
		for _, trade := range trades {
			row := []string{
				trade.ConfigID, trade.Symbol, strconv.Itoa(trade.Side), strconv.FormatInt(trade.EntryTime, 10), strconv.FormatInt(trade.ExitTime, 10),
				formatFloat(trade.EntryRaw), formatFloat(trade.EntryFill), formatFloat(trade.ExitRaw), formatFloat(trade.ExitFill),
				formatFloat(trade.Gross * 100), formatFloat(trade.Execution * 100), formatFloat(trade.Fees * 100),
				formatFloat(trade.Net * 100), formatFloat(trade.R), trade.Reason, strconv.Itoa(trade.Fold + 1),
			}
			if err := writer.Write(row); err != nil {
				return err
			}
		}
		return nil
	})
}

func atomicJSON(path string, value any) error {
	payload, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	payload = append(payload, '\n')
	temporary := path + ".tmp"
	if err := os.WriteFile(temporary, payload, 0o644); err != nil {
		return err
	}
	return os.Rename(temporary, path)
}

func verifyOOS(selectionPath, configPath, enginePath, protocolPath, auditPath, universePath, artifactsPath string) (string, error) {
	if selectionPath == "" {
		return "", errors.New("oos phase requires --selection-manifest")
	}
	selection := SelectionManifest{}
	if err := mustReadJSON(selectionPath, &selection); err != nil {
		return "", err
	}
	if selection.Status != "FROZEN_BEFORE_OOS" {
		return "", fmt.Errorf("unexpected selection status %q", selection.Status)
	}
	if selection.OOSOutcomesRead {
		return "", errors.New("selection manifest says OOS outcomes were already read")
	}
	if !selection.SelectionUsesDevelopmentOnly {
		return "", errors.New("selection was not declared development-only")
	}
	if selection.CandidateCount != 10 {
		return "", fmt.Errorf("selection manifest candidate_count=%d, expected 10", selection.CandidateCount)
	}
	executablePath, err := os.Executable()
	if err != nil {
		return "", err
	}
	experimentRoot := filepath.Dir(enginePath)
	resultsRoot := filepath.Dir(auditPath)
	checks := []struct {
		path     string
		expected string
		name     string
	}{
		{configPath, selection.OOSConfigsHash, "oos configs"},
		{filepath.Join(resultsRoot, "configs.csv"), selection.GridConfigsHash, "1000-config grid"},
		{enginePath, selection.EngineHash, "engine"},
		{executablePath, selection.EngineBinary, "engine binary"},
		{filepath.Join(experimentRoot, "backtest_test.go"), selection.EngineTestsHash, "engine tests"},
		{filepath.Join(experimentRoot, "select_candidates.py"), selection.SelectorHash, "selector"},
		{filepath.Join(experimentRoot, "prepare_experiment.py"), selection.PreparerHash, "preparer"},
		{filepath.Join(experimentRoot, "go.mod"), selection.GoModHash, "go module"},
		{protocolPath, selection.ProtocolHash, "protocol"},
		{auditPath, selection.DataAuditHash, "data audit"},
		{universePath, selection.UniverseHash, "universe"},
		{artifactsPath, selection.SourceArtifacts, "source artifacts"},
		{filepath.Join(resultsRoot, "metrics_dev.csv"), selection.DevelopmentMetricsHash, "development metrics"},
		{filepath.Join(resultsRoot, "dev_summary.csv"), selection.DevelopmentSummaryHash, "development summary"},
		{filepath.Join(resultsRoot, "run_dev.json"), selection.DevelopmentRunHash, "development run"},
		{filepath.Join(resultsRoot, "metrics_screen.csv"), selection.ScreenMetricsHash, "screen metrics"},
		{filepath.Join(resultsRoot, "screen_summary.csv"), selection.ScreenSummaryHash, "screen summary"},
		{filepath.Join(resultsRoot, "run_screen.json"), selection.ScreenRunHash, "screen run"},
	}
	for _, check := range checks {
		actual, err := fileSHA256(check.path)
		if err != nil {
			return "", err
		}
		if actual != check.expected {
			return "", fmt.Errorf("%s hash mismatch expected=%s actual=%s", check.name, check.expected, actual)
		}
	}
	return fileSHA256(selectionPath)
}

func main() {
	phase := flag.String("phase", "screen", "screen, dev, or oos")
	root := flag.String("root", ".", "experiment directory")
	configFile := flag.String("config-file", "", "config CSV; defaults by phase")
	workers := flag.Int("workers", 0, "parallel symbol workers")
	selectionManifest := flag.String("selection-manifest", "", "required frozen manifest for oos")
	flag.Parse()

	started := time.Now()
	if *workers <= 0 {
		*workers = runtime.NumCPU()
		if *workers > 8 {
			*workers = 8
		}
	}
	if *workers < 1 || *workers > 32 {
		fmt.Fprintln(os.Stderr, "workers must be in [1,32]")
		os.Exit(2)
	}

	experimentRoot, err := filepath.Abs(*root)
	if err != nil {
		panic(err)
	}
	resultsRoot := filepath.Join(experimentRoot, "results")
	auditPath := filepath.Join(resultsRoot, "data_audit.json")
	universePath := filepath.Join(resultsRoot, "universe.csv")
	artifactsPath := filepath.Join(resultsRoot, "source_artifacts.csv")
	protocolPath := filepath.Join(experimentRoot, "PROTOCOL.md")
	enginePath := filepath.Join(experimentRoot, "backtest.go")
	dataRoot := filepath.Join(filepath.Dir(experimentRoot), "kline_1mos")
	audit := Audit{}
	if err := mustReadJSON(auditPath, &audit); err != nil {
		panic(err)
	}
	if audit.Status != "PASS" {
		panic("data audit is not PASS")
	}
	universe, err := loadUniverse(universePath)
	if err != nil {
		panic(err)
	}
	if len(universe) != 100 {
		panic(fmt.Sprintf("expected 100 symbols, got %d", len(universe)))
	}

	defaultConfig := map[string]string{
		"screen": filepath.Join(resultsRoot, "configs.csv"),
		"dev":    filepath.Join(resultsRoot, "configs.csv"),
		"oos":    filepath.Join(resultsRoot, "oos_configs.csv"),
	}
	if *configFile == "" {
		*configFile = defaultConfig[*phase]
	}
	configs, err := loadConfigs(*configFile)
	if err != nil {
		panic(err)
	}
	if len(configs) == 0 {
		panic("no configs")
	}

	startMS, endMS := audit.StudyStartMS, audit.DevEndMS
	symbols := universe
	captureTrades := false
	selectionHash := ""
	switch *phase {
	case "screen":
		symbols = audit.Screening
		if len(configs) != 1000 || len(symbols) != 20 {
			panic(fmt.Sprintf("screen requires 1000 configs and 20 symbols, got %d/%d", len(configs), len(symbols)))
		}
	case "dev":
		if len(configs) != 1000 {
			panic(fmt.Sprintf("dev requires all 1000 configs, got %d", len(configs)))
		}
	case "oos":
		startMS, endMS = audit.OOSStartMS, audit.StudyEndMS
		captureTrades = true
		selectionHash, err = verifyOOS(*selectionManifest, *configFile, enginePath, protocolPath, auditPath, universePath, artifactsPath)
		if err != nil {
			panic(err)
		}
		if len(configs) != 10 {
			panic(fmt.Sprintf("oos requires 10 frozen configs, got %d", len(configs)))
		}
	default:
		panic("phase must be screen, dev, or oos")
	}
	for timeframe, step := range tfStep {
		if startMS%step != 0 || endMS%step != 0 {
			panic(fmt.Sprintf("phase boundaries are not aligned to %s: [%d,%d)", timeframe, startMS, endMS))
		}
	}

	fmt.Printf("[%s] start symbols=%d configs=%d workers=%d range=[%d,%d)\n", *phase, len(symbols), len(configs), *workers, startMS, endMS)
	jobs := make(chan string)
	results := make(chan SymbolResult)
	var workerGroup sync.WaitGroup
	for worker := 0; worker < *workers; worker++ {
		workerGroup.Add(1)
		go func() {
			defer workerGroup.Done()
			for symbol := range jobs {
				results <- processSymbol(symbol, dataRoot, configs, startMS, endMS, captureTrades)
			}
		}()
	}
	go func() {
		workerGroup.Wait()
		close(results)
	}()
	go func() {
		for _, symbol := range symbols {
			jobs <- symbol
		}
		close(jobs)
	}()

	metrics := make([]Metric, 0, len(symbols)*len(configs))
	trades := []Trade{}
	completed := 0
	for result := range results {
		if result.Err != nil {
			panic(fmt.Sprintf("%s: %v", result.Symbol, result.Err))
		}
		metrics = append(metrics, result.Metrics...)
		trades = append(trades, result.Trades...)
		completed++
		fmt.Printf("[%s] completed %03d/%03d %s\n", *phase, completed, len(symbols), result.Symbol)
	}
	sort.Slice(metrics, func(i, j int) bool {
		if metrics[i].Config.ID != metrics[j].Config.ID {
			return metrics[i].Config.ID < metrics[j].Config.ID
		}
		return metrics[i].Symbol < metrics[j].Symbol
	})
	sort.Slice(trades, func(i, j int) bool {
		if trades[i].ConfigID != trades[j].ConfigID {
			return trades[i].ConfigID < trades[j].ConfigID
		}
		if trades[i].ExitTime != trades[j].ExitTime {
			return trades[i].ExitTime < trades[j].ExitTime
		}
		return trades[i].Symbol < trades[j].Symbol
	})

	metricsPath := filepath.Join(resultsRoot, fmt.Sprintf("metrics_%s.csv", *phase))
	if err := writeMetrics(metricsPath, metrics); err != nil {
		panic(err)
	}
	if captureTrades {
		if err := writeTrades(filepath.Join(resultsRoot, "trades_oos.csv"), trades); err != nil {
			panic(err)
		}
	}
	configHash, err := fileSHA256(*configFile)
	if err != nil {
		panic(err)
	}
	auditHash, err := fileSHA256(auditPath)
	if err != nil {
		panic(err)
	}
	engineHash, err := fileSHA256(enginePath)
	if err != nil {
		panic(err)
	}
	protocolHash, err := fileSHA256(protocolPath)
	if err != nil {
		panic(err)
	}
	finished := time.Now()
	report := RunReport{
		Version: engineVersion, Status: "PASS", Phase: *phase,
		CreatedAt: finished.UTC().Format(time.RFC3339), StartedAtMS: started.UnixMilli(), FinishedAtMS: finished.UnixMilli(),
		ElapsedSeconds: finished.Sub(started).Seconds(), Symbols: len(symbols), Configs: len(configs),
		MetricRows: len(metrics), TradeRows: len(trades), PhaseStartMS: startMS, PhaseEndExclusiveMS: endMS,
		Workers: *workers, ConfigFile: *configFile, ConfigFileSHA256: configHash,
		DataAuditSHA256: auditHash, EngineSHA256: engineHash, ProtocolSHA256: protocolHash,
		SelectionManifest: *selectionManifest, SelectionSHA256: selectionHash, RealOrdersAllowed: false,
		ExecutionAssumptions: []string{
			"signal at completed close; fill at next contiguous bar open",
			"higher timeframe visible only after close_time; a detected higher-timeframe gap exits at the first execution open at or after the gap boundary",
			"same-bar stop and target resolves stop first",
			"one net position per (candidate config, symbol); candidate configs are evaluated as independent alternatives",
			"5bp taker fee plus 1bp slippage per side",
		},
	}
	if err := atomicJSON(filepath.Join(resultsRoot, fmt.Sprintf("run_%s.json", *phase)), report); err != nil {
		panic(err)
	}
	fmt.Printf("[%s] PASS metrics=%d trades=%d elapsed=%.2fs\n", *phase, len(metrics), len(trades), report.ElapsedSeconds)
}
