<#
Legacy Codex watcher -> `agent-bridge watch` (non-blocking Start-Process kept).

Old parameters are kept: -TaskId -TaskCwd -ThreadId -TimeoutSec -PollIntervalMs.
The unified entry auto-detects codex from CODEX_THREAD_ID/CODEX_APP_TOOLS_PIPE_PATH;
this shim pins --host codex so it also works when only -ThreadId is supplied.
-DryRun prints the exact command instead of starting it (used by tests).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidatePattern('^task_[a-fA-F0-9]+$')][string]$TaskId,
    [Parameter(Mandatory)][string]$TaskCwd,
    [string]$ThreadId = $env:CODEX_THREAD_ID,
    [ValidateRange(60, 43200)][int]$TimeoutSec = 14400,
    [ValidateRange(250, 30000)][int]$PollIntervalMs = 5000,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
if (-not $ThreadId) {
    throw 'ThreadId is required (default: CODEX_THREAD_ID); launch from the target Codex host.'
}
$resolvedCwd = (Resolve-Path -LiteralPath $TaskCwd).Path
$intervalSec = $PollIntervalMs / 1000
$watchArgs = @(
    'watch',
    '--tasks', $TaskId,
    '--host', 'codex',
    '--thread', $ThreadId,
    '--timeout', [string]$TimeoutSec,
    '--interval', [string]$intervalSec,
    '--cwd', ('"' + $resolvedCwd + '"')
)
$command = Get-Command agent-bridge -ErrorAction SilentlyContinue
if ($DryRun) {
    $display = if ($command) { $command.Source } else { 'agent-bridge' }
    Write-Output ($display + ' ' + ($watchArgs -join ' '))
    return
}
if (-not $command) {
    throw 'agent-bridge not found on PATH; install it first.'
}
$proc = Start-Process -FilePath $command.Source -ArgumentList $watchArgs -WindowStyle Hidden -PassThru
[pscustomobject]@{ task_id = $TaskId; cwd = $resolvedCwd; pid = $proc.Id }
