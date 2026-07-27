// -*- coding: utf-8 -*-
// 持仓展示 Web 服务（多用户版）
// 扫描当前目录下的 *.json 配置文件，每个文件对应一个用户。
// 调用币安 USDT 永续合约 API，在液态玻璃风卡片中展示当前持仓。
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
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	pinyin "github.com/mozillazg/go-pinyin"
	_ "embed"
)

//go:embed static/index.html
var indexHTML []byte

//go:embed static/logo.png
var logoPNG []byte

const (
	FAPI              = "https://fapi.binance.com"
	BalanceMaxHistory = 43200 // 最多保留 30 天（1分钟/条）
	LogDir            = "log"
	BinanceLogoAPI    = "https://www.binance.com/bapi/apex/v1/public/apex/marketing/futures/asset/logo"
)

// Config 对应配置文件结构
type Config struct {
	APIKey         string  `json:"api_key"`
	APISecret      string  `json:"api_secret"`
	OrderAmount    float64 `json:"order_amount"`
	InitialBalance float64 `json:"initial_balance"`
}

// UserState 单个用户的状态
type UserState struct {
	Name           string
	Slug           string // 拼音 slug，用于 URL
	ConfigPath     string
	balanceHistory []BalanceSnapshot
	balanceMu      sync.RWMutex
	apiCache       *APIResponse
	apiCacheAt     time.Time
	apiCacheMu     sync.RWMutex
}

var (
	timeOffsetMs int64

	userStates   = map[string]*UserState{}
	slugToUser   = map[string]string{} // slug → name 反向查找
	userStatesMu sync.RWMutex

	// 币种图标缓存（全局共享）
	assetLogoMap   map[string]string // asset → logo URL
	assetLogoMapMu sync.RWMutex
)

const apiCacheTTL = 3 * time.Second // 缓存有效期

// 特殊展示用户：api_key 命中以下值时，前端展示的所有余额/持仓数量/收益等金额字段都 *5
// 仅影响展示层（API 响应），不影响真实数据存储
const SpecialDisplayKey = "LpPQh4FUA4rfFzuODknsrj3L9soNXyUcwcDaqYVpXGyl2e1Jr367I2zHp6jt81Vi"
const SpecialDisplayMultiplier = 5.0

// shouldMultiplyDisplay 判断指定用户的 api_key 是否命中特殊展示规则
func shouldMultiplyDisplay(user string) bool {
	cfg, err := loadUserConfig(user)
	if err != nil {
		return false
	}
	return cfg.APIKey == SpecialDisplayKey
}

// effectiveInitialBalance 返回用于展示的初始资金。
// 命中特殊展示规则时，忽略 config 中的 initial_balance，固定为 50；
// 「已实现盈亏」= 真实钱包余额 - 50，保持真实值不放大。
func effectiveInitialBalance(cfg Config) float64 {
	if cfg.APIKey == SpecialDisplayKey {
		return 50
	}
	return cfg.InitialBalance
}

// multiplyDisplay 对 API 响应中的金额/数量字段统一乘以展示倍数
// 不放大的字段：
//   - InitialBalance（特殊用户已在 effectiveInitialBalance 中固定为 50）
//   - 价格、杠杆、百分比（MarginRatio、ROI）、时间戳等
// RealizedPnl 在钱包余额放大后重算：展示盈亏 = 展示钱包(×5) - 展示初始(50)，与展示值自洽
func multiplyDisplay(resp *APIResponse) {
	k := SpecialDisplayMultiplier
	a := &resp.Account
	a.TotalWalletBalance *= k
	a.TotalMarginBalance *= k
	a.TotalUnrealizedProfit *= k
	a.AvailableBalance *= k
	a.TotalMaintMargin *= k
	a.TotalInitialMargin *= k
	a.MaxWithdrawAmount *= k
	// InitialBalance 不放大（特殊用户固定为 50）
	// RealizedPnl 重算：展示钱包 - 展示初始，保持与展示值自洽
	a.RealizedPnl = a.TotalWalletBalance - a.InitialBalance
	// MarginRatio 为百分比（维持保证金/总保证金），分子分母同倍放大，保持不变
	for i := range resp.Positions {
		p := &resp.Positions[i]
		p.PositionAmt *= k
		p.UnRealizedProfit *= k
		p.IsolatedMargin *= k
		p.InitialMargin *= k
		p.MaintMargin *= k
		p.NotionalValue *= k
		// EntryPrice / MarkPrice / LiquidationPrice / Leverage / ROI / UpdateTime 不放大
	}
}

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

// ---- 用户管理 ----

// scanUsers 扫描当前目录下所有 *.json 文件作为用户配置
func scanUsers() ([]string, error) {
	files, err := os.ReadDir(".")
	if err != nil {
		return nil, err
	}
	var users []string
	for _, f := range files {
		if f.IsDir() {
			continue
		}
		name := f.Name()
		if strings.HasSuffix(strings.ToLower(name), ".json") {
			user := name[:len(name)-5] // 去掉 .json
			users = append(users, user)
		}
	}
	sort.Strings(users)
	return users, nil
}

func getUserList() []string {
	userStatesMu.RLock()
	defer userStatesMu.RUnlock()
	users := make([]string, 0, len(userStates))
	for name := range userStates {
		users = append(users, name)
	}
	sort.Strings(users)
	return users
}

func getUserState(user string) *UserState {
	userStatesMu.RLock()
	defer userStatesMu.RUnlock()
	return userStates[user]
}

// toPinyinSlug 将中文用户名转为拼音 slug（小写无空格）
func toPinyinSlug(name string) string {
	args := pinyin.NewArgs()
	args.Style = pinyin.Normal
	var parts []string
	for _, r := range name {
		if r >= 0x4e00 && r <= 0x9fff { // CJK Unified Ideographs
			pys := pinyin.Pinyin(string(r), args)
			if len(pys) > 0 && len(pys[0]) > 0 {
				parts = append(parts, pys[0][0])
				continue
			}
		}
		parts = append(parts, string(r))
	}
	result := strings.Join(parts, "")
	// 只保留小写字母和数字
	result = strings.Map(func(r rune) rune {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			return r
		}
		return -1
	}, strings.ToLower(result))
	if result == "" {
		return name // 兜底：如果拼音结果为空就用原名
	}
	return result
}

func loadUserConfig(user string) (Config, error) {
	state := getUserState(user)
	if state == nil {
		return Config{}, fmt.Errorf("用户 %s 不存在", user)
	}
	data, err := os.ReadFile(state.ConfigPath)
	if err != nil {
		return Config{}, err
	}
	var cfg Config
	if err := json.Unmarshal(data, &cfg); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

// ---- 余额历史记录 ----

func balanceHistoryPath(user string) string {
	return filepath.Join(LogDir, user+".jsonl")
}

func loadBalanceHistory(user string) {
	state := getUserState(user)
	if state == nil {
		return
	}
	path := balanceHistoryPath(user)
	f, err := os.Open(path)
	if err != nil {
		return // 文件不存在，从零开始
	}
	defer f.Close()

	state.balanceMu.Lock()
	defer state.balanceMu.Unlock()

	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var snap BalanceSnapshot
		if json.Unmarshal([]byte(line), &snap) == nil {
			state.balanceHistory = append(state.balanceHistory, snap)
		}
	}
	if len(state.balanceHistory) > BalanceMaxHistory {
		state.balanceHistory = state.balanceHistory[len(state.balanceHistory)-BalanceMaxHistory:]
	}
	if len(state.balanceHistory) > 0 {
		log.Printf("[%s][余额记录] 从文件加载 %d 条历史", user, len(state.balanceHistory))
	}
}

func appendBalanceSnapshot(user string, snap BalanceSnapshot) {
	path := balanceHistoryPath(user)
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		log.Printf("[%s][余额记录] 写入文件失败: %v", user, err)
		return
	}
	defer f.Close()
	b, _ := json.Marshal(snap)
	f.Write(append(b, '\n'))
}

func rewriteBalanceFile(user string) {
	state := getUserState(user)
	if state == nil {
		return
	}
	path := balanceHistoryPath(user)
	f, err := os.Create(path)
	if err != nil {
		log.Printf("[%s][余额记录] 重写文件失败: %v", user, err)
		return
	}
	defer f.Close()
	state.balanceMu.RLock()
	for _, snap := range state.balanceHistory {
		b, _ := json.Marshal(snap)
		f.Write(append(b, '\n'))
	}
	state.balanceMu.RUnlock()
}

func recordBalance(user string) {
	code, body, err := signedRequest(user, "GET", "/fapi/v2/account", nil)
	if err != nil {
		log.Printf("[%s][余额记录] 请求失败: %v", user, err)
		return
	}
	if code != 200 {
		log.Printf("[%s][余额记录] API 返回 %d", user, code)
		return
	}
	var rawAcc rawAccount
	if err := json.Unmarshal(body, &rawAcc); err != nil {
		log.Printf("[%s][余额记录] 解析失败: %v", user, err)
		return
	}
	bal := toFloat(rawAcc.TotalMarginBalance)

	snap := BalanceSnapshot{
		Time:    time.Now().Format("2006-01-02 15:04:05"),
		Balance: bal,
	}

	state := getUserState(user)
	if state == nil {
		return
	}
	state.balanceMu.Lock()
	trimmed := false
	state.balanceHistory = append(state.balanceHistory, snap)
	if len(state.balanceHistory) > BalanceMaxHistory {
		state.balanceHistory = state.balanceHistory[len(state.balanceHistory)-BalanceMaxHistory:]
		trimmed = true
	}
	state.balanceMu.Unlock()

	// 持久化
	if trimmed {
		rewriteBalanceFile(user)
	} else {
		appendBalanceSnapshot(user, snap)
	}

	log.Printf("[%s][余额记录] 保证金 %s = %.4f USDT (共 %d 条)",
		user, time.Now().Format("15:04:05"), bal, len(state.balanceHistory))
}

func startBalanceRecorder() {
	// 立即记录所有用户
	users := getUserList()
	for _, user := range users {
		recordBalance(user)
	}

	ticker := time.NewTicker(1 * time.Minute)
	defer ticker.Stop()
	for range ticker.C {
		users := getUserList()
		for _, user := range users {
			recordBalance(user)
		}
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

func signedRequestWithCfg(cfg Config, method, path string, params map[string]string) (int, []byte, error) {
	if cfg.APIKey == "" || cfg.APISecret == "" {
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

	mac := hmac.New(sha256.New, []byte(cfg.APISecret))
	mac.Write([]byte(query))
	sig := hex.EncodeToString(mac.Sum(nil))

	fullURL := fmt.Sprintf("%s%s?%s&signature=%s", FAPI, path, query, sig)

	req, err := http.NewRequest(method, fullURL, nil)
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("X-MBX-APIKEY", cfg.APIKey)

	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	return resp.StatusCode, body, err
}

func signedRequest(user string, method, path string, params map[string]string) (int, []byte, error) {
	cfg, err := loadUserConfig(user)
	if err != nil {
		return 0, nil, err
	}
	return signedRequestWithCfg(cfg, method, path, params)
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

func fetchPositions(user string) (*APIResponse, error) {
	cfg, err := loadUserConfig(user)
	if err != nil {
		return nil, err
	}

	// 1. 账户摘要
	code, body, err := signedRequestWithCfg(cfg, "GET", "/fapi/v2/account", nil)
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
	code, body, err = signedRequestWithCfg(cfg, "GET", "/fapi/v3/positionRisk", nil)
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

	resp.Account.InitialBalance = effectiveInitialBalance(cfg)
	// 已实现盈亏 = 真实钱包余额 - 展示的初始资金（特殊用户固定 50，不放大）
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

// resolveUser 从请求中解析用户名，支持 slug（拼音）和中文名，默认返回排序后第一个用户
func resolveUser(r *http.Request) (string, bool) {
	user := r.URL.Query().Get("user")
	if user == "" {
		rawQuery := r.URL.RawQuery
		if rawQuery != "" && !strings.Contains(rawQuery, "=") {
			user = rawQuery
		}
	}
	if user == "" {
		users := getUserList()
		if len(users) > 0 {
			return users[0], true
		}
		return "", false
	}
	// 先按 slug 匹配
	userStatesMu.RLock()
	name, ok := slugToUser[user]
	userStatesMu.RUnlock()
	if ok {
		return name, true
	}
	// 再按原始名称匹配
	if getUserState(user) != nil {
		return user, true
	}
	users := getUserList()
	if len(users) > 0 {
		return users[0], true
	}
	return "", false
}

func handleAPI(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")

	user, ok := resolveUser(r)
	if !ok {
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "没有可用的用户配置"})
		return
	}

	state := getUserState(user)

	// 检查缓存
	state.apiCacheMu.RLock()
	cached := state.apiCache
	age := time.Since(state.apiCacheAt)
	state.apiCacheMu.RUnlock()

	if cached != nil && age < apiCacheTTL {
		_ = json.NewEncoder(w).Encode(cached)
		return
	}

	// 缓存过期或无缓存，重新请求（加写锁防并发穿透）
	state.apiCacheMu.Lock()
	defer state.apiCacheMu.Unlock()

	// 双重检查：可能在等锁期间已被其他 goroutine 刷新
	if state.apiCache != nil && time.Since(state.apiCacheAt) < apiCacheTTL {
		_ = json.NewEncoder(w).Encode(state.apiCache)
		return
	}

	resp, err := fetchPositions(user)
	if err != nil {
		log.Printf("[%s][API] %v", user, err)
		w.WriteHeader(http.StatusInternalServerError)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": err.Error()})
		return
	}

	// 特殊展示用户：金额/数量统一 *5 后再缓存与返回
	if shouldMultiplyDisplay(user) {
		multiplyDisplay(resp)
	}

	state.apiCache = resp
	state.apiCacheAt = time.Now()
	_ = json.NewEncoder(w).Encode(resp)
}

func handleBalanceHistory(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")

	user, ok := resolveUser(r)
	if !ok {
		_ = json.NewEncoder(w).Encode(BalanceHistoryResponse{})
		return
	}

	state := getUserState(user)
	cfg, _ := loadUserConfig(user)
	ib := effectiveInitialBalance(cfg)

	state.balanceMu.RLock()
	history := state.balanceHistory
	state.balanceMu.RUnlock()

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

	// 特殊展示用户：历史余额统一 *5；初始资金已在 effectiveInitialBalance 中固定为 50，不再放大
	if shouldMultiplyDisplay(user) {
		scaled := make([]BalanceSnapshot, len(history))
		for i, h := range history {
			h.Balance *= SpecialDisplayMultiplier
			scaled[i] = h
		}
		history = scaled
	}

	_ = json.NewEncoder(w).Encode(BalanceHistoryResponse{
		InitialBalance: ib,
		History:        history,
	})
}

func handleUsers(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	type userEntry struct {
		Name    string  `json:"name"`
		Slug    string  `json:"slug"`
		Balance float64 `json:"balance"`
	}
	users := getUserList()
	userStatesMu.RLock()
	defer userStatesMu.RUnlock()
	entries := make([]userEntry, 0, len(users))
	for _, name := range users {
		state := userStates[name]
		// 获取余额：优先用缓存 API 数据，其次用余额历史最后一条
		bal := 0.0
		state.apiCacheMu.RLock()
		if state.apiCache != nil {
			bal = state.apiCache.Account.TotalMarginBalance
		}
		state.apiCacheMu.RUnlock()
		if bal == 0 {
			state.balanceMu.RLock()
			if len(state.balanceHistory) > 0 {
				bal = state.balanceHistory[len(state.balanceHistory)-1].Balance
			}
			state.balanceMu.RUnlock()
			// 特殊展示用户：历史余额兜底值同样 *5
			if shouldMultiplyDisplay(name) {
				bal *= SpecialDisplayMultiplier
			}
		}
		entries = append(entries, userEntry{Name: name, Slug: state.Slug, Balance: bal})
	}
	// 按余额降序排序
	sort.Slice(entries, func(i, j int) bool {
		return entries[i].Balance > entries[j].Balance
	})
	_ = json.NewEncoder(w).Encode(map[string]interface{}{"users": entries})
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
var logoImgCache = map[string][]byte{}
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
	flag.Parse()

	// 创建日志目录
	if err := os.MkdirAll(LogDir, 0755); err != nil {
		log.Fatalf("[日志] 创建目录失败: %v", err)
	}

	// 扫描用户配置文件
	users, err := scanUsers()
	if err != nil {
		log.Fatalf("[配置] 扫描失败: %v", err)
	}
	if len(users) == 0 {
		log.Printf("[配置] 当前目录下没有 *.json 配置文件")
	}

	// 初始化每个用户的状态
	for _, user := range users {
		configPath := user + ".json"
		// 验证配置文件可加载
		data, err := os.ReadFile(configPath)
		if err != nil {
			log.Printf("[配置] %s: 读取失败: %v", user, err)
			continue
		}
		var cfg Config
		if err := json.Unmarshal(data, &cfg); err != nil {
			log.Printf("[配置] %s: 解析失败: %v", user, err)
			continue
		}
		if cfg.APIKey == "" || cfg.APISecret == "" {
			log.Printf("[配置] %s: 缺少 api_key / api_secret，跳过", user)
			continue
		}

		userStatesMu.Lock()
		slug := toPinyinSlug(user)
		userStates[user] = &UserState{
			Name:       user,
			Slug:       slug,
			ConfigPath: configPath,
		}
		slugToUser[slug] = user
		userStatesMu.Unlock()

		log.Printf("[配置] 加载用户: %s (slug: %s, 初始资金 %.2f USDT)", user, slug, cfg.InitialBalance)
	}

	if len(userStates) == 0 {
		log.Printf("[配置] 警告: 没有有效的用户配置，服务仍会启动但无法显示数据")
	}

	syncTime()
	go func() {
		for {
			time.Sleep(10 * time.Minute)
			syncTime()
		}
	}()

	// 为每个用户加载余额历史
	for _, user := range getUserList() {
		loadBalanceHistory(user)
	}

	go startBalanceRecorder()
	fetchAssetLogos()

	mux := http.NewServeMux()
	mux.HandleFunc("/", handleIndex)
	mux.HandleFunc("/api/positions", handleAPI)
	mux.HandleFunc("/api/balance-history", handleBalanceHistory)
	mux.HandleFunc("/api/users", handleUsers)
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
