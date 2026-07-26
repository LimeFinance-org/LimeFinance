# -*- coding: utf-8 -*-
content = '''//@version=6
indicator("Crypto EMA TSS v3.2 (量能+动能+ATR+稳定背景)", shorttitle="EMA TSS v3.2", overlay=true, max_bars_back=500)

// ============================================================
// 1. EMA 参数
// ============================================================

groupEMA = "EMA 参数"

emaLen1 = input.int(34,  "EMA 1 周期", minval=1, group=groupEMA)
emaLen2 = input.int(60,  "EMA 2 周期", minval=1, group=groupEMA)
emaLen3 = input.int(80,  "EMA 3 周期", minval=1, group=groupEMA)
emaLen4 = input.int(200, "EMA 4 周期", minval=1, group=groupEMA)


// ============================================================
// 2. ATR / 标准化参数
// ============================================================

groupATR = "ATR 标准化参数"

atrLen = input.int(14, "ATR 周期", minval=1, group=groupATR)

slopeLookback1 = input.int(3,  "EMA34 斜率回看根数", minval=1, group=groupATR)
slopeLookback2 = input.int(5,  "EMA60 斜率回看根数", minval=1, group=groupATR)
slopeLookback3 = input.int(5,  "EMA80 斜率回看根数", minval=1, group=groupATR)
slopeLookback4 = input.int(10, "EMA200 斜率回看根数", minval=1, group=groupATR)


// ============================================================
// 3. 斜率参数
// ============================================================

groupSlope = "斜率评分参数"

slopeDeadzone = input.float(0.05, "斜率死区 (ATR倍数)", step=0.01, group=groupSlope)
slopeFull     = input.float(0.50, "斜率满分阈值 (ATR倍数)", step=0.05, group=groupSlope)


// ============================================================
// 4. EMA 距离参数
// ============================================================

groupDistance = "EMA 距离评分参数"

distanceDeadzone = input.float(0.05, "距离死区 (ATR倍数)", step=0.01, group=groupDistance)
distanceFull     = input.float(0.30, "距离满分阈值 (ATR倍数)", step=0.05, group=groupDistance)


// ============================================================
// 5. 持续性参数
// ============================================================

groupPersistence = "持续性参数"

persistenceLength = input.int(10, "持续性回看根数", minval=2, maxval=100, group=groupPersistence)


// ============================================================
// 6. 量能确认参数
// ============================================================

groupVolume = "量能确认参数"

volAvgLen = input.int(20, "成交量均线周期", minval=1, group=groupVolume)
volRatioFull = input.float(1.5, "量比满分阈值", step=0.1, group=groupVolume)
volRatioDeadzone = input.float(1.0, "量比死区阈值", step=0.05, group=groupVolume)


// ============================================================
// 7. 动能确认参数
// ============================================================

groupMomentum = "动能确认参数"

rsiLen = input.int(14, "RSI 周期", minval=1, group=groupMomentum)
rsiBullThreshold = input.int(55, "RSI 多头阈值", minval=51, maxval=80, group=groupMomentum)
rsiBearThreshold = input.int(45, "RSI 空头阈值", minval=20, maxval=49, group=groupMomentum)

macdFast = input.int(12, "MACD 快线", minval=1, group=groupMomentum)
macdSlow = input.int(26, "MACD 慢线", minval=1, group=groupMomentum)
macdSignal = input.int(9, "MACD 信号线", minval=1, group=groupMomentum)


// ============================================================
// 8. ATR 波动率过滤参数
// ============================================================

groupATRFilter = "ATR 波动率过滤参数"

atrRatioFull     = input.float(0.30, "ATR/价格 满分阈值 (%)", minval=0.01, step=0.01, group=groupATRFilter)
atrRatioDeadzone = input.float(0.10, "ATR/价格 死区阈值 (%)", minval=0.0,  step=0.01, group=groupATRFilter)


// ============================================================
// 9. 权重
// ============================================================

groupWeight = "评分权重"

alignmentWeight    = input.float(20.0, "排列权重", minval=0, maxval=100, group=groupWeight)
slopeWeight        = input.float(20.0, "斜率权重", minval=0, maxval=100, group=groupWeight)
distanceWeight     = input.float(20.0, "距离权重", minval=0, maxval=100, group=groupWeight)
persistenceWeight  = input.float(15.0, "持续性权重", minval=0, maxval=100, group=groupWeight)
volumeWeight       = input.float(15.0, "量能确认权重", minval=0, maxval=100, group=groupWeight)
momentumWeight     = input.float(5.0,  "动能确认权重", minval=0, maxval=100, group=groupWeight)
atrWeight          = input.float(5.0,  "ATR波动率权重", minval=0, maxval=100, group=groupWeight)


// ============================================================
// 10. 趋势阈值
// ============================================================

groupThreshold = "趋势阈值"

strongThreshold = input.float(80, "强趋势阈值", minval=1, maxval=100, group=groupThreshold)
trendThreshold  = input.float(65, "趋势阈值 (信号触发)", minval=1, maxval=100, group=groupThreshold)
weakThreshold   = input.float(40, "弱趋势阈值", minval=1, maxval=100, group=groupThreshold)


// ============================================================
// 11. 稳定趋势背景参数 (移植自 JustUncleL Scalping Tool)
// ============================================================

groupStableBG = "稳定趋势背景参数 (移植自 1.txt)"

pacLen       = input.int(34,  "PAC 通道周期", minval=2, group=groupStableBG)
showPAC      = input.bool(false, "显示 PAC 通道", group=groupStableBG)
showStableBG = input.bool(true,  "显示稳定趋势背景 (绿/红/黄)", group=groupStableBG)
showTSSBG    = input.bool(false, "显示 TSS 强度背景 (叠加)", group=groupStableBG)
stableTransp = input.int(88, "稳定背景透明度 (0=不透明, 100=透明)", minval=0, maxval=100, group=groupStableBG)


// ============================================================
// 12. 基础指标计算
// ============================================================

ema1 = ta.ema(close, emaLen1)
ema2 = ta.ema(close, emaLen2)
ema3 = ta.ema(close, emaLen3)
ema4 = ta.ema(close, emaLen4)

atr = ta.atr(atrLen)

// 成交量相关
volSma = ta.sma(volume, volAvgLen)
volRatio = volSma > 0 ? volume / volSma : 1.0

// 动能相关
rsi = ta.rsi(close, rsiLen)
[macdLine, macdSignalLine, macdHist] = ta.macd(close, macdFast, macdSlow, macdSignal)
macdHistNorm = atr != 0 ? macdHist / atr : 0

// ATR 波动率（ATR 占价格的百分比）
atrRatio = close != 0 ? (atr / close) * 100.0 : 0.0

// PAC 通道 (移植自 1.txt 的 Price Action Channel)
pacC = ta.ema(close, pacLen)
pacL = ta.ema(low,   pacLen)
pacU = ta.ema(high,  pacLen)


// ============================================================
// 13. 稳定趋势方向 (核心移植逻辑)
// ============================================================
// 用 fastEMA(ema1) + PAC 与 mediumEMA(ema4) 的双重同步确认
// EMA 高度平滑，相对位置变化缓慢，背景色会非常集中稳定

stableTrendDirection = ema1 > ema4 and pacL > ema4 ? 1 :
                        ema1 < ema4 and pacU < ema4 ? -1 : 0


// ============================================================
// 14. 工具函数
// ============================================================

normalizeScore(value, deadzone, fullValue) =>
    absValue = math.abs(value)
    result = 0.0
    if absValue <= deadzone
        result := 0.0
    else if absValue >= fullValue
        result := value > 0 ? 1.0 : -1.0
    else
        magnitude = (absValue - deadzone) / (fullValue - deadzone)
        result := value > 0 ? magnitude : -magnitude
    result

normalizePositive(value, deadzone, fullValue) =>
    result = 0.0
    if value <= deadzone
        result := 0.0
    else if value >= fullValue
        result := 1.0
    else
        result := (value - deadzone) / (fullValue - deadzone)
    result


// ============================================================
// 15. 第一部分：EMA 排列
// ============================================================

alignment12 = ema1 > ema2 ? 1.0 : ema1 < ema2 ? -1.0 : 0.0
alignment23 = ema2 > ema3 ? 1.0 : ema2 < ema3 ? -1.0 : 0.0
alignment34 = ema3 > ema4 ? 1.0 : ema3 < ema4 ? -1.0 : 0.0

alignmentRaw = alignment12 + alignment23 + alignment34
alignmentScore = alignmentRaw / 3.0 * alignmentWeight


// ============================================================
// 16. 第二部分：EMA 斜率
// ============================================================

slope1 = atr != 0 ? (ema1 - ema1[slopeLookback1]) / atr : 0
slope2 = atr != 0 ? (ema2 - ema2[slopeLookback2]) / atr : 0
slope3 = atr != 0 ? (ema3 - ema3[slopeLookback3]) / atr : 0
slope4 = atr != 0 ? (ema4 - ema4[slopeLookback4]) / atr : 0

slopeScore1 = normalizeScore(slope1, slopeDeadzone, slopeFull)
slopeScore2 = normalizeScore(slope2, slopeDeadzone, slopeFull)
slopeScore3 = normalizeScore(slope3, slopeDeadzone, slopeFull)
slopeScore4 = normalizeScore(slope4, slopeDeadzone, slopeFull)

slopeWeighted =
     slopeScore1 * 0.35 +
     slopeScore2 * 0.25 +
     slopeScore3 * 0.20 +
     slopeScore4 * 0.20

slopeScore = slopeWeighted * slopeWeight


// ============================================================
// 17. 第三部分：EMA 之间距离
// ============================================================

distance12 = atr != 0 ? (ema1 - ema2) / atr : 0
distance23 = atr != 0 ? (ema2 - ema3) / atr : 0
distance34 = atr != 0 ? (ema3 - ema4) / atr : 0

distanceScore12 = normalizeScore(distance12, distanceDeadzone, distanceFull)
distanceScore23 = normalizeScore(distance23, distanceDeadzone, distanceFull)
distanceScore34 = normalizeScore(distance34, distanceDeadzone, distanceFull)

distanceWeighted =
     distanceScore12 * 0.40 +
     distanceScore23 * 0.30 +
     distanceScore34 * 0.30

distanceScore = distanceWeighted * distanceWeight


// ============================================================
// 18. 第四部分：EMA 排列持续性
// ============================================================

bullAlignment = ema1 > ema2 and ema2 > ema3 and ema3 > ema4
bearAlignment = ema1 < ema2 and ema2 < ema3 and ema3 < ema4

bullCount = 0
bearCount = 0

for i = 0 to persistenceLength - 1
    bullCount += bullAlignment[i] ? 1 : 0
    bearCount += bearAlignment[i] ? 1 : 0

persistenceRaw = persistenceLength > 0 ?
     (bullCount - bearCount) / persistenceLength :
     0.0

persistenceScore = persistenceRaw * persistenceWeight


// ============================================================
// 19. 第五部分：量能确认
// ============================================================

volRatioScore = normalizePositive(volRatio, volRatioDeadzone, volRatioFull)

trendDirection = alignmentRaw > 0 ? 1.0 : alignmentRaw < 0 ? -1.0 : 0.0
volDirection = close > open ? 1.0 : close < open ? -1.0 : 0.0

volAlignment = 0.0
if trendDirection != 0 and volDirection == trendDirection
    volAlignment := volRatioScore * trendDirection
else if trendDirection != 0 and volDirection == -trendDirection
    volAlignment := -volRatioScore * 0.5 * trendDirection

volumeScore = volAlignment * volumeWeight


// ============================================================
// 20. 第六部分：动能确认
// ============================================================

rsiSignal = 0.0
if rsi > rsiBullThreshold
    rsiSignal := 1.0
else if rsi < rsiBearThreshold
    rsiSignal := -1.0
else if rsi > 50
    rsiSignal := 0.3
else if rsi < 50
    rsiSignal := -0.3

macdScore = normalizeScore(macdHistNorm, 0.01, 0.15)

momentumRaw = rsiSignal * 0.6 + macdScore * 0.4
momentumScore = momentumRaw * momentumWeight


// ============================================================
// 21. 第七部分：ATR 波动率过滤
// ============================================================

atrEnvScore = 0.0
if atrRatio >= atrRatioFull
    atrEnvScore := 1.0
else if atrRatio <= atrRatioDeadzone
    atrEnvScore := -0.5
else
    atrEnvScore := (atrRatio - atrRatioDeadzone) / (atrRatioFull - atrRatioDeadzone)

atrScore = 0.0
if trendDirection != 0
    atrScore := atrEnvScore * trendDirection
else
    atrScore := atrEnvScore * 0.3

atrScore := atrScore * atrWeight


// ============================================================
// 22. 最终 Trend Strength Score
// ============================================================

trendStrengthScore =
     alignmentScore +
     slopeScore +
     distanceScore +
     persistenceScore +
     volumeScore +
     momentumScore +
     atrScore

trendStrengthScore := math.max(-100, math.min(100, trendStrengthScore))


// ============================================================
// 23. 趋势状态 (基于 TSS 分数)
// ============================================================

strongBull = trendStrengthScore >= strongThreshold
bullTrend  = trendStrengthScore >= trendThreshold
weakBull   = trendStrengthScore >= weakThreshold and trendStrengthScore < trendThreshold

neutral =
     trendStrengthScore > -weakThreshold and
     trendStrengthScore < weakThreshold

weakBear =
     trendStrengthScore <= -weakThreshold and
     trendStrengthScore > -trendThreshold

bearTrend =
     trendStrengthScore <= -trendThreshold

strongBear =
     trendStrengthScore <= -strongThreshold


// ============================================================
// 24. EMA 显示
// ============================================================

plot(ema1, "EMA 34",  color=color.new(color.blue,   0), linewidth=1)
plot(ema2, "EMA 60",  color=color.new(color.orange, 0), linewidth=1)
plot(ema3, "EMA 80",  color=color.new(color.purple, 0), linewidth=1)
plot(ema4, "EMA 200", color=color.new(color.red,    0), linewidth=1)


// ============================================================
// 25. PAC 通道显示 (可选)
// ============================================================

plot(showPAC ? pacL : na, "PAC 下轨", color=color.new(color.gray, 50), linewidth=1)
plot(showPAC ? pacU : na, "PAC 上轨", color=color.new(color.gray, 50), linewidth=1)
plot(showPAC ? pacC : na, "PAC 中轨", color=color.new(color.gray, 0),  linewidth=1)


// ============================================================
// 26. 背景色：稳定趋势背景 (核心移植)
// ============================================================
// 移植自 JustUncleL Scalping Tool：
//   - fastEMA(EMA34) 与 PAC(EMA34 of Low) 都在 mediumEMA(EMA200) 之上 → 绿色
//   - fastEMA(EMA34) 与 PAC(EMA34 of High) 都在 mediumEMA(EMA200) 之下 → 红色
//   - 否则 → 黄色 (震荡/转换)
// EMA 之间相对位置变化缓慢，所以背景非常集中稳定

stableBGcolor = stableTrendDirection == 1  ? color.new(color.green,  stableTransp) :
                 stableTrendDirection == -1 ? color.new(color.red,    stableTransp) :
                                              color.new(color.yellow, stableTransp)

bgcolor(showStableBG ? stableBGcolor : na, title="稳定趋势背景")


// ============================================================
// 27. 背景色：TSS 强度背景 (可选叠加)
// ============================================================

tssBGcolor = strongBull ? color.new(color.green, 88) :
             bullTrend  ? color.new(color.green, 93) :
             strongBear ? color.new(color.red,   88) :
             bearTrend  ? color.new(color.red,   93) :
             neutral    ? color.new(color.gray,  96) :
             na

bgcolor(showTSSBG ? tssBGcolor : na, title="TSS 强度背景")


// ============================================================
// 28. Score 标签
// ============================================================

var label scoreLabel = na

if barstate.islast
    label.delete(scoreLabel)

    stableTrendText = stableTrendDirection == 1  ? "稳定多头" :
                       stableTrendDirection == -1 ? "稳定空头" :
                                                    "震荡转换"

    trendText =
         strongBull ? "强多头" :
         bullTrend  ? "多头趋势" :
         weakBull   ? "弱多头" :
         neutral    ? "震荡" :
         weakBear   ? "弱空头" :
         bearTrend  ? "空头趋势" :
         strongBear ? "强空头" :
         "震荡"

    scoreLabel := label.new(
         bar_index + 3,
         high,
         "趋势强度分数: " +
         str.tostring(trendStrengthScore, "#.0") +
         "\n" + trendText +
         "\n稳定背景: " + stableTrendText +
         "\n\n排列分: " + str.tostring(alignmentScore, "#.0") +
         "\n斜率分: " + str.tostring(slopeScore, "#.0") +
         "\n距离分: " + str.tostring(distanceScore, "#.0") +
         "\n持续分: " + str.tostring(persistenceScore, "#.0") +
         "\n量能分: " + str.tostring(volumeScore, "#.0") +
         "\n动能分: " + str.tostring(momentumScore, "#.0") +
         "\nATR分: " + str.tostring(atrScore, "#.0"),
         style=label.style_label_down,
         textcolor=color.white,
         color=color.new(color.black, 15)
     )


// ============================================================
// 29. 交易信号条件
// ============================================================

bullAlignNow = ema1 > ema2 and ema2 > ema3 and ema3 > ema4
bearAlignNow = ema1 < ema2 and ema2 < ema3 and ema3 < ema4

lastNotBull = ta.barssince(not bullAlignNow)
lastNotBear = ta.barssince(not bearAlignNow)

bullRecentCross = bullAlignNow and not na(lastNotBull) and lastNotBull <= 9
bearRecentCross = bearAlignNow and not na(lastNotBear) and lastNotBear <= 9

bullSignal = ta.crossover(trendStrengthScore, trendThreshold) and bullRecentCross
bearSignal = ta.crossunder(trendStrengthScore, -trendThreshold) and bearRecentCross

strongBullSignal = ta.crossover(trendStrengthScore, strongThreshold) and bullRecentCross
strongBearSignal = ta.crossunder(trendStrengthScore, -strongThreshold) and bearRecentCross


// ============================================================
// 30. 信号
// ============================================================

plotshape(
     bullSignal,
     title="多头信号",
     style=shape.triangleup,
     location=location.belowbar,
     size=size.tiny,
     color=color.green,
     text="T+"
)

plotshape(
     bearSignal,
     title="空头信号",
     style=shape.triangledown,
     location=location.abovebar,
     size=size.tiny,
     color=color.red,
     text="T-"
)


// ============================================================
// 31. Alerts
// ============================================================

alertcondition(
     bullSignal,
     title="趋势强度看多",
     message="趋势强度分数上穿看多阈值。"
)

alertcondition(
     bearSignal,
     title="趋势强度看空",
     message="趋势强度分数下穿看空阈值。"
)

alertcondition(
     strongBullSignal,
     title="强多头趋势",
     message="趋势强度分数进入强多头区域。"
)

alertcondition(
     strongBearSignal,
     title="强空头趋势",
     message="趋势强度分数进入强空头区域。"
)
'''

with open(r'c:\Users\baby\Desktop\LimeFinance\TradingView\指标\ema tss v3.2.txt', 'w', encoding='utf-8') as f:
    f.write(content)

print('done')
print('size:', len(content))
