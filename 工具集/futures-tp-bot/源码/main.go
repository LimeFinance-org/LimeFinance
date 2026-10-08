package main

import (
	"log"
	"path/filepath"
)

// buildTime 由编译时 -ldflags -X 注入
var buildTime = "dev"

func main() {
	log.SetFlags(log.LstdFlags)
	cfg := LoadConfig()
	app := NewApp(cfg)
	log.SetOutput(appLogWriter{app: app})

	if cfg.APIKey == "" || cfg.APISecret == "" {
		app.logf("[GUI] ⚠ API Key/Secret 未配置；持仓保护暂不可启动")
	}
	if cfg.TgBotToken == "" {
		app.logf("[GUI] Telegram 未配置；针推送仍可运行，但只记录本地日志")
	}
	app.logf("[GUI] 币安合约助手已启动，构建: %s", buildTime)
	app.logf("[GUI] 配置文件：%s；减仓模式=%s，回补方式=%s，区间=%.2f%%，档数=%d", filepath.Join(exeDir(), "config.json"), cfg.ProtectionMode, manualGridReplenishName(cfg), cfg.ManualGridRangePct, cfg.ManualGridLevels)

	if err := RunGUI(app); err != nil {
		app.logf("[GUI] 启动界面失败: %v", err)
		showGUIStartupError(err)
	}
}
