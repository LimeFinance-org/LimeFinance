package main

import "testing"

func TestNormalizeConfigKeepsStrategyDefaultsValid(t *testing.T) {
	cfg := DefaultConfig()
	if cfg.ProtectionMode != "grid" || cfg.ManualGridReplenishMode != manualGridReplenishHedge || !cfg.ManualGridReplenish || cfg.Activation != 3 || cfg.Callback != 0.5 || cfg.ManualGridRangePct != 5 || cfg.ManualGridLevels != 10 {
		t.Fatalf("unexpected manual grid defaults: mode=%q range=%v levels=%d", cfg.ProtectionMode, cfg.ManualGridRangePct, cfg.ManualGridLevels)
	}
	cfg.Callback = 0.56
	cfg.BTCETHCallback = 0.04
	cfg.NeedleConfirmationBars = 0
	cfg.NeedleTrendEmaFast = 100
	cfg.NeedleTrendEmaSlow = 0
	normalizeConfig(cfg)

	if cfg.Callback != 0.6 {
		t.Fatalf("callback was not rounded: got %v", cfg.Callback)
	}
	if cfg.BTCETHCallback != 0.1 {
		t.Fatalf("BTC/ETH callback was not clamped: got %v", cfg.BTCETHCallback)
	}
	if cfg.NeedleConfirmationBars != 2 || cfg.NeedleTrendEmaFast != 9 || cfg.NeedleTrendEmaSlow != 21 {
		t.Fatalf("invalid strategy values were not normalized: %+v", cfg)
	}
}

func TestNormalizeManualGridLevelsByMinimumSpacing(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridRangePct = 1
	cfg.ManualGridLevels = 50
	normalizeConfig(cfg)
	if cfg.ManualGridLevels != 3 {
		t.Fatalf("1%% range should allow at most 3 levels at 0.3%% spacing, got %d", cfg.ManualGridLevels)
	}

	cfg.ManualGridRangePct = 5
	cfg.ManualGridLevels = 50
	normalizeConfig(cfg)
	if cfg.ManualGridLevels != 16 {
		t.Fatalf("5%% range should allow at most 16 levels at 0.3%% spacing, got %d", cfg.ManualGridLevels)
	}

	cfg.ManualGridRangePct = 0.2
	cfg.ManualGridLevels = 50
	normalizeConfig(cfg)
	if cfg.ManualGridRangePct != manualGridMinSpacingPct || cfg.ManualGridLevels != 1 {
		t.Fatalf("sub-minimum range should normalize to one level at 0.3%%, got range=%.2f levels=%d", cfg.ManualGridRangePct, cfg.ManualGridLevels)
	}
}

func TestNormalizeManualGridReplenishModes(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ManualGridReplenish = true
	cfg.ManualGridReplenishMode = ""
	normalizeConfig(cfg)
	if cfg.ManualGridReplenishMode != manualGridReplenishSame || !cfg.ManualGridReplenish {
		t.Fatalf("legacy replenish=true should map to same-price mode, got mode=%q enabled=%v", cfg.ManualGridReplenishMode, cfg.ManualGridReplenish)
	}

	cfg.ManualGridReplenish = false
	cfg.ManualGridReplenishMode = manualGridReplenishStep
	normalizeConfig(cfg)
	if cfg.ManualGridReplenishMode != manualGridReplenishStep || !cfg.ManualGridReplenish {
		t.Fatalf("step replenish mode should remain enabled, got mode=%q enabled=%v", cfg.ManualGridReplenishMode, cfg.ManualGridReplenish)
	}

	cfg.ManualGridReplenishMode = manualGridReplenishHedge
	normalizeConfig(cfg)
	if cfg.ManualGridReplenishMode != manualGridReplenishHedge || !cfg.ManualGridReplenish {
		t.Fatalf("hedge replenish mode should remain enabled, got mode=%q enabled=%v", cfg.ManualGridReplenishMode, cfg.ManualGridReplenish)
	}

	cfg.ManualGridReplenish = true
	cfg.ManualGridReplenishMode = manualGridReplenishNone
	normalizeConfig(cfg)
	if cfg.ManualGridReplenishMode != manualGridReplenishNone || cfg.ManualGridReplenish {
		t.Fatalf("explicit none mode should disable replenish, got mode=%q enabled=%v", cfg.ManualGridReplenishMode, cfg.ManualGridReplenish)
	}
}

func TestNormalizeAcceptsBidirectionalManualMode(t *testing.T) {
	cfg := DefaultConfig()
	cfg.ProtectionMode = "hedge"
	normalizeConfig(cfg)
	if cfg.ProtectionMode != "hedge" {
		t.Fatalf("bidirectional manual mode should be preserved, got %q", cfg.ProtectionMode)
	}
	if cfg.ManualGridReplenishMode != manualGridReplenishHedge || !cfg.ManualGridReplenish {
		t.Fatalf("legacy hedge protection mode should map to hedge replenish mode, got mode=%q enabled=%v", cfg.ManualGridReplenishMode, cfg.ManualGridReplenish)
	}
	if cfg.ManualGridRangePct != 5 || cfg.ManualGridLevels != 10 {
		t.Fatalf("bidirectional mode should use 5%%/10 defaults, got %.2f%%/%d", cfg.ManualGridRangePct, cfg.ManualGridLevels)
	}
}

func TestNormalizeConfigAllowsZeroStopLossToDisableIt(t *testing.T) {
	cfg := DefaultConfig()
	cfg.TSStopLoss = 0
	cfg.BTCETHStopLoss = 0
	normalizeConfig(cfg)
	if cfg.TSStopLoss != 0 || cfg.BTCETHStopLoss != 0 {
		t.Fatalf("zero stop loss should remain disabled, got %.2f/%.2f", cfg.TSStopLoss, cfg.BTCETHStopLoss)
	}
}

func TestNormalizeNeedleBTCETHOverrides(t *testing.T) {
	cfg := DefaultConfig()
	if cfg.NeedleBTCETHAlertPct != 1 || cfg.NeedleBTCETHWindowMin != 3 {
		t.Fatalf("unexpected BTC/ETH needle defaults: %.2f%%/%d minutes", cfg.NeedleBTCETHAlertPct, cfg.NeedleBTCETHWindowMin)
	}

	cfg.NeedleAlertPct = 6
	cfg.NeedleBTCETHAlertPct = 0 // old config without the new field uses the BTC/ETH default
	cfg.NeedleBTCETHWindowMin = 0
	normalizeConfig(cfg)
	if cfg.NeedleBTCETHAlertPct != 1 || cfg.NeedleBTCETHWindowMin != 3 {
		t.Fatalf("missing BTC/ETH override was not normalized: %.2f%%/%d minutes", cfg.NeedleBTCETHAlertPct, cfg.NeedleBTCETHWindowMin)
	}

	cfg.NeedleBTCETHAlertPct = 60
	cfg.NeedleBTCETHWindowMin = 1000
	normalizeConfig(cfg)
	if cfg.NeedleBTCETHAlertPct != 1 || cfg.NeedleBTCETHWindowMin != 3 {
		t.Fatalf("invalid BTC/ETH override was not normalized: %.2f%%/%d minutes", cfg.NeedleBTCETHAlertPct, cfg.NeedleBTCETHWindowMin)
	}
}

func TestNormalizeGridUsesSixPreferredAndTenHardAggregateChecks(t *testing.T) {
	cfg := DefaultConfig()
	if !cfg.GridRequireProfitByPreferred {
		t.Fatal("grid should require profit by the preferred aggregate fill boundary by default")
	}
	if cfg.GridUnprofitableExitMode != "protect" {
		t.Fatalf("grid should default to protective exits, got %q", cfg.GridUnprofitableExitMode)
	}
	if cfg.GridPreferredFills != 6 || cfg.GridMaxFills != 10 || cfg.GridMaxSideRatio != 6 || cfg.GridSpacingPct != 1.5 || cfg.GridRebalanceFraction != 0.5 || cfg.GridEconomicMinEdgePct != 0.05 || cfg.GridInitialFillTimeoutSecs != 15 || cfg.GridLossCooldownSecs != 600 || !cfg.GridLossRearmRequired || cfg.GridLossRearmBars != 10 || cfg.GridEntryMinPathPct != 1.2 || cfg.GridEntryMaxPathPct != 0 || cfg.GridEntryEdgeMinPct != 0 || cfg.GridEntryMinTurns != 0 || !cfg.GridSafetyRequirePositiveRounds || cfg.GridBacktestMaxRebalancesPerBar != 1 || cfg.GridWalkForwardWindows != 4 || cfg.GridWalkForwardMinPositive != 3 || cfg.GridWalkForwardMinCycles != 3 || cfg.GridSafetyMinWinRatePct != 80 || cfg.GridSafetyMinChecks != 20 || cfg.GridPositionCheckSecs != 2 {
		t.Fatalf("unexpected grid defaults: preferred=%d max=%d ratio=%.1f spacing=%.2f fraction=%.2f lossCooldown=%d lossRearm=%v/%d path=%.1f/%.1f edge=%.1f turns=%d maxRebalances=%d walk=%d/%d/%d safety=%.1f checks=%d positionCheck=%d", cfg.GridPreferredFills, cfg.GridMaxFills, cfg.GridMaxSideRatio, cfg.GridSpacingPct, cfg.GridRebalanceFraction, cfg.GridLossCooldownSecs, cfg.GridLossRearmRequired, cfg.GridLossRearmBars, cfg.GridEntryMinPathPct, cfg.GridEntryMaxPathPct, cfg.GridEntryEdgeMinPct, cfg.GridEntryMinTurns, cfg.GridBacktestMaxRebalancesPerBar, cfg.GridWalkForwardWindows, cfg.GridWalkForwardMinPositive, cfg.GridWalkForwardMinCycles, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks, cfg.GridPositionCheckSecs)
	}
	cfg.GridMaxFills = 10
	cfg.GridPreferredFills = 6
	cfg.GridAddMode = "trend"
	cfg.GridSpacingPct = 0.31
	cfg.GridEntryEfficiency = 0.8
	cfg.GridSpacingCandidates = []float64{0.2, 0.4, 0.4}
	cfg.GridBacktestKeep = 0
	cfg.GridWalkForwardWindows = 9
	cfg.GridWalkForwardMinPositive = 9
	cfg.GridWalkForwardMinCycles = 0
	cfg.GridSafetyMinWinRatePct = 101
	cfg.GridSafetyMinChecks = 4
	cfg.GridMaxSideRatio = 0
	cfg.GridEntryMinTurns = 101
	cfg.GridEntryMinTurnCandidates = []int{-1, 1, 1}
	cfg.GridPositionCheckSecs = 61
	cfg.GridInitialFillTimeoutSecs = 1
	cfg.GridLossRearmBars = 0
	cfg.GridBacktestMaxRebalancesPerBar = 0
	cfg.GridRebalanceFraction = 0.5
	normalizeConfig(cfg)
	if cfg.GridMaxFills != 10 || cfg.GridMaxSideRatio != 6 || cfg.GridAddMode != "trend" || cfg.GridSpacingPct != 0.31 || cfg.GridEntryEfficiency != 0.8 || cfg.GridRebalanceFraction != 0.5 {
		t.Fatalf("valid grid values were not preserved: %+v", cfg)
	}
	if len(cfg.GridSpacingCandidates) != 1 || cfg.GridSpacingCandidates[0] != 0.4 || len(cfg.GridEntryMaxPathCandidates) == 0 || len(cfg.GridEntryEdgeMinCandidates) == 0 || len(cfg.GridEntryEdgeCandidates) != 3 || cfg.GridEntryMinTurns != 0 || len(cfg.GridEntryMinTurnCandidates) != 1 || cfg.GridEntryMinTurnCandidates[0] != 1 || cfg.GridBacktestKeep != 32 || cfg.GridBacktestMaxRebalancesPerBar != 1 || cfg.GridWalkForwardWindows != 4 || cfg.GridWalkForwardMinPositive != 3 || cfg.GridWalkForwardMinCycles != 3 || cfg.GridSafetyMinWinRatePct != 80 || cfg.GridSafetyMinChecks != 20 || cfg.GridPositionCheckSecs != 2 || cfg.GridInitialFillTimeoutSecs != 15 || cfg.GridLossRearmBars != 10 {
		t.Fatalf("grid backtest candidates were not normalized: spacing=%v maxPath=%v edgeMin=%v keep=%d maxRebalances=%d walk=%d/%d/%d safety=%.1f checks=%d positionCheck=%d lossRearmBars=%d", cfg.GridSpacingCandidates, cfg.GridEntryMaxPathCandidates, cfg.GridEntryEdgeMinCandidates, cfg.GridBacktestKeep, cfg.GridBacktestMaxRebalancesPerBar, cfg.GridWalkForwardWindows, cfg.GridWalkForwardMinPositive, cfg.GridWalkForwardMinCycles, cfg.GridSafetyMinWinRatePct, cfg.GridSafetyMinChecks, cfg.GridPositionCheckSecs, cfg.GridLossRearmBars)
	}
	cfg.GridMaxFills = 11
	cfg.GridPreferredFills = 11
	cfg.GridAddMode = "unknown"
	cfg.GridSpacingPct = 0.2
	normalizeConfig(cfg)
	if cfg.GridMaxFills != 10 || cfg.GridPreferredFills != 6 || cfg.GridAddMode != "auto" || cfg.GridSpacingPct != 1.5 {
		t.Fatalf("invalid grid values were not normalized: %+v", cfg)
	}
	cfg.GridUnprofitableExitMode = "hold"
	normalizeConfig(cfg)
	if cfg.GridUnprofitableExitMode != "wait_profit" {
		t.Fatalf("wait-profit alias was not normalized: got %q", cfg.GridUnprofitableExitMode)
	}
}

func TestResolveSignalOutcomeUsesSignalSnapshot(t *testing.T) {
	sig := &NeedlePending{
		Symbol:       "BTCUSDT",
		Side:         "long",
		SignalTime:   1000,
		ExtremePrice: 100,
		TargetPct:    5,
		HorizonMin:   4,
		BreakInvPct:  0.3,
	}
	klines := []Kline{
		{OpenTime: 2000, CloseTime: 3000, Open: 100, High: 106, Low: 100.1, Close: 104},
	}
	out := resolveSignalOutcome(sig, klines, 1000+4*60_000)
	if out == nil || out.outcome != "target" || out.strictWin != 1 || out.eventualTarget != 1 {
		t.Fatalf("unexpected outcome: %+v", out)
	}
}
