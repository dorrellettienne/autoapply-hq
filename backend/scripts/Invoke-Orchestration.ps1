[CmdletBinding()]
param(
    [Parameter()][ValidateRange(0,8)][int]$BrowserBudget = 2,
    [Parameter()][switch]$ReadResponseTab,
    [Parameter()][ValidatePattern('^[A-Za-z0-9_-]+$')][string]$BridgeWorker,
    [Parameter()][switch]$ReceiveOnly,
    [Parameter()][ValidateRange(30,3600)][int]$PollSeconds,
    [Parameter()][string[]]$Evidence = @(),
    [Parameter()][switch]$Once
)

$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$projectPython = Join-Path $workspace '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $projectPython -PathType Leaf)) {
    throw 'The project virtual environment is missing.'
}
$arguments = @('-m', 'hiringcafe_autoapply.cli', 'orchestration-run',
               '--browser-budget', [string]$BrowserBudget)
if (-not $Once) { $arguments += '--watch' }
if ($ReadResponseTab) { $arguments += '--read-response-tab' }
if ($BridgeWorker) { $arguments += @('--bridge-worker', $BridgeWorker) }
if ($ReceiveOnly) { $arguments += '--bridge-receive-only' }
foreach ($identifier in $Evidence) { $arguments += @('--evidence', $identifier) }
Push-Location -LiteralPath $workspace
$previousDryRun = $env:HIRINGCAFE_DRY_RUN
$previousPoll = $env:HIRINGCAFE_ORCHESTRATION_POLL_SECONDS
try {
    $env:HIRINGCAFE_DRY_RUN = 'true'
    if ($PSBoundParameters.ContainsKey('PollSeconds')) {
        $env:HIRINGCAFE_ORCHESTRATION_POLL_SECONDS = [string]$PollSeconds
    }
    & $projectPython @arguments
    $runnerExitCode = $LASTEXITCODE
} finally {
    $env:HIRINGCAFE_DRY_RUN = $previousDryRun
    $env:HIRINGCAFE_ORCHESTRATION_POLL_SECONDS = $previousPoll
    Pop-Location
}
exit $runnerExitCode
