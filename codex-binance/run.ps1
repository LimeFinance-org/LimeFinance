param(
    [string]$Config,
    [switch]$PublicOnly,
    [switch]$Once,
    [switch]$Preflight,
    [switch]$PrivateReadonly,
    [string[]]$Symbol
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$arguments = @("-m", "binance_bot")
if ($Config) { $arguments += @("--config", $Config) }
if ($PublicOnly) { $arguments += "--public-only" }
if ($Once) { $arguments += "--once" }
if ($Preflight) { $arguments += "--preflight" }
if ($PrivateReadonly) { $arguments += "--private-readonly" }
foreach ($item in $Symbol) {
    $arguments += @("--symbol", $item)
}

python @arguments
