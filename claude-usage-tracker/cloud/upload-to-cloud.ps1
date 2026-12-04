<#
  Moves the Claude usage tracker from this PC to a cloud server, so machines on ANY network can report.
  Uses ssh/scp, which are built into Windows 10/11 - nothing to install.

  Run on the admin PC, in PowerShell, from the claude-usage-tracker folder:
      powershell -ExecutionPolicy Bypass -File .\cloud\upload-to-cloud.ps1 -Server 203.0.113.9
  Options:
      -User ubuntu              login name (Hetzner/DigitalOcean: root, Oracle/AWS Ubuntu: ubuntu)
      -Domain usage.example.com your own domain (its DNS A record must point to the server first)
      -Key C:\path\to\key       private SSH key, if it is not the default one in %USERPROFILE%\.ssh
      -DryRun                   only prepare the upload folder and show what would happen

  Steps: 1) safe snapshot of usage.db  2) upload the app  3) run cloud/setup-cloud.sh on the server
         4) point this PC's server to the cloud address so the agents move over by themselves.
#>
param(
  [Parameter(Mandatory = $true)][string]$Server,
  [string]$User = "root",
  [string]$Domain = "",
  [string]$Key = "",
  [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$CloudDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$App = Split-Path -Parent $CloudDir
$Target = "$User@$Server"

function Step($t) { Write-Host ""; Write-Host "== $t ==" -ForegroundColor Cyan }
function Fail($t) { Write-Host $t -ForegroundColor Red; exit 1 }

if ($Server -notmatch '^[A-Za-z0-9.\-:]+$') { Fail "Invalid server address: $Server" }
if ($Domain -and $Domain -notmatch '^[A-Za-z0-9.\-]+$') { Fail "Invalid domain: $Domain" }
foreach ($f in "server.py", "dashboard.html", "agent.py", "cloud\setup-cloud.sh") {
  if (-not (Test-Path (Join-Path $App $f))) { Fail "Missing $f - run this script from the claude-usage-tracker folder." }
}
foreach ($c in "ssh", "scp") {
  if (-not (Get-Command $c -ErrorAction SilentlyContinue)) {
    Fail "$c was not found. Turn on 'OpenSSH Client' in Windows Settings > System > Optional features."
  }
}
$py = $null
foreach ($c in "py", "python") { if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break } }
if (-not $py) { Fail "Python was not found (it is needed to snapshot usage.db)." }

$sshOpts = @("-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20")
if ($Key) { $sshOpts += @("-i", $Key) }

# ------------------------------------------------------------------------------------------------
Step "1/4  Preparing the upload"
$Stage = Join-Path $env:TEMP "claude-usage-upload"
if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Force (Join-Path $Stage "cloud") | Out-Null
foreach ($f in "server.py", "dashboard.html", "agent.py", "install-template.ps1", "uninstall-template.ps1", "README.md") {
  $src = Join-Path $App $f
  if (Test-Path $src) { Copy-Item $src (Join-Path $Stage $f) }
}
# shell script must have Linux line endings
$sh = [IO.File]::ReadAllText((Join-Path $App "cloud\setup-cloud.sh")) -replace "`r`n", "`n"
[IO.File]::WriteAllText((Join-Path $Stage "cloud\setup-cloud.sh"), $sh, (New-Object Text.UTF8Encoding $false))

$db = Join-Path $App "usage.db"
if (Test-Path $db) {
  # consistent copy even while the server is running and writing
  $snap = Join-Path $Stage "usage-migrate.db"
  & $py -I -c "import sqlite3,sys; s=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" $db $snap
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path $snap)) { Fail "Could not snapshot usage.db." }
  Write-Host ("Snapshot of usage.db: {0:N1} MB (machines, usage history, groups, admin login)" -f ((Get-Item $snap).Length / 1MB))
} else {
  Write-Host "No usage.db yet - the cloud server starts empty."
}
Get-ChildItem -Recurse $Stage -File -Name | ForEach-Object { "  $_" }

if ($Domain) { $url = "https://$Domain" }
elseif ($Server -match '^\d+\.\d+\.\d+\.\d+$') { $url = "https://" + ($Server -replace '\.', '-') + ".sslip.io" }
else { $url = "" }

if ($DryRun) {
  Write-Host ""
  Write-Host "Dry run: would upload the files above to $Target`:claude-usage-upload, run" -ForegroundColor Yellow
  Write-Host "  sudo bash ~/claude-usage-upload/cloud/setup-cloud.sh $Domain" -ForegroundColor Yellow
  Write-Host "and then point this PC's server to $url" -ForegroundColor Yellow
  exit 0
}

# ------------------------------------------------------------------------------------------------
Step "2/4  Uploading to $Target"
Write-Host "(If asked, type 'yes' to trust the server, then its password if you did not set up an SSH key.)"
& ssh @sshOpts $Target "rm -rf ~/claude-usage-upload"
if ($LASTEXITCODE -ne 0) { Fail "Could not connect to $Target. Check the IP address, the user name (-User) and your SSH key." }
& scp @sshOpts -r -q $Stage "${Target}:claude-usage-upload"
if ($LASTEXITCODE -ne 0) { Fail "Upload failed." }
Write-Host "Uploaded." -ForegroundColor Green

# ------------------------------------------------------------------------------------------------
Step "3/4  Setting up the cloud server (takes 1-3 minutes)"
$log = Join-Path $env:TEMP "claude-usage-cloud-setup.log"
& ssh @sshOpts -t $Target "sudo bash ~/claude-usage-upload/cloud/setup-cloud.sh $Domain" | Tee-Object -FilePath $log
if ($LASTEXITCODE -ne 0) { Fail "Setup on the server failed - see the messages above (also saved in $log)." }
$m = Select-String -Path $log -Pattern 'PUBLIC_URL=(https://\S+)' | Select-Object -Last 1
if ($m) { $url = $m.Matches[0].Groups[1].Value }
if (-not $url) { Fail "Could not read the server's public address from the setup output." }

# ------------------------------------------------------------------------------------------------
Step "4/4  Moving the agents to the cloud"
Write-Host "Installed agents (2.2 and newer) learn the new address from THIS PC's server on their next sync,"
Write-Host "check that it works, switch, and re-send their history to the cloud (duplicates are ignored)."
$answer = Read-Host "Point this PC's server to $url now? (Y/n)"
if ($answer -eq "" -or $answer -match '^[Yy]') {
  $settings = Join-Path $App "settings.json"
  if (Test-Path $settings) { Copy-Item $settings "$settings.bak" -Force }
  # trust_proxy false: this PC is not behind the cloud's HTTPS proxy
  [ordered]@{ public_url = $url; trust_proxy = $false } | ConvertTo-Json | Set-Content -Path $settings -Encoding UTF8
  Write-Host "Saved $settings" -ForegroundColor Green
  Write-Host "Now restart start-server.bat on this PC (close its window and open it again)."
} else {
  Write-Host "Skipped. To do it later, put this in settings.json next to server.py and restart the server:"
  Write-Host "  { `"public_url`": `"$url`", `"trust_proxy`": false }"
}

Write-Host ""
Write-Host "Done. Dashboard: $url" -ForegroundColor Green
Write-Host "  - Keep this PC's server running for about a day, so every agent gets the chance to move over."
Write-Host "    (Agents only move while they can reach this PC, i.e. while they are on the office network.)"
Write-Host "  - Agent 2.0 machines: run the update command from the dashboard notice once."
Write-Host "  - When all machines show 'Online' in the cloud dashboard, you can stop the server on this PC."
Remove-Item -Recurse -Force $Stage -ErrorAction SilentlyContinue
