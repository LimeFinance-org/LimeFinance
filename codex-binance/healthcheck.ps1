param(
    [string]$HealthFile = (Join-Path $PSScriptRoot "state\health.json"),
    [int]$MaxAgeSeconds = 180,
    [switch]$RequireOpenAllowed
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath $HealthFile -PathType Leaf)) {
    throw "health file not found: $HealthFile"
}

$health = Get-Content -LiteralPath $HealthFile -Raw -Encoding UTF8 | ConvertFrom-Json
$lastCycle = [DateTimeOffset]::Parse(
    [string]$health.lastCycleAt,
    [Globalization.CultureInfo]::InvariantCulture,
    ([Globalization.DateTimeStyles]::AssumeUniversal -bor [Globalization.DateTimeStyles]::AdjustToUniversal)
)
$age = ([DateTimeOffset]::UtcNow - $lastCycle).TotalSeconds
if ($age -gt $MaxAgeSeconds) {
    throw "health is stale: age=$([math]::Round($age, 1))s"
}
if ([string]$health.status -ne "ok") {
    throw "runner status is $($health.status)"
}
if ($RequireOpenAllowed -and -not [bool]$health.openAllowed) {
    throw "runner is alive but opening is not allowed"
}

[pscustomobject]@{
    status = $health.status
    lastCycleAt = $health.lastCycleAt
    ageSeconds = [math]::Round($age, 1)
    safeMode = [bool]$health.safeMode
    openAllowed = [bool]$health.openAllowed
}
