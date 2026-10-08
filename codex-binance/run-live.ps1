param(
    [string]$Config = (Join-Path $PSScriptRoot "config.live.local.json"),
    [switch]$Once,
    [switch]$Preflight,
    [switch]$ConfirmLive,
    [string[]]$Symbol
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

if (-not $ConfirmLive) {
    throw "要启动主网变更路径，必须显式传入 -ConfirmLive；只读检查请使用 private-preflight.ps1"
}

if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    throw "找不到配置文件: $Config；请从 config.example.json 复制一份本地配置，并只修改 dryRun/allowLiveTrading"
}

$apiKey = Read-Host "Binance API key"
if ([string]::IsNullOrWhiteSpace($apiKey)) {
    throw "API key 不能为空"
}

$secretSecure = Read-Host "Binance API secret" -AsSecureString
$secretPtr = [IntPtr]::Zero
$previousKey = $env:BINANCE_API_KEY
$previousSecret = $env:BINANCE_API_SECRET
$previousConfirm = $env:LIME_BINANCE_LIVE_CONFIRM
$exitCode = 1

try {
    $secretPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secretSecure)
    $env:BINANCE_API_KEY = $apiKey.Trim()
    $env:BINANCE_API_SECRET = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretPtr)
    $env:LIME_BINANCE_LIVE_CONFIRM = "I_UNDERSTAND_LIVE_TRADING"

    $arguments = @("-m", "binance_bot", "--config", $Config)
    if ($Once) { $arguments += "--once" }
    if ($Preflight) { $arguments += "--preflight" }
    foreach ($item in $Symbol) {
        if (-not [string]::IsNullOrWhiteSpace($item)) {
            $arguments += @("--symbol", $item)
        }
    }

    python @arguments
    $exitCode = $LASTEXITCODE
}
finally {
    if ($secretPtr -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($secretPtr)
    }

    if ($null -eq $previousKey) {
        Remove-Item Env:BINANCE_API_KEY -ErrorAction SilentlyContinue
    } else {
        $env:BINANCE_API_KEY = $previousKey
    }
    if ($null -eq $previousSecret) {
        Remove-Item Env:BINANCE_API_SECRET -ErrorAction SilentlyContinue
    } else {
        $env:BINANCE_API_SECRET = $previousSecret
    }
    if ($null -eq $previousConfirm) {
        Remove-Item Env:LIME_BINANCE_LIVE_CONFIRM -ErrorAction SilentlyContinue
    } else {
        $env:LIME_BINANCE_LIVE_CONFIRM = $previousConfirm
    }
}

exit $exitCode
