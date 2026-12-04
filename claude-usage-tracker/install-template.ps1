# Claude usage agent installer - served by the admin server with this machine's code filled in.
$ErrorActionPreference = 'Stop'
$Server = '__SERVER__'
$Token  = '__TOKEN__'
$TaskName = 'ClaudeUsageAgent'
$Dir = Join-Path $env:USERPROFILE '.claude-usage-agent'

Write-Host "Installing Claude usage agent (server: $Server)..."

# Find a real Python 3 (the WindowsApps 'python.exe' stub only opens the Store).
$py = $null
foreach ($cand in @('py', 'python', 'python3')) {
  $cmd = Get-Command $cand -ErrorAction SilentlyContinue
  if (-not $cmd) { continue }
  try {
    $exe = (& $cmd.Source -c "import sys; print(sys.executable if sys.version_info >= (3, 8) else '')" 2>$null | Select-Object -First 1)
    if ($exe -and (Test-Path $exe)) { $py = $exe.Trim(); break }
  } catch { }
}
if (-not $py) {
  Write-Error "Python 3.8+ was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and run this command again."
  return
}
$pyw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = $py }

New-Item -ItemType Directory -Force $Dir | Out-Null
$agent = Join-Path $Dir 'agent.py'
Invoke-WebRequest -UseBasicParsing -Uri "$Server/agent.py" -OutFile $agent

# Save config and run the first sync now so problems show up immediately.
& $py $agent --server $Server --token $Token --save
if ($LASTEXITCODE -ne 0) {
  Write-Error "First sync failed. Check that the admin server is running and reachable at $Server."
  return
}

$action   = New-ScheduledTaskAction -Execute $pyw -Argument "`"$agent`""
$triggers = @(
  (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)),
  (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME")
)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings -Description 'Sends Claude Code token usage to the admin server' -Force | Out-Null

Write-Host ""
Write-Host "Done. This machine now reports its Claude Code usage every 10 minutes." -ForegroundColor Green
Write-Host "To remove it later, run:"
Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -Command `"irm '$Server/uninstall.ps1' | iex`""
