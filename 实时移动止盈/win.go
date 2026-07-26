package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"math"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ─────────────────────────────────────────────
// 配置
// ─────────────────────────────────────────────

const (
	checkPerSecond = 5
	configFile     = "config.json"
)

type Config struct {
	APIKey       string  `json:"api_key"`
	SecretKey    string  `json:"secret_key"`
	ActivatePct  float64 `json:"activate_profit_pct"`
	CallbackRate float64 `json:"callback_rate_pct"`
	StopLossPct  float64 `json:"stop_loss_pct"`
	BaseURL      string  `json:"base_url"`
}

func loadOrCreateConfig() (*Config, error) {

	cfg := &Config{
		APIKey:       "YOUR_API_KEY",
		SecretKey:    "YOUR_SECRET_KEY",
		ActivatePct:  3.0,
		CallbackRate: 1.0,
		StopLossPct:  10.0,
		BaseURL:      "https://fapi.binance.com",
	}

	if _, err := os.Stat(configFile); os.IsNotExist(err) {

		data, _ := json.MarshalIndent(cfg, "", "  ")

		if err := os.WriteFile(configFile, data, 0600); err != nil {
			return nil, err
		}

		log.Printf("已创建配置文件 %s，请填写 API Key 后重新运行", configFile)

		os.Exit(0)
	}

	data, err := os.ReadFile(configFile)
	if err != nil {
		return nil, err
	}

	if err := json.Unmarshal(data, cfg); err != nil {
		return nil, err
	}

	return cfg, nil
}

// ─────────────────────────────────────────────
// 数据结构
// ─────────────────────────────────────────────

type Position struct {
	Symbol           string `json:"symbol"`
	PositionSide     string `json:"positionSide"`
	PositionAmt      string `json:"positionAmt"`
	EntryPrice       string `json:"entryPrice"`
	MarkPrice        string `json:"markPrice"`
	UnRealizedProfit string `json:"unRealizedProfit"`
	Leverage         string `json:"leverage"`
}

type OrderResponse struct {
	OrderID int64  `json:"orderId"`
	Code    int    `json:"code"`
	Msg     string `json:"msg"`
}

type ExchangeInfo struct {
	Symbols []SymbolInfo `json:"symbols"`
}

type SymbolInfo struct {
	Symbol        string   `json:"symbol"`
	PricePrecision int      `json:"pricePrecision"`
	Filters      []Filter  `json:"filters"`
}

type Filter struct {
	FilterType string `json:"filterType"`
	TickSize   string `json:"tickSize,omitempty"`
	StepSize   string `json:"stepSize,omitempty"`
}

// ─────────────────────────────────────────────
// 精度缓存
// ─────────────────────────────────────────────

type PrecisionCache struct {
	pricePrecision map[string]int
	lastFetch     time.Time
	mu            sync.RWMutex
}

func newPrecisionCache() *PrecisionCache {
	return &PrecisionCache{
		pricePrecision: make(map[string]int),
	}
}

func (c *PrecisionCache) getPricePrecision(symbol string) int {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if v, ok := c.pricePrecision[symbol]; ok {
		return v
	}
	return 2 // 默认2位小数
}

func (c *PrecisionCache) setPricePrecision(symbol string, precision int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.pricePrecision[symbol] = precision
}

func (c *PrecisionCache) shouldRefresh() bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return time.Since(c.lastFetch) > 10*time.Minute
}

func (c *PrecisionCache) markRefreshed() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.lastFetch = time.Now()
}

// ─────────────────────────────────────────────
// 缓存
// ─────────────────────────────────────────────

type PositionCache struct {
	TrailingAlgoId int64   // 移动止盈 algoId
	StopAlgoId     int64   // 止损 algoId
	PositionAmt    float64 // 下单时的仓位数量
}

type TrailingCache struct {
	placed map[string]*PositionCache // symbol_side -> PositionCache
}

func newTrailingCache() *TrailingCache {

	return &TrailingCache{
		placed: make(map[string]*PositionCache),
	}
}

func (c *TrailingCache) key(symbol, side string) string {
	return symbol + "_" + side
}

func (c *TrailingCache) Has(symbol, side string) bool {
	_, ok := c.placed[c.key(symbol, side)]
	return ok
}

func (c *TrailingCache) GetTrailingAlgoId(symbol, side string) int64 {
	if pc, ok := c.placed[c.key(symbol, side)]; ok {
		return pc.TrailingAlgoId
	}
	return 0
}

func (c *TrailingCache) GetStopAlgoId(symbol, side string) int64 {
	if pc, ok := c.placed[c.key(symbol, side)]; ok {
		return pc.StopAlgoId
	}
	return 0
}

func (c *TrailingCache) GetPositionAmt(symbol, side string) float64 {
	if pc, ok := c.placed[c.key(symbol, side)]; ok {
		return pc.PositionAmt
	}
	return 0
}

func (c *TrailingCache) Set(symbol, side string, trailingAlgoId, stopAlgoId int64, positionAmt float64) {
	c.placed[c.key(symbol, side)] = &PositionCache{
		TrailingAlgoId: trailingAlgoId,
		StopAlgoId:     stopAlgoId,
		PositionAmt:    positionAmt,
	}
}

func (c *TrailingCache) SetTrailing(symbol, side string, algoId int64) {
	if pc, ok := c.placed[c.key(symbol, side)]; ok {
		pc.TrailingAlgoId = algoId
	}
}

func (c *TrailingCache) SetStop(symbol, side string, algoId int64) {
	if pc, ok := c.placed[c.key(symbol, side)]; ok {
		pc.StopAlgoId = algoId
	}
}

func (c *TrailingCache) Delete(symbol, side string) {
	delete(c.placed, c.key(symbol, side))
}

// ─────────────────────────────────────────────
// 签名
// ─────────────────────────────────────────────

func sign(secret, payload string) string {

	h := hmac.New(sha256.New, []byte(secret))

	h.Write([]byte(payload))

	return hex.EncodeToString(h.Sum(nil))
}

var (
	serverTimeMu  sync.RWMutex
	serverTimeMs  int64
	lastFetchTime time.Time
)

func getServerTime() (int64, error) {
	serverTimeMu.RLock()
	if time.Since(lastFetchTime) < 1*time.Second && serverTimeMs > 0 {
		defer serverTimeMu.RUnlock()
		return serverTimeMs, nil
	}
	serverTimeMu.RUnlock()

	resp, err := http.Get("https://fapi.binance.com/fapi/v1/time")
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return 0, err
	}

	var result struct {
		ServerTime int64 `json:"serverTime"`
	}
	if err := json.Unmarshal(body, &result); err != nil {
		return 0, err
	}

	serverTimeMu.Lock()
	serverTimeMs = result.ServerTime
	lastFetchTime = time.Now()
	serverTimeMu.Unlock()

	return result.ServerTime, nil
}

func timestamp() string {
	if st, err := getServerTime(); err == nil {
		return strconv.FormatInt(st, 10)
	}
	return strconv.FormatInt(time.Now().UnixMilli(), 10)
}

// ─────────────────────────────────────────────
// HTTP
// ─────────────────────────────────────────────

func (cfg *Config) get(path string, params url.Values) ([]byte, error) {

	params.Set("timestamp", timestamp())
	params.Set("recvWindow", "5000")

	raw := params.Encode()

	params.Set("signature", sign(cfg.SecretKey, raw))

	req, err := http.NewRequest(
		"GET",
		cfg.BaseURL+path+"?"+params.Encode(),
		nil,
	)

	if err != nil {
		return nil, err
	}

	req.Header.Set("X-MBX-APIKEY", cfg.APIKey)

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, err
	}

	defer resp.Body.Close()

	return io.ReadAll(resp.Body)
}

func (cfg *Config) delete(path string, params url.Values) ([]byte, error) {

	params.Set("timestamp", timestamp())
	params.Set("recvWindow", "5000")

	raw := params.Encode()
	params.Set("signature", sign(cfg.SecretKey, raw))

	req, err := http.NewRequest(
		"DELETE",
		cfg.BaseURL+path+"?"+params.Encode(),
		nil,
	)

	if err != nil {
		return nil, err
	}

	req.Header.Set("X-MBX-APIKEY", cfg.APIKey)

	resp, err := http.DefaultClient.Do(req)

	if err != nil {
		return nil, err
	}

	defer resp.Body.Close()

	return io.ReadAll(resp.Body)
}

func (cfg *Config) refreshPrecisionCache(pc *PrecisionCache) error {
	body, err := cfg.get("/fapi/v1/exchangeInfo", url.Values{})
	if err != nil {
		return err
	}

	var info ExchangeInfo
	if err := json.Unmarshal(body, &info); err != nil {
		return fmt.Errorf("解析精度失败: %s", string(body))
	}

	for _, symbol := range info.Symbols {
		if symbol.PricePrecision > 0 {
			pc.setPricePrecision(symbol.Symbol, symbol.PricePrecision)
			log.Printf("📊 [精度] %s pricePrecision: %d", symbol.Symbol, symbol.PricePrecision)
		}
	}

	pc.markRefreshed()
	log.Printf("✅ 精度缓存已更新，共 %d 个交易对", len(info.Symbols))
	return nil
}

func (cfg *Config) post(path string, params url.Values) ([]byte, error) {

	params.Set("timestamp", timestamp())
	params.Set("recvWindow", "5000")

	raw := params.Encode()

	params.Set("signature", sign(cfg.SecretKey, raw))

	log.Printf("🔍 [请求] POST %s%s", cfg.BaseURL+path, "?"+params.Encode())

	req, err := http.NewRequest(
		"POST",
		cfg.BaseURL+path,
		strings.NewReader(params.Encode()),
	)

	if err != nil {
		return nil, err
	}

	req.Header.Set("X-MBX-APIKEY", cfg.APIKey)
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, err
	}

	defer resp.Body.Close()

	return io.ReadAll(resp.Body)
}

// ─────────────────────────────────────────────
// 获取持仓
// ─────────────────────────────────────────────

func (cfg *Config) getPositions() ([]Position, error) {

	body, err := cfg.get("/fapi/v3/positionRisk", url.Values{})

	if err != nil {
		return nil, err
	}

	var positions []Position

	if err := json.Unmarshal(body, &positions); err != nil {

		return nil, fmt.Errorf(
			"解析持仓失败: %s",
			string(body),
		)
	}

	return positions, nil
}

func (cfg *Config) getMarkPrice(symbol string) (float64, error) {
	params := url.Values{}
	params.Set("symbol", symbol)

	body, err := cfg.get("/fapi/v1/premiumIndex", params)
	if err != nil {
		return 0, err
	}

	var result struct {
		MarkPrice string `json:"markPrice"`
	}
	if err := json.Unmarshal(body, &result); err != nil {
		return 0, fmt.Errorf("解析价格失败: %s", string(body))
	}

	markPrice, err := strconv.ParseFloat(result.MarkPrice, 64)
	if err != nil {
		return 0, fmt.Errorf("解析价格失败: %s", result.MarkPrice)
	}

	return markPrice, nil
}

func activePositions(positions []Position) []Position {

	var result []Position

	for _, p := range positions {

		amt, _ := strconv.ParseFloat(p.PositionAmt, 64)

		if math.Abs(amt) > 0 {
			result = append(result, p)
		}
	}

	return result
}

// ─────────────────────────────────────────────
// 盈亏百分比
// ─────────────────────────────────────────────

func profitPct(p Position) float64 {

	amt, _ := strconv.ParseFloat(p.PositionAmt, 64)

	entry, _ := strconv.ParseFloat(p.EntryPrice, 64)

	unrealized, _ := strconv.ParseFloat(p.UnRealizedProfit, 64)

	lev, _ := strconv.ParseFloat(p.Leverage, 64)

	if lev == 0 {
		lev = 1
	}

	notional := math.Abs(amt) * entry

	margin := notional / lev

	if margin == 0 {
		return 0
	}

	return unrealized / margin * 100
}

// ─────────────────────────────────────────────
// 下移动止损
// ─────────────────────────────────────────────

func (cfg *Config) placeTrailingStop(p Position, pc *PrecisionCache) (int64, error) {

	amt, _ := strconv.ParseFloat(p.PositionAmt, 64)

	entryPrice, _ := strconv.ParseFloat(p.EntryPrice, 64)

	absAmt := math.Abs(amt)

	var side string

	var activatePrice float64

	var callbackRate float64

	if p.Symbol == "ETHUSDT" || p.Symbol == "BTCUSDT" {

		callbackRate = 0.1

		if p.PositionSide == "LONG" {

			side = "SELL"

			activatePrice = entryPrice * 1.005

		} else {

			side = "BUY"

			activatePrice = entryPrice * 0.995

		}

	} else {

		callbackRate = cfg.CallbackRate

		if p.PositionSide == "LONG" {

			side = "SELL"

			activatePrice = entryPrice * (1 + cfg.ActivatePct/100)

		} else {

			side = "BUY"

			activatePrice = entryPrice * (1 - cfg.ActivatePct/100)

		}

	}

	// 根据 pricePrecision 截取激活价格精度
	precision := pc.getPricePrecision(p.Symbol)
	activatePrice, _ = strconv.ParseFloat(fmt.Sprintf("%."+strconv.Itoa(precision)+"f", activatePrice), 64)
	log.Printf("🔍 [调试] %s | 均价:%s | 激活价原:%.8f | 精度:%d | 激活价截取后:%s",
		p.Symbol, p.EntryPrice, activatePrice, precision,
		fmt.Sprintf("%."+strconv.Itoa(precision)+"f", activatePrice))

	params := url.Values{}

	params.Set("symbol", p.Symbol)

	params.Set("side", side)

	params.Set("positionSide", p.PositionSide)

	// Binance Algo API
	params.Set("algoType", "CONDITIONAL")

	params.Set("type", "TRAILING_STOP_MARKET")

	params.Set(
		"quantity",
		strconv.FormatFloat(absAmt, 'f', 3, 64),
	)

	// 注意这里必须是 activateprice
	params.Set(
		"activateprice",
		fmt.Sprintf("%."+strconv.Itoa(precision)+"f", activatePrice),
	)

	params.Set(
		"callbackRate",
		strconv.FormatFloat(callbackRate, 'f', 1, 64),
	)

	body, err := cfg.post("/fapi/v1/algoOrder", params)

	if err != nil {
		return 0, err
	}

	log.Printf("📦 Binance返回: %s", string(body))

	var resp map[string]interface{}

	if err := json.Unmarshal(body, &resp); err != nil {

		return 0, fmt.Errorf(
			"解析响应失败: %s",
			string(body),
		)
	}

	algoId, ok := resp["algoId"].(float64)

	if !ok || algoId == 0 {
		// 检查是否是 -2021 错误（立即触发）
		if code, ok := resp["code"].(float64); ok && int(code) == -2021 {
			log.Printf("⚠️ [立即触发] %s 当前价格已超过激活价，使用持仓中的标记价格重试", p.Symbol)

			markPrice, _ := strconv.ParseFloat(p.MarkPrice, 64)
			if markPrice == 0 {
				markPrice, err = cfg.getMarkPrice(p.Symbol)
				if err != nil {
					return 0, fmt.Errorf("获取标记价格失败: %v", err)
				}
			}

			// 根据最新价格重新计算激活价
			// ETHUSDT/BTCUSDT 使用固定的 0.5%，其他币种使用配置文件
			if p.Symbol == "ETHUSDT" || p.Symbol == "BTCUSDT" {
				if p.PositionSide == "LONG" {
					activatePrice = markPrice * 1.005
				} else {
					activatePrice = markPrice * 0.995
				}
			} else {
				if p.PositionSide == "LONG" {
					activatePrice = markPrice * (1 + cfg.ActivatePct/100)
				} else {
					activatePrice = markPrice * (1 - cfg.ActivatePct/100)
				}
			}

			activatePrice, _ = strconv.ParseFloat(
				fmt.Sprintf("%."+strconv.Itoa(precision)+"f", activatePrice), 64)

			log.Printf("🔄 [重试] %s | 最新价:%.8f | 新激活价:%.8f", p.Symbol, markPrice, activatePrice)

			// 更新参数
			params.Set("activateprice", fmt.Sprintf("%."+strconv.Itoa(precision)+"f", activatePrice))

			body, err = cfg.post("/fapi/v1/algoOrder", params)
			if err != nil {
				return 0, err
			}

			log.Printf("📦 Binance重试返回: %s", string(body))

			if err := json.Unmarshal(body, &resp); err != nil {
				return 0, fmt.Errorf("重试解析失败: %s", string(body))
			}

			algoId, ok = resp["algoId"].(float64)
			if !ok || algoId == 0 {
				return 0, fmt.Errorf("重试下单失败: %s", string(body))
			}
		} else {
			return 0, fmt.Errorf(
				"下单失败: %s",
				string(body),
			)
		}
	}

	log.Printf(
		"✅ [移动止损成功] %s %s | 激活价:%s | 回调:%.1f%% | AlgoID:%d",
		p.Symbol,
		p.PositionSide,
		fmt.Sprintf("%."+strconv.Itoa(precision)+"f", activatePrice),
		callbackRate,
		int64(algoId),
	)

	return int64(algoId), nil
}

// ─────────────────────────────────────────────
// 止损条件单（STOP_MARKET）
// ─────────────────────────────────────────────

func (cfg *Config) placeStopLoss(p Position, precisionCache *PrecisionCache) (int64, error) {

	entryPrice, _ := strconv.ParseFloat(p.EntryPrice, 64)

	var side string
	var stopPrice float64

	// BTC、ETH 强制 1%，其他用配置
	lossPct := cfg.StopLossPct
	if p.Symbol == "BTCUSDT" || p.Symbol == "ETHUSDT" {
		lossPct = 1.0
	}

	// 计算止损触发价格
	if p.PositionSide == "LONG" {
		side = "SELL"
		stopPrice = entryPrice * (1 - lossPct/100)
	} else {
		side = "BUY"
		stopPrice = entryPrice * (1 + lossPct/100)
	}

	// 根据精度截取
	precision := precisionCache.getPricePrecision(p.Symbol)
	stopPrice, _ = strconv.ParseFloat(
		fmt.Sprintf("%."+strconv.Itoa(precision)+"f", stopPrice), 64)

	params := url.Values{}

	params.Set("symbol", p.Symbol)
	params.Set("side", side)
	params.Set("positionSide", p.PositionSide)
	params.Set("type", "STOP_MARKET")
	params.Set("algoType", "CONDITIONAL")
	params.Set("triggerPrice", fmt.Sprintf("%."+strconv.Itoa(precision)+"f", stopPrice))
	params.Set("closePosition", "true")

	body, err := cfg.post("/fapi/v1/algoOrder", params)
	if err != nil {
		return 0, err
	}

	log.Printf("📦 [止损] Binance返回: %s", string(body))

	var resp map[string]interface{}
	if err := json.Unmarshal(body, &resp); err != nil {
		return 0, fmt.Errorf("解析响应失败: %s", string(body))
	}

	algoId, ok := resp["algoId"].(float64)
	if !ok || algoId == 0 {
		return 0, fmt.Errorf("止损下单失败: %s", string(body))
	}

	log.Printf("✅ [止损成功] %s %s | 触发价:%.8f | AlgoID:%d",
		p.Symbol, p.PositionSide, stopPrice, int64(algoId))

	return int64(algoId), nil
}

// ─────────────────────────────────────────────
// 取消 Algo 订单
// ─────────────────────────────────────────────

func (cfg *Config) cancelAlgoOrder(symbol string) error {

	params := url.Values{}

	params.Set("symbol", symbol)

	log.Printf("🔍 [取消订单] DELETE %s/fapi/v1/algoOpenOrders?%s", cfg.BaseURL, params.Encode())

	body, err := cfg.delete("/fapi/v1/algoOpenOrders", params)

	if err != nil {
		return err
	}

	log.Printf("📦 取消响应: %s", string(body))

	var resp map[string]interface{}

	if err := json.Unmarshal(body, &resp); err != nil {
		return fmt.Errorf("解析失败: %s", string(body))
	}

	if code, ok := resp["code"].(float64); ok && code != 200 {
		return fmt.Errorf("取消失败 code=%d msg=%s", int(code), resp["msg"])
	}

	log.Printf("✅ [取消成功] %s", symbol)

	return nil
}

// ─────────────────────────────────────────────
// 主程序
// ─────────────────────────────────────────────

func main() {

	cfg, err := loadOrCreateConfig()

	if err != nil {
		log.Fatal(err)
	}

	if cfg.APIKey == "YOUR_API_KEY" ||
		cfg.SecretKey == "YOUR_SECRET_KEY" {

		log.Fatal("请先填写 config.json")
	}

	log.Printf(
		"🚀 启动持仓监控 | 每秒检测%d次 | 激活盈利:%.1f%% | 回调:%.1f%% | 止损触发:%.1f%%",
		checkPerSecond,
		cfg.ActivatePct,
		cfg.CallbackRate,
		cfg.StopLossPct,
	)

	cache := newTrailingCache()
	precisionCache := newPrecisionCache()

	// 启动时获取一次精度信息
	if err := cfg.refreshPrecisionCache(precisionCache); err != nil {
		log.Printf("⚠️ 获取精度信息失败: %v", err)
	}

	interval := time.Duration(1000/checkPerSecond) * time.Millisecond

	failedCooldown := make(map[string]time.Time)

	for {

		time.Sleep(interval)

		positions, err := cfg.getPositions()

		if err != nil {

			log.Printf("⚠️ 获取持仓失败: %v", err)

			continue
		}

		// 每10分钟刷新精度缓存
		if precisionCache.shouldRefresh() {
			if err := cfg.refreshPrecisionCache(precisionCache); err != nil {
				log.Printf("⚠️ 刷新精度信息失败: %v", err)
			}
		}

		active := activePositions(positions)

		activeKeys := make(map[string]bool)

		for _, p := range active {

			key := cache.key(p.Symbol, p.PositionSide)

			activeKeys[key] = true

			pct := profitPct(p)

			// ─────────────────────────
			// 新仓位或仓位数量变化
			// ─────────────────────────

			currentAmt, _ := strconv.ParseFloat(p.PositionAmt, 64)
			currentAmt = math.Abs(currentAmt)

			if !cache.Has(p.Symbol, p.PositionSide) {

				// 下单失败冷却
				if t, ok := failedCooldown[key]; ok {

					if time.Since(t) < 10*time.Second {
						continue
					}
				}

				log.Printf(
					"🆕 [新仓位] %s %s | 均价:%s | 盈亏:%.2f%%",
					p.Symbol,
					p.PositionSide,
					p.EntryPrice,
					pct,
				)

				// 同时挂移动止盈和止损
				trailingAlgoId, trailingErr := cfg.placeTrailingStop(p, precisionCache)
				stopAlgoId, stopErr := cfg.placeStopLoss(p, precisionCache)

				if trailingErr != nil {
					log.Printf("❌ 移动止盈失败: %v", trailingErr)
				}
				if stopErr != nil {
					log.Printf("❌ 止损失败: %v", stopErr)
				}

				// 只有两个单都成功才记录缓存
				if trailingErr == nil && stopErr == nil {
					cache.Set(
						p.Symbol,
						p.PositionSide,
						trailingAlgoId,
						stopAlgoId,
						currentAmt,
					)
				} else {
					failedCooldown[key] = time.Now()
				}
			} else {
				// 检查仓位数量是否变化
				cachedAmt := cache.GetPositionAmt(p.Symbol, p.PositionSide)
				if math.Abs(currentAmt-cachedAmt) > 0.0001 {
					// 数量变化 -> 取消旧订单
					if err := cfg.cancelAlgoOrder(p.Symbol); err != nil {
						log.Printf("⚠️ 取消订单失败: %v", err)
					}

					if currentAmt > 0 {
						// 仍有持仓 -> 重新下单
						log.Printf(
							"🔄 [仓位变化] %s %s | 数量: %.4f -> %.4f",
							p.Symbol, p.PositionSide, cachedAmt, currentAmt,
						)
						// 同时挂移动止盈和止损
						trailingAlgoId, trailingErr := cfg.placeTrailingStop(p, precisionCache)
						stopAlgoId, stopErr := cfg.placeStopLoss(p, precisionCache)
						if trailingErr != nil {
							log.Printf("❌ 移动止盈失败: %v", trailingErr)
						}
						if stopErr != nil {
							log.Printf("❌ 止损失败: %v", stopErr)
						}
						if trailingErr == nil && stopErr == nil {
							cache.Set(p.Symbol, p.PositionSide, trailingAlgoId, stopAlgoId, currentAmt)
						}
					} else {
						// 仓位关闭 -> 从缓存删除
						log.Printf("📤 [仓位关闭] %s %s", p.Symbol, p.PositionSide)
						cache.Delete(p.Symbol, p.PositionSide)
					}
				}
			}
		}

		// 清理缓存 - 处理完全关闭的仓位
		for k, pc := range cache.placed {
			if !activeKeys[k] && (pc.TrailingAlgoId > 0 || pc.StopAlgoId > 0) {
				parts := strings.Split(k, "_")
				if len(parts) == 2 {
					symbol := parts[0]
					if err := cfg.cancelAlgoOrder(symbol); err != nil {
						log.Printf("⚠️ 取消订单失败 %s: %v", k, err)
					}
				}
				delete(cache.placed, k)
				log.Printf("📤 已清理缓存 %s", k)
			}
		}
	}
}