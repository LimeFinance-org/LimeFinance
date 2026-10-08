@echo off
chcp 65001 >nul
setlocal
rem Standalone Windows amd64 build. Go 1.20.x is required for Server 2012.
set SOURCE_DIR=%~dp0
set OUT_DIR=%~dp0..\成品
if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"
set GO_CMD=go
for /f "delims=" %%G in ('go env GOPATH') do set GO_PATH=%%G
if exist "%GO_PATH%\bin\go1.20.14.exe" set GO_CMD=%GO_PATH%\bin\go1.20.14.exe
set CGO_ENABLED=0
set GOOS=windows
set GOARCH=amd64
"%GO_CMD%" build -buildvcs=false -trimpath -ldflags "-H=windowsgui -s -w -X main.buildTime=release-server2012-dynamic-grid-cancel-safe" -o "%OUT_DIR%\futures-tp-bot.exe" "%SOURCE_DIR%."
if errorlevel 1 goto failed
echo BUILD OK: %OUT_DIR%\futures-tp-bot.exe
echo Target machine does not need Go. WebView2 Runtime is still required.
exit /b 0
:failed
echo BUILD FAILED. Close %OUT_DIR%\futures-tp-bot.exe and try again.
exit /b 1
