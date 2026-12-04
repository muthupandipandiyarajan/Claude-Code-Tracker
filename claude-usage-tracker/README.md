# Claude Code usage tracker (admin)

The admin holds the Claude account and sets up Claude Code on several machines. This app
shows the admin, and only the admin:

- how many machines were given access, and which are online, offline, waiting for install, revoked or uninstalled
- how many tokens each machine used (input, output, cache write, cache read, and total), by day, model, project and session
- each machine's share of the account's usage
- which Claude account each machine is signed in with (email, plan, organization, role)
- teams (user groups): machines grouped by team, with per-team totals and a team filter
- warnings: one install code used on several computers, machines on different Claude accounts, account
  switches, API-key use, agents that need an update

Machines can report from the office network, or from any network once the server runs in the cloud
(section 1a) or behind Tailscale Funnel (section 1b).

```
 Machine A ─ agent ─┐
 Machine B ─ agent ─┼──►  server.py + usage.db  ──►  Admin dashboard (login)
 Machine C ─ agent ─┘
```

It uses the Python 3.8+ standard library only, so there is nothing to `pip install`.

## 1. Start the server (admin's machine)

Double-click **`start-server.bat`**, or run:

```powershell
python server.py
```

The console prints the URL and a **setup key** on the first run:

```
Claude usage tracker running:  http://192.168.1.20:8787
  FIRST-TIME SETUP: open the URL above and create the admin login.
  Setup key: AF8634BB
```

Open the URL, enter the setup key, and create the admin username and password.

If the console says **port 8787 is already in use**, the server is already running in another window:
close that window first (two copies at once would split the data between them).

Machines on the office network must be able to reach port 8787. Allow it through the Windows Firewall
(run once in an admin PowerShell):

```powershell
New-NetFirewallRule -DisplayName "Claude usage server" -Direction Inbound -Protocol TCP -LocalPort 8787 -Action Allow
```

## 1a. Run the server in the cloud (recommended: any network, PC can be off)

The server runs on a small rented Linux machine instead of this PC. Machines report from any network,
the dashboard opens from anywhere over HTTPS, and nothing needs to run or be installed on your PC.
Cost: about $4-6/month (Hetzner, DigitalOcean, AWS Lightsail) or free (Oracle Cloud Always Free).

**A. One-time: an SSH key on your PC** (PowerShell; press Enter at every question):
```powershell
ssh-keygen -t ed25519
Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub     # copy this line for step B
```

**B. Create the server** at your provider:
- Image: **Ubuntu 24.04** (22.04 or Debian 12 also work). Size: the smallest one is plenty.
- SSH key: paste the line from step A.
- Firewall: allow ports **22, 80 and 443** (Hetzner and DigitalOcean allow everything by default;
  on Oracle Cloud add ingress rules for TCP 80 and 443 to the subnet's security list).
- Note the server's public **IPv4 address**.

**C. Move the app** (PowerShell, in this folder):
```powershell
powershell -ExecutionPolicy Bypass -File .\cloud\upload-to-cloud.ps1 -Server 203.0.113.9
```
Use `-User ubuntu` on Oracle Cloud and AWS. Add `-Domain usage.example.com` to use your own domain
(point its DNS A record to the server first); without it you get a free address like
`https://203-0-113-9.sslip.io`.

The script copies your data (machines, history, groups, admin login), sets up the server (service that
restarts by itself, HTTPS via Caddy, firewall, nightly backups in `/var/backups/claude-usage`), checks it,
and then offers to point this PC's server to the cloud. Say **Y**, then restart `start-server.bat`.

**D. Let the agents move.** Keep this PC's server running for about a day. Each agent (2.2 or newer)
learns the cloud address at its next sync on the office network, checks it, switches, and re-sends its
history once (duplicates are ignored, so nothing is counted twice or lost). Agent 2.0 machines: run the
update command from the dashboard notice once. When every machine shows **Online** in the cloud
dashboard, stop the server on this PC.

**Updating later:** run the same `upload-to-cloud.ps1` command again. It updates the app files and keeps
the cloud data (the uploaded copy of your PC's data is only used the very first time).

## 1b. Reach the server from any network with Tailscale (alternative)

Out of the box only machines on the office network can reach the server. To let machines on **any
network** report (laptops at home, remote team members), give it a public HTTPS address with
**Tailscale Funnel** (free). Only the admin PC needs Tailscale.

1. On the admin PC, in PowerShell inside this folder:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup-public-access.ps1
   ```
   It installs Tailscale if needed, asks you to sign in (a free account is enough), turns on Funnel for
   port 8787 (approve the link it shows the first time), saves the address in `settings.json`, and tests it.
2. Restart `start-server.bat`. It prints the public address, e.g. `https://admin-pc.tail1234.ts.net`.
3. Open the dashboard at that address. It works from anywhere.

What happens next:
- New install commands (**+ Add machine**) use the HTTPS address, so new machines work from any network.
- Machines already running agent **2.2 or newer** update themselves to the latest agent and move to
  the new address while they are still on the office network (about 20 minutes). They only switch after
  checking that the new address accepts their code, so a wrong address can never cut them off.
- Older agents (2.0): run the update command from the dashboard notice once, on the office network.
- The office LAN address keeps working too.

Keep the admin PC switched on and the server window open. Funnel starts again by itself after a reboot.
To stop public access: `tailscale funnel --https=443 off`, then delete `settings.json` and restart the server.

**Security with a public address:** traffic is HTTPS; the login is locked for an address after 5 wrong
passwords; machines need their install code; requests without a valid code are refused before their
data is read. Use a strong admin password.

## 2. Give a machine access

1. In the dashboard, click **+ Add machine**. Enter a name (for example "Ravi laptop") and the person.
2. Copy the PowerShell command it shows. It is shown only once.
3. On that machine, sign in to Claude Code with the account, then paste the command into PowerShell.

The command downloads the agent, runs the first sync, and creates a scheduled task that
syncs every 10 minutes. The machine then shows as **Online** in the dashboard.

The machine needs Python 3.8+. If Python is missing, the installer says so.

## Teams (user groups)

Put team members' machines into groups, for example "Backend team" or "QA team".

- **Manage groups** (on the Teams card) creates, renames and deletes groups. Deleting a group keeps
  its machines; they become **Ungrouped**.
- Choose a group when you **+ Add machine**, or change it later with the **Group** dropdown in a
  machine's detail view.
- The **Teams** card shows each group's machines, how many are online, its tokens, and its share of the
  account. Click a team to filter the whole dashboard (stats, machine table, chart and models) to it.
  Click **All teams** to see everything again. The dashboard remembers your choice.
- A machine's **share** is always its share of the whole account, also when a team is selected. With a
  team selected, the Total tokens card shows the team's share of the account.

## Machine status

| Status | Meaning |
|---|---|
| **Online** | The agent synced in the last 15 minutes (it syncs every 10). |
| **Offline** | No sync for 15 minutes: the computer is off, has no network, or the agent was deleted by hand. |
| **Waiting for install** | Install code created, but the agent has not run on the machine yet. |
| **Uninstalled** | The agent was removed with the uninstall command. Installing again turns it back to Online. |
| **Revoked** | The admin revoked the code; the agent's reports are rejected. Use **New code** to allow it again. |

## Managing machines (click a row)

| Button | What it does |
|---|---|
| **New code** | Creates a new install code. The old one stops working immediately. Use this if a code leaked. |
| **Revoke** | Rejects the machine's agent from now on. Its usage history is kept. |
| **Delete** | Removes the machine and all its usage history. |

**Code reused**: every machine reports its computer name. If one code is used from two
computers, the dashboard shows a warning and lists both.

## How "share" is calculated

Each message's tokens are weighted by the model's API list price (input, output,
5-minute and 1-hour cache writes, cache reads). A machine's share is its weighted
total divided by everyone's total in the selected range. One Opus token therefore counts for
more than one Haiku token, which is roughly how plan limits behave.
The **Last 5h** range matches the plan's 5-hour window.

This is a relative share. Anthropic does not expose the plan's usage limit per machine.

## Good to know

- **What is sent:** only token counts, model, timestamp, session id, project folder name, and which
  Claude account Claude Code is signed in with (email, name, organization, role, plan, from
  `~/.claude.json`). Prompts, code, responses, login tokens and API keys are never sent.
- **Claude account per machine:** the table's **Claude account** column shows the account each machine is
  signed in with. Click a machine to see every account it has used, with first/last seen and tokens per
  account. The dashboard warns when machines use different accounts, when a machine switches accounts,
  or when one uses an API key or is not signed in.
- **Agent updates:** agents from v2.2 on update themselves from the server. Older agents don't report the
  Claude account; the dashboard lists them and shows a one-time update command.
- **Not tracked:** only Claude Code writes these logs, so claude.ai web and desktop chat usage is not included.
- **Data location:** everything is in `usage.db` next to `server.py`. Back up that file. On a cloud
  server it is `/opt/claude-usage/usage.db`, with automatic daily backups in `/var/backups/claude-usage`
  (last 14 days).
- **Light / dark:** the dashboard follows the Windows setting; the ◐ button switches it.
- **Forgot the admin password:** stop the server and run `python server.py --reset-admin`.
  A new setup key is printed.
- **Wrong IP in the install command** (several network cards, or a VPN): start with
  `python server.py --public-url http://<correct-ip>:8787`.
- **Remove the agent from a machine:** open the machine in the dashboard, expand
  **Remove the agent from this computer**, and run the command on that computer. It stops the
  agent, tells the server, and deletes the files, so the dashboard shows **Uninstalled** right away.
  If the agent is deleted by hand instead, the server cannot know, so the machine shows
  **Offline** once it has not synced for 15 minutes. Installing again turns it back to Online.
- **Network:** the office LAN address is plain HTTP. For access from other networks use the HTTPS
  address from a cloud server (section 1a) or Tailscale (section 1b); never forward port 8787 on the router.
- **New Claude model shows as "unknown":** add its price to `PRICING` in `server.py`.

## Files

| File | Purpose |
|---|---|
| `server.py` | The admin server (API, database, login) |
| `dashboard.html` | The admin dashboard |
| `agent.py` | The agent that runs on each machine |
| `install-template.ps1`, `uninstall-template.ps1` | Windows install / uninstall commands for the agent |
| `start-server.bat` | Starts the server on Windows |
| `setup-public-access.ps1` | Any-network access through Tailscale Funnel (section 1b) |
| `cloud/upload-to-cloud.ps1`, `cloud/setup-cloud.sh` | Move the server to a cloud server (section 1a) |
| `usage.db` | All data; keep it private and backed up |
| `settings.json` | Public address settings, created by the setup scripts (optional) |
| `CLAUDE.md` | Full technical project notes for developers and Claude Code |
