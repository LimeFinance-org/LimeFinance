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
	engineVersion = "strategy_systematic_v6_strict_engine_1"
	warmupBars    = 300
	feePerSide    = 5.0 / 10_000.0
	slipPerSide   = 1.0 / 10_000.0
)

var tfStep = map[string]int64{"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}

type Bar struct {
	OpenTime, CloseTime    int64
	Open, High, Low, Close float64
	Volume, QuoteVolume    float64
}

type Features struct {
	TF                          string
	Step                        int64
	Bars                        []Bar
	EMA34, EMA60, EMA80, EMA200 []float64
	ATR, RSI, ADX, VolumeEMA20  []float64
	DonHigh6, DonLow6           []float64
	DonHigh12, DonLow12         []float64
	DonHigh24, DonLow24         []float64
	DonHigh48, DonLow48         []float64
	Slope34, Slope80, Slope200  []float64
}

type Config struct {
	ID             string
	TrendTF        string
	EntryTF        string
	TrendRule      string
	Family         string
	Variant        int
	ATRMin         float64
	SpreadMin      float64
	StopPct        float64
	TargetPct      float64
	ExitMode       string
	MaxHoldMinutes int
}

type Trade struct {
	ConfigID                       string
	Symbol                         string
	Side                           int
	EntryTime, ExitTime            int64
	EntryRaw, EntryFill            float64
	ExitRaw, ExitFill              float64
	Gross, Execution, Fees, Net, R float64
	Reason                         string
	Fold                           int
}

type Metric struct {
	Config                      Config
	Symbol                      string
	Trades, Wins                int
	GrossSum, ExecutionSum      float64
	FeeSum, NetSum, NetRSum     float64
	PositiveNet, NegativeNetAbs float64
	FoldTrades, FoldWins        [3]int
	FoldNet, FoldR              [3]float64
	ExitTarget, ExitStop        int
	ExitSignal, ExitTrend       int
	ExitTimeout, ExitGap        int
	ExitPhaseEnd                int
}

type SymbolResult struct {
	Symbol  string
	Metrics []Metric
	Trades  []Trade
	Err     error
}

type Audit struct {
	StudyStartMS     int64 `json:"study_start_ms"`
	DevelopmentEndMS int64 `json:"development_end_exclusive_ms"`
	OOSStartMS       int64 `json:"oos_start_inclusive_ms"`
	StudyEndMS       int64 `json:"study_end_exclusive_ms"`
}

type RunReport struct {
	Version           string  `json:"version"`
	Status            string  `json:"status"`
	Phase             string  `json:"phase"`
	CreatedAt         string  `json:"created_at"`
	Symbols           int     `json:"symbols"`
	Configs           int     `json:"configs"`
	MetricRows        int     `json:"metric_rows"`
	TradeRows         int     `json:"trade_rows"`
	PhaseStartMS      int64   `json:"phase_start_ms"`
	PhaseEndMS        int64   `json:"phase_end_exclusive_ms"`
	ElapsedSeconds    float64 `json:"elapsed_seconds"`
	ConfigFile        string  `json:"config_file"`
	ConfigSHA256      string  `json:"config_file_sha256"`
	EngineSHA256      string  `json:"engine_sha256"`
	ProtocolSHA256    string  `json:"protocol_sha256"`
	DataAuditSHA256   string  `json:"data_audit_sha256"`
	RealOrdersAllowed bool    `json:"real_orders_allowed"`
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

func parseFloat(value string) (float64, error) {
	parsed, err := strconv.ParseFloat(value, 64)
	if err != nil || math.IsNaN(parsed) || math.IsInf(parsed, 0) {
		return 0, fmt.Errorf("invalid float %q", value)
	}
	return parsed, nil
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

func loadSeries(path, timeframe string) (*Features, error) {
	step, ok := tfStep[timeframe]
	if !ok {
		return nil, fmt.Errorf("unknown timeframe %s", timeframe)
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
	reader.FieldsPerRecord = len(header)
	columns := headerMap(header)
	needed := []string{"open_time", "close_time", "open", "high", "low", "close", "volume", "quote_vol"}
	indices := make(map[string]int, len(needed))
	for _, name := range needed {
		index, indexErr := requiredIndex(columns, name)
		if indexErr != nil {
			return nil, fmt.Errorf("%s: %w", path, indexErr)
		}
		indices[name] = index
	}
	bars := make([]Bar, 0, 10_000)
	for line := 2; ; line++ {
		row, readErr := reader.Read()
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return nil, fmt.Errorf("%s line %d: %w", path, line, readErr)
		}
		openTime, err := strconv.ParseInt(row[indices["open_time"]], 10, 64)
		if err != nil {
			return nil, fmt.Errorf("%s line %d open_time: %w", path, line, err)
		}
		closeTime, err := strconv.ParseInt(row[indices["close_time"]], 10, 64)
		if err != nil {
			return nil, fmt.Errorf("%s line %d close_time: %w", path, line, err)
		}
		values := make([]float64, 6)
		for valueIndex, name := range []string{"open", "high", "low", "close", "volume", "quote_vol"} {
			values[valueIndex], err = parseFloat(row[indices[name]])
			if err != nil {
				return nil, fmt.Errorf("%s line %d %s: %w", path, line, name, err)
			}
		}
		if openTime%step != 0 || closeTime != openTime+step-1 {
			return nil, fmt.Errorf("%s line %d invalid %s timestamp grid", path, line, timeframe)
		}
		if values[0] <= 0 || values[1] <= 0 || values[2] <= 0 || values[3] <= 0 ||
			values[1] < math.Max(values[0], values[3]) || values[2] > math.Min(values[0], values[3]) || values[1] < values[2] {
			return nil, fmt.Errorf("%s line %d invalid OHLC", path, line)
		}
		if len(bars) > 0 {
			previous := bars[len(bars)-1]
			if openTime <= previous.OpenTime || closeTime <= previous.CloseTime || previous.CloseTime >= openTime {
				return nil, fmt.Errorf("%s line %d overlapping/non-increasing timestamp", path, line)
			}
		}
		bars = append(bars, Bar{
			OpenTime: openTime, CloseTime: closeTime,
			Open: values[0], High: values[1], Low: values[2], Close: values[3],
			Volume: values[4], QuoteVolume: values[5],
		})
	}
	if len(bars) < warmupBars+30 {
		return nil, fmt.Errorf("%s has only %d bars", path, len(bars))
	}
	closeValues := make([]float64, len(bars))
	tr := make([]float64, len(bars))
	gain := make([]float64, len(bars))
	loss := make([]float64, len(bars))
	plusDM := make([]float64, len(bars))
	minusDM := make([]float64, len(bars))
	for i, bar := range bars {
		closeValues[i] = bar.Close
		previousClose := bar.Close
		if i > 0 {
			previousClose = bars[i-1].Close
			change := bar.Close - previousClose
			if change > 0 {
				gain[i] = change
			} else {
				loss[i] = -change
			}
			upMove := bar.High - bars[i-1].High
			downMove := bars[i-1].Low - bar.Low
			if upMove > downMove && upMove > 0 {
				plusDM[i] = upMove
			} else if downMove > upMove && downMove > 0 {
				minusDM[i] = downMove
			}
		}
		tr[i] = math.Max(bar.High-bar.Low, math.Max(math.Abs(bar.High-previousClose), math.Abs(bar.Low-previousClose)))
	}
	atr := ema(tr, 14)
	avgGain := ema(gain, 14)
	avgLoss := ema(loss, 14)
	rsi := make([]float64, len(bars))
	for i := range rsi {
		switch {
		case avgLoss[i] == 0 && avgGain[i] > 0:
			rsi[i] = 100
		case avgLoss[i] == 0:
			rsi[i] = 50
		default:
			rsi[i] = 100 - 100/(1+avgGain[i]/avgLoss[i])
		}
	}
	plusDI, minusDI := make([]float64, len(bars)), make([]float64, len(bars))
	dx := make([]float64, len(bars))
	plusDMEMA, minusDMEMA := ema(plusDM, 14), ema(minusDM, 14)
	for i := range bars {
		if atr[i] > 0 {
			plusDI[i] = 100 * plusDMEMA[i] / atr[i]
			minusDI[i] = 100 * minusDMEMA[i] / atr[i]
		}
		sum := plusDI[i] + minusDI[i]
		if sum > 0 {
			dx[i] = 100 * math.Abs(plusDI[i]-minusDI[i]) / sum
		}
	}
	adx := ema(dx, 14)
	quote := make([]float64, len(bars))
	for i := range bars {
		quote[i] = bars[i].QuoteVolume
	}
	return &Features{
		TF: timeframe, Step: step, Bars: bars,
		EMA34: ema(closeValues, 34), EMA60: ema(closeValues, 60), EMA80: ema(closeValues, 80), EMA200: ema(closeValues, 200),
		ATR: atr, RSI: rsi, ADX: adx, VolumeEMA20: ema(quote, 20),
		DonHigh6: rollingExtreme(bars, 6, true), DonLow6: rollingExtreme(bars, 6, false),
		DonHigh12: rollingExtreme(bars, 12, true), DonLow12: rollingExtreme(bars, 12, false),
		DonHigh24: rollingExtreme(bars, 24, true), DonLow24: rollingExtreme(bars, 24, false),
		DonHigh48: rollingExtreme(bars, 48, true), DonLow48: rollingExtreme(bars, 48, false),
		Slope34: slope(ema(closeValues, 34), 5), Slope80: slope(ema(closeValues, 80), 5), Slope200: slope(ema(closeValues, 200), 5),
	}, nil
}

func ema(values []float64, length int) []float64 {
	result := make([]float64, len(values))
	if len(values) == 0 {
		return result
	}
	alpha := 2.0 / float64(length+1)
	result[0] = values[0]
	for i := 1; i < len(values); i++ {
		result[i] = alpha*values[i] + (1-alpha)*result[i-1]
	}
	return result
}

func slope(values []float64, lookback int) []float64 {
	result := make([]float64, len(values))
	for i := lookback; i < len(values); i++ {
		result[i] = values[i] - values[i-lookback]
	}
	return result
}

func rollingExtreme(bars []Bar, window int, maximum bool) []float64 {
	result := make([]float64, len(bars))
	for i := window; i < len(bars); i++ {
		value := bars[i-window].High
		if !maximum {
			value = bars[i-window].Low
		}
		for j := i - window + 1; j < i; j++ {
			candidate := bars[j].High
			if !maximum {
				candidate = bars[j].Low
			}
			if (maximum && candidate > value) || (!maximum && candidate < value) {
				value = candidate
			}
		}
		result[i] = value
	}
	return result
}

func trendState(series *Features, rule string) []int8 {
	result := make([]int8, len(series.Bars))
	for i := warmupBars; i < len(series.Bars); i++ {
		closeValue := series.Bars[i].Close
		spread := (series.EMA34[i] - series.EMA80[i]) / closeValue
		slopeValue := 0.0
		if series.ATR[i] > 0 {
			slopeValue = series.Slope34[i] / series.ATR[i]
		}
		long, short := false, false
		stackFullLong := closeValue > series.EMA34[i] && series.EMA34[i] > series.EMA60[i] && series.EMA60[i] > series.EMA80[i] && series.EMA80[i] > series.EMA200[i]
		stackFullShort := closeValue < series.EMA34[i] && series.EMA34[i] < series.EMA60[i] && series.EMA60[i] < series.EMA80[i] && series.EMA80[i] < series.EMA200[i]
		slopeLong := closeValue > series.EMA80[i] && series.EMA34[i] > series.EMA80[i] && spread > 0.0005 && slopeValue > 0.05
		slopeShort := closeValue < series.EMA80[i] && series.EMA34[i] < series.EMA80[i] && spread < -0.0005 && slopeValue < -0.05
		switch rule {
		case "STACK":
			long = closeValue > series.EMA34[i] && series.EMA34[i] > series.EMA80[i] && series.EMA80[i] > series.EMA200[i]
			short = closeValue < series.EMA34[i] && series.EMA34[i] < series.EMA80[i] && series.EMA80[i] < series.EMA200[i]
		case "STACK_FULL":
			long, short = stackFullLong, stackFullShort
		case "STACK_ADX20":
			long, short = stackFullLong && series.ADX[i] >= 20, stackFullShort && series.ADX[i] >= 20
		case "STACK_ADX25":
			long, short = stackFullLong && series.ADX[i] >= 25, stackFullShort && series.ADX[i] >= 25
		case "STACK_PERSIST":
			long, short = stackFullLong, stackFullShort
			for j := 1; j <= 2 && (long || short); j++ {
				if i-j < warmupBars {
					long, short = false, false
					break
				}
				previousClose := series.Bars[i-j].Close
				previousLong := previousClose > series.EMA34[i-j] && series.EMA34[i-j] > series.EMA60[i-j] && series.EMA60[i-j] > series.EMA80[i-j] && series.EMA80[i-j] > series.EMA200[i-j]
				previousShort := previousClose < series.EMA34[i-j] && series.EMA34[i-j] < series.EMA60[i-j] && series.EMA60[i-j] < series.EMA80[i-j] && series.EMA80[i-j] < series.EMA200[i-j]
				long = long && previousLong
				short = short && previousShort
			}
		case "SLOPE_SPREAD":
			long, short = slopeLong, slopeShort
		case "SLOPE_ADX20":
			long, short = slopeLong && series.ADX[i] >= 20, slopeShort && series.ADX[i] >= 20
		case "SLOPE_ADX25":
			long, short = slopeLong && series.ADX[i] >= 25, slopeShort && series.ADX[i] >= 25
		case "RANGE_RSI20":
			long, short = series.ADX[i] <= 20 && series.RSI[i] <= 50, series.ADX[i] <= 20 && series.RSI[i] >= 50
		case "RANGE_RSI25":
			long, short = series.ADX[i] <= 25 && series.RSI[i] <= 50, series.ADX[i] <= 25 && series.RSI[i] >= 50
		case "RANGE_PRICE20":
			long, short = series.ADX[i] <= 20 && closeValue < series.EMA34[i], series.ADX[i] <= 20 && closeValue > series.EMA34[i]
		default:
			panic("unknown trend rule " + rule)
		}
		if long {
			result[i] = 1
		} else if short {
			result[i] = -1
		}
	}
	return result
}

func alignTrend(trend *Features, entry *Features, source []int8) []int8 {
	if trend.TF == entry.TF {
		return source
	}
	result := make([]int8, len(entry.Bars))
	trendIndex := -1
	for entryIndex, bar := range entry.Bars {
		for trendIndex+1 < len(trend.Bars) && trend.Bars[trendIndex+1].CloseTime <= bar.CloseTime {
			trendIndex++
		}
		if trendIndex < warmupBars {
			continue
		}
		current := trend.Bars[trendIndex]
		nextContiguous := trendIndex+1 < len(trend.Bars) && trend.Bars[trendIndex+1].OpenTime-current.OpenTime == trend.Step
		if !nextContiguous && bar.OpenTime >= current.OpenTime+trend.Step {
			continue
		}
		if bar.CloseTime-current.CloseTime >= trend.Step {
			continue
		}
		result[entryIndex] = source[trendIndex]
	}
	return result
}

func signalSeries(series *Features, config Config) ([]bool, []bool) {
	long := make([]bool, len(series.Bars))
	short := make([]bool, len(series.Bars))
	for i := warmupBars + 24; i < len(series.Bars); i++ {
		closeValue := series.Bars[i].Close
		atrPct := 0.0
		if closeValue > 0 {
			atrPct = series.ATR[i] / closeValue
		}
		spread := math.Abs(series.EMA34[i]-series.EMA80[i]) / closeValue
		if atrPct < config.ATRMin || spread < config.SpreadMin {
			continue
		}
		barRange := series.Bars[i].High - series.Bars[i].Low
		closeLocation := 0.5
		if barRange > 0 {
			closeLocation = (closeValue - series.Bars[i].Low) / barRange
		}
		bullishBody := series.Bars[i].Close > series.Bars[i].Open
		bearishBody := series.Bars[i].Close < series.Bars[i].Open
		longSignal, shortSignal := false, false
		switch config.Family {
		case "RECLAIM":
			lookback := 3
			if config.Variant == 1 {
				lookback = 6
			}
			if series.Bars[i-1].Close <= series.EMA34[i-1] && closeValue > series.EMA34[i] {
				for j := i - lookback; j < i; j++ {
					if j >= 0 && series.Bars[j].Low <= series.EMA34[j] {
						longSignal = true
						break
					}
				}
			}
			if series.Bars[i-1].Close >= series.EMA34[i-1] && closeValue < series.EMA34[i] {
				for j := i - lookback; j < i; j++ {
					if j >= 0 && series.Bars[j].High >= series.EMA34[j] {
						shortSignal = true
						break
					}
				}
			}
		case "CROSS":
			slowNow, slowPrev := series.EMA80[i], series.EMA80[i-1]
			if config.Variant == 1 {
				slowNow, slowPrev = series.EMA60[i], series.EMA60[i-1]
			}
			longSignal = series.EMA34[i-1] <= slowPrev && series.EMA34[i] > slowNow
			shortSignal = series.EMA34[i-1] >= slowPrev && series.EMA34[i] < slowNow
		case "CROSS_LONG":
			fastNow, fastPrev, slowNow, slowPrev := series.EMA80[i], series.EMA80[i-1], series.EMA200[i], series.EMA200[i-1]
			if config.Variant == 1 {
				fastNow, fastPrev, slowNow, slowPrev = series.EMA60[i], series.EMA60[i-1], series.EMA80[i], series.EMA80[i-1]
			}
			longSignal = fastPrev <= slowPrev && fastNow > slowNow
			shortSignal = fastPrev >= slowPrev && fastNow < slowNow
		case "CROSS_PERSIST":
			slowNow := series.EMA80[i]
			if config.Variant == 1 {
				slowNow = series.EMA60[i]
			}
			horizon := 6
			if config.Variant == 1 {
				horizon = 12
			}
			for j := i - horizon + 1; j <= i; j++ {
				if j <= warmupBars+24 {
					continue
				}
				crossSlowNow, crossSlowPrev := series.EMA80[j], series.EMA80[j-1]
				if config.Variant == 1 {
					crossSlowNow, crossSlowPrev = series.EMA60[j], series.EMA60[j-1]
				}
				if series.EMA34[j-1] <= crossSlowPrev && series.EMA34[j] > crossSlowNow && series.EMA34[i] > slowNow {
					longSignal = true
				}
				if series.EMA34[j-1] >= crossSlowPrev && series.EMA34[j] < crossSlowNow && series.EMA34[i] < slowNow {
					shortSignal = true
				}
			}
		case "BREAKOUT":
			high, low, previousHigh, previousLow := series.DonHigh12[i], series.DonLow12[i], series.DonHigh12[i-1], series.DonLow12[i-1]
			if config.Variant == 1 {
				high, low, previousHigh, previousLow = series.DonHigh24[i], series.DonLow24[i], series.DonHigh24[i-1], series.DonLow24[i-1]
			}
			longSignal = high > 0 && closeValue > high && series.Bars[i-1].Close <= previousHigh
			shortSignal = low > 0 && closeValue < low && series.Bars[i-1].Close >= previousLow
		case "RSI_RECLAIM":
			lowLevel, reclaim := 35.0, 45.0
			if config.Variant == 1 {
				lowLevel, reclaim = 40.0, 50.0
			}
			longSignal = series.RSI[i-1] < lowLevel && series.RSI[i] >= reclaim && closeValue > series.EMA34[i]
			shortSignal = series.RSI[i-1] > 100-lowLevel && series.RSI[i] <= 100-reclaim && closeValue < series.EMA34[i]
		case "RSI_EXTREME":
			level := 30.0
			if config.Variant == 1 {
				level = 35.0
			}
			longSignal = series.RSI[i-1] > level && series.RSI[i] <= level && closeValue < series.EMA34[i]
			shortSignal = series.RSI[i-1] < 100-level && series.RSI[i] >= 100-level && closeValue > series.EMA34[i]
		case "EMA_TOUCH":
			reference := series.EMA34
			if config.Variant == 1 {
				reference = series.EMA60
			}
			longSignal = series.Bars[i-1].Close > reference[i-1] && series.Bars[i].Low <= reference[i] && closeValue > reference[i]
			shortSignal = series.Bars[i-1].Close < reference[i-1] && series.Bars[i].High >= reference[i] && closeValue < reference[i]
		case "MOMENTUM":
			lookback, threshold := 3, 0.5
			if config.Variant == 1 {
				lookback, threshold = 6, 1.0
			}
			if i > lookback+1 && series.ATR[i] > 0 && series.ATR[i-1] > 0 {
				moveNow := closeValue - series.Bars[i-lookback].Close
				movePrev := series.Bars[i-1].Close - series.Bars[i-1-lookback].Close
				body := closeValue - series.Bars[i].Open
				upperWick := series.Bars[i].High - closeValue
				lowerWick := closeValue - series.Bars[i].Low
				longSignal = movePrev <= threshold*series.ATR[i-1] && moveNow > threshold*series.ATR[i] && body > 0 && upperWick <= 0.5*series.ATR[i]
				shortSignal = movePrev >= -threshold*series.ATR[i-1] && moveNow < -threshold*series.ATR[i] && body < 0 && lowerWick <= 0.5*series.ATR[i]
			}
		case "MEAN_REVERT":
			threshold, rsiLevel := 1.0, 35.0
			if config.Variant == 1 {
				threshold, rsiLevel = 1.5, 30.0
			}
			if series.ATR[i] > 0 && series.ATR[i-1] > 0 {
				distanceNow := (series.EMA34[i] - closeValue) / series.ATR[i]
				distancePrev := (series.EMA34[i-1] - series.Bars[i-1].Close) / series.ATR[i-1]
				longSignal = distancePrev < threshold && distanceNow >= threshold && series.RSI[i] <= rsiLevel
				shortSignal = distancePrev > -threshold && distanceNow <= -threshold && series.RSI[i] >= 100-rsiLevel
			}
		case "PULLBACK_CONFIRM":
			reference := series.EMA34
			if config.Variant >= 2 {
				reference = series.EMA60
			}
			entryLong := closeValue > series.EMA34[i] && series.EMA34[i] > series.EMA80[i] && series.Slope34[i] > 0
			entryShort := closeValue < series.EMA34[i] && series.EMA34[i] < series.EMA80[i] && series.Slope34[i] < 0
			if config.Variant >= 2 {
				entryLong = entryLong && series.EMA80[i] > series.EMA200[i]
				entryShort = entryShort && series.EMA80[i] < series.EMA200[i]
			}
			longSignal = entryLong && series.Bars[i].Low <= reference[i] && closeValue > reference[i] && bullishBody && closeLocation >= 0.65
			shortSignal = entryShort && series.Bars[i].High >= reference[i] && closeValue < reference[i] && bearishBody && closeLocation <= 0.35
			if series.ATR[i] > 0 {
				longSignal = longSignal && closeValue-reference[i] <= series.ATR[i]
				shortSignal = shortSignal && reference[i]-closeValue <= series.ATR[i]
			}
			if config.Variant%2 == 1 && i > 0 {
				longSignal = longSignal && closeValue > series.Bars[i-1].High
				shortSignal = shortSignal && closeValue < series.Bars[i-1].Low
			}
		case "BREAKOUT_CONFIRM":
			high, low, previousHigh, previousLow := series.DonHigh12[i], series.DonLow12[i], series.DonHigh12[i-1], series.DonLow12[i-1]
			if config.Variant >= 2 {
				high, low, previousHigh, previousLow = series.DonHigh24[i], series.DonLow24[i], series.DonHigh24[i-1], series.DonLow24[i-1]
			}
			volumeFactor := 1.0
			if config.Variant%2 == 1 {
				volumeFactor = 1.2
			}
			volumeOK := series.Bars[i].QuoteVolume >= volumeFactor*series.VolumeEMA20[i]
			entryLong := closeValue > series.EMA34[i] && series.EMA34[i] > series.EMA80[i]
			entryShort := closeValue < series.EMA34[i] && series.EMA34[i] < series.EMA80[i]
			longSignal = high > 0 && closeValue > high && series.Bars[i-1].Close <= previousHigh && bullishBody && closeLocation >= 0.70 && volumeOK && entryLong
			shortSignal = low > 0 && closeValue < low && series.Bars[i-1].Close >= previousLow && bearishBody && closeLocation <= 0.30 && volumeOK && entryShort
		case "SLOPE_RECLAIM":
			reference := series.EMA34
			if config.Variant >= 2 {
				reference = series.EMA60
			}
			longSignal = series.Bars[i-1].Close <= reference[i-1] && closeValue > reference[i] && series.Bars[i].Low <= reference[i] && bullishBody && closeLocation >= 0.65 && series.Slope34[i] > 0
			shortSignal = series.Bars[i-1].Close >= reference[i-1] && closeValue < reference[i] && series.Bars[i].High >= reference[i] && bearishBody && closeLocation <= 0.35 && series.Slope34[i] < 0
			if config.Variant%2 == 1 && i > 0 {
				longSignal = longSignal && closeValue > series.Bars[i-1].High
				shortSignal = shortSignal && closeValue < series.Bars[i-1].Low
			}
		case "RSI_TREND_PULLBACK":
			lowLevel, reclaim := 40.0, 48.0
			if config.Variant == 1 {
				lowLevel, reclaim = 35.0, 45.0
			} else if config.Variant >= 2 {
				lowLevel, reclaim = 45.0, 52.0
			}
			entryLong := closeValue > series.EMA34[i] && series.EMA34[i] > series.EMA80[i] && series.Slope34[i] > 0
			entryShort := closeValue < series.EMA34[i] && series.EMA34[i] < series.EMA80[i] && series.Slope34[i] < 0
			longSignal = entryLong && series.RSI[i-1] < lowLevel && series.RSI[i] >= reclaim && bullishBody && closeLocation >= 0.60
			shortSignal = entryShort && series.RSI[i-1] > 100-lowLevel && series.RSI[i] <= 100-reclaim && bearishBody && closeLocation <= 0.40
		case "RANGE_RSI_REVERSAL":
			lowLevel, reclaim := 30.0, 35.0
			if config.Variant == 1 {
				lowLevel, reclaim = 25.0, 35.0
			} else if config.Variant == 2 {
				lowLevel, reclaim = 35.0, 45.0
			} else if config.Variant == 3 {
				lowLevel, reclaim = 40.0, 50.0
			}
			longSignal = series.RSI[i-1] <= lowLevel && series.RSI[i] >= reclaim && bullishBody && closeLocation >= 0.60
			shortSignal = series.RSI[i-1] >= 100-lowLevel && series.RSI[i] <= 100-reclaim && bearishBody && closeLocation <= 0.40
		case "FALSE_BREAKOUT":
			high, low := series.DonHigh12[i], series.DonLow12[i]
			if config.Variant >= 2 {
				high, low = series.DonHigh24[i], series.DonLow24[i]
			}
			longSignal = low > 0 && series.Bars[i].Low < low && closeValue > low && bullishBody && closeLocation >= 0.55
			shortSignal = high > 0 && series.Bars[i].High > high && closeValue < high && bearishBody && closeLocation <= 0.45
			if config.Variant%2 == 1 {
				volumeOK := series.Bars[i].QuoteVolume >= series.VolumeEMA20[i]
				longSignal = longSignal && volumeOK
				shortSignal = shortSignal && volumeOK
			}
		case "FALSE_BREAKOUT_EXT":
			high, low := series.DonHigh12[i], series.DonLow12[i]
			if config.Variant >= 6 {
				high, low = series.DonHigh48[i], series.DonLow48[i]
			} else if config.Variant >= 4 {
				high, low = series.DonHigh6[i], series.DonLow6[i]
			} else if config.Variant >= 2 {
				high, low = series.DonHigh24[i], series.DonLow24[i]
			}
			locationThreshold := 0.55
			if config.Variant%2 == 1 {
				locationThreshold = 0.65
			}
			longSignal = low > 0 && series.Bars[i].Low < low && closeValue > low && bullishBody && closeLocation >= locationThreshold
			shortSignal = high > 0 && series.Bars[i].High > high && closeValue < high && bearishBody && closeLocation <= 1-locationThreshold
			if config.Variant%2 == 1 {
				volumeOK := series.Bars[i].QuoteVolume >= 1.1*series.VolumeEMA20[i]
				longSignal = longSignal && volumeOK
				shortSignal = shortSignal && volumeOK
			}
			if series.ATR[i] > 0 {
				longSignal = longSignal && low-series.Bars[i].Low <= 2.0*series.ATR[i]
				shortSignal = shortSignal && series.Bars[i].High-high <= 2.0*series.ATR[i]
			}
		case "FALSE_BREAKOUT_STRONG":
			group := config.Variant / 4
			high, low := series.DonHigh6[i], series.DonLow6[i]
			if group == 1 {
				high, low = series.DonHigh12[i], series.DonLow12[i]
			} else if group == 2 {
				high, low = series.DonHigh24[i], series.DonLow24[i]
			} else if group >= 3 {
				high, low = series.DonHigh48[i], series.DonLow48[i]
			}
			locationThreshold := []float64{0.65, 0.75, 0.80, 0.85}[config.Variant%4]
			volumeFactor := []float64{1.0, 1.2, 1.5, 1.8}[config.Variant%4]
			maxOvershoot := []float64{2.0, 1.5, 1.0, 0.75}[config.Variant%4]
			volumeOK := series.Bars[i].QuoteVolume >= volumeFactor*series.VolumeEMA20[i]
			longSignal = low > 0 && series.Bars[i].Low < low && closeValue > low && bullishBody && closeLocation >= locationThreshold && volumeOK
			shortSignal = high > 0 && series.Bars[i].High > high && closeValue < high && bearishBody && closeLocation <= 1-locationThreshold && volumeOK
			if config.Variant%4 >= 2 {
				longSignal = longSignal && series.ADX[i] <= 25
				shortSignal = shortSignal && series.ADX[i] <= 25
			}
			if series.ATR[i] > 0 {
				longSignal = longSignal && low-series.Bars[i].Low <= maxOvershoot*series.ATR[i]
				shortSignal = shortSignal && series.Bars[i].High-high <= maxOvershoot*series.ATR[i]
			}
		case "BAND_RECLAIM":
			width := 1.0
			if config.Variant >= 2 {
				width = 1.5
			}
			upper := series.EMA34[i] + width*series.ATR[i]
			lower := series.EMA34[i] - width*series.ATR[i]
			longSignal = series.Bars[i-1].Close <= lower && closeValue > lower && bullishBody && closeLocation >= 0.55
			shortSignal = series.Bars[i-1].Close >= upper && closeValue < upper && bearishBody && closeLocation <= 0.45
			if config.Variant%2 == 1 {
				longSignal = longSignal && closeValue < series.EMA34[i]
				shortSignal = shortSignal && closeValue > series.EMA34[i]
			}
		default:
			panic("unknown entry family " + config.Family)
		}
		long[i], short[i] = longSignal, shortSignal
	}
	return long, short
}

func reversal(series *Features, index, side int) bool {
	if index < warmupBars {
		return false
	}
	if side == 1 {
		return series.Bars[index].Close < series.EMA34[index] && series.EMA34[index] < series.EMA80[index]
	}
	return series.Bars[index].Close > series.EMA34[index] && series.EMA34[index] > series.EMA80[index]
}

func foldFor(entryTime, start, end int64) int {
	span := end - start
	if span <= 0 {
		return -1
	}
	foldStart := [3]int64{start + span*6/15, start + span*9/15, start + span*12/15}
	foldEnd := [3]int64{start + span*9/15, start + span*12/15, end}
	for i := range foldStart {
		if entryTime >= foldStart[i] && entryTime < foldEnd[i] {
			return i
		}
	}
	return -1
}

func runBacktest(symbol string, config Config, entry *Features, trend []int8, signals Signals, startMS, endMS int64, capture bool) (Metric, []Trade) {
	metric := Metric{Config: config, Symbol: symbol}
	first := sort.Search(len(entry.Bars), func(i int) bool { return entry.Bars[i].OpenTime >= startMS })
	lastExclusive := sort.Search(len(entry.Bars), func(i int) bool { return entry.Bars[i].OpenTime >= endMS })
	if first >= lastExclusive || first >= len(entry.Bars) {
		return metric, nil
	}
	last := lastExclusive - 1
	position := 0
	entryTime, entryRaw, entryFill := int64(0), 0.0, 0.0
	stopPrice, targetPrice := 0.0, 0.0
	trades := make([]Trade, 0)
	closedAtOpen := false
	closePosition := func(exitTime int64, rawExit float64, reason string) {
		exitFill := rawExit * (1 - slipPerSide*float64(position))
		gross := (rawExit - entryRaw) / entryRaw * float64(position)
		execution := (exitFill - entryFill) / entryFill * float64(position)
		fees := feePerSide * (1 + exitFill/entryFill)
		net := execution - fees
		trade := Trade{
			ConfigID: config.ID, Symbol: symbol, Side: position,
			EntryTime: entryTime, ExitTime: exitTime,
			EntryRaw: entryRaw, EntryFill: entryFill, ExitRaw: rawExit, ExitFill: exitFill,
			Gross: gross, Execution: execution, Fees: fees, Net: net,
			R: net / config.StopPct, Reason: reason, Fold: foldFor(entryTime, startMS, endMS),
		}
		metric.Trades++
		metric.GrossSum += gross
		metric.ExecutionSum += execution
		metric.FeeSum += fees
		metric.NetSum += net
		metric.NetRSum += trade.R
		if net > 0 {
			metric.Wins++
			metric.PositiveNet += net
		} else {
			metric.NegativeNetAbs += -net
		}
		if trade.Fold >= 0 {
			metric.FoldTrades[trade.Fold]++
			metric.FoldNet[trade.Fold] += net
			metric.FoldR[trade.Fold] += trade.R
			if net > 0 {
				metric.FoldWins[trade.Fold]++
			}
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

	for i := first; i <= last; i++ {
		bar := entry.Bars[i]
		currentContiguous := i == 0 || bar.OpenTime-entry.Bars[i-1].OpenTime == entry.Step
		closedAtOpen = false
		if position != 0 && !currentContiguous {
			closePosition(entry.Bars[i-1].CloseTime, entry.Bars[i-1].Close, "data_gap")
			closedAtOpen = true
			continue
		}
		if position != 0 {
			stopAtOpen := (position == 1 && bar.Open <= stopPrice) || (position == -1 && bar.Open >= stopPrice)
			targetAtOpen := (position == 1 && bar.Open >= targetPrice) || (position == -1 && bar.Open <= targetPrice)
			if stopAtOpen {
				closePosition(bar.OpenTime, bar.Open, "stop")
				closedAtOpen = true
			} else if targetAtOpen {
				closePosition(bar.OpenTime, targetPrice, "target")
				closedAtOpen = true
			}
		}
		if position != 0 && currentContiguous && i > 0 && entry.Bars[i-1].CloseTime >= startMS {
			if config.ExitMode == "TREND" {
				decision := trend[i-1]
				if decision != int8(position) {
					closePosition(bar.OpenTime, bar.Open, "trend_invalidation")
					closedAtOpen = true
				} else if reversal(entry, i-1, position) {
					closePosition(bar.OpenTime, bar.Open, "signal_reversal")
					closedAtOpen = true
				}
			}
			if position != 0 && !closedAtOpen && bar.OpenTime-entryTime >= int64(config.MaxHoldMinutes)*60_000 {
				closePosition(bar.OpenTime, bar.Open, "timeout")
				closedAtOpen = true
			}
		}
		if position == 0 && !closedAtOpen && currentContiguous && i > 0 && entry.Bars[i-1].CloseTime >= startMS {
			longEntry := signals.Long[i-1] && trend[i-1] == 1
			shortEntry := signals.Short[i-1] && trend[i-1] == -1
			if longEntry != shortEntry {
				if longEntry {
					position = 1
				} else {
					position = -1
				}
				entryTime, entryRaw = bar.OpenTime, bar.Open
				entryFill = entryRaw * (1 + slipPerSide*float64(position))
				stopPrice = entryFill * (1 - config.StopPct*float64(position))
				targetPrice = entryFill * (1 + config.TargetPct*float64(position))
			}
		}
		if position != 0 {
			stopHit, targetHit := false, false
			if position == 1 {
				stopHit, targetHit = bar.Low <= stopPrice, bar.High >= targetPrice
			} else {
				stopHit, targetHit = bar.High >= stopPrice, bar.Low <= targetPrice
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
		if position != 0 && i == last {
			closePosition(bar.CloseTime, bar.Close, "phase_end")
		}
	}
	return metric, trades
}

type Signals struct{ Long, Short []bool }

func readConfigs(path string) ([]Config, error) {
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
	reader.FieldsPerRecord = len(header)
	columns := headerMap(header)
	names := []string{"config_id", "trend_tf", "entry_tf", "trend_rule", "family", "variant", "atr_min", "spread_min", "stop_pct", "target_pct", "exit_mode", "max_hold_minutes"}
	indices := make(map[string]int, len(names))
	for _, name := range names {
		indices[name], err = requiredIndex(columns, name)
		if err != nil {
			return nil, err
		}
	}
	configs := make([]Config, 0)
	seen := map[string]bool{}
	for {
		row, readErr := reader.Read()
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return nil, readErr
		}
		variant, err := strconv.Atoi(row[indices["variant"]])
		if err != nil {
			return nil, err
		}
		atrMin, err := parseFloat(row[indices["atr_min"]])
		if err != nil {
			return nil, err
		}
		spreadMin, err := parseFloat(row[indices["spread_min"]])
		if err != nil {
			return nil, err
		}
		stop, err := parseFloat(row[indices["stop_pct"]])
		if err != nil {
			return nil, err
		}
		target, err := parseFloat(row[indices["target_pct"]])
		if err != nil {
			return nil, err
		}
		if stop <= 0 || target <= 0 || math.Abs(stop-target) > 1e-12 {
			return nil, fmt.Errorf("stop/target must be positive and 1:1 for %s", row[indices["config_id"]])
		}
		exitMode := row[indices["exit_mode"]]
		if exitMode != "TREND" && exitMode != "BRACKET_ONLY" {
			return nil, fmt.Errorf("unknown exit mode %q", exitMode)
		}
		hold, err := strconv.Atoi(row[indices["max_hold_minutes"]])
		if err != nil {
			return nil, err
		}
		id := row[indices["config_id"]]
		if seen[id] {
			return nil, fmt.Errorf("duplicate config %s", id)
		}
		seen[id] = true
		if _, ok := tfStep[row[indices["trend_tf"]]]; !ok {
			return nil, fmt.Errorf("unknown trend timeframe")
		}
		if _, ok := tfStep[row[indices["entry_tf"]]]; !ok {
			return nil, fmt.Errorf("unknown entry timeframe")
		}
		if tfStep[row[indices["trend_tf"]]] < tfStep[row[indices["entry_tf"]]] {
			return nil, fmt.Errorf("trend timeframe below entry timeframe")
		}
		if rule := row[indices["trend_rule"]]; rule != "STACK" && rule != "STACK_FULL" && rule != "SLOPE_SPREAD" && rule != "STACK_ADX20" && rule != "STACK_ADX25" && rule != "STACK_PERSIST" && rule != "SLOPE_ADX20" && rule != "SLOPE_ADX25" && rule != "RANGE_RSI20" && rule != "RANGE_RSI25" && rule != "RANGE_PRICE20" {
			return nil, fmt.Errorf("unknown trend rule %q", rule)
		}
		family := row[indices["family"]]
		knownFamily := map[string]bool{
			"RECLAIM": true, "CROSS": true, "CROSS_LONG": true, "CROSS_PERSIST": true,
			"BREAKOUT": true, "RSI_RECLAIM": true, "RSI_EXTREME": true, "EMA_TOUCH": true,
			"MOMENTUM": true, "MEAN_REVERT": true, "PULLBACK_CONFIRM": true, "BREAKOUT_CONFIRM": true,
			"SLOPE_RECLAIM": true, "RSI_TREND_PULLBACK": true, "RANGE_RSI_REVERSAL": true,
			"FALSE_BREAKOUT": true, "BAND_RECLAIM": true,
			"FALSE_BREAKOUT_EXT": true, "FALSE_BREAKOUT_STRONG": true,
		}
		if !knownFamily[family] {
			return nil, fmt.Errorf("unknown entry family %q", family)
		}
		configs = append(configs, Config{
			ID: id, TrendTF: row[indices["trend_tf"]], EntryTF: row[indices["entry_tf"]],
			TrendRule: row[indices["trend_rule"]], Family: family, Variant: variant,
			ATRMin: atrMin, SpreadMin: spreadMin, StopPct: stop, TargetPct: target, ExitMode: exitMode, MaxHoldMinutes: hold,
		})
	}
	sort.Slice(configs, func(i, j int) bool { return configs[i].ID < configs[j].ID })
	return configs, nil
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
	reader.FieldsPerRecord = len(header)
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
	items := make([]item, 0)
	for {
		row, readErr := reader.Read()
		if errors.Is(readErr, io.EOF) {
			break
		}
		if readErr != nil {
			return nil, readErr
		}
		rank, err := strconv.Atoi(row[rankIndex])
		if err != nil {
			return nil, err
		}
		items = append(items, item{row[symbolIndex], rank})
	}
	sort.Slice(items, func(i, j int) bool { return items[i].rank < items[j].rank })
	result := make([]string, len(items))
	for i, item := range items {
		result[i] = item.symbol
	}
	return result, nil
}

func processSymbol(symbol, dataRoot string, configs []Config, startMS, endMS int64, capture bool) SymbolResult {
	series := map[string]*Features{}
	for _, tf := range []string{"1m", "3m", "5m", "15m"} {
		path := filepath.Join(dataRoot, tf, fmt.Sprintf("%s_%s.csv", symbol, tf))
		loaded, err := loadSeries(path, tf)
		if err != nil {
			return SymbolResult{Symbol: symbol, Err: err}
		}
		series[tf] = loaded
	}
	trendBase := map[string][]int8{}
	trendAligned := map[string][]int8{}
	signalCache := map[string]Signals{}
	metrics := make([]Metric, 0, len(configs))
	allTrades := make([]Trade, 0)
	for _, config := range configs {
		baseKey := config.TrendTF + "|" + config.TrendRule
		if _, ok := trendBase[baseKey]; !ok {
			trendBase[baseKey] = trendState(series[config.TrendTF], config.TrendRule)
		}
		trendKey := baseKey + "|" + config.EntryTF
		if _, ok := trendAligned[trendKey]; !ok {
			trendAligned[trendKey] = alignTrend(series[config.TrendTF], series[config.EntryTF], trendBase[baseKey])
		}
		signalKey := fmt.Sprintf("%s|%s|%d|%.6f|%.6f", config.EntryTF, config.Family, config.Variant, config.ATRMin, config.SpreadMin)
		if _, ok := signalCache[signalKey]; !ok {
			long, short := signalSeries(series[config.EntryTF], config)
			signalCache[signalKey] = Signals{long, short}
		}
		metric, trades := runBacktest(symbol, config, series[config.EntryTF], trendAligned[trendKey], signalCache[signalKey], startMS, endMS, capture)
		metrics = append(metrics, metric)
		allTrades = append(allTrades, trades...)
	}
	return SymbolResult{Symbol: symbol, Metrics: metrics, Trades: allTrades}
}

func formatFloat(value float64) string { return strconv.FormatFloat(value, 'g', 12, 64) }

func writeCSV(path string, header []string, rows [][]string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	temporary := path + ".tmp"
	handle, err := os.Create(temporary)
	if err != nil {
		return err
	}
	closed := false
	defer func() {
		if !closed {
			_ = handle.Close()
		}
	}()
	buffer := bufio.NewWriterSize(handle, 4<<20)
	writer := csv.NewWriter(buffer)
	if err := writer.Write(header); err != nil {
		return err
	}
	for _, row := range rows {
		if err := writer.Write(row); err != nil {
			return err
		}
	}
	writer.Flush()
	if err := writer.Error(); err != nil {
		return err
	}
	if err := buffer.Flush(); err != nil {
		return err
	}
	if err := handle.Close(); err != nil {
		return err
	}
	closed = true
	if err := os.Rename(temporary, path); err != nil {
		return err
	}
	return nil
}

func writeMetrics(path string, metrics []Metric) error {
	header := []string{"config_id", "symbol", "trend_tf", "entry_tf", "trend_rule", "family", "variant", "atr_min", "spread_min", "stop_pct", "target_pct", "exit_mode", "max_hold_minutes", "trades", "wins", "net_sum_pct", "gross_sum_pct", "execution_sum_pct", "fee_sum_pct", "net_r_sum", "positive_net_sum_pct", "negative_net_abs_sum_pct", "fold1_trades", "fold1_wins", "fold1_net_pct", "fold1_r", "fold2_trades", "fold2_wins", "fold2_net_pct", "fold2_r", "fold3_trades", "fold3_wins", "fold3_net_pct", "fold3_r", "exit_target", "exit_stop", "exit_signal", "exit_trend", "exit_timeout", "exit_gap", "exit_phase_end"}
	rows := make([][]string, 0, len(metrics))
	for _, metric := range metrics {
		rows = append(rows, []string{
			metric.Config.ID, metric.Symbol, metric.Config.TrendTF, metric.Config.EntryTF, metric.Config.TrendRule, metric.Config.Family,
			strconv.Itoa(metric.Config.Variant), formatFloat(metric.Config.ATRMin), formatFloat(metric.Config.SpreadMin), formatFloat(metric.Config.StopPct), formatFloat(metric.Config.TargetPct), metric.Config.ExitMode, strconv.Itoa(metric.Config.MaxHoldMinutes),
			strconv.Itoa(metric.Trades), strconv.Itoa(metric.Wins), formatFloat(metric.NetSum * 100), formatFloat(metric.GrossSum * 100), formatFloat(metric.ExecutionSum * 100), formatFloat(metric.FeeSum * 100), formatFloat(metric.NetRSum), formatFloat(metric.PositiveNet * 100), formatFloat(metric.NegativeNetAbs * 100),
			strconv.Itoa(metric.FoldTrades[0]), strconv.Itoa(metric.FoldWins[0]), formatFloat(metric.FoldNet[0] * 100), formatFloat(metric.FoldR[0]), strconv.Itoa(metric.FoldTrades[1]), strconv.Itoa(metric.FoldWins[1]), formatFloat(metric.FoldNet[1] * 100), formatFloat(metric.FoldR[1]), strconv.Itoa(metric.FoldTrades[2]), strconv.Itoa(metric.FoldWins[2]), formatFloat(metric.FoldNet[2] * 100), formatFloat(metric.FoldR[2]),
			strconv.Itoa(metric.ExitTarget), strconv.Itoa(metric.ExitStop), strconv.Itoa(metric.ExitSignal), strconv.Itoa(metric.ExitTrend), strconv.Itoa(metric.ExitTimeout), strconv.Itoa(metric.ExitGap), strconv.Itoa(metric.ExitPhaseEnd),
		})
	}
	return writeCSV(path, header, rows)
}

func writeTrades(path string, trades []Trade) error {
	header := []string{"config_id", "symbol", "side", "entry_time_ms", "exit_time_ms", "entry_raw", "entry_fill", "exit_raw", "exit_fill", "gross_return_pct", "execution_return_pct", "fees_pct", "net_return_pct", "net_r", "exit_reason", "fold"}
	rows := make([][]string, 0, len(trades))
	for _, trade := range trades {
		rows = append(rows, []string{trade.ConfigID, trade.Symbol, strconv.Itoa(trade.Side), strconv.FormatInt(trade.EntryTime, 10), strconv.FormatInt(trade.ExitTime, 10), formatFloat(trade.EntryRaw), formatFloat(trade.EntryFill), formatFloat(trade.ExitRaw), formatFloat(trade.ExitFill), formatFloat(trade.Gross * 100), formatFloat(trade.Execution * 100), formatFloat(trade.Fees * 100), formatFloat(trade.Net * 100), formatFloat(trade.R), trade.Reason, strconv.Itoa(trade.Fold + 1)})
	}
	return writeCSV(path, header, rows)
}

func writeJSON(path string, value any) error {
	payload, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	payload = append(payload, '\n')
	return os.WriteFile(path, payload, 0o644)
}

func main() {
	phase := flag.String("phase", "dev", "dev or oos")
	root := flag.String("root", ".", "experiment directory")
	dataRootFlag := flag.String("data-root", "", "data directory containing 1m/3m/5m/15m folders")
	configFile := flag.String("config-file", "", "config CSV")
	workers := flag.Int("workers", 0, "parallel workers")
	flag.Parse()
	started := time.Now()
	if *workers <= 0 {
		*workers = runtime.NumCPU()
		if *workers > 8 {
			*workers = 8
		}
	}
	if *workers < 1 || *workers > 32 {
		panic("workers must be in [1,32]")
	}
	experimentRoot, err := filepath.Abs(*root)
	if err != nil {
		panic(err)
	}
	resultsRoot := filepath.Join(experimentRoot, "results")
	auditPath := filepath.Join(resultsRoot, "data_audit.json")
	audit := Audit{}
	data, err := os.ReadFile(auditPath)
	if err != nil {
		panic(err)
	}
	if err := json.Unmarshal(data, &audit); err != nil {
		panic(err)
	}
	universe, err := loadUniverse(filepath.Join(resultsRoot, "universe.csv"))
	if err != nil {
		panic(err)
	}
	if len(universe) != 100 {
		panic(fmt.Sprintf("expected 100 symbols, got %d", len(universe)))
	}
	if *configFile == "" {
		*configFile = filepath.Join(resultsRoot, "configs.csv")
		if *phase == "oos" {
			*configFile = filepath.Join(resultsRoot, "configs_oos.csv")
		}
	}
	configs, err := readConfigs(*configFile)
	if err != nil {
		panic(err)
	}
	if len(configs) == 0 {
		panic("no configs")
	}
	startMS, endMS := audit.StudyStartMS, audit.DevelopmentEndMS
	capture := false
	if *phase == "oos" {
		startMS, endMS = audit.OOSStartMS, audit.StudyEndMS
		capture = true
	} else if *phase != "dev" {
		panic("phase must be dev or oos")
	}
	dataRoot := filepath.Join(filepath.Dir(experimentRoot), "kline_1mos")
	if *dataRootFlag != "" {
		dataRoot, err = filepath.Abs(*dataRootFlag)
		if err != nil {
			panic(err)
		}
	}
	fmt.Printf("[%s] start symbols=%d configs=%d workers=%d range=[%d,%d)\n", *phase, len(universe), len(configs), *workers, startMS, endMS)
	jobs := make(chan string)
	results := make(chan SymbolResult)
	var group sync.WaitGroup
	for worker := 0; worker < *workers; worker++ {
		group.Add(1)
		go func() {
			defer group.Done()
			for symbol := range jobs {
				results <- processSymbol(symbol, dataRoot, configs, startMS, endMS, capture)
			}
		}()
	}
	go func() {
		for _, symbol := range universe {
			jobs <- symbol
		}
		close(jobs)
		group.Wait()
		close(results)
	}()
	metrics := make([]Metric, 0, len(universe)*len(configs))
	trades := make([]Trade, 0)
	completed := 0
	for result := range results {
		if result.Err != nil {
			panic(fmt.Sprintf("%s: %v", result.Symbol, result.Err))
		}
		metrics = append(metrics, result.Metrics...)
		trades = append(trades, result.Trades...)
		completed++
		fmt.Printf("[%s] completed %03d/%03d %s\n", *phase, completed, len(universe), result.Symbol)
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
	if err := writeMetrics(filepath.Join(resultsRoot, fmt.Sprintf("metrics_%s.csv", *phase)), metrics); err != nil {
		panic(err)
	}
	if capture {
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
	engineHash, err := fileSHA256(filepath.Join(experimentRoot, "main.go"))
	if err != nil {
		panic(err)
	}
	protocolHash, err := fileSHA256(filepath.Join(experimentRoot, "PROTOCOL.md"))
	if err != nil {
		panic(err)
	}
	finished := time.Now()
	report := RunReport{
		Version: engineVersion, Status: "PASS", Phase: *phase, CreatedAt: finished.UTC().Format(time.RFC3339),
		Symbols: len(universe), Configs: len(configs), MetricRows: len(metrics), TradeRows: len(trades),
		PhaseStartMS: startMS, PhaseEndMS: endMS, ElapsedSeconds: finished.Sub(started).Seconds(), ConfigFile: *configFile,
		ConfigSHA256: configHash, EngineSHA256: engineHash, ProtocolSHA256: protocolHash, DataAuditSHA256: auditHash, RealOrdersAllowed: false,
	}
	if err := writeJSON(filepath.Join(resultsRoot, fmt.Sprintf("run_%s.json", *phase)), report); err != nil {
		panic(err)
	}
	fmt.Printf("[%s] PASS metrics=%d trades=%d elapsed=%.2fs\n", *phase, len(metrics), len(trades), report.ElapsedSeconds)
}
