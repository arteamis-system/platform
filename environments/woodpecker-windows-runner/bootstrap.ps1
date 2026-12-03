<powershell>
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = 'C:\ArteamisCI'
New-Item -ItemType Directory -Force $root | Out-Null
icacls.exe $root /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE) { throw 'Cannot restrict the runner directory.' }

$expiry = New-ScheduledTaskAction -Execute 'C:\Windows\System32\shutdown.exe' -Argument '/s /t 0 /f'
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddHours(3)
$system = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries
Register-ScheduledTask -TaskName 'ArteamisCI-Expiry' -Action $expiry -Trigger $trigger -Principal $system -Settings $settings -Force | Out-Null

if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
  Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' | Out-Null
}

$sshDir = Join-Path $env:ProgramData 'ssh'
New-Item -ItemType Directory -Force $sshDir | Out-Null
$authorized = Join-Path $sshDir 'administrators_authorized_keys'
Set-Content -LiteralPath $authorized -Encoding Ascii -Value '__CONTROLLER_SSH_KEY__'
icacls.exe $authorized /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null
if ($LASTEXITCODE) { throw 'Cannot restrict administrator SSH key access.' }

& "$env:WINDIR\System32\OpenSSH\ssh-keygen.exe" -A
if ($LASTEXITCODE) { throw 'OpenSSH host key generation failed.' }
$hostKey = Join-Path $sshDir 'ssh_host_ed25519_key.pub'
try {
  Invoke-WebRequest -UseBasicParsing -Method Put -Uri '__HOST_KEY_UPLOAD__' `
    -InFile $hostKey -ContentType 'text/plain' -Headers @{ 'If-None-Match' = '*' } -TimeoutSec 25 | Out-Null
} catch {
  throw 'Unable to send the public SSH host key to the controller.'
}

if (-not (Get-NetFirewallRule -Name 'ArteamisCI-OpenSSH' -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name 'ArteamisCI-OpenSSH' -DisplayName 'Arteamis CI OpenSSH' -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}
Set-Service -Name sshd -StartupType Automatic
Start-Service -Name sshd
'ready' | Set-Content "$root\bootstrap.status"
</powershell>
