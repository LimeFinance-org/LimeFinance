package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	MainNetBase = "https://fapi.binance.com"
	TestNetBase = "https://testnet.binancefuture.com"
)

// APIError 币安接口错误
type APIError struct {
	Code int    `json:"code"`
	Msg  string `json:"msg"`
}

func (e *APIError) Error() string { return fmt.Sprintf("币安API错误 %d: %s", e.Code, e.Msg) }

// Client 币安 U 本位合约 REST 客户端
type Client struct {
	key     string
	secret  string
	base    string
	hc      *http.Client
	timeMu  sync.RWMutex
	timeOff int64 // 本地与服务器时间偏移(ms)
}

func NewClient(key, secret string, testnet bool) *Client {
	base := MainNetBase
	if testnet {
		base = TestNetBase
	}
	return &Client{
		key:    key,
		secret: secret,
		base:   base,
		// 使用系统默认网络栈，代理由用户的全局 VPN/系统网络接管。
		hc: &http.Client{Timeout: 12 * time.Second},
	}
}

// request 发送请求；signed=true 时附加签名参数
func (c *Client) request(method, path string, params url.Values, signed bool, out interface{}) error {
	if params == nil {
		params = url.Values{}
	}
	if signed {
		params.Set("recvWindow", "5000")
		c.timeMu.RLock()
		offset := c.timeOff
		c.timeMu.RUnlock()
		params.Set("timestamp", strconv.FormatInt(time.Now().UnixMilli()+offset, 10))
	}
	q := params.Encode()
	if signed {
		mac := hmac.New(sha256.New, []byte(c.secret))
		mac.Write([]byte(q))
		q += "&signature=" + hex.EncodeToString(mac.Sum(nil))
	}
	reqURL := c.base + path
	if q != "" {
		reqURL += "?" + q
	}
	req, err := http.NewRequest(method, reqURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("X-MBX-APIKEY", c.key)
	resp, err := c.hc.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}
	if resp.StatusCode != http.StatusOK {
		var ae APIError
		if json.Unmarshal(body, &ae) == nil && ae.Msg != "" {
			// 时间戳偏差则自动校时并重试一次
			if ae.Code == -1021 {
				if c.syncTime() {
					return c.request(method, path, params, signed, out)
				}
			}
			return &ae
		}
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, truncate(string(body), 300))
	}
	if out != nil {
		return json.Unmarshal(body, out)
	}
	return nil
}

// syncTime 与服务器对时
func (c *Client) syncTime() bool {
	var st struct {
		ServerTime int64 `json:"serverTime"`
	}
	if err := c.request("GET", "/fapi/v1/time", nil, false, &st); err != nil {
		return false
	}
	c.timeMu.Lock()
	c.timeOff = st.ServerTime - time.Now().UnixMilli()
	c.timeMu.Unlock()
	return true
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n]) + "..."
}

// ---------------- 数据结构 ----------------

// PositionRisk 持仓风险（/fapi/v2 与 /fapi/v3 字段兼容）
type PositionRisk struct {
	Symbol           string `json:"symbol"`
	PositionAmt      string `json:"positionAmt"` // 正=多 负=空
	EntryPrice       string `json:"entryPrice"`
	MarkPrice        string `json:"markPrice"`
	UnRealizedProfit string `json:"unRealizedProfit"`
	PositionSide     string `json:"positionSide"` // BOTH / LONG / SHORT
	Leverage         string `json:"leverage"`
}

func (p *PositionRisk) Amt() float64 {
	v, _ := strconv.ParseFloat(p.PositionAmt, 64)
	return v
}

func (p *PositionRisk) Entry() float64 {
	v, _ := strconv.ParseFloat(p.EntryPrice, 64)
	return v
}

// Order 订单
type Order struct {
	OrderID                 int64           `json:"orderId"`
	ClientOrderID           string          `json:"clientOrderId"`
	Symbol                  string          `json:"symbol"`
	Status                  string          `json:"status"` // NEW / FILLED / CANCELED ...
	Type                    string          `json:"type"`   // TRAILING_STOP_MARKET ...
	Side                    string          `json:"side"`   // BUY / SELL
	TimeInForce             string          `json:"timeInForce"`
	OrigQty                 string          `json:"origQty"`
	Price                   string          `json:"price"`
	StopPrice               string          `json:"stopPrice"`
	ActivatePrice           string          `json:"activatePrice"`
	PriceRate               string          `json:"priceRate"`
	AvgPrice                string          `json:"avgPrice"`
	ExecutedQty             string          `json:"executedQty"`
	ReduceOnly              bool            `json:"reduceOnly"`
	PositionSide            string          `json:"positionSide"`
	SelfTradePreventionMode string          `json:"selfTradePreventionMode"`
	PreventedMatchID        json.RawMessage `json:"preventedMatchId"`
	PreventedQuantity       json.RawMessage `json:"preventedQuantity"`
	ExpiryReason            json.RawMessage `json:"expiryReason"`
	StreamExpiryReason      json.RawMessage `json:"er"`
	Time                    int64           `json:"time"`
	UpdateTime              int64           `json:"updateTime"`
}

// FuturesUserTrade 是 USDⓈ-M 合约账户成交记录。
// realizedPnl 和 commission 都来自币安成交明细，不使用本地按均价推算的值。
type FuturesUserTrade struct {
	ID              int64  `json:"id"`
	OrderID         int64  `json:"orderId"`
	Symbol          string `json:"symbol"`
	Side            string `json:"side"`
	PositionSide    string `json:"positionSide"`
	Price           string `json:"price"`
	Qty             string `json:"qty"`
	QuoteQty        string `json:"quoteQty"`
	RealizedPnl     string `json:"realizedPnl"`
	Commission      string `json:"commission"`
	CommissionAsset string `json:"commissionAsset"`
	MarginAsset     string `json:"marginAsset"`
	Time            int64  `json:"time"`
}

// FuturesIncome 是 USDⓈ-M 合约资金流水记录。
// 本策略只使用 FUNDING_FEE；REALIZED_PNL 不在这里重复计入，避免和成交
// 明细中的 realizedPnl 重复计算。
type FuturesIncome struct {
	Symbol     string `json:"symbol"`
	IncomeType string `json:"incomeType"`
	Income     string `json:"income"`
	Asset      string `json:"asset"`
	Time       int64  `json:"time"`
	TranID     int64  `json:"tranId"`
	TradeID    string `json:"tradeId"`
}

// SymbolFilters 交易精度
type SymbolFilters struct {
	TickSize    string
	StepSize    string
	MinQty      string
	MinNotional string
	PricePrec   int
	QtyPrec     int
}

// ---------------- 公共接口 ----------------

// AllPrices 一次性获取全部合约最新价（权重2，5次/秒完全够）
func (c *Client) AllPrices() (map[string]float64, error) {
	var arr []struct {
		Symbol string `json:"symbol"`
		Price  string `json:"price"`
	}
	if err := c.request("GET", "/fapi/v1/ticker/price", nil, false, &arr); err != nil {
		return nil, err
	}
	m := make(map[string]float64, len(arr))
	for _, it := range arr {
		v, _ := strconv.ParseFloat(it.Price, 64)
		m[it.Symbol] = v
	}
	return m, nil
}

// ExchangeFilters 获取全部交易对精度
func (c *Client) ExchangeFilters() (map[string]*SymbolFilters, error) {
	var info struct {
		Symbols []struct {
			Symbol  string `json:"symbol"`
			Status  string `json:"status"`
			Filters []struct {
				FilterType     string `json:"filterType"`
				TickSize       string `json:"tickSize"`
				StepSize       string `json:"stepSize"`
				MinQty         string `json:"minQty"`
				MinNotional    string `json:"notional"`
				MinNotionalAlt string `json:"minNotional"`
			} `json:"filters"`
		} `json:"symbols"`
	}
	if err := c.request("GET", "/fapi/v1/exchangeInfo", nil, false, &info); err != nil {
		return nil, err
	}
	m := map[string]*SymbolFilters{}
	for _, s := range info.Symbols {
		if s.Status != "TRADING" {
			continue
		}
		f := &SymbolFilters{}
		for _, fl := range s.Filters {
			switch fl.FilterType {
			case "PRICE_FILTER":
				f.TickSize = fl.TickSize
			case "LOT_SIZE":
				f.StepSize = fl.StepSize
				f.MinQty = fl.MinQty
			case "MIN_NOTIONAL", "NOTIONAL":
				f.MinNotional = fl.MinNotional
				if f.MinNotional == "" {
					f.MinNotional = fl.MinNotionalAlt
				}
			}
		}
		f.PricePrec = decimalsOf(f.TickSize)
		f.QtyPrec = decimalsOf(f.StepSize)
		m[s.Symbol] = f
	}
	return m, nil
}

// DualSidePosition 是否双向持仓(对冲)模式
func (c *Client) DualSidePosition() (bool, error) {
	var r struct {
		DualSidePosition bool `json:"dualSidePosition"`
	}
	if err := c.request("GET", "/fapi/v1/positionSide/dual", nil, true, &r); err != nil {
		return false, err
	}
	return r.DualSidePosition, nil
}

// ---------------- 签名接口 ----------------

// PositionRiskAll 获取当前全部持仓（含0仓位，内部过滤）
func (c *Client) PositionRiskAll() ([]PositionRisk, error) {
	var arr []PositionRisk
	err := c.request("GET", "/fapi/v2/positionRisk", nil, true, &arr)
	if err != nil && retryableReadError(err) {
		// 这是只读持仓查询，网络层 EOF/连接重置时安全重试一次；
		// 下单接口不走这里，避免把不确定的下单结果重复提交。
		time.Sleep(150 * time.Millisecond)
		err = c.request("GET", "/fapi/v2/positionRisk", nil, true, &arr)
	}
	if err != nil {
		return nil, err
	}
	return arr, nil
}

func retryableReadError(err error) bool {
	if err == nil {
		return false
	}
	s := strings.ToLower(err.Error())
	return strings.Contains(s, "eof") || strings.Contains(s, "connection reset") || strings.Contains(s, "connection closed")
}

// OpenOrders 查询单一交易对当前挂单
func (c *Client) OpenOrders(symbol string) ([]Order, error) {
	var arr []Order
	p := url.Values{}
	p.Set("symbol", symbol)
	if err := c.request("GET", "/fapi/v1/openOrders", p, true, &arr); err != nil {
		return nil, err
	}
	return arr, nil
}

// GetOrder 查询单个订单状态
func (c *Client) GetOrder(symbol string, orderID int64) (*Order, error) {
	var o Order
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("orderId", strconv.FormatInt(orderID, 10))
	if err := c.request("GET", "/fapi/v1/order", p, true, &o); err != nil {
		return nil, err
	}
	return &o, nil
}

// GetOrderByClientID 查询客户端订单号。下单请求超时或响应丢失时，
// 交易所可能已经接受订单但没有返回 orderId，此接口用于恢复这类状态。
func (c *Client) GetOrderByClientID(symbol, clientOrderID string) (*Order, error) {
	var o Order
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("origClientOrderId", clientOrderID)
	if err := c.request("GET", "/fapi/v1/order", p, true, &o); err != nil {
		return nil, err
	}
	return &o, nil
}

// PositionRiskV3 v3 持仓接口（实时移动止盈用，与 algoOrder 配套）
func (c *Client) PositionRiskV3() ([]PositionRisk, error) {
	var arr []PositionRisk
	if err := c.request("GET", "/fapi/v3/positionRisk", nil, true, &arr); err != nil {
		return nil, err
	}
	return arr, nil
}

// UserTrades 查询指定交易对的账户成交明细。
// Binance 要求 symbol；时间范围不能超过7天，调用方需要用
// UserTradesSince 查询较长的策略周期。
func (c *Client) UserTrades(symbol string, startTime, endTime int64) ([]FuturesUserTrade, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	if startTime > 0 {
		p.Set("startTime", strconv.FormatInt(startTime, 10))
	}
	if endTime > 0 {
		p.Set("endTime", strconv.FormatInt(endTime, 10))
	}
	p.Set("limit", "1000")
	var arr []FuturesUserTrade
	if err := c.request("GET", "/fapi/v1/userTrades", p, true, &arr); err != nil {
		return nil, err
	}
	return arr, nil
}

// UserTradesByOrderID 查询一张指定订单的全部成交，用于把程序初始反向仓的
// 真实手续费精确纳入本轮统计，而不必用“向前回看若干秒”混入用户的历史成交。
func (c *Client) UserTradesByOrderID(symbol string, orderID int64) ([]FuturesUserTrade, error) {
	if orderID <= 0 {
		return nil, nil
	}
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("orderId", strconv.FormatInt(orderID, 10))
	p.Set("limit", "1000")
	var arr []FuturesUserTrade
	if err := c.request("GET", "/fapi/v1/userTrades", p, true, &arr); err != nil {
		return nil, err
	}
	return arr, nil
}

const maxUserTradesWindowMs = int64(7*24*time.Hour/time.Millisecond) - 1

// UserTradesSince 拉取一个策略周期内的全部成交。
// userTrades 没有 page 参数，单次最多1000条；如果单个窗口刚好返回1000条，
// 再递归切半，不能静默丢掉后续成交。
func (c *Client) UserTradesSince(symbol string, startTime, endTime int64) ([]FuturesUserTrade, error) {
	if endTime <= 0 {
		endTime = time.Now().UnixMilli()
	}
	if startTime <= 0 {
		startTime = endTime - 24*60*60*1000
	}
	if startTime > endTime {
		return nil, fmt.Errorf("成交查询起始时间晚于结束时间")
	}
	all := make([]FuturesUserTrade, 0)
	for cursor := startTime; cursor <= endTime; {
		windowEnd := cursor + maxUserTradesWindowMs
		if windowEnd < cursor || windowEnd > endTime {
			windowEnd = endTime
		}
		part, err := c.userTradesWindow(symbol, cursor, windowEnd, 0)
		if err != nil {
			return nil, err
		}
		all = append(all, part...)
		if windowEnd >= endTime {
			break
		}
		cursor = windowEnd + 1
	}
	return dedupeFuturesUserTrades(all), nil
}

func (c *Client) userTradesWindow(symbol string, startTime, endTime int64, depth int) ([]FuturesUserTrade, error) {
	arr, err := c.UserTrades(symbol, startTime, endTime)
	if err != nil {
		return nil, err
	}
	if len(arr) < 1000 {
		return arr, nil
	}
	if depth >= 12 || startTime >= endTime {
		return nil, fmt.Errorf("%s 在成交查询窗口内达到1000条上限，无法完整对账", symbol)
	}
	mid := startTime + (endTime-startTime)/2
	left, err := c.userTradesWindow(symbol, startTime, mid, depth+1)
	if err != nil {
		return nil, err
	}
	right, err := c.userTradesWindow(symbol, mid+1, endTime, depth+1)
	if err != nil {
		return nil, err
	}
	return append(left, right...), nil
}

func dedupeFuturesUserTrades(items []FuturesUserTrade) []FuturesUserTrade {
	seen := make(map[int64]bool, len(items))
	out := make([]FuturesUserTrade, 0, len(items))
	for _, item := range items {
		if item.ID > 0 {
			if seen[item.ID] {
				continue
			}
			seen[item.ID] = true
		}
		out = append(out, item)
	}
	return out
}

// IncomeHistory 查询合约资金流水。调用方传入 FUNDING_FEE 时，返回的 income
// 已经带正负号：收取为负，获得为正，可直接加到组合收益中。
func (c *Client) IncomeHistory(symbol, incomeType string, startTime, endTime int64) ([]FuturesIncome, error) {
	p := url.Values{}
	if symbol != "" {
		p.Set("symbol", symbol)
	}
	if incomeType != "" {
		p.Set("incomeType", incomeType)
	}
	if startTime > 0 {
		p.Set("startTime", strconv.FormatInt(startTime, 10))
	}
	if endTime > 0 {
		p.Set("endTime", strconv.FormatInt(endTime, 10))
	}
	p.Set("limit", "1000")
	all := make([]FuturesIncome, 0)
	for page := 1; page <= 100; page++ {
		p.Set("page", strconv.Itoa(page))
		var batch []FuturesIncome
		if err := c.request("GET", "/fapi/v1/income", p, true, &batch); err != nil {
			return nil, err
		}
		if len(batch) == 0 {
			break
		}
		all = append(all, batch...)
		if len(batch) < 1000 {
			break
		}
	}
	return dedupeFuturesIncome(all), nil
}

func dedupeFuturesIncome(items []FuturesIncome) []FuturesIncome {
	seen := make(map[string]bool, len(items))
	out := make([]FuturesIncome, 0, len(items))
	for _, item := range items {
		key := fmt.Sprintf("%s:%d:%d:%s:%s", item.IncomeType, item.TranID, item.Time, item.TradeID, item.Income)
		if seen[key] {
			continue
		}
		seen[key] = true
		out = append(out, item)
	}
	return out
}

// ---------------- 实时移动止盈 Algo API ----------------

// AlgoOrder 算法条件单响应/错误
type AlgoOrder struct {
	AlgoID        int64  `json:"algoId"`
	ClientAlgoID  string `json:"clientAlgoId"`
	AlgoType      string `json:"algoType"`
	OrderType     string `json:"orderType"`
	Symbol        string `json:"symbol"`
	Side          string `json:"side"`
	PositionSide  string `json:"positionSide"`
	Quantity      string `json:"quantity"`
	AlgoStatus    string `json:"algoStatus"`
	ActivatePrice string `json:"activatePrice"`
	CallbackRate  string `json:"callbackRate"`
	TriggerPrice  string `json:"triggerPrice"`
	OrderID       int64  `json:"orderId"`
	Status        string `json:"status"`
	AvgPrice      string `json:"avgPrice"`
	Code          int    `json:"code"`
	Msg           string `json:"msg"`
}

// OpenAlgoOrders 查询指定交易对当前未触发的 Algo 条件单。
// 只用于识别本程序带有 clientAlgoId 前缀的订单，避免接管用户其他条件单。
func (c *Client) OpenAlgoOrders(symbol string) ([]AlgoOrder, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	var arr []AlgoOrder
	if err := c.request("GET", "/fapi/v1/openAlgoOrders", p, true, &arr); err != nil {
		return nil, err
	}
	return arr, nil
}

// GetAlgoOrder 查询单个 Algo 条件单状态。
func (c *Client) GetAlgoOrder(symbol string, algoID int64) (*AlgoOrder, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("algoId", strconv.FormatInt(algoID, 10))
	var ao AlgoOrder
	if err := c.request("GET", "/fapi/v1/algoOrder", p, true, &ao); err != nil {
		return nil, err
	}
	// 部分 Algo 接口错误会以 HTTP 200 + JSON code 返回，不能只依赖
	// transport 层的 HTTP 状态判断，否则会把不存在的订单当成空状态。
	if ao.Code != 0 && ao.Code != 200 {
		return nil, &APIError{Code: ao.Code, Msg: ao.Msg}
	}
	return &ao, nil
}

// CancelAlgoOrder 只撤销指定 Algo 单，不影响同币种的其他条件单。
func (c *Client) CancelAlgoOrder(symbol string, algoID int64) error {
	if algoID <= 0 {
		return nil
	}
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("algoId", strconv.FormatInt(algoID, 10))
	var resp struct {
		Complete bool `json:"complete"`
		// Binance has returned this success code as both a JSON number and a
		// JSON string for the Futures Algo endpoint. Keep the raw value so a
		// successful cancel is not mistaken for a decode failure.
		Code json.RawMessage `json:"code"`
		Msg  string          `json:"msg"`
	}
	if err := c.request("DELETE", "/fapi/v1/algoOrder", p, true, &resp); err != nil {
		return err
	}
	if len(resp.Code) > 0 && string(resp.Code) != "null" {
		var code int
		if err := json.Unmarshal(resp.Code, &code); err == nil {
			if code != 0 && code != 200 {
				return &APIError{Code: code, Msg: resp.Msg}
			}
		} else {
			var codeText string
			if err := json.Unmarshal(resp.Code, &codeText); err != nil {
				return fmt.Errorf("币安 Algo 撤单响应 code 格式无效: %s", string(resp.Code))
			}
			if codeText != "" && codeText != "0" && codeText != "200" {
				return fmt.Errorf("币安 Algo 撤单失败 code=%s: %s", codeText, resp.Msg)
			}
		}
	}
	return nil
}

// placeAlgoTrailing 移动止盈算法条件单；prefix 用于区分本程序的不同功能。
func (c *Client) placeAlgoTrailing(symbol, side, positionSide, quantity, activatePrice, callbackRate, prefix string, reduceOnly bool) (*AlgoOrder, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("side", side)
	p.Set("positionSide", positionSide)
	p.Set("type", "TRAILING_STOP_MARKET")
	p.Set("algoType", "CONDITIONAL")
	p.Set("quantity", quantity)
	p.Set("activatePrice", activatePrice)
	p.Set("callbackRate", callbackRate)
	if reduceOnly {
		p.Set("reduceOnly", "true")
	}
	p.Set("clientAlgoId", prefix+strconv.FormatInt(time.Now().UnixNano(), 36))
	var ao AlgoOrder
	if err := c.request("POST", "/fapi/v1/algoOrder", p, true, &ao); err != nil {
		return nil, err
	}
	return &ao, nil
}

// PlaceAlgoTrailing 移动止盈算法条件单。
// 注意：当前 USDⓈ-M Algo API 使用驼峰参数 activatePrice。
func (c *Client) PlaceAlgoTrailing(symbol, side, positionSide, quantity, activatePrice, callbackRate string) (*AlgoOrder, error) {
	return c.placeAlgoTrailing(symbol, side, positionSide, quantity, activatePrice, callbackRate, "tsTp", false)
}

// PlaceAlgoStopMarket 止损算法条件单（触发后全平仓）
func (c *Client) PlaceAlgoStopMarket(symbol, side, positionSide, triggerPrice string) (*AlgoOrder, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("side", side)
	p.Set("positionSide", positionSide)
	p.Set("type", "STOP_MARKET")
	p.Set("algoType", "CONDITIONAL")
	p.Set("triggerPrice", triggerPrice)
	p.Set("closePosition", "true")
	p.Set("clientAlgoId", "tsSl"+strconv.FormatInt(time.Now().UnixNano(), 36))
	var ao AlgoOrder
	if err := c.request("POST", "/fapi/v1/algoOrder", p, true, &ao); err != nil {
		return nil, err
	}
	return &ao, nil
}

// CancelAllAlgoOrders 撤销指定交易对全部未触发算法条件单
func (c *Client) CancelAllAlgoOrders(symbol string) error {
	p := url.Values{}
	p.Set("symbol", symbol)
	var resp struct {
		Code int    `json:"code"`
		Msg  string `json:"msg"`
	}
	if err := c.request("DELETE", "/fapi/v1/algoOpenOrders", p, true, &resp); err != nil {
		return err
	}
	if resp.Code != 200 && resp.Code != 0 {
		return &APIError{Code: resp.Code, Msg: resp.Msg}
	}
	return nil
}

// CancelOrder 撤单
func (c *Client) CancelOrder(symbol string, orderID int64) error {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("orderId", strconv.FormatInt(orderID, 10))
	return c.request("DELETE", "/fapi/v1/order", p, true, nil)
}

// CancelOrderByClientID 按客户端订单号撤单，用于处理 orderId 尚未返回的下单失败。
func (c *Client) CancelOrderByClientID(symbol, clientOrderID string) error {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("origClientOrderId", clientOrderID)
	return c.request("DELETE", "/fapi/v1/order", p, true, nil)
}

// PlaceTrailingTP 挂来回开平仓使用的追踪止盈 Algo 单。
// side: 平仓方向(SELL平多/BUY平空)；activation: 激活价；callbackRate: 回撤%
func (c *Client) PlaceTrailingTP(symbol, side, quantity, activation, callbackRate string, hedge bool, positionSide string) (*Order, error) {
	if !hedge {
		positionSide = "BOTH"
	}
	ao, err := c.placeAlgoTrailing(symbol, side, positionSide, quantity, activation, callbackRate, "tptg", !hedge)
	if err != nil {
		return nil, err
	}
	return algoOrderAsOrder(ao), nil
}

func algoOrderAsOrder(ao *AlgoOrder) *Order {
	if ao == nil {
		return nil
	}
	return &Order{
		OrderID:       ao.AlgoID,
		ClientOrderID: ao.ClientAlgoID,
		Symbol:        ao.Symbol,
		Status:        ao.AlgoStatus,
		Type:          ao.OrderType,
		Side:          ao.Side,
		OrigQty:       ao.Quantity,
		StopPrice:     ao.TriggerPrice,
		ActivatePrice: ao.ActivatePrice,
		PriceRate:     ao.CallbackRate,
		AvgPrice:      ao.AvgPrice,
		PositionSide:  ao.PositionSide,
	}
}

// PlaceMarket 市价单（重开仓）
func (c *Client) PlaceMarket(symbol, side, quantity string, hedge bool, positionSide string) (*Order, error) {
	return c.placeMarket(symbol, side, quantity, hedge, positionSide, false, "")
}

// PlaceMarketReduceOnly 市价平仓。对冲模式下必须带 positionSide，避免反向开仓。
func (c *Client) PlaceMarketReduceOnly(symbol, side, quantity string, hedge bool, positionSide string) (*Order, error) {
	return c.placeMarket(symbol, side, quantity, hedge, positionSide, true, "gridClose")
}

// PlaceMarketReduceOnlyWithClientOrderID 使用调用方提供的客户端订单号做
// 保护性平仓。请求超时或响应丢失时，调用方可以先按这个订单号确认，
// 避免在对冲模式下重复发送同方向订单。
func (c *Client) PlaceMarketReduceOnlyWithClientOrderID(symbol, side, quantity, clientOrderID string, hedge bool, positionSide string) (*Order, error) {
	return c.placeMarketWithClientOrderID(symbol, side, quantity, hedge, positionSide, true, clientOrderID)
}

func (c *Client) placeMarket(symbol, side, quantity string, hedge bool, positionSide string, reduceOnly bool, clientPrefix string) (*Order, error) {
	clientOrderID := ""
	if clientPrefix != "" {
		clientOrderID = clientPrefix + strconv.FormatInt(time.Now().UnixNano(), 36)
	}
	return c.placeMarketWithClientOrderID(symbol, side, quantity, hedge, positionSide, reduceOnly, clientOrderID)
}

func (c *Client) placeMarketWithClientOrderID(symbol, side, quantity string, hedge bool, positionSide string, reduceOnly bool, clientOrderID string) (*Order, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("side", side)
	p.Set("type", "MARKET")
	p.Set("quantity", quantity)
	if hedge {
		p.Set("positionSide", positionSide)
	}
	if reduceOnly && !hedge {
		p.Set("reduceOnly", "true")
	}
	if clientOrderID != "" {
		p.Set("newClientOrderId", clientOrderID)
	}
	var o Order
	if err := c.request("POST", "/fapi/v1/order", p, true, &o); err != nil {
		return nil, err
	}
	return &o, nil
}

// Price 获取指定交易对最新成交价，适合单币策略按秒轮询，避免拉取全市场报价。
func (c *Client) Price(symbol string) (float64, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	var r struct {
		Price string `json:"price"`
	}
	if err := c.request("GET", "/fapi/v1/ticker/price", p, false, &r); err != nil {
		return 0, err
	}
	v, err := strconv.ParseFloat(r.Price, 64)
	if err != nil || v <= 0 {
		return 0, fmt.Errorf("币安返回无效价格: %q", r.Price)
	}
	return v, nil
}

// PlaceLimit 限价开仓单。调用方负责确保该价格不会意外改变持仓方向。
func (c *Client) PlaceLimit(symbol, side, quantity, price string, hedge bool, positionSide string) (*Order, error) {
	return c.placeLimit(symbol, side, quantity, price, hedge, positionSide, "rtRe")
}

// PlaceGridLimit 单币网格限价开仓单，使用独立 clientOrderId 前缀，避免和来回开平仓重开单混淆。
func (c *Client) PlaceGridLimit(symbol, side, quantity, price string, hedge bool, positionSide string) (*Order, error) {
	return c.placeLimit(symbol, side, quantity, price, hedge, positionSide, "grid")
}

// PlaceGridLimitWithClientOrderID 与 PlaceGridLimit 相同，但由调用方提供
// 客户端订单号，使请求失败后仍可按 origClientOrderId 对账/撤销。
func (c *Client) PlaceGridLimitWithClientOrderID(symbol, side, quantity, price, clientOrderID string, hedge bool, positionSide string) (*Order, error) {
	return c.placeLimitWithClientOrderID(symbol, side, quantity, price, hedge, positionSide, clientOrderID)
}

// PlaceGridReduceLimit 网格平仓限价单。使用 IOC，未立即成交的部分由调用方决定是否保护性兜底。
func (c *Client) PlaceGridReduceLimit(symbol, side, quantity, price string, hedge bool, positionSide string) (*Order, error) {
	return c.PlaceGridReduceLimitWithClientOrderID(symbol, side, quantity, price, "gridClose"+strconv.FormatInt(time.Now().UnixNano(), 36), hedge, positionSide)
}

// PlaceGridReduceLimitWithClientOrderID 使用调用方提供的客户端订单号，
// 使 IOC 限价平仓在请求超时后仍可查询、撤销和核对实际成交量。
func (c *Client) PlaceGridReduceLimitWithClientOrderID(symbol, side, quantity, price, clientOrderID string, hedge bool, positionSide string) (*Order, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("side", side)
	p.Set("type", "LIMIT")
	p.Set("timeInForce", "IOC")
	p.Set("quantity", quantity)
	p.Set("price", price)
	p.Set("newClientOrderId", clientOrderID)
	if hedge {
		p.Set("positionSide", positionSide)
	} else {
		p.Set("reduceOnly", "true")
	}
	var o Order
	if err := c.request("POST", "/fapi/v1/order", p, true, &o); err != nil {
		return nil, err
	}
	return &o, nil
}

// PlaceManualGridReduceLimitWithClientOrderID 挂手开网格的 GTC 减仓限价单。
// 与单币网格的 IOC 保护性平仓单分开使用客户端订单号，避免互相识别。
func (c *Client) PlaceManualGridReduceLimitWithClientOrderID(symbol, side, quantity, price, clientOrderID string, hedge bool, positionSide string) (*Order, error) {
	return c.PlaceManualGridLimitWithClientOrderID(symbol, side, quantity, price, clientOrderID, hedge, positionSide, true)
}

// PlaceManualGridLimitWithClientOrderID 挂手开网格的 GTC 限价单。
// reduceOnly=true 用于减仓；false 用于循环网格在原价等待回补。
func (c *Client) PlaceManualGridLimitWithClientOrderID(symbol, side, quantity, price, clientOrderID string, hedge bool, positionSide string, reduceOnly bool) (*Order, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("side", side)
	p.Set("type", "LIMIT")
	p.Set("timeInForce", "GTC")
	p.Set("quantity", quantity)
	p.Set("price", price)
	p.Set("newClientOrderId", clientOrderID)
	if hedge {
		p.Set("positionSide", positionSide)
	} else if reduceOnly {
		p.Set("reduceOnly", "true")
	}
	var o Order
	if err := c.request("POST", "/fapi/v1/order", p, true, &o); err != nil {
		return nil, err
	}
	return &o, nil
}

func (c *Client) placeLimit(symbol, side, quantity, price string, hedge bool, positionSide, prefix string) (*Order, error) {
	return c.placeLimitWithClientOrderID(symbol, side, quantity, price, hedge, positionSide, prefix+strconv.FormatInt(time.Now().UnixNano(), 36))
}

func (c *Client) placeLimitWithClientOrderID(symbol, side, quantity, price string, hedge bool, positionSide, clientOrderID string) (*Order, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("side", side)
	p.Set("type", "LIMIT")
	p.Set("timeInForce", "GTC")
	p.Set("quantity", quantity)
	p.Set("price", price)
	p.Set("newClientOrderId", clientOrderID)
	if hedge {
		p.Set("positionSide", positionSide)
	}
	var o Order
	if err := c.request("POST", "/fapi/v1/order", p, true, &o); err != nil {
		return nil, err
	}
	return &o, nil
}

// ---------------- 精度工具 ----------------

// Kline 单根K线
type Kline struct {
	OpenTime  int64
	Open      float64
	High      float64
	Low       float64
	Close     float64
	Volume    float64 // 基础成交量
	CloseTime int64
	QuoteVol  float64 // 计价成交量（USDT），优先用于跨币比较
}

// parseJSONFloat 解析 json 数字或字符串形式的浮点数
func parseJSONFloat(b []byte) float64 {
	var s string
	if json.Unmarshal(b, &s) == nil {
		v, _ := strconv.ParseFloat(s, 64)
		return v
	}
	var f float64
	_ = json.Unmarshal(b, &f)
	return f
}

// Klines 获取K线（公开接口）
func (c *Client) Klines(symbol, interval string, limit int, startTime int64) ([]Kline, error) {
	p := url.Values{}
	p.Set("symbol", symbol)
	p.Set("interval", interval)
	p.Set("limit", strconv.Itoa(limit))
	if startTime > 0 {
		p.Set("startTime", strconv.FormatInt(startTime, 10))
	}
	var raw [][]json.RawMessage
	if err := c.request("GET", "/fapi/v1/klines", p, false, &raw); err != nil {
		return nil, err
	}
	out := make([]Kline, 0, len(raw))
	for _, r := range raw {
		if len(r) < 8 {
			continue
		}
		k := Kline{
			Open:     parseJSONFloat(r[1]),
			High:     parseJSONFloat(r[2]),
			Low:      parseJSONFloat(r[3]),
			Close:    parseJSONFloat(r[4]),
			Volume:   parseJSONFloat(r[5]),
			QuoteVol: parseJSONFloat(r[7]),
		}
		_ = json.Unmarshal(r[0], &k.OpenTime)
		_ = json.Unmarshal(r[6], &k.CloseTime)
		out = append(out, k)
	}
	return out, nil
}

// TickersQuoteVolume 全市场24h计价成交额（symbol→quoteVolume，公开接口，权重40）
func (c *Client) TickersQuoteVolume() (map[string]float64, error) {
	var raw []struct {
		Symbol      string `json:"symbol"`
		QuoteVolume string `json:"quoteVolume"`
	}
	if err := c.request("GET", "/fapi/v1/ticker/24hr", nil, false, &raw); err != nil {
		return nil, err
	}
	m := make(map[string]float64, len(raw))
	for _, t := range raw {
		v, _ := strconv.ParseFloat(t.QuoteVolume, 64)
		m[t.Symbol] = v
	}
	return m, nil
}

// PerpetualSymbols 全部 TRADING 状态的 U 本位永续交易对（公开接口）
func (c *Client) PerpetualSymbols() ([]string, error) {
	var info struct {
		Symbols []struct {
			Symbol       string `json:"symbol"`
			Status       string `json:"status"`
			ContractType string `json:"contractType"`
		} `json:"symbols"`
	}
	if err := c.request("GET", "/fapi/v1/exchangeInfo", nil, false, &info); err != nil {
		return nil, err
	}
	out := make([]string, 0, len(info.Symbols))
	for _, s := range info.Symbols {
		if s.Status == "TRADING" && s.ContractType == "PERPETUAL" {
			out = append(out, s.Symbol)
		}
	}
	return out, nil
}

// decimalsOf "0.0010"→3, "1"→0, "0.1"→1
func decimalsOf(step string) int {
	step = strings.ToLower(strings.TrimSpace(step))
	if step == "" {
		return -1
	}
	if i := strings.IndexAny(step, "e"); i >= 0 {
		// 科学计数法 如 1e-8
		exp, err := strconv.Atoi(step[i+1:])
		if err != nil {
			return -1
		}
		if exp >= 0 {
			return 0
		}
		return -exp
	}
	dot := strings.IndexByte(step, '.')
	if dot < 0 {
		return 0
	}
	s := strings.TrimRight(step[dot+1:], "0")
	return len(s)
}

// fmtByPrec 按精度格式化数值
func fmtByPrec(v float64, prec int) string {
	if prec < 0 || math.IsInf(v, 0) || math.IsNaN(v) {
		return strconv.FormatFloat(v, 'f', -1, 64)
	}
	return strconv.FormatFloat(v, 'f', prec, 64)
}

// FmtPrice 按交易对价格精度格式化
func FmtPrice(v float64, f *SymbolFilters) string {
	if f == nil {
		return strconv.FormatFloat(v, 'f', -1, 64)
	}
	return fmtByPrec(v, f.PricePrec)
}

// FmtQty 按交易对数量精度格式化
func FmtQty(v float64, f *SymbolFilters) string {
	if f == nil {
		return strconv.FormatFloat(v, 'f', -1, 64)
	}
	return fmtByPrec(v, f.QtyPrec)
}
