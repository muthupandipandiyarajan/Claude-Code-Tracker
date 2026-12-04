# Claude usage agent uninstaller - served by the admin server.
# Stops the agent, tells the server (so the dashboard shows "Uninstalled" at once), then deletes the files.
$ErrorActionPreference = 'Continue'
$Server   = '__SERVER__'
$TaskName = 'ClaudeUsageAgent'
$Dir      = Join-Path $env:USERPROFILE '.claude-usage-agent'
$CfgFile  = Join-Path $Dir 'config.json'

Write-Host "Removing Claude usage agent..."

# 1. Read this machine's saved server + install code before anything is deleted.
$cfg = $null
if (Test-Path $CfgFile) {
  try { $cfg = Get-Content $CfgFile -Raw | ConvertFrom-Json } catch { }
}

# 2. Stop the agent first, so it cannot sync again after the server is told.
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -like '*.claude-usage-agent*agent.py*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# 3. Tell the server.
$notified = $false
if ($cfg -and $cfg.token) {
  $srv = if ($cfg.server) { [string]$cfg.server } else { $Server }
  try {
    Invoke-RestMethod -Method Post -Uri ($srv.TrimEnd('/') + '/api/uninstall') `
      -Headers @{ Authorization = "Bearer $($cfg.token)" } -ContentType 'application/json' -Body '{}' -TimeoutSec 20 | Out-Null
    $notified = $true
  } catch {
    Write-Warning "Could not reach the admin server at $srv ($($_.Exception.Message))."
  }
} else {
  Write-Warning "No agent settings found on this machine, so the server could not be told."
}

# 4. Delete the agent files.
Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue

Write-Host ""
if ($notified) {
  Write-Host "Done. The agent is removed and the dashboard now shows this machine as Uninstalled." -ForegroundColor Green
} else {
  Write-Host "The agent is removed from this machine. The dashboard will show it as Offline within 15 minutes." -ForegroundColor Yellow
}
