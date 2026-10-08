package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// NeedleCandidate 等待确认的反转候选
type NeedleCandidate struct {
	TriggerTime  int64
	TriggerOpen  float64
	TriggerHigh  float64
	TriggerLow   float64
	TriggerClose float64
	VolumeRatio  float64
	SpikeDir     string // "up" / "down"
	ImpulsePct   float64
	ExtremePrice float64
}

// NeedlePending 已推送、等待4小时结果评估的信号
type NeedlePending struct {
	Key          string  `json:"key"`
	Symbol       string  `json:"symbol"`
	Side         string  `json:"side"` // short / long
	SignalTime   int64   `json:"signal_time"`
	AlertPrice   float64 `json:"alert_price"`
	ExtremePrice float64 `json:"extreme_price"`
	TargetPct    float64 `json:"target_pct"`
	HorizonMin   int     `json:"horizon_minutes"`
	BreakInvPct  float64 `json:"breakout_invalidation_pct"`
	Strategy     string  `json:"strategy"`
	RegisteredAt int64   `json:"registered_at"`
}

// NeedleOutcome 4小时评估结果（追加到 jsonl）
type NeedleOutcome struct {
	*NeedlePending
	Outcome        string  `json:"outcome"`
	Win            int     `json:"win"`
	StrictWin      int     `json:"strict_win"`
	EventualTarget int     `json:"eventual_target"`
	MaxFavPct      float64 `json:"max_favorable_excursion_pct"`
	EntryTime      int64   `json:"entry_time"`
	EntryPrice     float64 `json:"entry_price"`
	TargetPrice    float64 `json:"target_price"`
	StopPrice      float64 `json:"stop_price"`
	ResolvedAt     int64   `json:"resolved_at"`
}

// NeedleRowDisplay 针推送页表格行（事件流，最新在前）
type NeedleRowDisplay struct {
	Time     string `json:"time"`
	Symbol   string `json:"symbol"`
	Type     string `json:"type"`
	Side     string `json:"side"`
	Impulse  string `json:"impulse"`
	VolRatio string `json:"volRatio"`
	Retrace  string `json:"retrace"`
	Detail   string `json:"detail"`
}

// NeedleEngine 针推送引擎
type NeedleEngine struct {
	mu       sync.Mutex
	cli      *Client
	cfg      *Config
	tg       *http.Client // Telegram 专用（可走代理）
	stopCh   chan struct{}
	stopOnce sync.Once
	logF     func(string)
	rowsF    func([]*NeedleRowDisplay)

	symbols    []string
	symbolsRd  int // 已扫描轮数（每10轮刷新交易对）
	candidates map[string]*NeedleCandidate
	cooldown   map[string]time.Time // key: symbol|side
	pending    map[string]*NeedlePending
	events     []*NeedleRowDisplay
}

func NewNeedleEngine(cli *Client, cfg *Config, logF func(string), rowsF func([]*NeedleRowDisplay)) *NeedleEngine {
	return &NeedleEngine{
		cli: cli,
		cfg: cfg,
		// Telegram 请求同样走系统默认网络栈，由全局 VPN 接管。
		tg:         &http.Client{Timeout: 10 * time.Second},
		stopCh:     make(chan struct{}),
		logF:       logF,
		rowsF:      rowsF,
		candidates: map[string]*NeedleCandidate{},
		cooldown:   map[string]time.Time{},
		pending:    map[string]*NeedlePending{},
	}
}

func (e *NeedleEngine) logf(format string, a ...interface{}) {
	if e.logF != nil {
		e.logF(fmt.Sprintf(format, a...))
	}
}

func isBTCETHNeedleSymbol(symbol string) bool {
	switch strings.ToUpper(strings.TrimSpace(symbol)) {
	case "BTCUSDT", "ETHUSDT":
		return true
	default:
		return false
	}
}

// needleImpulseParams 返回指定交易对的异动阈值和统计时间范围。
// 普通币种沿用全局参数，BTC/ETH 使用独立配置。
func (e *NeedleEngine) needleImpulseParams(symbol string) (float64, int) {
	alertPct := e.cfg.NeedleAlertPct
	lookback := e.cfg.NeedleImpulseLookback
	if isBTCETHNeedleSymbol(symbol) {
		if e.cfg.NeedleBTCETHAlertPct > 0 {
			alertPct = e.cfg.NeedleBTCETHAlertPct
		}
		if e.cfg.NeedleBTCETHWindowMin > 0 {
			lookback = e.cfg.NeedleBTCETHWindowMin
		}
	}
	if lookback < 1 {
		lookback = 1
	}
	return alertPct, lookback
}

// Stop 停止
func (e *NeedleEngine) Stop() {
	e.stopOnce.Do(func() { close(e.stopCh) })
}

func needlePendingPath() string { return filepath.Join(exeDir(), "needle_pending_signals.json") }
func needleOutcomePath() string { return filepath.Join(exeDir(), "needle_signal_outcomes.jsonl") }

// loadPending 恢复仍在4小时窗口内的待评估信号
func (e *NeedleEngine) loadPending() {
	data, err := os.ReadFile(needlePendingPath())
	if err != nil {
		return
	}
	var records []*NeedlePending
	if json.Unmarshal(data, &records) != nil {
		return
	}
	nowMs := time.Now().UnixMilli()
	horizonMs := int64(e.cfg.NeedleHorizonMinutes) * 60_000
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, r := range records {
		if r == nil || r.SignalTime == 0 {
			continue
		}
		// 兼容旧版待评估文件：新版本将回测参数随信号保存，避免改配置后历史结果失真。
		if r.TargetPct <= 0 {
			r.TargetPct = e.cfg.NeedleBacktestTargetPct
		}
		if r.HorizonMin <= 0 {
			r.HorizonMin = e.cfg.NeedleHorizonMinutes
		}
		if r.BreakInvPct <= 0 {
			r.BreakInvPct = e.cfg.NeedleBreakInvalidPct
		}
		if nowMs-r.SignalTime >= 0 && nowMs-r.SignalTime <= horizonMs {
			e.pending[r.Key] = r
		}
	}
	if len(e.pending) > 0 {
		e.logf("[针推送] 恢复 %d 条待评估信号", len(e.pending))
	}
}

// savePending 持久化待评估信号
func (e *NeedleEngine) savePending() {
	e.mu.Lock()
	records := make([]*NeedlePending, 0, len(e.pending))
	for _, p := range e.pending {
		records = append(records, p)
	}
	e.mu.Unlock()
	data, _ := json.MarshalIndent(records, "", "  ")
	path := needlePendingPath()
	if os.WriteFile(path, data, 0600) == nil {
		_ = os.Chmod(path, 0600)
	}
}

// Run 主循环
func (e *NeedleEngine) Run() {
	e.logf("[针推送] 启动：通用异动阈值 %.1f%%/%d分钟，BTC/ETH %.1f%%/%d分钟 / 放量 %.1fx / 回撤比例 %.0f%% / 扫描间隔 %ds / 冷却 %ds",
		e.cfg.NeedleAlertPct, e.cfg.NeedleImpulseLookback,
		e.cfg.NeedleBTCETHAlertPct, e.cfg.NeedleBTCETHWindowMin,
		e.cfg.NeedleVolRatio, e.cfg.NeedleRetraceRatio*100,
		e.cfg.NeedleScanSecs, e.cfg.NeedleCooldownSecs)
	if e.cfg.TgBotToken == "" {
		e.logf("[针推送] 未配置 Telegram Bot Token，只记录日志不推送")
	}
	e.loadPending()

	interval := time.Duration(e.cfg.NeedleScanSecs) * time.Second
	for {
		select {
		case <-e.stopCh:
			return
		default:
		}
		start := time.Now()
		e.refreshSymbols()
		e.scanOnce()
		e.updatePendingOutcomes()
		e.savePending()

		wait := interval - time.Since(start)
		if wait < 0 {
			wait = 0
		}
		select {
		case <-e.stopCh:
			return
		case <-time.After(wait):
		}
	}
}

// refreshSymbols 首轮及每10轮刷新交易对列表
func (e *NeedleEngine) refreshSymbols() {
	e.mu.Lock()
	round := e.symbolsRd
	e.mu.Unlock()
	if round != 0 && round%10 != 0 {
		return
	}
	e.doRefreshSymbols()
}

// ForceRefreshSymbols 手动强制刷新交易对（UI 按钮）
func (e *NeedleEngine) ForceRefreshSymbols() {
	go e.doRefreshSymbols()
}

func (e *NeedleEngine) doRefreshSymbols() {
	perp, err := e.cli.PerpetualSymbols()
	if err != nil {
		e.logf("[针推送] 获取交易对列表失败: %v", err)
		return
	}
	vols, err := e.cli.TickersQuoteVolume()
	if err != nil {
		e.logf("[针推送] 获取24h成交额失败: %v", err)
		return
	}
	filtered := make([]string, 0, len(perp))
	for _, s := range perp {
		if vols[s] >= e.cfg.NeedleMinVol {
			filtered = append(filtered, s)
		}
	}
	e.mu.Lock()
	e.symbols = filtered
	e.mu.Unlock()
	e.logf("[针推送] 交易对已刷新: %d 个永续（24h成交额 ≥ %.0fM USDT）",
		len(filtered), e.cfg.NeedleMinVol/1e6)
}

// scanOnce 并发扫描全部交易对
func (e *NeedleEngine) scanOnce() {
	e.mu.Lock()
	symbols := append([]string(nil), e.symbols...)
	e.symbolsRd++
	e.mu.Unlock()
	if len(symbols) == 0 {
		return
	}
	start := time.Now()
	sem := make(chan struct{}, e.cfg.NeedleMaxWorkers)
	var wg sync.WaitGroup
	for _, sym := range symbols {
		wg.Add(1)
		sem <- struct{}{}
		go func(s string) {
			defer wg.Done()
			defer func() { <-sem }()
			defer func() {
				if r := recover(); r != nil {
					e.logf("[针推送] [%s] 分析异常: %v", s, r)
				}
			}()
			e.analyzeSymbol(s)
		}(sym)
	}
	wg.Wait()
	e.mu.Lock()
	candN, pendN := len(e.candidates), len(e.pending)
	e.mu.Unlock()
	e.logf("[针推送] 本轮扫描 %d 个交易对完成（%.1fs），候选 %d / 待评估 %d",
		len(symbols), time.Since(start).Seconds(), candN, pendN)
	e.pushStatus()
}

// pushStatus 刷新状态行（由外部注入的回调展示）
func (e *NeedleEngine) pushStatus() {
	e.mu.Lock()
	snapshot := make([]*NeedleRowDisplay, len(e.events))
	copy(snapshot, e.events)
	e.mu.Unlock()
	if e.rowsF != nil {
		e.rowsF(snapshot)
	}
}

// addEvent 追加事件行（内部已持锁调用）
func (e *NeedleEngine) addEventLocked(typ, symbol, side string, impulse, vol, retrace float64, detail string) {
	row := &NeedleRowDisplay{
		Time:   time.Now().Format("15:04:05"),
		Symbol: symbol,
		Type:   typ,
		Side:   side,
		Detail: detail,
	}
	if impulse > 0 {
		row.Impulse = fmt.Sprintf("%.2f%%", impulse)
	}
	if vol > 0 {
		row.VolRatio = fmt.Sprintf("%.1fx", vol)
	}
	if retrace > 0 {
		row.Retrace = fmt.Sprintf("%.2f%%", retrace)
	}
	e.events = append([]*NeedleRowDisplay{row}, e.events...)
	if len(e.events) > 200 {
		e.events = e.events[:200]
	}
}

// analyzeSymbol 分析单个交易对（K线异动反转 + 趋势突破附加策略）
func (e *NeedleEngine) analyzeSymbol(symbol string) {
	kl, err := e.cli.Klines(symbol, "1m", e.cfg.NeedleKlineLimit, 0)
	if err != nil || len(kl) < e.cfg.NeedleKlineLimit {
		return
	}
	closed := kl[:len(kl)-1] // 去掉未收盘的最后一根

	// 附加策略优先：非插针趋势突破（当前仅空头侧）
	if e.cfg.NeedleTrendBreakout {
		if tb := e.detectTrendBreakout(symbol, closed); tb != nil {
			e.handleTrendBreakout(symbol, closed, tb)
			return
		}
	}

	newCand := e.detectReversalCandidateFor(symbol, closed)

	e.mu.Lock()
	cand := e.candidates[symbol]
	if newCand != nil && (cand == nil || newCand.TriggerTime > cand.TriggerTime) {
		cand = newCand
		e.candidates[symbol] = cand
		e.addEventLocked("新候选", symbol, spikeSideName(cand.SpikeDir),
			cand.ImpulsePct, cand.VolumeRatio, 0,
			fmt.Sprintf("等待反转确认（失效参考 %s）", trimPrice(e.invalidationPrice(cand))))
		e.logf("[针推送] [%s] 发现%s方向反转候选，异动 %.2f%%、放量 %.1fx，等待确认",
			symbol, cand.SpikeDir, cand.ImpulsePct, cand.VolumeRatio)
	}
	if cand == nil {
		e.mu.Unlock()
		return
	}
	// 评估在锁外做（含网络请求15m趋势）
	e.mu.Unlock()

	status, conf := e.evaluateReversalCandidate(symbol, cand, closed)

	e.mu.Lock()
	switch status {
	case "invalidated", "expired", "trend_blocked":
		delete(e.candidates, symbol)
		typ := map[string]string{"invalidated": "失效", "expired": "过期", "trend_blocked": "趋势阻挡"}[status]
		detail := map[string]string{
			"invalidated":   fmt.Sprintf("再次突破极值超%.2f%%", e.cfg.NeedleBreakInvalidPct),
			"expired":       fmt.Sprintf("超过%d根K线未确认", e.cfg.NeedleMaxCandidateBars),
			"trend_blocked": "15m趋势仍沿异动方向",
		}[status]
		e.addEventLocked(typ, symbol, spikeSideName(cand.SpikeDir), cand.ImpulsePct, cand.VolumeRatio, 0, detail)
	case "confirmed":
		delete(e.candidates, symbol)
		if !e.checkCooldownLocked(symbol, sideOf(conf.SignalSide), e.cfg.NeedleCooldownSecs) {
			e.mu.Unlock()
			return
		}
		e.registerPendingLocked(symbol, conf.SignalSide, conf.SignalTime, conf.LatestClose, cand.ExtremePrice, "needle_reversal")
		e.mu.Unlock()

		invalid := e.invalidationPrice(cand)
		spikeLabel := "拉升"
		if cand.SpikeDir == "down" {
			spikeLabel = "下砸"
		}
		_, impulseWindow := e.needleImpulseParams(symbol)
		msg := fmt.Sprintf(
			"<b>%s</b> 反转确认：<b>%s</b>\n"+
				"前%d分钟%s %.2f%%\n"+
				"连续%d根1分钟K线反向收盘，回撤 %.2f%%（要求≥异动幅度×%.0f%%=%.2f%%）\n"+
				"回测目标：确认后%d小时内反转≥%.0f%%\n"+
				"确认价：%s\n"+
				"极值：%s\n"+
				"信号失效参考：%s",
			symbol, conf.SignalSide, impulseWindow, spikeLabel, cand.ImpulsePct,
			conf.ConfirmationBars, conf.RetracePct, e.cfg.NeedleRetraceRatio*100, conf.RequiredRetracePct,
			e.cfg.NeedleHorizonMinutes/60, e.cfg.NeedleBacktestTargetPct,
			trimPrice(conf.LatestClose), trimPrice(cand.ExtremePrice), trimPrice(invalid))
		e.mu.Lock()
		e.addEventLocked("推送", symbol, conf.SignalSide, cand.ImpulsePct, cand.VolumeRatio, conf.RetracePct, "反转确认信号已推送")
		e.mu.Unlock()
		e.logf("[针推送] 告警: %s", plainText(msg))
		e.sendTelegram(msg)
		return
	default:
		// waiting：继续等
	}
	e.mu.Unlock()
}

// detectReversalCandidate 插针候选检测（放量创极值 + 拒绝影线）
func (e *NeedleEngine) detectReversalCandidate(closed []Kline) *NeedleCandidate {
	return e.detectReversalCandidateFor("", closed)
}

func (e *NeedleEngine) detectReversalCandidateFor(symbol string, closed []Kline) *NeedleCandidate {
	alertPct, lookback := e.needleImpulseParams(symbol)
	if len(closed) < lookback {
		return nil
	}
	window := closed[len(closed)-lookback:]
	firstOpen := window[0].Open
	last := window[len(window)-1]
	if firstOpen <= 0 {
		return nil
	}

	windowHigh, windowLow := math.Inf(-1), math.Inf(1)
	prevHigh, prevLow := math.Inf(-1), math.Inf(1)
	volSum := 0.0
	for i, k := range window {
		if k.High > windowHigh {
			windowHigh = k.High
		}
		if k.Low < windowLow {
			windowLow = k.Low
		}
		if i < len(window)-1 {
			if k.High > prevHigh {
				prevHigh = k.High
			}
			if k.Low < prevLow {
				prevLow = k.Low
			}
			volSum += k.QuoteVol
		}
	}
	upPct := (windowHigh - firstOpen) / firstOpen * 100
	downPct := (firstOpen - windowLow) / firstOpen * 100

	candleRange := math.Max(last.High-last.Low, 1e-12)
	upperWick := last.High - math.Max(last.Open, last.Close)
	lowerWick := math.Min(last.Open, last.Close) - last.Low
	closePos := (last.Close - last.Low) / candleRange

	// 1分钟窗口只有当前K线，无法在窗口内计算前序均量；
	// 改用窗口之前最近最多10根已收盘K线作为成交量基准。
	avgVol := 0.0
	if len(window) == 1 && len(closed) > 1 {
		baseline := closed[:len(closed)-1]
		if len(baseline) > 10 {
			baseline = baseline[len(baseline)-10:]
		}
		for _, k := range baseline {
			volSum += k.QuoteVol
		}
		avgVol = volSum / float64(len(baseline))
	} else {
		avgVol = volSum / float64(len(window)-1)
	}
	volRatio := 0.0
	if avgVol > 0 {
		volRatio = last.QuoteVol / avgVol
	}

	base := NeedleCandidate{
		TriggerTime:  last.OpenTime,
		TriggerOpen:  last.Open,
		TriggerHigh:  last.High,
		TriggerLow:   last.Low,
		TriggerClose: last.Close,
		VolumeRatio:  volRatio,
	}
	// 上冲后拒绝：创窗口新高、长上影、收盘回到中下部
	if upPct >= alertPct && upPct >= downPct &&
		last.High >= prevHigh &&
		upperWick/candleRange >= e.cfg.NeedleMinWickRatio &&
		closePos <= e.cfg.NeedleMaxClosePosition &&
		volRatio >= e.cfg.NeedleVolRatio {
		c := base
		c.SpikeDir = "up"
		c.ImpulsePct = upPct
		c.ExtremePrice = windowHigh
		return &c
	}
	// 下探后拒绝：创窗口新低、长下影、收盘回到中上部
	if downPct >= alertPct && downPct > upPct &&
		last.Low <= prevLow &&
		lowerWick/candleRange >= e.cfg.NeedleMinWickRatio &&
		closePos >= 1-e.cfg.NeedleMaxClosePosition &&
		volRatio >= e.cfg.NeedleVolRatio {
		c := base
		c.SpikeDir = "down"
		c.ImpulsePct = downPct
		c.ExtremePrice = windowLow
		return &c
	}
	return nil
}

// ReversalConfirm 反转确认信息
type ReversalConfirm struct {
	SignalSide         string
	SignalTime         int64
	LatestClose        float64
	RetracePct         float64
	RequiredRetracePct float64
	ConfirmationBars   int
}

// evaluateReversalCandidate 评估候选：waiting/invalidated/expired/trend_blocked/confirmed
func (e *NeedleEngine) evaluateReversalCandidate(symbol string, cand *NeedleCandidate, closed []Kline) (string, *ReversalConfirm) {
	var after []Kline
	for _, k := range closed {
		if k.OpenTime > cand.TriggerTime {
			after = append(after, k)
		}
	}
	if len(after) == 0 {
		return "waiting", nil
	}
	if len(after) > e.cfg.NeedleMaxCandidateBars {
		return "expired", nil
	}
	if cand.SpikeDir == "up" {
		newHigh := math.Inf(-1)
		for _, k := range after {
			if k.High > newHigh {
				newHigh = k.High
			}
		}
		if newHigh >= cand.TriggerHigh*(1+e.cfg.NeedleBreakInvalidPct/100) {
			return "invalidated", nil
		}
	} else {
		newLow := math.Inf(1)
		for _, k := range after {
			if k.Low < newLow {
				newLow = k.Low
			}
		}
		if newLow <= cand.TriggerLow*(1-e.cfg.NeedleBreakInvalidPct/100) {
			return "invalidated", nil
		}
	}
	if len(after) < e.cfg.NeedleConfirmationBars {
		return "waiting", nil
	}

	confBars := after[len(after)-e.cfg.NeedleConfirmationBars:]
	confirmationStart := len(after) - e.cfg.NeedleConfirmationBars
	var previousClose float64
	if confirmationStart == 0 {
		previousClose = cand.TriggerClose
	} else {
		previousClose = after[confirmationStart-1].Close
	}
	var latestClose float64
	var retracePct float64
	var breakConfirmed bool
	var signalSide string
	consecutive := true
	if cand.SpikeDir == "up" {
		for i := 0; i < len(confBars); i++ {
			prev := previousClose
			if i > 0 {
				prev = confBars[i-1].Close
			}
			if !(confBars[i].Close < prev) {
				consecutive = false
			}
		}
		latestClose = confBars[len(confBars)-1].Close
		retracePct = (cand.ExtremePrice - latestClose) / cand.ExtremePrice * 100
		breakConfirmed = latestClose < cand.TriggerLow
		signalSide = "做空"
	} else {
		for i := 0; i < len(confBars); i++ {
			prev := previousClose
			if i > 0 {
				prev = confBars[i-1].Close
			}
			if !(confBars[i].Close > prev) {
				consecutive = false
			}
		}
		latestClose = confBars[len(confBars)-1].Close
		retracePct = (latestClose - cand.ExtremePrice) / cand.ExtremePrice * 100
		breakConfirmed = latestClose > cand.TriggerHigh
		signalSide = "做多"
	}

	required := math.Max(0, cand.ImpulsePct*e.cfg.NeedleRetraceRatio)
	if !(consecutive && breakConfirmed && retracePct >= required) {
		return "waiting", nil
	}

	trendSame := e.sameDirectionTrend(symbol, cand.SpikeDir)
	if trendSame == nil {
		return "waiting", nil
	}
	if *trendSame {
		return "trend_blocked", nil
	}
	return "confirmed", &ReversalConfirm{
		SignalSide:         signalSide,
		SignalTime:         confBars[len(confBars)-1].OpenTime,
		LatestClose:        latestClose,
		RetracePct:         retracePct,
		RequiredRetracePct: required,
		ConfirmationBars:   len(confBars),
	}
}

// sameDirectionTrend 15分钟趋势是否仍沿异动方向加速（nil=数据不足）
func (e *NeedleEngine) sameDirectionTrend(symbol, spikeDir string) *bool {
	kl, err := e.cli.Klines(symbol, "15m", e.cfg.NeedleTrendKlineLimit+1, 0)
	if err != nil || len(kl) < e.cfg.NeedleTrendKlineLimit+1 {
		return nil
	}
	closed := kl[:len(kl)-1]
	closes := make([]float64, len(closed))
	for i, k := range closed {
		closes[i] = k.Close
	}
	if len(closes) < e.cfg.NeedleTrendEmaSlow+e.cfg.NeedleTrendSlopeLookback {
		return nil
	}
	fast := ema(closes, e.cfg.NeedleTrendEmaFast)
	slow := ema(closes, e.cfg.NeedleTrendEmaSlow)
	slopeIdx := len(fast) - 1 - e.cfg.NeedleTrendSlopeLookback

	var result bool
	if spikeDir == "up" {
		result = fast[len(fast)-1] > slow[len(slow)-1] && fast[len(fast)-1] > fast[slopeIdx]
	} else {
		result = fast[len(fast)-1] < slow[len(slow)-1] && fast[len(fast)-1] < fast[slopeIdx]
	}
	return &result
}

// TBSignal 趋势突破信号
type TBSignal struct {
	Side          string // short / long
	SignalSide    string // 做空 / 做多
	SignalTime    int64
	SignalPrice   float64
	VolumeRatio   float64
	AtrPct        float64
	PreviousLevel float64
}

// detectTrendBreakout 非插针趋势突破（当前仅空头侧）
func (e *NeedleEngine) detectTrendBreakout(symbol string, closed []Kline) *TBSignal {
	minBars := e.cfg.NeedleTBLookback + 2
	if v := e.cfg.NeedleTBVolWindow + 2; v > minBars {
		minBars = v
	}
	if v := e.cfg.NeedleTrendEmaSlow + 4; v > minBars {
		minBars = v
	}
	if len(closed) < minBars {
		return nil
	}
	n := len(closed)
	highs := make([]float64, n)
	lows := make([]float64, n)
	closes := make([]float64, n)
	for i, k := range closed {
		highs[i] = k.High
		lows[i] = k.Low
		closes[i] = k.Close
	}
	latest := closed[n-1]
	latestClose, previousClose := closes[n-1], closes[n-2]
	if latestClose <= 0 || previousClose <= 0 {
		return nil
	}

	prevLow := minFloat(lows[n-(e.cfg.NeedleTBLookback+1) : n-1])
	prevPrevLow := minFloat(lows[n-(e.cfg.NeedleTBLookback+2) : n-2])

	volWindow := closed[n-(e.cfg.NeedleTBVolWindow+1) : n-1]
	volSum := 0.0
	for _, k := range volWindow {
		volSum += k.QuoteVol
	}
	avgVol := volSum / float64(len(volWindow))
	if avgVol <= 0 {
		return nil
	}
	volRatio := latest.QuoteVol / avgVol

	fast := ema(closes, 9)
	slow := ema(closes, 21)
	trendEma := ema(closes, 50)
	localDowntrend := fast[len(fast)-1] < slow[len(slow)-1] &&
		slow[len(slow)-1] < trendEma[len(trendEma)-1] &&
		fast[len(fast)-1] < fast[len(fast)-4]
	notOverextended := latestClose >= slow[len(slow)-1]*(1-e.cfg.NeedleTBMaxExtension/100)

	// ATR%
	trSum, trCount := 0.0, 0
	for i := n - 14; i < n; i++ {
		tr := math.Max(highs[i]-lows[i], math.Max(math.Abs(highs[i]-closes[i-1]), math.Abs(lows[i]-closes[i-1])))
		trSum += tr
		trCount++
	}
	atrPct := trSum / float64(trCount) / latestClose * 100

	shortBreakout := latestClose < prevLow*(1-e.cfg.NeedleTBPct/100) &&
		previousClose >= prevPrevLow*(1-e.cfg.NeedleTBPct/100) &&
		localDowntrend && notOverextended &&
		volRatio >= e.cfg.NeedleTBMinVolRatio && atrPct >= e.cfg.NeedleTBMinAtrPct

	if shortBreakout {
		trendSame := e.sameDirectionTrend(symbol, "down")
		if trendSame == nil || !*trendSame {
			return nil
		}
		return &TBSignal{
			Side:          "short",
			SignalSide:    "做空",
			SignalTime:    latest.CloseTime,
			SignalPrice:   latestClose,
			VolumeRatio:   volRatio,
			AtrPct:        atrPct,
			PreviousLevel: prevLow,
		}
	}
	return nil
}

// handleTrendBreakout 趋势突破信号推送
func (e *NeedleEngine) handleTrendBreakout(symbol string, closed []Kline, tb *TBSignal) {
	e.mu.Lock()
	if !e.checkCooldownLocked(symbol, tb.Side, e.cfg.NeedleTBCooldownSecs) {
		e.mu.Unlock()
		return
	}
	e.registerPendingLocked(symbol, tb.SignalSide, tb.SignalTime, tb.SignalPrice, tb.SignalPrice, "trend_breakout")
	e.mu.Unlock()

	var directionLabel, levelLabel string
	var invalid float64
	if tb.Side == "short" {
		invalid = tb.SignalPrice * (1 + e.cfg.NeedleBreakInvalidPct/100)
		directionLabel = "向下"
		levelLabel = "前60分钟区间低点"
	} else {
		invalid = tb.SignalPrice * (1 - e.cfg.NeedleBreakInvalidPct/100)
		directionLabel = "向上"
		levelLabel = "前60分钟区间高点"
	}
	msg := fmt.Sprintf(
		"<b>%s</b> 趋势突破信号：<b>%s</b>\n"+
			"%s突破%s，突破幅度≥%.1f%%\n"+
			"1m EMA9/21/50趋势一致，15m趋势同向；成交量 %.1fx，ATR %.2f%%\n"+
			"回测目标：信号后%d小时内同方向≥%.0f%%\n"+
			"信号价：%s\n"+
			"突破前区间参考：%s\n"+
			"信号失效参考：%s\n"+
			"类型：趋势突破（非插针反转）",
		symbol, tb.SignalSide, directionLabel, levelLabel, e.cfg.NeedleTBPct,
		tb.VolumeRatio, tb.AtrPct,
		e.cfg.NeedleHorizonMinutes/60, e.cfg.NeedleBacktestTargetPct,
		trimPrice(tb.SignalPrice), trimPrice(tb.PreviousLevel), trimPrice(invalid))
	e.mu.Lock()
	e.addEventLocked("突破推送", symbol, tb.SignalSide, 0, tb.VolumeRatio, 0, "趋势突破信号已推送")
	e.mu.Unlock()
	e.logf("[针推送] 告警: %s", plainText(msg))
	e.sendTelegram(msg)
}

// checkCooldownLocked 冷却检查（通过则消耗冷却，需持锁）
func (e *NeedleEngine) checkCooldownLocked(symbol, side string, cooldownSeconds int) bool {
	key := symbol + "|" + side
	now := time.Now()
	if t, ok := e.cooldown[key]; ok && now.Sub(t) < time.Duration(cooldownSeconds)*time.Second {
		return false
	}
	e.cooldown[key] = now
	return true
}

// registerPendingLocked 登记待评估信号（需持锁）
func (e *NeedleEngine) registerPendingLocked(symbol, signalSide string, signalTime int64, alertPrice, extremePrice float64, strategy string) {
	side := "short"
	if signalSide == "做多" {
		side = "long"
	}
	key := fmt.Sprintf("%s:%d:%s", symbol, signalTime, side)
	e.pending[key] = &NeedlePending{
		Key:          key,
		Symbol:       symbol,
		Side:         side,
		SignalTime:   signalTime,
		AlertPrice:   alertPrice,
		ExtremePrice: extremePrice,
		TargetPct:    e.cfg.NeedleBacktestTargetPct,
		HorizonMin:   e.cfg.NeedleHorizonMinutes,
		BreakInvPct:  e.cfg.NeedleBreakInvalidPct,
		Strategy:     strategy,
		RegisteredAt: time.Now().UnixMilli(),
	}
}

// updatePendingOutcomes 用真实K线评估待评估信号的4小时结果
func (e *NeedleEngine) updatePendingOutcomes() {
	e.mu.Lock()
	if len(e.pending) == 0 {
		e.mu.Unlock()
		return
	}
	signals := make([]*NeedlePending, 0, len(e.pending))
	for _, p := range e.pending {
		signals = append(signals, p)
	}
	e.mu.Unlock()

	nowMs := time.Now().UnixMilli()
	var resolved []string
	for _, sig := range signals {
		kl, err := e.cli.Klines(sig.Symbol, "1m", sig.HorizonMin+2, sig.SignalTime+1)
		if err != nil || len(kl) == 0 {
			continue
		}
		outcome := resolveSignalOutcome(sig, kl, nowMs)
		if outcome == nil {
			continue
		}
		rec := &NeedleOutcome{NeedlePending: sig}
		rec.Outcome = outcome.outcome
		rec.Win = outcome.strictWin
		rec.StrictWin = outcome.strictWin
		rec.EventualTarget = outcome.eventualTarget
		rec.MaxFavPct = outcome.maxFavPct
		rec.EntryTime = outcome.entryTime
		rec.EntryPrice = outcome.entryPrice
		rec.TargetPrice = outcome.targetPrice
		rec.StopPrice = outcome.stopPrice
		rec.ResolvedAt = nowMs
		if data, err := json.Marshal(rec); err == nil {
			f, err := os.OpenFile(needleOutcomePath(), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
			if err == nil {
				_, _ = f.Write(append(data, '\n'))
				_ = f.Close()
				_ = os.Chmod(needleOutcomePath(), 0600)
			}
		}
		resolved = append(resolved, sig.Key)
		e.logf("[针推送] [%s] 4小时结果: 严格=%s，最终达标=%v，MFE %.2f%%",
			sig.Symbol, outcome.outcome, outcome.eventualTarget == 1, outcome.maxFavPct)
		e.mu.Lock()
		e.addEventLocked("结果", sig.Symbol, sideOf(signalSideOf(sig.Side)), 0, 0, 0,
			fmt.Sprintf("严格=%s 最终达标=%v MFE=%.2f%%", outcome.outcome, outcome.eventualTarget == 1, outcome.maxFavPct))
		e.mu.Unlock()
	}
	if len(resolved) > 0 {
		e.mu.Lock()
		for _, k := range resolved {
			delete(e.pending, k)
		}
		e.mu.Unlock()
	}
}

// signalOutcome 4小时评估结果（内部结构）
type signalOutcome struct {
	outcome        string
	entryTime      int64
	entryPrice     float64
	targetPrice    float64
	stopPrice      float64
	strictWin      int
	eventualTarget int
	maxFavPct      float64
}

// resolveSignalOutcome 严格先后结果 + 4小时内最终是否达标
func resolveSignalOutcome(sig *NeedlePending, klines []Kline, nowMs int64) *signalOutcome {
	var completed []Kline
	for _, k := range klines {
		if k.CloseTime <= nowMs && k.CloseTime != 0 {
			completed = append(completed, k)
		}
	}
	var after []Kline
	for _, k := range completed {
		if k.OpenTime > sig.SignalTime {
			after = append(after, k)
		}
	}
	if len(after) == 0 {
		return nil
	}
	entry := after[0]
	if entry.Open <= 0 {
		return nil
	}

	var targetPrice, stopPrice float64
	if sig.Side == "short" {
		targetPrice = entry.Open * (1 - sig.TargetPct/100)
		stopPrice = sig.ExtremePrice * (1 + sig.BreakInvPct/100)
	} else {
		targetPrice = entry.Open * (1 + sig.TargetPct/100)
		stopPrice = sig.ExtremePrice * (1 - sig.BreakInvPct/100)
	}

	cutoffMs := sig.SignalTime + int64(sig.HorizonMin)*60_000
	firstOutcome := ""
	maxFav := 0.0
	eventualTarget := 0
	for _, k := range after {
		if k.OpenTime > cutoffMs {
			break
		}
		var hitStop, hitTarget bool
		if sig.Side == "short" {
			hitStop = k.High >= stopPrice
			hitTarget = k.Low <= targetPrice
		} else {
			hitStop = k.Low <= stopPrice
			hitTarget = k.High >= targetPrice
		}
		fav := (entry.Open - k.Low) / entry.Open * 100
		if sig.Side == "long" {
			fav = (k.High - entry.Open) / entry.Open * 100
		}
		if fav > maxFav {
			maxFav = fav
		}
		if maxFav >= sig.TargetPct {
			eventualTarget = 1
		}
		if firstOutcome == "" {
			if hitStop && hitTarget {
				firstOutcome = "stop_same_bar"
			} else if hitStop {
				firstOutcome = "stop"
			} else if hitTarget {
				firstOutcome = "target"
			}
		}
	}

	horizonComplete := nowMs >= cutoffMs
	if firstOutcome == "" {
		if !horizonComplete {
			return nil
		}
		firstOutcome = "timeout"
	} else if (firstOutcome == "stop" || firstOutcome == "stop_same_bar") && !horizonComplete {
		// 严格结果已失败，但需等满4小时再判断"之后是否最终达标"
		return nil
	}
	strictWin := 0
	if firstOutcome == "target" {
		strictWin = 1
	}
	return &signalOutcome{
		outcome:        firstOutcome,
		entryTime:      entry.OpenTime,
		entryPrice:     entry.Open,
		targetPrice:    targetPrice,
		stopPrice:      stopPrice,
		strictWin:      strictWin,
		eventualTarget: eventualTarget,
		maxFavPct:      maxFav,
	}
}

// sendTelegram 推送 Telegram 消息（异步）
func (e *NeedleEngine) sendTelegram(text string) {
	if e.cfg.TgBotToken == "" {
		return
	}
	go func() {
		payload := map[string]interface{}{
			"chat_id":    e.cfg.TgChatID,
			"text":       text,
			"parse_mode": "HTML",
		}
		if e.cfg.TgThreadID != 0 {
			payload["message_thread_id"] = e.cfg.TgThreadID
		}
		body, _ := json.Marshal(payload)
		api := "https://api.telegram.org/bot" + e.cfg.TgBotToken + "/sendMessage"
		resp, err := e.tg.Post(api, "application/json", bytes.NewReader(body))
		if err != nil {
			e.logf("[针推送] Telegram 推送异常: %v", err)
			return
		}
		defer resp.Body.Close()
		if resp.StatusCode == 200 {
			e.logf("[针推送] Telegram 推送成功: %s", plainText(text))
		} else {
			e.logf("[针推送] Telegram 推送失败 HTTP %d", resp.StatusCode)
		}
	}()
}

// ---------------- 工具 ----------------

func ema(values []float64, period int) []float64 {
	if len(values) == 0 {
		return nil
	}
	alpha := 2.0 / float64(period+1)
	out := make([]float64, len(values))
	out[0] = values[0]
	for i := 1; i < len(values); i++ {
		out[i] = values[i]*alpha + out[i-1]*(1-alpha)
	}
	return out
}

func maxFloat(v []float64) float64 {
	m := math.Inf(-1)
	for _, x := range v {
		if x > m {
			m = x
		}
	}
	return m
}

func minFloat(v []float64) float64 {
	m := math.Inf(1)
	for _, x := range v {
		if x < m {
			m = x
		}
	}
	return m
}

func spikeSideName(dir string) string {
	if dir == "up" {
		return "异动↑"
	}
	return "异动↓"
}

func sideOf(signalSide string) string {
	if signalSide == "做多" || signalSide == "long" {
		return "long"
	}
	return "short"
}

func signalSideOf(side string) string {
	if side == "long" {
		return "做多"
	}
	return "做空"
}

// invalidationPrice 候选失效参考价
func (e *NeedleEngine) invalidationPrice(c *NeedleCandidate) float64 {
	if c.SpikeDir == "up" {
		return c.ExtremePrice * (1 + e.cfg.NeedleBreakInvalidPct/100)
	}
	return c.ExtremePrice * (1 - e.cfg.NeedleBreakInvalidPct/100)
}

// trimPrice 数值转字符串（最多8位小数，去尾零）
func trimPrice(v float64) string {
	s := fmt.Sprintf("%.8f", v)
	s = strings.TrimRight(s, "0")
	s = strings.TrimRight(s, ".")
	if s == "" {
		return "0"
	}
	return s
}

// plainText 去掉 HTML 标签用于日志展示
func plainText(s string) string {
	s = strings.ReplaceAll(s, "<b>", "")
	s = strings.ReplaceAll(s, "</b>", "")
	s = strings.ReplaceAll(s, "\n", " | ")
	return s
}
