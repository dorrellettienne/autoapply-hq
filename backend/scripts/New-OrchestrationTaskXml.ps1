[CmdletBinding()]
param(
    [Parameter()][string]$OutputPath,
    [Parameter()][ValidatePattern('^[A-Za-z0-9_-]+$')][string]$BridgeWorker,
    [Parameter()][switch]$PublishPending,
    [Parameter()][ValidateRange(30,3600)][int]$PollSeconds = 300
)

$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
if (-not $OutputPath) { $OutputPath = Join-Path $workspace 'data\orchestration\task-disabled.xml' }
$python = Join-Path $workspace '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The project virtual environment is missing.'
}
$account = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$command = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$pythonArgs = '-m hiringcafe_autoapply.cli orchestration-run --watch'
if ($BridgeWorker) {
    $pythonArgs += ' --browser-budget 0 --bridge-worker ' + $BridgeWorker
    if (-not $PublishPending) { $pythonArgs += ' --bridge-receive-only' }
} elseif ($PublishPending) {
    throw 'Publishing requires a named bridge worker.'
}
$arguments = '-NoProfile -NonInteractive -Command "' +
    '$env:HIRINGCAFE_DRY_RUN=''true''; $env:HIRINGCAFE_ORCHESTRATION_POLL_SECONDS=''' +
    $PollSeconds + '''; & ''' + $python.Replace("'", "''") + ''' ' + $pythonArgs +
    '; exit $LASTEXITCODE"'
$escapedCommand = [Security.SecurityElement]::Escape($command)
$escapedArguments = [Security.SecurityElement]::Escape($arguments)
$escapedWorkspace = [Security.SecurityElement]::Escape($workspace)
$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>HiringCafe local preparation polling. Review before enabling.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>$account</UserId></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="LocalUser">
      <UserId>$account</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Enabled>false</Enabled>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT5M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="LocalUser">
    <Exec>
      <Command>$escapedCommand</Command>
      <Arguments>$escapedArguments</Arguments>
      <WorkingDirectory>$escapedWorkspace</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
[xml]$parsed = $xml
if ([string]$parsed.Task.Settings.Enabled -ne 'false') { throw 'Generated task must be disabled.' }
$parent = Split-Path -Parent ([System.IO.Path]::GetFullPath($OutputPath))
New-Item -ItemType Directory -Path $parent -Force | Out-Null
Set-Content -LiteralPath $OutputPath -Value $xml -Encoding Unicode
Write-Output ([System.IO.Path]::GetFullPath($OutputPath))
