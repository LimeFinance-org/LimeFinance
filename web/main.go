// -*- coding: utf-8 -*-
// 持仓展示 Web 服务
// 读取 ../config.json 中的 api_key / api_secret，
// 调用币安 USDT 永续合约 /fapi/v2/account 与 /fapi/v3/positionRisk，
// 在液态玻璃风卡片中展示当前持仓。
package main

import (
	"bufio"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	_ "embed"
)

//go:embed static/index.html
var indexHTML []byte

//go:embed static/logo.png
var logoPNG []byte

const (
	FAPI               = "https://fapi.binance.com"
	BalanceMaxHistory  = 43200            // 最多保留 30 天（1分钟/条）
	BalanceHistoryFile = "balance_history.jsonl" // 持久化文件
	BinanceLogoAPI     = "https://www.binance.com/bapi/apex/v1/public/apex/marketing/futures/asset/logo"
)

// Config 对应 config.json 结构
type Config struct {
	APIKey         string  `json:"api_key"`
	APISecret      string  `json:"api_secret"`
	OrderAmount    float64 `json:"order_amount"`
	InitialBalance float64 `json:"initial_balance"`
}

var (
	cfgMu        sync.RWMutex
	cfg          Config
	cfgPath      string
	timeOffsetMs int64

	// 余额历史
	balanceHistory   []BalanceSnapshot
	balanceHistoryMu sync.RWMutex

	// API 响应缓存（避免多用户并发时重复请求币安）
	apiCache   *APIResponse
	apiCacheMu sync.RWMutex
	apiCacheAt time.Time

	// 币种图标缓存
	assetLogoMap   map[string]string // asset → logo URL
	assetLogoMapMu sync.RWMutex
)

const apiCacheTTL = 3 * time.Second // 缓存有效期

// BalanceSnapshot 余额快照
type BalanceSnapshot struct {
	Time    string  `json:"time"`
	Balance float64 `json:"balance"`
}

// BalanceHistoryResponse 余额历史 API 响应
type BalanceHistoryResponse struct {
	InitialBalance float64           `json:"initial_balance"`
	History        []BalanceSnapshot `json:"history"`
}

// ---- 配置加载 ----

func loadConfig() error {
	cfgMu.Lock()
	defer cfgMu.Unlock()
	data, err := os.ReadFile(cfgPath)
	if err != nil {
		return err
	}
	return json.Unmarshal(data, &cfg)
}

// ---- 余额历史记录 ----

func loadBalanceHistory() {
	f, err := os.Open(BalanceHistoryFile)
	if err != nil {
		return // 文件不存在，从零开始
	}
	defer f.Close()

	balanceHistoryMu.Lock()
	defer balanceHistoryMu.Unlock()

	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var snap BalanceSnapshot
		if json.Unmarshal([]byte(line), &snap) == nil {
			balanceHistory = append(balanceHistory, snap)
		}
	}
	// 裁剪到最大保留量
	if len(balanceHistory) > BalanceMaxHistory {
		balanceHistory = balanceHistory[len(balanceHistory)-BalanceMaxHistory:]
	}
	if len(balanceHistory) > 0 {
		log.Printf("[余额记录] 从文件加载 %d 条历史", len(balanceHistory))
	}
}

func appendBalanceSnapshot(snap BalanceSnapshot) {
	f, err := os.OpenFile(BalanceHistoryFile, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		log.Printf("[余额记录] 写入文件失败: %v", err)
		return
	}
	defer f.Close()
	b, _ := json.Marshal(snap)
	f.Write(append(b, '\n'))
}

func rewriteBalanceFile() {
	f, err := os.Create(BalanceHistoryFile)
	if err != nil {
		log.Printf("[余额记录] 重写文件失败: %v", err)
		return
	}
	defer f.Close()
	for _, snap := range balanceHistory {
		b, _ := json.Marshal(snap)
		f.Write(append(b, '\n'))
	}
}

func recordBalance() {
	code, body, err := signedRequest("GET", "/fapi/v2/account", nil)
	if err != nil {
		log.Printf("[余额记录] 请求失败: %v", err)
		return
	}
	if code != 200 {
		log.Printf("[余额记录] API 返回 %d", code)
		return
	}
	var rawAcc rawAccount
	if err := json.Unmarshal(body, &rawAcc); err != nil {
		log.Printf("[余额记录] 解析失败: %v", err)
		return
	}
	bal := toFloat(rawAcc.TotalMarginBalance)

	snap := BalanceSnapshot{
		Time:    time.Now().Format("2006-01-02 15:04:05"),
		Balance: bal,
	}

	balanceHistoryMu.Lock()
	trimmed := false
	balanceHistory = append(balanceHistory, snap)
	if len(balanceHistory) > BalanceMaxHistory {
		balanceHistory = balanceHistory[len(balanceHistory)-BalanceMaxHistory:]
		trimmed = true
	}
	balanceHistoryMu.Unlock()

	// 持久化
	if trimmed {
		balanceHistoryMu.RLock()
		rewriteBalanceFile()
		balanceHistoryMu.RUnlock()
	} else {
		appendBalanceSnapshot(snap)
	}

	log.Printf("[余额记录] 保证金 %s = %.4f USDT (共 %d 条)",
		time.Now().Format("15:04:05"), bal, len(balanceHistory))
}

func startBalanceRecorder() {
	recordBalance() // 立即记录第一条
	ticker := time.NewTicker(1 * time.Minute)
	defer ticker.Stop()
	for range ticker.C {
		recordBalance()
	}
}

// ---- 时间校对 ----

func nowMs() int64 {
	return time.Now().UnixMilli() + timeOffsetMs
}

func syncTime() {
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Get(FAPI + "/fapi/v1/time")
	if err != nil {
		log.Printf("[时间校对] 失败: %v", err)
		return
	}
	defer resp.Body.Close()
	var t struct {
		ServerTime int64 `json:"serverTime"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&t); err != nil {
		log.Printf("[时间校对] 解析失败: %v", err)
		return
	}
	timeOffsetMs = t.ServerTime - time.Now().UnixMilli()
	log.Printf("[时间校对] 偏移 %dms", timeOffsetMs)
}

// ---- 签名请求 ----

func signedRequest(method, path string, params map[string]string) (int, []byte, error) {
	cfgMu.RLock()
	apiKey, apiSecret := cfg.APIKey, cfg.APISecret
	cfgMu.RUnlock()

	if apiKey == "" || apiSecret == "" {
		return 0, nil, fmt.Errorf("config 中缺少 api_key / api_secret")
	}

	if params == nil {
		params = map[string]string{}
	}
	params["timestamp"] = strconv.FormatInt(nowMs(), 10)
	params["recvWindow"] = "5000"

	vals := url.Values{}
	for k, v := range params {
		vals.Set(k, v)
	}
	query := vals.Encode()

	mac := hmac.New(sha256.New, []byte(apiSecret))
	mac.Write([]byte(query))
	sig := hex.EncodeToString(mac.Sum(nil))

	fullURL := fmt.Sprintf("%s%s?%s&signature=%s", FAPI, path, query, sig)

	req, err := http.NewRequest(method, fullURL, nil)
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("X-MBX-APIKEY", apiKey)

	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	return resp.StatusCode, body, err
}

// ---- Binance 响应结构（数字以字符串形式返回）----

type rawPosition struct {
	Symbol           string `json:"symbol"`
	PositionAmt      string `json:"positionAmt"`
	EntryPrice       string `json:"entryPrice"`
	MarkPrice        string `json:"markPrice"`
	UnRealizedProfit string `json:"unRealizedProfit"`
	LiquidationPrice string `json:"liquidationPrice"`
	Leverage         string `json:"leverage"`
	Isolated         bool   `json:"isolated"`
	IsolatedMargin   string `json:"isolatedMargin"`
	Notional         string `json:"notional"`
	PositionSide     string `json:"positionSide"`
	UpdateTime       int64  `json:"updateTime"`
	InitialMargin    string `json:"initialMargin"`
	MaintMargin      string `json:"maintMargin"`
}

type rawAccount struct {
	TotalWalletBalance    string        `json:"totalWalletBalance"`
	TotalMarginBalance    string        `json:"totalMarginBalance"`
	TotalUnrealizedProfit string        `json:"totalUnrealizedProfit"`
	AvailableBalance      string        `json:"availableBalance"`
	TotalMaintMargin      string        `json:"totalMaintMargin"`
	TotalInitialMargin    string        `json:"totalInitialMargin"`
	MaxWithdrawAmount     string        `json:"maxWithdrawAmount"`
	Positions             []rawPosition `json:"positions"`
}

// ---- 前端视图结构 ----

type PositionView struct {
	Symbol           string  `json:"symbol"`
	PositionSide     string  `json:"positionSide"`
	PositionAmt      float64 `json:"positionAmt"`
	EntryPrice       float64 `json:"entryPrice"`
	MarkPrice        float64 `json:"markPrice"`
	LiquidationPrice float64 `json:"liquidationPrice"`
	UnRealizedProfit float64 `json:"unRealizedProfit"`
	Leverage         int     `json:"leverage"`
	MarginType       string  `json:"marginType"`
	IsolatedMargin   float64 `json:"isolatedMargin"`
	InitialMargin    float64 `json:"initialMargin"`
	MaintMargin      float64 `json:"maintMargin"`
	NotionalValue    float64 `json:"notionalValue"`
	ROI              float64 `json:"roi"`
	UpdateTime       int64   `json:"updateTime"`
}

type AccountView struct {
	TotalWalletBalance    float64 `json:"totalWalletBalance"`
	TotalMarginBalance    float64 `json:"totalMarginBalance"`
	TotalUnrealizedProfit float64 `json:"totalUnrealizedProfit"`
	AvailableBalance      float64 `json:"availableBalance"`
	TotalMaintMargin      float64 `json:"totalMaintMargin"`
	TotalInitialMargin    float64 `json:"totalInitialMargin"`
	MaxWithdrawAmount     float64 `json:"maxWithdrawAmount"`
	MarginRatio           float64 `json:"marginRatio"`
	InitialBalance        float64 `json:"initialBalance"`
	RealizedPnl           float64 `json:"realizedPnl"`
}

type APIResponse struct {
	Account   AccountView    `json:"account"`
	Positions []PositionView `json:"positions"`
	UpdatedAt string         `json:"updatedAt"`
	Error     string         `json:"error,omitempty"`
}

// ---- 工具函数 ----

func toFloat(s string) float64 {
	f, _ := strconv.ParseFloat(strings.TrimSpace(s), 64)
	return f
}

func toInt(s string) int {
	f, _ := strconv.ParseFloat(strings.TrimSpace(s), 64)
	return int(f)
}

// ---- 数据拉取 ----

func fetchPositions() (*APIResponse, error) {
	// 1. 账户摘要
	code, body, err := signedRequest("GET", "/fapi/v2/account", nil)
	if err != nil {
		return nil, fmt.Errorf("账户请求失败: %w", err)
	}
	if code != 200 {
		return nil, fmt.Errorf("账户 API 返回 %d: %s", code, string(body))
	}
	var rawAcc rawAccount
	if err := json.Unmarshal(body, &rawAcc); err != nil {
		return nil, fmt.Errorf("账户解析失败: %w", err)
	}

	// 2. 用 v3 positionRisk 补充 markPrice / liquidationPrice
	code, body, err = signedRequest("GET", "/fapi/v3/positionRisk", nil)
	if err != nil {
		return nil, fmt.Errorf("持仓请求失败: %w", err)
	}
	if code != 200 {
		return nil, fmt.Errorf("持仓 API 返回 %d: %s", code, string(body))
	}
	var riskPositions []rawPosition
	if err := json.Unmarshal(body, &riskPositions); err != nil {
		return nil, fmt.Errorf("持仓解析失败: %w", err)
	}
	// 建索引：symbol|positionSide → markPrice / liquidationPrice / isolatedMargin
	type riskFields struct{ markPrice, liqPrice, isolatedMargin string }
	riskMap := make(map[string]riskFields)
	for _, rp := range riskPositions {
		key := rp.Symbol + "|" + rp.PositionSide
		riskMap[key] = riskFields{rp.MarkPrice, rp.LiquidationPrice, rp.IsolatedMargin}
	}

	resp := &APIResponse{
		Positions: []PositionView{},
		Account: AccountView{
			TotalWalletBalance:    toFloat(rawAcc.TotalWalletBalance),
			TotalMarginBalance:    toFloat(rawAcc.TotalMarginBalance),
			TotalUnrealizedProfit: toFloat(rawAcc.TotalUnrealizedProfit),
			AvailableBalance:      toFloat(rawAcc.AvailableBalance),
			TotalMaintMargin:      toFloat(rawAcc.TotalMaintMargin),
			TotalInitialMargin:    toFloat(rawAcc.TotalInitialMargin),
			MaxWithdrawAmount:     toFloat(rawAcc.MaxWithdrawAmount),
		},
		UpdatedAt: time.Now().Format("2006-01-02 15:04:05"),
	}
	if resp.Account.TotalMarginBalance > 0 {
		resp.Account.MarginRatio = resp.Account.TotalMaintMargin / resp.Account.TotalMarginBalance * 100
	}

	cfgMu.RLock()
	resp.Account.InitialBalance = cfg.InitialBalance
	cfgMu.RUnlock()
	resp.Account.RealizedPnl = resp.Account.TotalWalletBalance - resp.Account.InitialBalance

	for _, p := range rawAcc.Positions {
		amt := toFloat(p.PositionAmt)
		if amt == 0 {
			continue
		}
		leverage := toInt(p.Leverage)
		notional := toFloat(p.Notional)
		// 初始保证金 = 名义价值 / 杠杆
		initialMargin := 0.0
		if leverage > 0 && notional != 0 {
			initialMargin = absFloat(notional) / float64(leverage)
		}
		var roi float64
		if initialMargin > 0 {
			roi = toFloat(p.UnRealizedProfit) / initialMargin * 100
		}
		markPrice := toFloat(p.MarkPrice)
		liqPrice := toFloat(p.LiquidationPrice)
		// v2 account 的 markPrice/liquidationPrice 可能为 "0"，用 v3 risk 数据覆盖
		isolatedMargin := 0.0
		if rf, ok := riskMap[p.Symbol+"|"+p.PositionSide]; ok {
			if m := toFloat(rf.markPrice); m > 0 {
				markPrice = m
			}
			if l := toFloat(rf.liqPrice); l > 0 {
				liqPrice = l
			}
			isolatedMargin = toFloat(rf.isolatedMargin)
		}
		// 用 v3 的 isolatedMargin 判断保证金类型：有值=逐仓，为0=全仓
		marginType := "cross"
		if isolatedMargin > 0 {
			marginType = "isolated"
		}
		resp.Positions = append(resp.Positions, PositionView{
			Symbol:           p.Symbol,
			PositionSide:     p.PositionSide,
			PositionAmt:      amt,
			EntryPrice:       toFloat(p.EntryPrice),
			MarkPrice:        markPrice,
			LiquidationPrice: liqPrice,
			UnRealizedProfit: toFloat(p.UnRealizedProfit),
			Leverage:         leverage,
			MarginType:       marginType,
			IsolatedMargin:   isolatedMargin,
			InitialMargin:    initialMargin,
			MaintMargin:      toFloat(p.MaintMargin),
			NotionalValue:    notional,
			ROI:              roi,
			UpdateTime:       p.UpdateTime,
		})
	}

	return resp, nil
}

func absFloat(x float64) float64 {
	if x < 0 {
		return -x
	}
	return x
}

// ---- HTTP 处理 ----

func handleAPI(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")

	// 检查缓存
	apiCacheMu.RLock()
	cached := apiCache
	age := time.Since(apiCacheAt)
	apiCacheMu.RUnlock()

	if cached != nil && age < apiCacheTTL {
		_ = json.NewEncoder(w).Encode(cached)
		return
	}

	// 缓存过期或无缓存，重新请求（加写锁防并发穿透）
	apiCacheMu.Lock()
	defer apiCacheMu.Unlock()

	// 双重检查：可能在等锁期间已被其他 goroutine 刷新
	if apiCache != nil && time.Since(apiCacheAt) < apiCacheTTL {
		_ = json.NewEncoder(w).Encode(apiCache)
		return
	}

	// 每次请求前重载配置，便于热更新 key
	if err := loadConfig(); err != nil {
		log.Printf("[配置] 重载失败: %v", err)
	}

	resp, err := fetchPositions()
	if err != nil {
		log.Printf("[API] %v", err)
		w.WriteHeader(http.StatusInternalServerError)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": err.Error()})
		return
	}

	apiCache = resp
	apiCacheAt = time.Now()
	_ = json.NewEncoder(w).Encode(resp)
}

func handleBalanceHistory(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")

	cfgMu.RLock()
	ib := cfg.InitialBalance
	cfgMu.RUnlock()

	balanceHistoryMu.RLock()
	defer balanceHistoryMu.RUnlock()

	history := balanceHistory

	// 确保至少有初始余额点
	if len(history) == 0 {
		history = []BalanceSnapshot{
			{Time: time.Now().Format("2006-01-02 15:04:05"), Balance: ib},
		}
	}

	// 降采样：?samples=N 指定最多返回 N 个点
	if s := r.URL.Query().Get("samples"); s != "" {
		if n, err := strconv.Atoi(s); err == nil && n > 0 && n < len(history) {
			step := float64(len(history)-1) / float64(n-1)
			sampled := make([]BalanceSnapshot, n)
			for i := 0; i < n; i++ {
				idx := int(float64(i)*step + 0.5)
				if idx >= len(history) {
					idx = len(history) - 1
				}
				sampled[i] = history[idx]
			}
			history = sampled
		}
	}

	_ = json.NewEncoder(w).Encode(BalanceHistoryResponse{
		InitialBalance: ib,
		History:        history,
	})
}

func handleIndex(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(indexHTML)
}

func handleLogo(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "image/png")
	w.Header().Set("Cache-Control", "public, max-age=86400")
	_, _ = w.Write(logoPNG)
}

// ---- 币种图标 ----

func fetchAssetLogos() {
	client := &http.Client{Timeout: 15 * time.Second}
	resp, err := client.Get(BinanceLogoAPI)
	if err != nil {
		log.Printf("[图标] 拉取失败: %v", err)
		return
	}
	defer resp.Body.Close()

	var result struct {
		Data []struct {
			Asset string `json:"asset"`
			Logo  string `json:"logo"`
		} `json:"data"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		log.Printf("[图标] 解析失败: %v", err)
		return
	}

	assetLogoMapMu.Lock()
	assetLogoMap = make(map[string]string, len(result.Data))
	for _, d := range result.Data {
		assetLogoMap[strings.ToUpper(d.Asset)] = d.Logo
	}
	assetLogoMapMu.Unlock()

	log.Printf("[图标] 已缓存 %d 个币种图标", len(result.Data))
}

func handleAssetLogo(w http.ResponseWriter, r *http.Request) {
	asset := strings.ToUpper(r.URL.Query().Get("asset"))
	if asset == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	assetLogoMapMu.RLock()
	logoURL, ok := assetLogoMap[asset]
	assetLogoMapMu.RUnlock()

	if !ok {
		w.WriteHeader(http.StatusNotFound)
		return
	}

	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "public, max-age=86400")
	_ = json.NewEncoder(w).Encode(map[string]string{"logo": logoURL})
}

// 图片代理：服务器从币安 CDN 拉取图标，转发给客户端（解决国内用户无法直连币安 CDN 的问题）
var logoImgCache   = map[string][]byte{}
var logoImgCacheMu sync.RWMutex

func handleAssetLogoImg(w http.ResponseWriter, r *http.Request) {
	asset := strings.ToUpper(r.URL.Query().Get("asset"))
	if asset == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}

	// 先查图片缓存
	logoImgCacheMu.RLock()
	imgData, ok := logoImgCache[asset]
	logoImgCacheMu.RUnlock()

	if ok {
		w.Header().Set("Content-Type", "image/png")
		w.Header().Set("Cache-Control", "public, max-age=86400")
		w.Write(imgData)
		return
	}

	// 查 logo URL
	assetLogoMapMu.RLock()
	logoURL, ok := assetLogoMap[asset]
	assetLogoMapMu.RUnlock()

	if !ok {
		w.WriteHeader(http.StatusNotFound)
		return
	}

	// 从币安 CDN 拉取图片
	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Get(logoURL)
	if err != nil {
		log.Printf("[图标代理] 拉取失败 %s: %v", asset, err)
		w.WriteHeader(http.StatusBadGateway)
		return
	}
	defer resp.Body.Close()

	imgData, err = io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != 200 {
		log.Printf("[图标代理] 读取失败 %s: %v (status %d)", asset, err, resp.StatusCode)
		w.WriteHeader(http.StatusBadGateway)
		return
	}

	// 缓存图片
	logoImgCacheMu.Lock()
	logoImgCache[asset] = imgData
	logoImgCacheMu.Unlock()

	w.Header().Set("Content-Type", resp.Header.Get("Content-Type"))
	if w.Header().Get("Content-Type") == "" {
		w.Header().Set("Content-Type", "image/png")
	}
	w.Header().Set("Cache-Control", "public, max-age=86400")
	w.Write(imgData)
}

func main() {
	port := flag.Int("port", 80, "Web 服务监听端口")
	flag.StringVar(&cfgPath, "config", "../config.json", "config.json 路径")
	flag.Parse()

	// 兼容：若指定路径不存在但当前目录存在 config.json，回退使用
	if _, err := os.Stat(cfgPath); err != nil {
		if _, err2 := os.Stat("config.json"); err2 == nil {
			cfgPath = "config.json"
		}
	}

	if err := loadConfig(); err != nil {
		log.Fatalf("[配置] 加载失败 (%s): %v", cfgPath, err)
	}
	log.Printf("[配置] 加载成功: %s", cfgPath)

	syncTime()
	go func() {
		for {
			time.Sleep(10 * time.Minute)
			syncTime()
		}
	}()
	loadBalanceHistory()
	go startBalanceRecorder()
	fetchAssetLogos()

	mux := http.NewServeMux()
	mux.HandleFunc("/", handleIndex)
	mux.HandleFunc("/api/positions", handleAPI)
	mux.HandleFunc("/api/balance-history", handleBalanceHistory)
	mux.HandleFunc("/logo.png", handleLogo)
	mux.HandleFunc("/favicon.ico", handleLogo) // 用 logo 作为网站图标
	mux.HandleFunc("/api/asset-logo", handleAssetLogo)
	mux.HandleFunc("/api/asset-logo-img", handleAssetLogoImg)

	// Windows 上 localhost 解析为 ::1 (IPv6) 时常失败；
	// 优先尝试 IPv6 双栈监听，回退到 IPv4，确保 http://localhost:port/ 可用
	addr := fmt.Sprintf(":%d", *port)
	ln, err := net.Listen("tcp", "[::]"+addr)
	if err != nil {
		ln, err = net.Listen("tcp4", "0.0.0.0"+addr)
		if err != nil {
			log.Fatalf("[Web] 监听失败: %v", err)
		}
		log.Printf("[Web] IPv6 不可用，已回退到 IPv4")
	}

	log.Printf("[Web] 服务启动:")
	log.Printf("       本机访问: http://localhost%s/  http://127.0.0.1%s/", addr, addr)
	if lanIP := getLANIP(); lanIP != "" {
		log.Printf("       局域网访问: http://%s%s/", lanIP, addr)
	}
	log.Printf("[Web] HTTPS 由 Cloudflare 提供（源站仅 HTTP）")
	if err := http.Serve(ln, mux); err != nil {
		log.Fatal(err)
	}
}

// getLANIP 返回本机第一个非回环 IPv4 地址（用于局域网访问提示）
func getLANIP() string {
	ifaces, err := net.Interfaces()
	if err != nil {
		return ""
	}
	for _, iface := range ifaces {
		if iface.Flags&net.FlagUp == 0 || iface.Flags&net.FlagLoopback != 0 {
			continue
		}
		addrs, err := iface.Addrs()
		if err != nil {
			continue
		}
		for _, a := range addrs {
			ipnet, ok := a.(*net.IPNet)
			if !ok || ipnet.IP.IsLoopback() {
				continue
			}
			ip4 := ipnet.IP.To4()
			if ip4 == nil {
				continue
			}
			return ip4.String()
		}
	}
	return ""
}
