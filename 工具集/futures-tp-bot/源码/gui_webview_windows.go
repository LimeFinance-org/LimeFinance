//go:build windows

package main

import (
	"embed"
	"fmt"
	"path/filepath"
	"syscall"
	"unsafe"

	webview "github.com/jchv/go-webview2"
)

//go:embed ui.html
var uiHTML embed.FS

// RunGUI 使用 WebView2 作为桌面渲染层：没有监听端口，页面只存在于当前 exe 内。
func RunGUI(app *App) error {
	setPerMonitorDPIAware()
	windowWidth, windowHeight := initialWindowSize()
	w := webview.NewWithOptions(webview.WebViewOptions{
		Debug:    false,
		DataPath: filepath.Join(exeDir(), "webview-data"),
		WindowOptions: webview.WindowOptions{
			Title:  "LimeFinance · 币安合约助手",
			Width:  windowWidth,
			Height: windowHeight,
			Center: true,
		},
	})
	if w == nil {
		return fmt.Errorf("无法创建 WebView2 窗口，请确认 Windows 已安装 Microsoft Edge WebView2 Runtime")
	}
	// 默认尺寸适合普通桌面，同时保留原生窗口的拖拽缩放能力。
	// 页面本身还有响应式布局，缩到较窄时会自动切换为单列。
	w.SetSize(920, 620, webview.HintMin)

	bind := func(name string, fn interface{}) error {
		if err := w.Bind(name, fn); err != nil {
			w.Destroy()
			return fmt.Errorf("绑定 GUI 操作 %s 失败: %w", name, err)
		}
		return nil
	}
	if err := bind("getState", func() (StateResp, error) { return app.State(), nil }); err != nil {
		return err
	}
	if err := bind("startRT", func() error { return app.StartRT() }); err != nil {
		return err
	}
	if err := bind("stopRT", func() error { app.StopRT(); return nil }); err != nil {
		return err
	}
	if err := bind("startTS", func() error { return app.StartTS() }); err != nil {
		return err
	}
	if err := bind("stopTS", func() error { app.StopTS(); return nil }); err != nil {
		return err
	}
	if err := bind("startND", func() error { return app.StartND() }); err != nil {
		return err
	}
	if err := bind("stopND", func() error { app.StopND(); return nil }); err != nil {
		return err
	}
	if err := bind("startGrid", func() error { return app.StartGrid() }); err != nil {
		return err
	}
	if err := bind("stopGrid", func() error { app.StopGrid(); return nil }); err != nil {
		return err
	}
	if err := bind("stopAll", func() error {
		app.StopRT()
		app.StopND()
		app.StopGrid()
		return nil
	}); err != nil {
		return err
	}
	if err := bind("toggleRT", func(symbol string, enabled bool) error {
		return app.RTToggle(symbol, enabled)
	}); err != nil {
		return err
	}
	if err := bind("saveConfig", func(cfg PublicCfg) error { return app.ApplyCfg(cfg) }); err != nil {
		return err
	}
	if err := bind("saveCredentials", func(credentials CredentialsInput) error {
		return app.SetCredentials(credentials)
	}); err != nil {
		return err
	}
	if err := bind("getTelegramCredentials", func() TelegramCredentials {
		return app.GetTelegramCredentials()
	}); err != nil {
		return err
	}
	if err := bind("runGridBacktest", func(input GridBacktestInput) (*GridBacktestResult, error) {
		return app.RunGridBacktest(input)
	}); err != nil {
		return err
	}

	data, err := uiHTML.ReadFile("ui.html")
	if err != nil {
		w.Destroy()
		return err
	}
	w.SetHtml(string(data))
	w.Run()
	w.Destroy()
	return nil
}

// showGUIStartupError 避免 windowsgui 子系统下启动失败时只表现为闪退。
// 具体底层错误已经由 appLogWriter 写入 logs/app-YYYY-MM-DD.log。
func showGUIStartupError(err error) {
	message := fmt.Sprintf("程序界面启动失败。\n\n请确认已安装 WebView2 Runtime x64，且成品目录具有写入权限。\n\n详细错误：\n%v", err)
	user32 := syscall.NewLazyDLL("user32.dll")
	messageBox := user32.NewProc("MessageBoxW")
	if err := messageBox.Find(); err != nil {
		return
	}
	text, textErr := syscall.UTF16PtrFromString(message)
	title, titleErr := syscall.UTF16PtrFromString("LimeFinance 启动失败")
	if textErr != nil || titleErr != nil {
		return
	}
	const mbIconError = 0x10
	_, _, _ = messageBox.Call(
		0,
		uintptr(unsafe.Pointer(text)),
		uintptr(unsafe.Pointer(title)),
		mbIconError,
	)
}

// initialWindowSize 按当前主屏工作区计算启动尺寸，避免固定像素在高分辨率
// 屏幕上显得过小，同时限制上下界以兼容普通笔记本和小显示器。
func initialWindowSize() (uint, uint) {
	width, height := 1440, 900
	user32 := syscall.NewLazyDLL("user32.dll")
	getSystemMetrics := user32.NewProc("GetSystemMetrics")
	if err := getSystemMetrics.Find(); err == nil {
		if v, _, _ := getSystemMetrics.Call(smCxWorkArea); v > 0 {
			width = int(v) * 82 / 100
		}
		if v, _, _ := getSystemMetrics.Call(smCyWorkArea); v > 0 {
			height = int(v) * 78 / 100
		}
	}

	if width < 1180 {
		width = 1180
	} else if width > 1800 {
		width = 1800
	}
	if height < 780 {
		height = 780
	} else if height > 1100 {
		height = 1100
	}
	return uint(width), uint(height)
}

const (
	smCxWorkArea = 59 // SM_CXWORKAREA
	smCyWorkArea = 60 // SM_CYWORKAREA
)

// setPerMonitorDPIAware 防止 Windows 在 125%/150% 缩放下把整个 WebView2
// 当作低分辨率位图放大，导致文字和持仓价格发糊。
func setPerMonitorDPIAware() {
	user32 := syscall.NewLazyDLL("user32.dll")
	if p := user32.NewProc("SetProcessDpiAwarenessContext"); p != nil {
		if err := p.Find(); err == nil {
			// DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)(-4)
			_, _, _ = p.Call(^uintptr(3))
			return
		}
	}
	if p := user32.NewProc("SetProcessDPIAware"); p != nil {
		if err := p.Find(); err == nil {
			_, _, _ = p.Call()
		}
	}
}
