param(
    [string]$Config = (Join-Path $PSScriptRoot "config.example.json"),
    [string[]]$Symbol
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$apiKey = Read-Host "Binance API key"
if ([string]::IsNullOrWhiteSpace($apiKey)) {
    throw "API key 不能为空"
}

$secretSecure = Read-Host "Binance API secret" -AsSecureString
$secretPtr = [IntPtr]::Zero
$previousKey = $env:BINANCE_API_KEY
$previousSecret = $env:BINANCE_API_SECRET

try {
    $secretPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secretSecure)
    $env:BINANCE_API_KEY = $apiKey.Trim()
    $env:BINANCE_API_SECRET = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretPtr)

    $arguments = @(
        "-m", "binance_bot",
        "--config", $Config,
        "--private-readonly",
        "--preflight"
    )
    foreach ($item in $Symbol) {
        if (-not [string]::IsNullOrWhiteSpace($item)) {
            $arguments += @("--symbol", $item)
        }
    }

    python @arguments
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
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
}
