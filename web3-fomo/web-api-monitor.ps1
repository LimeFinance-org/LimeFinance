[CmdletBinding()]
param(
    [string]$ConfigPath = "",
    [string]$HarPath = "",
    [switch]$Once
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot "web-monitor.config.json"
}

$ConfigPath = [IO.Path]::GetFullPath($ConfigPath)
if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    throw "找不到配置文件：$ConfigPath。请复制 web-monitor.config.example.json 为 web-monitor.config.json，并填写 access_token 与 refresh_token。"
}

$script:Config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
$script:ConfigDirectory = Split-Path -Parent $ConfigPath
$script:BaseUrl = "https://prod-api.fomo.family"
$script:PrivyBaseUrl = "https://auth.privy.io"

# These are public web-app identifiers read from the current FOMO web bundle.
# They are not user credentials.
$script:PrivyAppId = "cm6h485o300n3zj9yl6vpedq7"
$script:PrivyClientId = "client-WY5gFSayQjxnQhG4rP6SnwPAyPZWZpNRhJ6b9rzMnYwqH"
$script:PrivyClientHeader = "react-auth:3.34.0"
$script:UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
$script:SupportedChains = "1,56,143,4663,8453,1399811149"

function Get-ConfigValue {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [string]$Default = ""
    )

    $property = $script:Config.PSObject.Properties[$Name]
    if ($null -ne $property -and $null -ne $property.Value) {
        return [string]$property.Value
    }
    return $Default
}

function Normalize-AccessToken {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return "" }
    $text = $Value.Trim()
    if ($text -match "^(?i)Bearer\s+") {
        return ($text -replace "^(?i)Bearer\s+", "").Trim()
    }
    return $text
}

function Get-HarCredentials {
    param([Parameter(Mandatory = $true)][string]$Path)

    $har = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    $accessToken = ""
    $refreshToken = ""

    foreach ($entry in @($har.log.entries | Sort-Object startedDate)) {
        if ($null -eq $entry.request) { continue }
        $url = [string]$entry.request.url
        $requestHeaders = @{}
        foreach ($header in @($entry.request.headers)) {
            if ($null -ne $header.name -and $null -ne $header.value) {
                $requestHeaders[[string]$header.name.ToLowerInvariant()] = [string]$header.value
            }
        }

        if ($url -match "prod-api\.fomo\.family") {
            if ($requestHeaders.ContainsKey("authorization")) {
                $candidate = Normalize-AccessToken $requestHeaders["authorization"]
                if (-not [string]::IsNullOrWhiteSpace($candidate)) {
                    $accessToken = $candidate
                }
            }
        }

        if ($url -match "auth\.privy\.io/api/v1/sessions" -and [string]$entry.request.method -eq "POST") {
            $jsonTexts = @()
            if ($null -ne $entry.request.postData -and $entry.request.postData.text) {
                $jsonTexts += [string]$entry.request.postData.text
            }
            if ($null -ne $entry.response.content -and $entry.response.content.text) {
                $jsonTexts += [string]$entry.response.content.text
            }
            foreach ($text in $jsonTexts) {
                try {
                    $object = $text | ConvertFrom-Json
                    if ([string]::IsNullOrWhiteSpace($refreshToken) -and $object.refresh_token) {
                        $refreshToken = [string]$object.refresh_token
                    }
                } catch { }
            }
            if ([string]::IsNullOrWhiteSpace($accessToken) -and $requestHeaders.ContainsKey("authorization")) {
                $accessToken = Normalize-AccessToken $requestHeaders["authorization"]
            }
        }
    }

    return [pscustomobject]@{
        accessToken = $accessToken
        refreshToken = $refreshToken
    }
}

$configHarPath = Get-ConfigValue -Name "har_path"
$script:HarPath = if (-not [string]::IsNullOrWhiteSpace($HarPath)) { $HarPath } else { $configHarPath }
if (-not [string]::IsNullOrWhiteSpace($script:HarPath) -and -not [IO.Path]::IsPathRooted($script:HarPath)) {
    $script:HarPath = Join-Path $script:ConfigDirectory $script:HarPath
}

$harCredentials = $null
if (-not [string]::IsNullOrWhiteSpace($script:HarPath)) {
    if (-not (Test-Path -LiteralPath $script:HarPath -PathType Leaf)) {
        throw "HAR 文件不存在：$($script:HarPath)"
    }
    $harCredentials = Get-HarCredentials -Path $script:HarPath
}

$script:Handle = Get-ConfigValue -Name "handle" -Default "unipcs"
$script:SeedAccessToken = Normalize-AccessToken (Get-ConfigValue -Name "access_token")
$script:RefreshToken = Get-ConfigValue -Name "refresh_token"
if ($null -ne $harCredentials) {
    if ([string]::IsNullOrWhiteSpace($script:SeedAccessToken)) {
        $script:SeedAccessToken = Normalize-AccessToken $harCredentials.accessToken
    }
    if ([string]::IsNullOrWhiteSpace($script:RefreshToken)) {
        $script:RefreshToken = [string]$harCredentials.refreshToken
    }
}
$pollText = Get-ConfigValue -Name "poll_seconds" -Default "3"
$durationText = Get-ConfigValue -Name "duration_hours" -Default "2"
$logPathText = Get-ConfigValue -Name "log_path" -Default "web-api-monitor.log"

if ([string]::IsNullOrWhiteSpace($script:RefreshToken)) {
    throw "没有找到 refresh_token。请把包含网页 API 与 Privy sessions 请求的 HAR 路径填入 har_path，或填写 refresh_token。"
}
if ([string]::IsNullOrWhiteSpace($script:SeedAccessToken)) {
    throw "没有找到当前 access_token。请使用同一份新 HAR，或填写尚未过期的网页 Bearer。"
}

$script:PollSeconds = 3
try { $script:PollSeconds = [Math]::Max(1, [Math]::Min(60, [int]$pollText)) } catch { }

$script:DurationSeconds = 7200
try { $script:DurationSeconds = [Math]::Max(0, [int]([double]$durationText * 3600)) } catch { }
if ($Once) { $script:DurationSeconds = 0 }

$script:LogPath = if ([IO.Path]::IsPathRooted($logPathText)) {
    $logPathText
} else {
    Join-Path $script:ConfigDirectory $logPathText
}

function Get-BeijingNow {
    return [DateTimeOffset]::Now.ToOffset([TimeSpan]::FromHours(8))
}

function Write-MonitorLog {
    param(
        [Parameter(Mandatory = $true)][string]$Event,
        [object]$Data = $null
    )

    $line = (Get-BeijingNow).ToString("yyyy-MM-dd HH:mm:ss.fff") + " " + $Event
    if ($null -ne $Data) {
        $line += " " + ($Data | ConvertTo-Json -Compress -Depth 16)
    }

    Add-Content -LiteralPath $script:LogPath -Value $line -Encoding utf8
    Write-Host $line
}

function Invoke-CurlJson {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][hashtable]$Headers,
        [ValidateSet("GET", "POST")][string]$Method = "GET",
        [string]$Body = ""
    )

    $curlArgs = @(
        "-sS", "--compressed", "--ipv4", "--http1.1",
        "--retry", "2", "--retry-all-errors", "--retry-delay", "1",
        "--connect-timeout", "10", "--max-time", "30",
        "-X", $Method
    )

    foreach ($name in $Headers.Keys) {
        $curlArgs += @("-H", ("{0}: {1}" -f $name, [string]$Headers[$name]))
    }

    if (-not [string]::IsNullOrWhiteSpace($Body)) {
        $curlArgs += @("--data-raw", $Body)
    }

    $marker = "__FOMO_HTTP__"
    $writeOut = [Environment]::NewLine + $marker + ":%{http_code}"
    $curlArgs += @("-w", $writeOut, $Url)

    $raw = ((& curl.exe @curlArgs 2>&1) -join [Environment]::NewLine)
    $markerIndex = $raw.LastIndexOf($marker, [StringComparison]::Ordinal)
    if ($markerIndex -lt 0) {
        return [pscustomobject]@{
            Success = $false
            Http = 0
            Body = $raw
        }
    }

    $bodyText = $raw.Substring(0, $markerIndex).Trim()
    $meta = $raw.Substring($markerIndex + $marker.Length)
    $match = [regex]::Match($meta, ":(?<code>\d{3})")
    $httpCode = 0
    if ($match.Success) {
        $httpCode = [int]$match.Groups["code"].Value
    }

    return [pscustomobject]@{
        Success = ($httpCode -ge 200 -and $httpCode -lt 300)
        Http = $httpCode
        Body = $bodyText
    }
}

function Get-JwtExpiry {
    param([Parameter(Mandatory = $true)][string]$Jwt)

    try {
        $parts = $Jwt.Split(".")
        if ($parts.Count -ne 3) { return 0 }

        $payload = $parts[1].Replace("-", "+").Replace("_", "/")
        switch ($payload.Length % 4) {
            2 { $payload += "==" }
            3 { $payload += "=" }
        }

        $json = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($payload))
        $claims = $json | ConvertFrom-Json
        return [int64]$claims.exp
    } catch {
        return 0
    }
}

function Save-RotatedRefreshToken {
    param([Parameter(Mandatory = $true)][string]$Value)

    $property = $script:Config.PSObject.Properties["refresh_token"]
    if ($null -eq $property) {
        $script:Config | Add-Member -NotePropertyName "refresh_token" -NotePropertyValue $Value
    } else {
        $property.Value = $Value
    }

    $tempPath = $ConfigPath + ".tmp"
    $script:Config | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $tempPath -Encoding utf8
    Move-Item -LiteralPath $tempPath -Destination $ConfigPath -Force
}

$script:AccessToken = $script:SeedAccessToken
$script:RefreshDueAt = [DateTimeOffset]::MinValue

function Refresh-AccessToken {
    if ([string]::IsNullOrWhiteSpace($script:RefreshToken)) {
        throw "没有可用的 refresh_token"
    }

    $headers = @{
        "content-type" = "application/json"
        "accept" = "application/json"
        "origin" = "https://fomo.family"
        "referer" = "https://fomo.family/"
        "privy-app-id" = $script:PrivyAppId
        "privy-client-id" = $script:PrivyClientId
        "privy-client" = $script:PrivyClientHeader
        "privy-ca-id" = ([Guid]::NewGuid().ToString())
        "authorization" = "Bearer " + $script:AccessToken
    }
    $payload = @{ refresh_token = $script:RefreshToken } | ConvertTo-Json -Compress
    $response = Invoke-CurlJson -Url ($script:PrivyBaseUrl + "/api/v1/sessions") -Headers $headers -Method "POST" -Body $payload

    if (-not $response.Success) {
        $hint = ""
        try {
            $errorObject = $response.Body | ConvertFrom-Json
            if ($null -ne $errorObject.message) { $hint = [string]$errorObject.message }
            elseif ($null -ne $errorObject.error) { $hint = [string]$errorObject.error }
        } catch { }
        if ($hint.Length -gt 180) { $hint = $hint.Substring(0, 180) }
        throw ("Privy 续期失败，HTTP {0}{1}" -f $response.Http, $(if ($hint) { ": " + $hint } else { "" }))
    }

    $session = $response.Body | ConvertFrom-Json
    $newAccessToken = [string]$session.token
    if ([string]::IsNullOrWhiteSpace($newAccessToken)) {
        throw "Privy 续期响应没有 token"
    }

    $newRefreshToken = [string]$session.refresh_token
    if (-not [string]::IsNullOrWhiteSpace($newRefreshToken)) {
        $script:RefreshToken = $newRefreshToken
        Save-RotatedRefreshToken -Value $newRefreshToken
    }

    $script:AccessToken = $newAccessToken
    $expiry = Get-JwtExpiry -Jwt $script:AccessToken
    if ($expiry -gt 0) {
        $script:RefreshDueAt = [DateTimeOffset]::FromUnixTimeSeconds($expiry).AddMinutes(-5)
        $expiresText = [DateTimeOffset]::FromUnixTimeSeconds($expiry).ToOffset([TimeSpan]::FromHours(8)).ToString("yyyy-MM-dd HH:mm:ss")
    } else {
        $script:RefreshDueAt = [DateTimeOffset]::Now.AddMinutes(45)
        $expiresText = "未知"
    }

    Write-MonitorLog -Event "TOKEN_REFRESHED" -Data @{
        expiresAtBeijing = $expiresText
        refreshRotated = (-not [string]::IsNullOrWhiteSpace($newRefreshToken))
    }
}

function Ensure-AccessToken {
    if ([string]::IsNullOrWhiteSpace($script:AccessToken) -or [DateTimeOffset]::Now -ge $script:RefreshDueAt) {
        Refresh-AccessToken
    }
}

function Invoke-FomoGet {
    param([Parameter(Mandatory = $true)][string]$Path)

    Ensure-AccessToken
    $headers = @{
        "authorization" = "Bearer " + $script:AccessToken
        "x-supported-chains" = $script:SupportedChains
        "origin" = "https://fomo.family"
        "referer" = "https://fomo.family/"
        "accept" = "*/*"
        "user-agent" = $script:UserAgent
    }

    $response = Invoke-CurlJson -Url ($script:BaseUrl + $Path) -Headers $headers
    if ($response.Http -eq 401) {
        Write-MonitorLog -Event "ACCESS_TOKEN_REJECTED_REFRESHING"
        Refresh-AccessToken
        $headers["authorization"] = "Bearer " + $script:AccessToken
        $response = Invoke-CurlJson -Url ($script:BaseUrl + $Path) -Headers $headers
    }

    if (-not $response.Success) {
        throw ("FOMO API 请求失败，HTTP {0}，路径 {1}" -f $response.Http, $Path)
    }

    try {
        return $response.Body | ConvertFrom-Json
    } catch {
        throw ("FOMO API 返回不是 JSON，路径 {0}" -f $Path)
    }
}

function Get-ResponseObject {
    param([object]$Root)
    if ($null -ne $Root.responseObject) { return $Root.responseObject }
    return $Root
}

function Get-Number {
    param([object]$Value)

    if ($null -eq $Value -or [string]::IsNullOrWhiteSpace([string]$Value)) { return 0.0 }
    try {
        return [double]::Parse([string]$Value, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture)
    } catch {
        return 0.0
    }
}

function Get-TradeContext {
    param([object]$ResponseObject)

    $byId = @{}
    $byAddress = @{}
    foreach ($wrapper in @($ResponseObject.activeTrades) + @($ResponseObject.closedTrades)) {
        if ($null -eq $wrapper -or $null -eq $wrapper.trade) { continue }
        $trade = $wrapper.trade
        $symbol = [string]$trade.tokenSymbol
        if ([string]::IsNullOrWhiteSpace($symbol)) { $symbol = [string]$trade.tokenMetadata.symbol }
        $address = [string]$trade.tokenAddress
        if ([string]::IsNullOrWhiteSpace($address)) { continue }
        $context = [pscustomobject]@{
            symbol = $symbol
            address = $address.ToLowerInvariant()
            networkId = [string]$(if ($null -ne $trade.networkId) { $trade.networkId } elseif ($null -ne $trade.tokenMetadata.networkId) { $trade.tokenMetadata.networkId } else { "" })
        }
        if (-not [string]::IsNullOrWhiteSpace([string]$trade.id)) {
            $byId[[string]$trade.id] = $context
        }
        $byAddress[$context.address] = $context
    }

    return [pscustomobject]@{
        byId = $byId
        byAddress = $byAddress
    }
}

function Get-BalanceSnapshot {
    param([object]$ResponseObject)

    $map = @{}
    $addressMap = @{}
    $tradeContext = @{}
    $positionValue = 0.0

    foreach ($item in @($ResponseObject.balances)) {
        if ($null -eq $item) { continue }
        $token = $item.tokenFilterResult.token
        if ($null -eq $token) { continue }

        $address = [string]$token.address
        if ([string]::IsNullOrWhiteSpace($address)) { $address = [string]$item.balance.tokenAddress }
        if ([string]::IsNullOrWhiteSpace($address)) { continue }
        $address = $address.ToLowerInvariant()

        $network = [string]$token.networkId
        if ([string]::IsNullOrWhiteSpace($network)) { $network = [string]$item.activeTrade.networkId }
        $tokenId = [string]$item.balance.tokenId
        if ([string]::IsNullOrWhiteSpace($tokenId)) { $tokenId = $address + ":" + $network }

        $quantity = Get-Number $item.balance.shiftedBalance
        if ($quantity -eq 0 -and $null -ne $item.userToken) {
            $quantity = Get-Number $item.userToken.humanAmountRemaining
        }
        $price = Get-Number $item.tokenFilterResult.priceUSD
        $value = [Math]::Abs($quantity * $price)
        $cost = Get-Number $item.userToken.currentCostBasisUsd
        $includeInEquity = $true
        if ($null -ne $item.valuation -and [string]$item.valuation.includeInEquity -eq "false") {
            $includeInEquity = $false
        }
        if ($includeInEquity) { $positionValue += $value }

        $holding = [pscustomobject]@{
            key = $tokenId
            address = $address
            symbol = [string]$token.symbol
            name = [string]$token.name
            networkId = $network
            quantity = $quantity
            priceUsd = $price
            valueUsd = $value
            costBasisUsd = $cost
            includeInEquity = $includeInEquity
        }
        $map[$tokenId] = $holding
        $addressMap[$address] = $holding

        if ($null -ne $item.activeTrade -and -not [string]::IsNullOrWhiteSpace([string]$item.activeTrade.id)) {
            $tradeContext[[string]$item.activeTrade.id] = [pscustomobject]@{
                symbol = [string]$token.symbol
                address = $address
                networkId = $network
            }
        }
    }

    $nativeValue = 0.0
    foreach ($native in @($ResponseObject.nativeEvmBalances)) {
        if ($null -eq $native) { continue }
        $value = Get-Number $native.valueUsd
        if ($value -eq 0) {
            $value = (Get-Number $native.amount) * (Get-Number $native.priceUsd)
        }
        $nativeValue += [Math]::Abs($value)
    }

    $perpValue = 0.0
    if ($null -ne $ResponseObject.hyperliquidPerps -and $null -ne $ResponseObject.hyperliquidPerps.marginSummary) {
        $perpValue = Get-Number $ResponseObject.hyperliquidPerps.marginSummary.accountValue
    }

    return [pscustomobject]@{
        map = $map
        addressMap = $addressMap
        tradeContext = $tradeContext
        count = $map.Count
        positionValueUsd = $positionValue
        nativeValueUsd = $nativeValue
        perpValueUsd = $perpValue
        portfolioValueUsd = $positionValue + $nativeValue + $perpValue
    }
}

function Get-SwapKey {
    param([object]$Swap)

    $id = [string]$Swap.id
    if (-not [string]::IsNullOrWhiteSpace($id)) { return $id }
    return (
        [string]$Swap.createdAt + "|" +
        [string]$Swap.inTokenAddress + "|" +
        [string]$Swap.outTokenAddress + "|" +
        [string]$Swap.humanUsdAmountIn + "|" +
        [string]$Swap.humanUsdAmountOut
    )
}

function Convert-SwapRecord {
    param(
        [object]$Swap,
        [object]$BalanceSnapshot,
        [object]$TradeContext
    )

    $inAddress = ([string]$Swap.inTokenAddress).ToLowerInvariant()
    $outAddress = ([string]$Swap.outTokenAddress).ToLowerInvariant()
    $inUsd = Get-Number $Swap.humanUsdAmountIn
    $outUsd = Get-Number $Swap.humanUsdAmountOut
    $stableAddresses = @(
        "epjfwdd5aufqssqem2qn1xzybapc8g4weggkzwytdt1v",
        "0x55d398326f99059ff775485246999027b3197955",
        "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d",
        "0x833589fcd6edb6e08f4c7c32d4f71b54bd a02913".Replace(" ", ""),
        "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
    )

    $inIsStable = $stableAddresses -contains $inAddress
    $outIsStable = $stableAddresses -contains $outAddress
    $isBuy = $false
    if ($inIsStable -and -not $outIsStable) {
        $isBuy = $true
    } elseif (-not $inIsStable -and $outIsStable) {
        $isBuy = $false
    } elseif ($outUsd -gt 0 -and $inUsd -gt 0) {
        $ratio = (Get-Number $Swap.inHumanAmount) / $inUsd
        $isBuy = [Math]::Abs($ratio - 1) -lt 0.11
    } else {
        $isBuy = $inUsd -gt 0
    }

    $targetAddress = if ($isBuy) { $outAddress } else { $inAddress }
    $targetTradeId = if ($isBuy) { [string]$Swap.outTradeId } else { [string]$Swap.inTradeId }
    $context = $null
    if ($null -ne $TradeContext -and $TradeContext.byId.ContainsKey($targetTradeId)) {
        $context = $TradeContext.byId[$targetTradeId]
    }
    if ($null -eq $context -and $BalanceSnapshot.tradeContext.ContainsKey($targetTradeId)) {
        $context = $BalanceSnapshot.tradeContext[$targetTradeId]
    }
    if ($null -eq $context -and $BalanceSnapshot.addressMap.ContainsKey($targetAddress)) {
        $context = $BalanceSnapshot.addressMap[$targetAddress]
    }

    $symbol = if ($null -ne $context -and -not [string]::IsNullOrWhiteSpace([string]$context.symbol)) {
        [string]$context.symbol
    } elseif ($targetAddress.Length -gt 10) {
        $targetAddress.Substring(0, 8) + "..."
    } else {
        $targetAddress
    }
    $network = if ($null -ne $context) { [string]$context.networkId } else { "" }
    $amountUsd = if ($isBuy) { $inUsd } else { $outUsd }
    if ($amountUsd -eq 0) { $amountUsd = [Math]::Max($inUsd, $outUsd) }

    [pscustomobject]@{
        key = Get-SwapKey $Swap
        id = [string]$Swap.id
        action = if ($isBuy) { "买入" } else { "卖出" }
        symbol = $symbol
        tokenAddress = $targetAddress
        networkId = $network
        amountUsd = $amountUsd
        createdAt = [string]$Swap.createdAt
        inTokenAddress = $inAddress
        outTokenAddress = $outAddress
    }
}

function Format-Usd {
    param([double]$Value)
    return $Value.ToString("N2", [Globalization.CultureInfo]::InvariantCulture)
}

New-Item -ItemType File -Path $script:LogPath -Force | Out-Null
Write-MonitorLog -Event "START" -Data @{
    handle = $script:Handle
    pollSeconds = $script:PollSeconds
    durationHours = [Math]::Round($script:DurationSeconds / 3600, 2)
    api = "web"
    endpoints = @("/v2/users/userHandle/{handle}", "/v2/users/{userId}/swaps?limit=100", "/v2/users/{userId}/balances")
}

$profilePath = "/v2/users/userHandle/" + [Uri]::EscapeDataString($script:Handle)
$profileRoot = Invoke-FomoGet -Path $profilePath
$profileObject = Get-ResponseObject $profileRoot
if ($null -ne $profileObject.user) { $profileObject = $profileObject.user }
if ($null -eq $profileObject -or [string]::IsNullOrWhiteSpace([string]$profileObject.id)) {
    throw "无法通过网页 API 解析用户 handle：$($script:Handle)"
}
$script:UserId = [string]$profileObject.id
Write-MonitorLog -Event "PROFILE_RESOLVED" -Data @{
    handle = $script:Handle
    displayName = [string]$profileObject.displayName
}

$balancesPath = "/v2/users/" + [Uri]::EscapeDataString($script:UserId) + "/balances"
$swapsPath = "/v2/users/" + [Uri]::EscapeDataString($script:UserId) + "/swaps?limit=100"
$tradesPath = "/trades?userId=" + [Uri]::EscapeDataString($script:UserId) + "&orderBy=closedAt&tradeType=both"

$initialBalanceRoot = Invoke-FomoGet -Path $balancesPath
$initialSwapRoot = Invoke-FomoGet -Path $swapsPath
$initialTradeRoot = Invoke-FomoGet -Path $tradesPath
$balanceSnapshot = Get-BalanceSnapshot -ResponseObject (Get-ResponseObject $initialBalanceRoot)
$tradeContext = Get-TradeContext -ResponseObject (Get-ResponseObject $initialTradeRoot)
$initialSwaps = @((Get-ResponseObject $initialSwapRoot).swaps)

$script:KnownSwaps = @{}
foreach ($swap in $initialSwaps) {
    if ($null -ne $swap) { $script:KnownSwaps[(Get-SwapKey $swap)] = $true }
}
$script:KnownHoldings = @{}
foreach ($key in $balanceSnapshot.map.Keys) {
    $script:KnownHoldings[$key] = $balanceSnapshot.map[$key]
}

Write-MonitorLog -Event "BASELINE_READY" -Data @{
    swaps = $initialSwaps.Count
    holdings = $balanceSnapshot.count
    portfolioUsd = (Format-Usd $balanceSnapshot.portfolioValueUsd)
}

$topHoldings = @($balanceSnapshot.map.Values | Sort-Object valueUsd -Descending | Select-Object -First 8 | ForEach-Object {
    @{
        symbol = $_.symbol
        networkId = $_.networkId
        quantity = $_.quantity
        valueUsd = (Format-Usd $_.valueUsd)
    }
})
Write-MonitorLog -Event "BASELINE_TOP_HOLDINGS" -Data $topHoldings

$startedAt = [DateTimeOffset]::Now
$pollNumber = 0
while ($true) {
    if ($script:DurationSeconds -gt 0 -and ([DateTimeOffset]::Now - $startedAt).TotalSeconds -ge $script:DurationSeconds) {
        break
    }
    if ($Once -and $pollNumber -gt 0) {
        break
    }

    try {
        $swapRoot = Invoke-FomoGet -Path $swapsPath
        $balanceRoot = Invoke-FomoGet -Path $balancesPath
        $swaps = @((Get-ResponseObject $swapRoot).swaps)
        $balanceSnapshot = Get-BalanceSnapshot -ResponseObject (Get-ResponseObject $balanceRoot)

        $newSwaps = @($swaps | Where-Object {
            $key = Get-SwapKey $_
            -not $script:KnownSwaps.ContainsKey($key)
        })
        if ($newSwaps.Count -gt 0) {
            try {
                $tradeRoot = Invoke-FomoGet -Path $tradesPath
                $tradeContext = Get-TradeContext -ResponseObject (Get-ResponseObject $tradeRoot)
            } catch {
                Write-MonitorLog -Event "TRADE_CONTEXT_REFRESH_FAILED" -Data @{ message = $_.Exception.Message }
            }

            foreach ($swap in $newSwaps) {
                $record = Convert-SwapRecord -Swap $swap -BalanceSnapshot $balanceSnapshot -TradeContext $tradeContext
                Write-MonitorLog -Event "WEB_NEW_SWAP" -Data @{
                    id = $record.id
                    action = $record.action
                    symbol = $record.symbol
                    amountUsd = (Format-Usd $record.amountUsd)
                    createdAt = $record.createdAt
                    tokenAddress = $record.tokenAddress
                    networkId = $record.networkId
                }
                $script:KnownSwaps[$record.key] = $true
            }
        }

        foreach ($key in $balanceSnapshot.map.Keys) {
            $current = $balanceSnapshot.map[$key]
            if (-not $script:KnownHoldings.ContainsKey($key)) {
                Write-MonitorLog -Event "WEB_NEW_HOLDING" -Data @{
                    symbol = $current.symbol
                    networkId = $current.networkId
                    quantity = $current.quantity
                    valueUsd = (Format-Usd $current.valueUsd)
                }
                continue
            }

            $old = $script:KnownHoldings[$key]
            $delta = $current.quantity - $old.quantity
            if ([Math]::Abs($delta) -gt 0.000000000001) {
                Write-MonitorLog -Event "WEB_HOLDING_QUANTITY_CHANGED" -Data @{
                    symbol = $current.symbol
                    networkId = $current.networkId
                    oldQuantity = $old.quantity
                    newQuantity = $current.quantity
                    delta = $delta
                    valueUsd = (Format-Usd $current.valueUsd)
                }
            }
        }

        foreach ($key in @($script:KnownHoldings.Keys)) {
            if (-not $balanceSnapshot.map.ContainsKey($key)) {
                $old = $script:KnownHoldings[$key]
                Write-MonitorLog -Event "WEB_HOLDING_REMOVED_OR_CLOSED" -Data @{
                    symbol = $old.symbol
                    networkId = $old.networkId
                    oldQuantity = $old.quantity
                }
            }
        }

        $script:KnownHoldings = @{}
        foreach ($key in $balanceSnapshot.map.Keys) {
            $script:KnownHoldings[$key] = $balanceSnapshot.map[$key]
        }

        $pollNumber++
        if (($pollNumber % 10) -eq 0) {
            Write-MonitorLog -Event "STATUS" -Data @{
                elapsedMinutes = [Math]::Round(([DateTimeOffset]::Now - $startedAt).TotalMinutes, 2)
                api = "web"
                swapsReturned = $swaps.Count
                holdings = $balanceSnapshot.count
                portfolioUsd = (Format-Usd $balanceSnapshot.portfolioValueUsd)
            }
        }
    } catch {
        Write-MonitorLog -Event "POLL_ERROR" -Data @{ message = $_.Exception.Message }
    }

    if ($Once) { break }
    Start-Sleep -Seconds $script:PollSeconds
}

Write-MonitorLog -Event "STOP" -Data @{
    elapsedMinutes = [Math]::Round(([DateTimeOffset]::Now - $startedAt).TotalMinutes, 2)
    polls = $pollNumber
}

