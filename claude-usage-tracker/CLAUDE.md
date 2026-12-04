# Claude Code usage tracker — project memory

Project memory for anyone (human or Claude) working on this folder. Claude Code loads this file
automatically. Keep it current when behaviour, files, APIs or decisions change.
Last updated: 2026-11-30.

## 1. What it is

An admin owns the Claude account and sets up Claude Code on several team members' machines. This app
shows the admin, and only the admin, how much each machine uses:

- which machines were given access and their status (online / offline / waiting / revoked / uninstalled)
- tokens per machine (input, output, cache write, cache read), messages, sessions, last use
- each machine's **share** of the account's usage (weighted by model price)
- which **Claude account** each machine is signed in with (email, plan, organization, role)
- **teams (user groups)** of machines, with per-team totals and a team filter
- usage per day, per model, per project folder, per session

Not tracked: claude.ai web/desktop chat usage (only Claude Code writes the local logs).

```
 Machine A ─ agent.py ─┐   HTTPS (public) or HTTP (office LAN)
 Machine B ─ agent.py ─┼──►  server.py + usage.db  ──►  dashboard.html (admin login)
 Machine C ─ agent.py ─┘
```

**Hard constraint: Python 3.8+ standard library only** (server and agent). No pip packages, no build
step, no frontend framework. Keep it that way.

## 2. Files

| File | Purpose |
|---|---|
| `server.py` | Admin server: HTTP API, SQLite storage, auth, reporting. Serves the dashboard and agent files. ~980 lines |
| `dashboard.html` | Whole admin UI (HTML + CSS + vanilla JS in one file, read from disk on every request, so UI edits need no restart) |
| `agent.py` | Runs on each machine every 10 min: reads Claude Code logs, sends token counts + signed-in account |
| `install-template.ps1` | Windows installer served at `/install.ps1?t=<code>` (`__SERVER__`, `__TOKEN__` filled in) |
| `uninstall-template.ps1` | Windows uninstaller served at `/uninstall.ps1`; tells the server, then removes the agent |
| `setup-public-access.ps1` | Optional: public HTTPS for a PC-hosted server via Tailscale Funnel |
| `cloud/upload-to-cloud.ps1` | Run on the admin PC: snapshot DB, scp app to a Linux cloud server, run setup, repoint PC server |
| `cloud/setup-cloud.sh` | Run on the cloud server (Ubuntu 22.04+/Debian 12+): Python, Caddy HTTPS, systemd service, firewall, backups |
| `start-server.bat` | Starts `python server.py %*` on Windows; keep its window open |
| `README.md` | User-facing guide (setup, teams, public access, cloud, security) |
| `usage.db` | SQLite data (never commit/share; contains admin password hash, install-code hashes, account emails) |
| `settings.json` | Optional, created by the setup scripts: `{"public_url": "...", "trust_proxy": true/false}` |

Not a git repository. Back up before large edits (copy files somewhere outside the folder).

## 3. Running

```powershell
python server.py                       # http://0.0.0.0:8787; first run prints a SETUP KEY for creating the admin
python server.py --public-url https://x.example --trust-proxy --port 8787 --db usage.db --host 0.0.0.0
python server.py --reset-admin         # forgot password: removes admin login, prints a new setup key
```
- `public_url` comes from `--public-url`, else `settings.json`, else the LAN address (`lan_ip()`).
- `trust_proxy`: `--trust-proxy`, else `settings.json` value if present, else true when public_url is https.
- A second server copy on the same port **exits with a clear error** (`ExclusiveServer` uses
  `SO_EXCLUSIVEADDRUSE` on Windows). Reason: Windows let two copies share port 8787 silently and syncs
  landed on an old copy at random (real incident, 2026-11-27).
- Firewall for LAN use: `New-NetFirewallRule -DisplayName "Claude usage server" -Direction Inbound -Protocol TCP -LocalPort 8787 -Action Allow`

## 4. Data model (SQLite, `Store` class; migrations run in `Store.__init__`)

| Table | Key columns |
|---|---|
| `admins` | username, pw_hash (PBKDF2-SHA256 200k), salt |
| `sessions` | token_hash, username, expires (7 days) |
| `machines` | id, name, assignee, notes, token_hash (SHA-256 of install code `cut_…`), created_at, code_issued_at, enrolled_at, last_sync, hostname, os_user, agent_version, revoked_at, uninstalled_at, current_account, group_id |
| `user_groups` | id, name (UNIQUE, NOCASE), description, created_at — named `user_groups` because `GROUPS` is an SQLite keyword |
| `machine_hosts` | (machine_id, hostname, os_user) first/last seen — detects one code used on several computers |
| `usage` | PK (machine_id, key=message id); ts, model, session, project, subagent, input, output, cw5m, cw1h, cread, account |
| `machine_accounts` | PK (machine_id, account); auth, email, name, org_uuid, org_name, org_type, org_role, plan, billing_type, rate_tier, first/last seen |

- Usage upsert keeps the **max** of each count per message key, so re-sending history never double counts.
- Migrations add columns with `ALTER TABLE` if missing (`uninstalled_at`, `current_account`, `group_id`,
  `usage.account`). Add new columns the same way, never recreate tables.
- Status (`Store._status`): revoked > uninstalled > waiting (never enrolled) > online (synced within
  `ONLINE_MINUTES` = 15) > offline. Agents sync every 10 min.
- Share = machine cost / whole-account cost; cost uses `PRICING` (USD per MTok input/output/cache read;
  cache write 5m = 1.25× input, 1h = 2× input). Unknown models use `FALLBACK_PRICE` and are listed in a
  dashboard warning. Add new models to `PRICING`.

## 5. HTTP API (`Handler` in server.py)

Public / agent (agent auth = `Authorization: Bearer <install code>`):
| Method | Path | Notes |
|---|---|---|
| GET | `/`, `/index.html` | dashboard.html |
| GET | `/api/health` | `{"ok": true}` |
| GET | `/agent.py` | current agent source (used by install, update, self-update) |
| GET | `/install.ps1?t=CODE` | installer with server + code filled in; 403 if code invalid/revoked |
| GET | `/update.ps1` | one-time updater for old agents (`UPDATE_PS1` constant) |
| GET | `/uninstall.ps1` | uninstaller (reads the machine's own saved config) |
| POST | `/api/ingest` | records + host, os_user, agent_version, account. Response: accepted, machine, `latest_agent`, `server` (public URL agents should move to) |
| POST | `/api/ping` | no side effects; lets an agent verify a new server address knows its code |
| POST | `/api/uninstall` | marks machine Uninstalled |

Admin (session cookie `cut_session`; mutating calls also need header `X-CUT: 1` as CSRF guard):
| Method | Path | Notes |
|---|---|---|
| GET | `/api/me` | `{setup:true}` before first admin, else user or 401 |
| GET | `/api/overview?hours=N&group=G` | hours 0 = all time; group "" all, 0 ungrouped, N group. Adds `uninstall`, `update`, `latest_agent`, `online_minutes` |
| GET | `/api/machines/ID?hours=N` | detail: daily, models, projects, sessions, accounts |
| POST | `/api/setup`, `/api/login`, `/api/logout`, `/api/password` | auth; login limiter per client IP |
| POST | `/api/machines` | name, assignee, notes, group_id → install commands (code shown once) |
| POST | `/api/machines/ID/regenerate` \| `revoke` \| `update` | update accepts name, assignee, notes, group_id (null = ungroup) |
| DELETE | `/api/machines/ID` | deletes machine and all its usage |
| POST | `/api/groups` | name, description (409 on duplicate name) |
| POST | `/api/groups/ID/update` | rename / description |
| DELETE | `/api/groups/ID` | machines stay, become ungrouped |

Overview with a group filter: totals, counts, models, daily cover only that group; each machine's
`share` stays its share of the **whole** account; `totals.account_share` = group's share; `groups` (per-team
summary, plus id 0 "Ungrouped") is always over all machines; `color_index` keeps machine colours stable.

## 6. Agent (`agent.py`, current VERSION 2.4)

- Installed to `%USERPROFILE%\.claude-usage-agent\` (config.json = server + code, state.json = file
  offsets). Windows: scheduled task `ClaudeUsageAgent` (every 10 min + at logon, runs `pythonw`).
  Mac/Linux: cron `*/10`. Override dirs with `CUT_STATE_DIR`, `CLAUDE_CONFIG_DIR`.
- Reads `~/.claude/projects/**/*.jsonl` incrementally; sends only token counts + model, time, session id,
  project folder name. **Never** prompts, code or responses.
- Reads the signed-in account from `~/.claude.json` → `oauthAccount` (whitelisted fields in
  `ACCOUNT_FIELDS`). **Never** reads `.credentials.json`, tokens or API keys; for API-key auth it only
  reports `auth: "api_key"`.
- Always sends at least one (possibly empty) batch = heartbeat.
- **Self-update (2.2+)**: if the server's `latest_agent` differs, downloads `/agent.py` over its own file
  (only when running from the install dir). Takes effect next run.
- **Server move (2.3+)**: if the response's `server` differs from the saved one, calls `/api/ping` there;
  only if that works it saves the new address. **2.4**: then deletes state.json so the whole history is
  re-sent once to the new server (no gap; duplicates ignored).
- `--uninstall` tells the server (used by the Mac/Linux uninstall command). `--reset` resends all history.
- Version history: 2.0 basic · 2.1 uninstall · 2.2 account reporting + self-update · 2.3 follow new
  server address + /api/ping · 2.4 re-send history after moving.
- Agents older than 2.2 cannot self-update; the dashboard lists them with the one-time update command.

## 7. Dashboard (`dashboard.html`)

- Clean admin-console design (2026-11-30), light + dark following the OS, toggle stored in
  localStorage `cut-theme`; also stores `cut-hours` (range) and `cut-group` (team filter).
- Sections: sticky header (range: 5h/24h/7d/30d/all) → warnings (different accounts, API key / not
  signed in, account switches, code reused, unknown models) → "Agent update needed" callout (commands
  behind a toggle) → **Teams** card (tiles, click to filter; Manage groups dialog) → KPI cards → machines
  table → tokens-per-day stacked chart (SVG, hover tooltip) → by-model table.
- Machines table: initials avatar in machine colour, status + "synced X ago", computer, Claude account
  (plan chip, truncated org), share bar, tokens (in/out underneath, full breakdown in tooltip),
  messages, sessions, last used. Row → detail dialog: facts, group dropdown (saves immediately), remove-
  agent commands, KPIs, accounts used on the machine, daily chart, models, projects, sessions,
  New code / Revoke / Delete.
- Earlier designs were rejected by the user: the original plain UI ("needs to look better") and a
  green-terminal "hacker" theme ("too bad"; hard to read). Keep it clean and readable for all admins.
- The dashboard auto-refreshes every 60 s while no dialog is open.

## 8. Ways to host (deployment)

1. **Office LAN only** (default): `start-server.bat` on the admin PC. Machines elsewhere cannot report.
2. **Cloud server (recommended, chosen 2026-11-30)**: `cloud/upload-to-cloud.ps1 -Server <IP> [-User ubuntu] [-Domain d] [-Key k] [-DryRun]`.
   On the server: app in `/opt/claude-usage` (user `claudeusage`), systemd `claude-usage.service`
   bound to 127.0.0.1:8787, Caddy (`/etc/caddy/Caddyfile`) for automatic HTTPS (default host
   `<ip-with-dashes>.sslip.io`), ufw / Oracle iptables opened for 80/443, daily backup timer
   `claude-usage-backup.timer` → `/var/backups/claude-usage` (14 kept). Re-running updates files and keeps
   data. The upload script then writes the PC's `settings.json` (`public_url` = cloud URL,
   `trust_proxy: false`) so the PC server tells agents to move; keep it running ~1 day, then stop it.
3. **Tailscale Funnel**: `setup-public-access.ps1` (installs Tailscale via winget, `tailscale funnel --bg 8787`,
   writes settings.json). User asked for a no-install alternative, so cloud became the preferred option.

Never forward port 8787 on a router (plain HTTP).

## 9. Security measures (keep them)

- Admin-only data; PBKDF2 password hashes; install codes stored as SHA-256; codes shown once.
- Session cookie HttpOnly, SameSite=Strict; `Secure` only when the request came over HTTPS via the
  trusted proxy (so LAN http login still works). `X-CUT` header on mutating calls.
- Login limiter per **real** client IP (`client_ip()` reads X-Forwarded-For / CF-Connecting-IP only for
  requests from 127.0.0.1 when trust_proxy is on).
- `/api/ingest`, `/api/uninstall`, `/api/ping` check the machine code **before** reading the body;
  other POSTs over 64 KB are refused (413); ingest max 20 MB.
- Response headers: nosniff, X-Frame-Options DENY, Cache-Control no-store.
- Revoked codes are rejected (403); "New code" invalidates the old code immediately.
- Data stored includes account emails/names of team members — tell users.

## 10. Testing approach

No test suite is kept in the repo; tests were throwaway scripts. To re-test, write scripts that:
- copy `usage.db` to a temp folder and start `server.py --port 8799 --host 127.0.0.1 --db <copy>` (never
  touch the live DB or port 8787),
- call the API with `urllib` (create admin via `server.Store(...).create_admin`, log in, send `X-CUT: 1`),
- run `agent.py` with `CUT_STATE_DIR` / `CLAUDE_CONFIG_DIR` pointing at temp folders and fake `.jsonl` logs,
- for UI: build a preview HTML with `window.fetch` stubbed by data from `Store.overview()` and screenshot
  it with headless Edge (`msedge --headless=new --screenshot=... --virtual-time-budget=4000`),
- syntax checks: `py -I -m py_compile server.py agent.py`; extract the dashboard `<script>` and run
  `node --check`; PowerShell `[System.Management.Automation.Language.Parser]::ParseFile`; `bash -n`.
Areas covered so far: uninstall flow, account tracking (no secrets stored), self-update, groups (21
checks), public access/proxy behaviour (13 checks), server move with history re-send.
**Not yet run on a real Linux server: `cloud/setup-cloud.sh`** (no Docker/WSL on the dev PC).

## 11. Gotchas learned

- Windows: two server copies could bind the same port (fixed with exclusive bind, see §3).
- Windows `python.exe` in WindowsApps is a Store stub; the installer finds a real Python via `py`.
- `$env:TEMP` may be a short 8.3 path (`IDEAPA~1`); don't compute relative paths by string length.
- Python output is buffered when redirected; use `-u` when capturing server output.
- In bash with `set -o pipefail`, avoid `grep -q` at the end of a pipe (SIGPIPE can fail the check).
- PowerShell 5.1 `Set-Content -Encoding UTF8` writes a BOM; `load_settings()` reads with `utf-8-sig`.
- Shell scripts uploaded from Windows must have LF endings (upload script converts them).
- The status window shows Online for up to 15 min after an agent is deleted by hand; only the uninstall
  command marks it Uninstalled immediately.

## 12. History (most recent last)

- 2026-11-27: base app existed (machines, install codes, usage, share, revoke, code-reuse warning).
- 2026-11-27: Uninstalled status + `/api/uninstall` + uninstall commands; online window 30 → 15 min.
- 2026-11-27: Claude account per machine (agent 2.2), `machine_accounts`, account warnings,
  self-updating agent; fixed "current account" tie by storing `machines.current_account`.
- 2026-11-27: found duplicate server processes; added exclusive port binding.
- 2026-11-27 → 30: UI redesigns (terminal theme rejected → clean admin console).
- 2026-11-30: Teams / user groups (`user_groups`, group filter, Manage groups, per-team cards).
- 2026-11-30: any-network access: proxy-aware IP + secure cookie + early auth, `settings.json`,
  `/api/ping`, agent 2.3/2.4 server move, Tailscale script, cloud scripts (chosen approach).

## 13. Open items / ideas

- Run `cloud/upload-to-cloud.ps1` against a real server (provider not chosen yet: Hetzner, DigitalOcean,
  Oracle Cloud or AWS Lightsail) and fix anything `setup-cloud.sh` trips on.
- At last check (2026-11-30) the live DB had 2 machines: "Purushothaman" (agent 2.0, needs the one-time
  update command) and "Muthu" (agent 2.2, status Uninstalled).
- Possible next features: several admin logins / team leads who see only their own team; "Mark as
  uninstalled" button for agents deleted by hand; per-account token totals across machines.
