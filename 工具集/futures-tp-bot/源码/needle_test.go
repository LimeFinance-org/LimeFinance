package main

import "testing"

func TestNeedleBTCETHUsesIndependentWindowAndThreshold(t *testing.T) {
	cfg := DefaultConfig()
	cfg.NeedleAlertPct = 10
	cfg.NeedleImpulseLookback = 10
	cfg.NeedleBTCETHAlertPct = 4
	cfg.NeedleBTCETHWindowMin = 3
	e := NewNeedleEngine(nil, cfg, nil, nil)

	if pct, minutes := e.needleImpulseParams("BTCUSDT"); pct != 4 || minutes != 3 {
		t.Fatalf("BTC parameters = %.2f%%/%d minutes, want 4%%/3 minutes", pct, minutes)
	}
	if pct, minutes := e.needleImpulseParams("ETHUSDT"); pct != 4 || minutes != 3 {
		t.Fatalf("ETH parameters = %.2f%%/%d minutes, want 4%%/3 minutes", pct, minutes)
	}
	if pct, minutes := e.needleImpulseParams("LSKUSDT"); pct != 10 || minutes != 10 {
		t.Fatalf("generic parameters = %.2f%%/%d minutes, want 10%%/10 minutes", pct, minutes)
	}
}

func TestNeedleBTCETHCandidateUsesThreeMinuteWindow(t *testing.T) {
	cfg := DefaultConfig()
	cfg.NeedleAlertPct = 10
	cfg.NeedleImpulseLookback = 10
	cfg.NeedleBTCETHAlertPct = 4
	cfg.NeedleBTCETHWindowMin = 3
	e := NewNeedleEngine(nil, cfg, nil, nil)
	klines := []Kline{
		{Open: 100, High: 100.5, Low: 99.9, Close: 100.2, QuoteVol: 100},
		{Open: 100.2, High: 101, Low: 100.1, Close: 100.5, QuoteVol: 100},
		{Open: 100.5, High: 104, Low: 100, Close: 102, QuoteVol: 300},
	}

	if candidate := e.detectReversalCandidateFor("BTCUSDT", klines); candidate == nil || candidate.SpikeDir != "up" || candidate.ImpulsePct < 4 {
		t.Fatalf("BTC/ETH-specific 3-minute candidate was not detected: %+v", candidate)
	}
	if candidate := e.detectReversalCandidateFor("LSKUSDT", klines); candidate != nil {
		t.Fatalf("generic 10-minute detector should not use the BTC/ETH 3-minute window: %+v", candidate)
	}

	cfg.NeedleBTCETHAlertPct = 3
	cfg.NeedleBTCETHWindowMin = 1
	if candidate := e.detectReversalCandidateFor("BTCUSDT", klines); candidate == nil || candidate.ImpulsePct < 3 {
		t.Fatalf("BTC/ETH one-minute candidate was not detected with the prior-volume baseline: %+v", candidate)
	}
}
