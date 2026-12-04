# Makes the Claude usage server reachable from ANY network, not just the office LAN, using
# Tailscale Funnel: a free, fixed HTTPS address such as https://admin-pc.tail1234.ts.net
#
# Run once on the admin PC (the one that runs start-server.bat), in PowerShell:
#     powershell -ExecutionPolicy Bypass -File .\setup-public-access.ps1
# Safe to run again. Only this PC needs Tailscale; team machines just use the HTTPS address.

$ErrorActionPreference = 'Stop'
$Port = 8787
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Find-Tailscale {
  $c = Get-Command tailscale -ErrorAction SilentlyContinue
  if ($c) { return $c.Source }
  foreach ($p in "$env:ProgramFiles\Tailscale\tailscale.exe", "${env:ProgramFiles(x86)}\Tailscale\tailscale.exe") {
    if (Test-Path $p) { return $p }
  }
  return $null
}

function Get-TsStatus($ts) {
  try { return (& $ts status --json 2>$null | Out-String | ConvertFrom-Json) } catch { return $null }
}

Write-Host ""
Write-Host "== 1/4  Tailscale ==" -ForegroundColor Cyan
$ts = Find-Tailscale
if (-not $ts) {
  Write-Host "Installing Tailscale. Windows will ask for permission - click Yes."
  winget install --id Tailscale.Tailscale -e --accept-source-agreements --accept-package-agreements
  $ts = Find-Tailscale
  if (-not $ts) {
    Write-Host "Tailscale did not install. Install it from https://tailscale.com/download/windows, then run this script again." -ForegroundColor Red
    return
  }
}
Write-Host "Found: $ts"

Write-Host ""
Write-Host "== 2/4  Sign in ==" -ForegroundColor Cyan
$st = Get-TsStatus $ts
if (-not $st -or $st.BackendState -ne 'Running') {
  Write-Host "Sign in with your Tailscale account in the browser that opens (a free account is enough)."
  & $ts up
  $st = Get-TsStatus $ts
}
if (-not $st -or $st.BackendState -ne 'Running' -or -not $st.Self.DNSName) {
  Write-Host "Tailscale is not signed in yet. Sign in from the Tailscale icon in the taskbar, then run this script again." -ForegroundColor Red
  return
}
$url = "https://" + $st.Self.DNSName.TrimEnd('.')
Write-Host "This PC's address: $url"

Write-Host ""
Write-Host "== 3/4  Turn on Funnel (public HTTPS) for port $Port ==" -ForegroundColor Cyan
Write-Host "If a link is shown, open it and allow Funnel (and HTTPS) for this computer; the command then continues."
& $ts funnel --bg $Port
if ($LASTEXITCODE -ne 0) {
  Write-Host "Funnel could not be turned on. Follow the message above, then run this script again." -ForegroundColor Red
  return
}

Write-Host ""
Write-Host "== 4/4  Save the address and test ==" -ForegroundColor Cyan
[ordered]@{ public_url = $url; trust_proxy = $true } | ConvertTo-Json | Set-Content -Path (Join-Path $Here 'settings.json') -Encoding UTF8
Write-Host "Saved to settings.json"
try {
  $r = Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 30
  if ($r.ok) { Write-Host "Test OK: the server answers at $url" -ForegroundColor Green }
} catch {
  Write-Host "Not answering yet ($($_.Exception.Message))." -ForegroundColor Yellow
  Write-Host "That is normal if the server is not running, or if the address was just created (DNS can take a few minutes)."
}

Write-Host ""
Write-Host "Done." -ForegroundColor Green
Write-Host "  1. Restart the server: close the start-server.bat window and open it again."
Write-Host "  2. Open the dashboard at $url (it works from any network)."
Write-Host "  3. Machines with agent 2.2 or newer switch to the new address by themselves within about 20 minutes."
Write-Host "     New install commands from '+ Add machine' already use the HTTPS address."
Write-Host "  Keep this PC switched on and the server window open; Funnel itself starts again after a reboot."
