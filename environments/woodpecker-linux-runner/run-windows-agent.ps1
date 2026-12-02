$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = 'C:\ArteamisCI'
$agent = Join-Path $root 'woodpecker-agent'
$allowed = @('WOODPECKER_AGENT_SECRET', 'WOODPECKER_HOSTNAME', 'WOODPECKER_SERVER')
foreach ($record in Get-Content -LiteralPath (Join-Path $agent 'agent.env')) {
  $pair = $record -split '=', 2
  if ($pair.Count -ne 2 -or $pair[0] -notin $allowed) {
    throw 'Unexpected field in the agent profile.'
  }
  Set-Item -Path "Env:$($pair[0])" -Value $pair[1]
}
if (-not $env:WOODPECKER_AGENT_SECRET -or -not $env:WOODPECKER_SERVER -or -not $env:WOODPECKER_HOSTNAME) {
  throw 'Woodpecker Windows runner profile is incomplete.'
}
$env:WOODPECKER_GRPC_SECURE = 'true'
$env:WOODPECKER_GRPC_SKIP_VERIFY = 'false'
$env:WOODPECKER_BACKEND = 'local'
$env:WOODPECKER_HEALTHCHECK = 'false'
$env:WOODPECKER_MAX_WORKFLOWS = '1'
$env:WOODPECKER_AGENT_LABELS = '!runner_task=desktop-windows'
$env:WOODPECKER_BACKEND_LOCAL_ISOLATED_HOME = 'true'
$env:WOODPECKER_BACKEND_LOCAL_TEMP_DIR = Join-Path $agent 'work'
foreach ($name in @('USERPROFILE', 'APPDATA', 'LOCALAPPDATA')) {
  $value = [Environment]::GetEnvironmentVariable($name)
  if ($value) { [Environment]::SetEnvironmentVariable("ARTEAMIS_HOST_$name", $value) }
}
$env:Path = @(
  (Join-Path $root 'tools\git\cmd'),
  (Join-Path $root 'tools\node-v24.10.0-win-x64'),
  (Join-Path $root 'tools\pnpm\node_modules\.bin'),
  $env:Path
) -join ';'
New-Item -ItemType Directory -Force $env:WOODPECKER_BACKEND_LOCAL_TEMP_DIR | Out-Null
$process = Start-Process -FilePath (Join-Path $agent 'woodpecker-agent.exe') -NoNewWindow -Wait -PassThru `
  -ArgumentList @('--agent-config', (Join-Path $agent 'agent.conf')) `
  -RedirectStandardOutput (Join-Path $agent 'agent.stdout.log') `
  -RedirectStandardError (Join-Path $agent 'agent.stderr.log')
exit $process.ExitCode
