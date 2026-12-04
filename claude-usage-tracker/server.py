#!/usr/bin/env python3
"""
Claude Code usage tracker - admin server.

The admin (who holds the Claude account) registers each machine here and gets a one-line
install command per machine. The agent on that machine then reports its Claude Code token
usage. Only the admin can log in and see:
  * how many machines were given access, which are online, which were revoked
  * how many tokens each machine consumed (input / output / cache), and its share

Python 3.8+ standard library only.
    python server.py                  # http://0.0.0.0:8787
    python server.py --port 9000 --public-url http://10.0.0.5:9000
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
MAX_BODY = 20 * 1024 * 1024
SESSION_DAYS = 7
ONLINE_MINUTES = 15          # agent syncs every 10 min; no sync within this window -> "offline"
COOKIE = "cut_session"
# Claude account fields the agent may report (never credentials)
ACCOUNT_KEYS = ("uuid", "email", "name", "full_name", "org_uuid", "org_name", "org_type",
                "org_role", "plan", "billing_type", "rate_tier")


UPDATE_PS1 = r"""# Updates an installed Claude usage agent to the server's latest version.
$Dir = Join-Path $env:USERPROFILE '.claude-usage-agent'
$agent = Join-Path $Dir 'agent.py'
if (-not (Test-Path (Join-Path $Dir 'config.json'))) { Write-Error 'The agent is not installed on this machine. Use the install command instead.'; return }
Invoke-WebRequest -UseBasicParsing -Uri '__SERVER__/agent.py' -OutFile $agent
$py = (Get-ScheduledTask -TaskName 'ClaudeUsageAgent' -ErrorAction SilentlyContinue).Actions.Execute
if (-not $py) { $py = 'python' }
& $py $agent
Write-Host 'Agent updated. It now also reports the signed-in Claude account.' -ForegroundColor Green
"""


def agent_version():
    m = re.search(r'^VERSION = "([^"]+)"', (HERE / "agent.py").read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else ""

# ---------------------------------------------------------------- pricing (weights only)
# USD per million tokens: (input, output, cache_read). Cache writes: 5m = 1.25x input,
# 1h = 2x input. Used only to weight usage so an Opus token counts more than a Haiku token.
PRICING = {
    "claude-fable-5-1": (10.0, 50.0, 0.25), "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.00), "claude-mythos-5": (10.0, 50.0, 1.00),
    "claude-opus-5-5": (4.0, 20.0, 0.20), "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50), "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50), "claude-opus-4-5": (5.0, 25.0, 0.50),
    "claude-opus-4": (15.0, 75.0, 1.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20), "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-haiku-4-5": (1.0, 5.0, 0.10),
    "claude-3-5-haiku": (0.80, 4.0, 0.08),
}
FALLBACK_PRICE = (3.0, 15.0, 0.30)
_PREFIXES = sorted(PRICING, key=len, reverse=True)


def price_for(model):
    m = (model or "").lower()
    for p in _PREFIXES:
        if m.startswith(p):
            return PRICING[p], True
    return FALLBACK_PRICE, False


def cost_of(model, i, o, c5, c1, cr):
    (pi, po, pr), _ = price_for(model)
    return (i * pi + o * po + c5 * pi * 1.25 + c1 * pi * 2.0 + cr * pr) / 1_000_000


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000).hex()


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    username TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS machines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, assignee TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    token_hash TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL, code_issued_at TEXT NOT NULL,
    enrolled_at TEXT, last_sync TEXT,
    hostname TEXT, os_user TEXT, agent_version TEXT,
    revoked_at TEXT, uninstalled_at TEXT, current_account TEXT, group_id INTEGER);
CREATE TABLE IF NOT EXISTS user_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE, description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS machine_hosts (
    machine_id INTEGER NOT NULL, hostname TEXT NOT NULL, os_user TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    PRIMARY KEY (machine_id, hostname, os_user));
CREATE TABLE IF NOT EXISTS usage (
    machine_id INTEGER NOT NULL, key TEXT NOT NULL, ts TEXT NOT NULL, model TEXT NOT NULL,
    session TEXT, project TEXT, subagent INTEGER NOT NULL DEFAULT 0,
    input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,
    cw5m INTEGER NOT NULL DEFAULT 0, cw1h INTEGER NOT NULL DEFAULT 0,
    cread INTEGER NOT NULL DEFAULT 0, account TEXT,
    PRIMARY KEY (machine_id, key));
CREATE TABLE IF NOT EXISTS machine_accounts (
    machine_id INTEGER NOT NULL, account TEXT NOT NULL, auth TEXT NOT NULL,
    email TEXT, name TEXT, org_uuid TEXT, org_name TEXT, org_type TEXT, org_role TEXT,
    plan TEXT, billing_type TEXT, rate_tier TEXT,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    PRIMARY KEY (machine_id, account));
CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage(ts);
CREATE INDEX IF NOT EXISTS idx_usage_m_ts ON usage(machine_id, ts);
"""

UPSERT = """
INSERT INTO usage (machine_id, key, ts, model, session, project, subagent,
                   input, output, cw5m, cw1h, cread, account)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(machine_id, key) DO UPDATE SET
    account = coalesce(usage.account, excluded.account),
    input  = max(usage.input,  excluded.input),
    output = max(usage.output, excluded.output),
    cw5m   = max(usage.cw5m,   excluded.cw5m),
    cw1h   = max(usage.cw1h,   excluded.cw1h),
    cread  = max(usage.cread,  excluded.cread)
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # migrate databases created by older versions
        for table, col, typ in (("machines", "uninstalled_at", "TEXT"), ("machines", "current_account", "TEXT"),
                                ("usage", "account", "TEXT"), ("machines", "group_id", "INTEGER")):
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_usage_m_acc ON usage(machine_id, account)")
        self.db.commit()
        self.lock = threading.RLock()

    def q(self, sql, params=()):
        with self.lock:
            return self.db.execute(sql, params).fetchall()

    def x(self, sql, params=()):
        with self.lock, self.db:
            return self.db.execute(sql, params)

    # ---- admins & sessions
    def has_admin(self):
        return bool(self.q("SELECT 1 FROM admins LIMIT 1"))

    def create_admin(self, username, password):
        salt = secrets.token_bytes(16)
        self.x("INSERT OR REPLACE INTO admins VALUES (?,?,?,?)",
               (username, hash_pw(password, salt), salt.hex(), now_iso()))

    def check_admin(self, username, password):
        rows = self.q("SELECT pw_hash, salt FROM admins WHERE username=?", (username,))
        if not rows:
            hash_pw(password, b"0" * 16)  # same timing for unknown users
            return False
        return hmac.compare_digest(rows[0]["pw_hash"], hash_pw(password, bytes.fromhex(rows[0]["salt"])))

    def new_session(self, username):
        tok = secrets.token_urlsafe(32)
        self.x("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        self.x("INSERT INTO sessions VALUES (?,?,?)",
               (hash_token(tok), username, time.time() + SESSION_DAYS * 86400))
        return tok

    def session_user(self, tok):
        if not tok:
            return None
        rows = self.q("SELECT username, expires FROM sessions WHERE token_hash=?", (hash_token(tok),))
        if rows and rows[0]["expires"] > time.time():
            return rows[0]["username"]
        return None

    def end_session(self, tok):
        if tok:
            self.x("DELETE FROM sessions WHERE token_hash=?", (hash_token(tok),))

    # ---- machines
    def add_machine(self, name, assignee, notes, group_id=None):
        tok = "cut_" + secrets.token_urlsafe(24)
        ts = now_iso()
        cur = self.x("""INSERT INTO machines (name, assignee, notes, token_hash, created_at, code_issued_at, group_id)
                        VALUES (?,?,?,?,?,?,?)""", (name, assignee, notes, hash_token(tok), ts, ts, group_id))
        return cur.lastrowid, tok

    # ---- user groups (teams)
    def group_exists(self, gid):
        return bool(self.q("SELECT 1 FROM user_groups WHERE id=?", (gid,)))

    def add_group(self, name, description):
        try:
            return self.x("INSERT INTO user_groups (name, description, created_at) VALUES (?,?,?)",
                          (name, description, now_iso())).lastrowid
        except sqlite3.IntegrityError:
            return None  # name already used

    def update_group(self, gid, name=None, description=None):
        try:
            cur = self.x("UPDATE user_groups SET name=coalesce(?,name), description=coalesce(?,description) WHERE id=?",
                         (name, description, gid))
        except sqlite3.IntegrityError:
            return "duplicate"
        return "ok" if cur.rowcount else "missing"

    def delete_group(self, gid):
        # machines stay; they just become ungrouped
        with self.lock, self.db:
            self.db.execute("UPDATE machines SET group_id=NULL WHERE group_id=?", (gid,))
            return self.db.execute("DELETE FROM user_groups WHERE id=?", (gid,)).rowcount

    def regenerate(self, mid):
        tok = "cut_" + secrets.token_urlsafe(24)
        cur = self.x("UPDATE machines SET token_hash=?, code_issued_at=?, revoked_at=NULL WHERE id=?",
                     (hash_token(tok), now_iso(), mid))
        return tok if cur.rowcount else None

    def machine_by_token(self, tok):
        rows = self.q("SELECT * FROM machines WHERE token_hash=?", (hash_token(tok),))
        return rows[0] if rows else None

    @staticmethod
    def clean_account(acc):
        """Normalise the agent's account report. Returns None for agents older than v2.2."""
        if not isinstance(acc, dict):
            return None
        auth = str(acc.get("auth") or "none")[:20]
        out = {k: str(acc[k])[:200] for k in ACCOUNT_KEYS if acc.get(k)}
        out["auth"] = auth
        # key that identifies the account on this machine
        out["account"] = out.get("uuid") or ("api-key" if auth == "api_key" else "not-signed-in")
        return out

    def ingest(self, m, host, os_user, version, records, account=None):
        acc = self.clean_account(account)
        acc_key = acc["account"] if acc else None
        rows = []
        for r in records:
            if not isinstance(r, dict) or not r.get("key") or not r.get("ts"):
                continue
            rows.append((m["id"], str(r["key"])[:200], str(r["ts"])[:40], str(r.get("model", ""))[:100],
                         str(r.get("session", ""))[:100], str(r.get("project", ""))[:200],
                         1 if r.get("subagent") else 0,
                         int(r.get("input") or 0), int(r.get("output") or 0),
                         int(r.get("cw5m") or 0), int(r.get("cw1h") or 0), int(r.get("cread") or 0),
                         acc_key))
        ts = now_iso()
        with self.lock, self.db:
            self.db.executemany(UPSERT, rows)
            if acc:
                self.db.execute(
                    """INSERT INTO machine_accounts (machine_id, account, auth, email, name, org_uuid, org_name,
                           org_type, org_role, plan, billing_type, rate_tier, first_seen, last_seen)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(machine_id, account) DO UPDATE SET
                           auth=excluded.auth, email=excluded.email, name=excluded.name,
                           org_uuid=excluded.org_uuid, org_name=excluded.org_name, org_type=excluded.org_type,
                           org_role=excluded.org_role, plan=excluded.plan, billing_type=excluded.billing_type,
                           rate_tier=excluded.rate_tier, last_seen=excluded.last_seen""",
                    (m["id"], acc["account"], acc["auth"], acc.get("email"), acc.get("name") or acc.get("full_name"),
                     acc.get("org_uuid"), acc.get("org_name"), acc.get("org_type"), acc.get("org_role"),
                     acc.get("plan"), acc.get("billing_type"), acc.get("rate_tier"), ts, ts))
                self.db.execute("UPDATE machines SET current_account=? WHERE id=?", (acc["account"], m["id"]))
            # a sync after an uninstall means the agent was installed again
            self.db.execute("""UPDATE machines SET last_sync=?, enrolled_at=coalesce(enrolled_at, ?),
                               hostname=?, os_user=?, agent_version=?, uninstalled_at=NULL WHERE id=?""",
                            (ts, ts, host, os_user, version, m["id"]))
            self.db.execute("""INSERT INTO machine_hosts VALUES (?,?,?,?,?)
                               ON CONFLICT(machine_id, hostname, os_user) DO UPDATE SET last_seen=excluded.last_seen""",
                            (m["id"], host, os_user, ts, ts))
        return len(rows)

    # ---- reporting
    @staticmethod
    def _range(hours, col="ts"):
        if hours > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
            return f"WHERE {col} >= ?", [cutoff]
        return "", []

    @staticmethod
    def _local_day(hr):
        try:
            return (datetime.strptime(hr, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
                    .astimezone().strftime("%Y-%m-%d"))
        except ValueError:
            return hr[:10]

    @staticmethod
    def _account_dict(a):
        return {k: a[k] for k in ("account", "auth", "email", "name", "org_uuid", "org_name", "org_type",
                                  "org_role", "plan", "billing_type", "rate_tier", "first_seen", "last_seen")}

    def _status(self, m):
        if m["revoked_at"]:
            return "revoked"
        if m["uninstalled_at"]:
            return "uninstalled"
        if not m["enrolled_at"]:
            return "waiting"
        last = datetime.strptime(m["last_sync"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return "online" if datetime.now(timezone.utc) - last < timedelta(minutes=ONLINE_MINUTES) else "offline"

    def overview(self, hours, group=None):
        """group: None = all machines, 0 = ungrouped machines, N = machines in group N.
        A machine's share is always its share of the whole account; totals, models, daily and
        counts cover only the selected group."""
        where, params = self._range(hours)
        machines = self.q("SELECT * FROM machines ORDER BY id")
        group_of = {m["id"]: (m["group_id"] or 0) for m in machines}
        in_scope = (lambda mid: True) if group is None else (lambda mid: group_of.get(mid, 0) == group)
        group_names = {g["id"]: g for g in self.q("SELECT * FROM user_groups ORDER BY name COLLATE NOCASE")}
        hosts = {}
        for h in self.q("SELECT machine_id, hostname, os_user, last_seen FROM machine_hosts ORDER BY last_seen DESC"):
            hosts.setdefault(h["machine_id"], []).append(
                {"hostname": h["hostname"], "os_user": h["os_user"], "last_seen": h["last_seen"]})
        grouped = self.q(f"""
            SELECT machine_id, model, substr(ts,1,13) hr, count(*) n, sum(input) i, sum(output) o,
                   sum(cw5m) c5, sum(cw1h) c1, sum(cread) cr
            FROM usage {where} GROUP BY machine_id, model, hr""", params)
        sess = {r["machine_id"]: r for r in self.q(f"""
            SELECT machine_id, count(DISTINCT session) s, max(ts) last FROM usage {where}
            GROUP BY machine_id""", params)}
        last_activity = {r["machine_id"]: r["last"] for r in self.q(
            "SELECT machine_id, max(ts) last FROM usage GROUP BY machine_id")}
        accounts = {}
        for a in self.q("SELECT * FROM machine_accounts ORDER BY last_seen DESC"):
            accounts.setdefault(a["machine_id"], []).append(self._account_dict(a))

        stats, models, daily, unknown = {}, {}, {}, set()
        tot = dict(cost=0.0, messages=0, input=0, output=0, cache_write=0, cache_read=0)        # whole account
        scope = dict(cost=0.0, messages=0, input=0, output=0, cache_write=0, cache_read=0)      # selected group
        for r in grouped:
            c = cost_of(r["model"], r["i"], r["o"], r["c5"], r["c1"], r["cr"])
            s = stats.setdefault(r["machine_id"], dict(cost=0.0, messages=0, input=0, output=0,
                                                         cache_write=0, cache_read=0, by_model={}))
            buckets = (s, tot, scope) if in_scope(r["machine_id"]) else (s, tot)
            for d in buckets:
                d["cost"] += c
                d["messages"] += r["n"]
                d["input"] += r["i"]
                d["output"] += r["o"]
                d["cache_write"] += r["c5"] + r["c1"]
                d["cache_read"] += r["cr"]
            s["by_model"][r["model"]] = s["by_model"].get(r["model"], 0.0) + c
            if not in_scope(r["machine_id"]):
                continue
            if not price_for(r["model"])[1]:
                unknown.add(r["model"])
            md = models.setdefault(r["model"], dict(model=r["model"], cost=0.0, messages=0, tokens=0))
            md["cost"] += c
            md["messages"] += r["n"]
            md["tokens"] += r["i"] + r["o"] + r["c5"] + r["c1"] + r["cr"]
            dd = daily.setdefault(self._local_day(r["hr"]), {})
            dd[str(r["machine_id"])] = dd.get(str(r["machine_id"]), 0) + r["i"] + r["o"] + r["c5"] + r["c1"] + r["cr"]

        total_cost = tot["cost"] or 1.0
        out = []
        for idx, m in enumerate(machines):
            s = stats.get(m["id"], dict(cost=0.0, messages=0, input=0, output=0, cache_write=0,
                                        cache_read=0, by_model={}))
            hl = hosts.get(m["id"], [])
            out.append({
                "id": m["id"], "name": m["name"], "assignee": m["assignee"], "notes": m["notes"],
                "status": self._status(m), "created_at": m["created_at"],
                "code_issued_at": m["code_issued_at"], "enrolled_at": m["enrolled_at"],
                "last_sync": m["last_sync"], "revoked_at": m["revoked_at"],
                "uninstalled_at": m["uninstalled_at"],
                "hostname": m["hostname"], "os_user": m["os_user"], "agent_version": m["agent_version"],
                "hosts": hl, "shared_code": len({h["hostname"] for h in hl}) > 1,
                "last_activity": last_activity.get(m["id"]),
                "sessions": sess[m["id"]]["s"] if m["id"] in sess else 0,
                "messages": s["messages"], "input": s["input"], "output": s["output"],
                "cache_write": s["cache_write"], "cache_read": s["cache_read"],
                "tokens": s["input"] + s["output"] + s["cache_write"] + s["cache_read"],
                "cost": s["cost"], "share": s["cost"] / total_cost * 100 if tot["cost"] else 0.0,
                "top_model": max(s["by_model"], key=s["by_model"].get) if s["by_model"] else "",
                # Claude account currently signed in (most recently reported) + every account seen
                "account": next((a for a in accounts.get(m["id"], []) if a["account"] == m["current_account"]),
                                accounts[m["id"]][0] if m["id"] in accounts else None),
                "accounts_seen": len(accounts.get(m["id"], [])),
                "group_id": m["group_id"] if m["group_id"] in group_names else None,
                "group": group_names[m["group_id"]]["name"] if m["group_id"] in group_names else "",
                "color_index": idx,  # stable colour, whatever filter is applied
            })

        # per-group summary (always over all machines, so the team cards can be compared)
        def summary(gid, name, description, ms):
            return {"id": gid, "name": name, "description": description, "machines": len(ms),
                    "online": sum(1 for m in ms if m["status"] == "online"),
                    "active": sum(1 for m in ms if m["status"] in ("online", "offline", "waiting")),
                    "tokens": sum(m["tokens"] for m in ms), "messages": sum(m["messages"] for m in ms),
                    "share": sum(m["share"] for m in ms)}
        groups = [summary(g["id"], g["name"], g["description"], [m for m in out if m["group_id"] == g["id"]])
                  for g in group_names.values()]
        ungrouped = [m for m in out if not m["group_id"]]
        if ungrouped:
            groups.append(summary(0, "Ungrouped", "Machines not in any group", ungrouped))

        out = [m for m in out if group is None or (m["group_id"] or 0) == group]
        counts = {k: sum(1 for m in out if m["status"] == k)
                  for k in ("online", "offline", "waiting", "revoked", "uninstalled")}
        counts["issued"] = len(out) - counts["revoked"]
        counts["used_in_range"] = sum(1 for m in out if m["messages"])
        scope["tokens"] = scope["input"] + scope["output"] + scope["cache_write"] + scope["cache_read"]
        scope["account_share"] = scope["cost"] / total_cost * 100 if tot["cost"] else 0.0
        mlist = sorted(models.values(), key=lambda v: -v["cost"])
        scope_cost = scope["cost"] or 1.0
        for md in mlist:
            md["share"] = md["cost"] / scope_cost * 100
        return {
            "generated_at": now_iso(), "hours": hours, "totals": scope, "counts": counts,
            "group": group, "groups": groups,
            "machines": out, "models": mlist,
            "daily": [{"day": d, "by": daily[d]} for d in sorted(daily)],
            "unknown_models": sorted(unknown),
        }

    def machine_detail(self, mid, hours):
        ms = self.q("SELECT id, current_account FROM machines WHERE id=?", (mid,))
        if not ms:
            return None
        where, params = self._range(hours)
        where = (where + " AND" if where else "WHERE") + " machine_id=?"
        params = params + [mid]
        daily, models, projects = {}, {}, {}
        for r in self.q(f"""SELECT model, project, substr(ts,1,13) hr, count(*) n, sum(input) i,
                            sum(output) o, sum(cw5m) c5, sum(cw1h) c1, sum(cread) cr
                            FROM usage {where} GROUP BY model, project, hr""", params):
            tokens = r["i"] + r["o"] + r["c5"] + r["c1"] + r["cr"]
            c = cost_of(r["model"], r["i"], r["o"], r["c5"], r["c1"], r["cr"])
            d = daily.setdefault(self._local_day(r["hr"]), dict(input=0, output=0, cache_write=0, cache_read=0))
            d["input"] += r["i"]
            d["output"] += r["o"]
            d["cache_write"] += r["c5"] + r["c1"]
            d["cache_read"] += r["cr"]
            md = models.setdefault(r["model"], dict(model=r["model"], messages=0, tokens=0, output=0, cost=0.0))
            md["messages"] += r["n"]
            md["tokens"] += tokens
            md["output"] += r["o"]
            md["cost"] += c
            pj = projects.setdefault(r["project"] or "(unknown)", dict(project=r["project"] or "(unknown)",
                                                                       messages=0, tokens=0, cost=0.0))
            pj["messages"] += r["n"]
            pj["tokens"] += tokens
            pj["cost"] += c
        sessions = [dict(r) for r in self.q(f"""
            SELECT session, min(ts) start, max(ts) end, count(*) messages, max(project) project,
                   sum(input+output+cw5m+cw1h+cread) tokens, sum(output) output
            FROM usage {where} GROUP BY session ORDER BY end DESC LIMIT 25""", params)]
        # every Claude account seen on this machine, with its usage in the selected range
        used = {r["account"]: r for r in self.q(f"""
            SELECT account, count(*) messages, sum(input+output+cw5m+cw1h+cread) tokens
            FROM usage {where} GROUP BY account""", params)}
        accounts = []
        for a in self.q("SELECT * FROM machine_accounts WHERE machine_id=? ORDER BY last_seen DESC", (mid,)):
            d = self._account_dict(a)
            u = used.pop(a["account"], None)
            d["messages"], d["tokens"] = (u["messages"], u["tokens"]) if u else (0, 0)
            d["current"] = a["account"] == ms[0]["current_account"]
            accounts.append(d)
        accounts.sort(key=lambda d: not d["current"])  # current account first, rest by last seen
        if None in used:  # usage synced before account tracking existed
            u = used[None]
            accounts.append({"account": None, "auth": "unknown", "messages": u["messages"], "tokens": u["tokens"]})
        return {
            "accounts": accounts,
            "daily": [dict(day=k, **v) for k, v in sorted(daily.items())],
            "models": sorted(models.values(), key=lambda v: -v["tokens"]),
            "projects": sorted(projects.values(), key=lambda v: -v["tokens"])[:15],
            "sessions": sessions,
        }


# ---------------------------------------------------------------- HTTP
class LoginLimiter:
    def __init__(self):
        self.fails = {}
        self.lock = threading.Lock()

    def blocked(self, ip):
        with self.lock:
            n, until = self.fails.get(ip, (0, 0))
            return until > time.time()

    def fail(self, ip):
        with self.lock:
            n, _ = self.fails.get(ip, (0, 0))
            n += 1
            self.fails[ip] = (n, time.time() + (60 if n >= 5 else 0))

    def ok(self, ip):
        with self.lock:
            self.fails.pop(ip, None)


class App:
    store = None
    setup_key = None
    public_url = ""
    trust_proxy = False   # true when an HTTPS proxy (Tailscale Funnel, Cloudflare Tunnel...) forwards to us
    port = 8787
    limiter = LoginLimiter()


SETTINGS_FILE = HERE / "settings.json"   # written by setup-public-access.ps1


def load_settings():
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def server_base(handler):
    if App.public_url:
        return App.public_url.rstrip("/")
    host = handler.headers.get("Host") or f"127.0.0.1:{App.port}"
    hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host
    if hostname in ("localhost", "127.0.0.1", "[::1]"):
        host = f"{lan_ip()}:{App.port}"
    return "http://" + host


class Handler(BaseHTTPRequestHandler):
    server_version = "ClaudeUsageTracker/2.0"

    def log_message(self, fmt, *args):
        pass

    # -- helpers
    def send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def js(self, code, obj, headers=None):
        self.send(code, json.dumps(obj), headers=headers)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > MAX_BODY:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n))

    def cookie_token(self):
        c = SimpleCookie(self.headers.get("Cookie") or "")
        return c[COOKIE].value if COOKIE in c else None

    def admin(self):
        return App.store.session_user(self.cookie_token())

    def require_admin(self, mutating=False):
        user = self.admin()
        if not user:
            self.js(401, {"error": "login required"})
            return None
        # CSRF guard for state-changing calls (cookie is also SameSite=Strict)
        if mutating and self.headers.get("X-CUT") != "1":
            self.js(403, {"error": "missing header"})
            return None
        return user

    def via_proxy(self):
        return App.trust_proxy and self.client_address[0] in ("127.0.0.1", "::1")

    def client_ip(self):
        """The real visitor IP. Behind a local HTTPS proxy every request comes from 127.0.0.1, so the
        login limiter would otherwise lock everyone out together."""
        ip = self.client_address[0]
        if self.via_proxy():
            fwd = (self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if fwd:
                return fwd[:64]
        return ip

    def is_https(self):
        if not self.via_proxy():
            return False
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            return True
        public_host = urlparse(App.public_url).hostname if App.public_url.startswith("https://") else None
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        return bool(public_host) and host == public_host.lower()

    def session_cookie(self, tok, max_age):
        # Secure only over HTTPS, so signing in over plain http on the office LAN keeps working
        secure = "; Secure" if self.is_https() else ""
        return {"Set-Cookie": f"{COOKIE}={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"}

    # -- routes
    def do_GET(self):
        url = urlparse(self.path)
        p = url.path
        qs = parse_qs(url.query)
        hours = 0
        try:
            hours = max(0, int(qs.get("hours", ["0"])[0]))
        except ValueError:
            pass

        if p in ("/", "/index.html"):
            return self.send(200, (HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/api/health":
            return self.js(200, {"ok": True})
        if p == "/agent.py":
            return self.send(200, (HERE / "agent.py").read_bytes(), "text/x-python; charset=utf-8")
        if p == "/install.ps1":
            tok = qs.get("t", [""])[0]
            m = App.store.machine_by_token(tok) if tok else None
            if not m or m["revoked_at"]:
                return self.send(403, "Write-Error 'This install code is invalid or was revoked. Ask the admin for a new one.'",
                                 "text/plain; charset=utf-8")
            script = (HERE / "install-template.ps1").read_text(encoding="utf-8")
            script = script.replace("__SERVER__", server_base(self)).replace("__TOKEN__", tok)
            return self.send(200, script, "text/plain; charset=utf-8")
        if p == "/update.ps1":
            # one-time update for agents older than v2.2 (newer agents update themselves)
            return self.send(200, UPDATE_PS1.replace("__SERVER__", server_base(self)), "text/plain; charset=utf-8")
        if p == "/uninstall.ps1":
            # no code needed: the script reads the machine's own saved config
            script = (HERE / "uninstall-template.ps1").read_text(encoding="utf-8")
            return self.send(200, script.replace("__SERVER__", server_base(self)), "text/plain; charset=utf-8")
        if p == "/api/me":
            if not App.store.has_admin():
                return self.js(200, {"setup": True})
            user = self.admin()
            return self.js(200, {"user": user}) if user else self.js(401, {"error": "login required"})
        if p == "/api/overview":
            if self.require_admin():
                g = qs.get("group", [""])[0]
                group = int(g) if g.isdigit() else None   # "" = all, "0" = ungrouped, N = group N
                if group and not App.store.group_exists(group):
                    group = None                           # deleted group -> show everything
                d = App.store.overview(hours, group)
                d["uninstall"] = self.uninstall_info()
                base = server_base(self)
                d["latest_agent"] = agent_version()
                d["update"] = {
                    "windows": f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm \'{base}/update.ps1\' | iex"',
                    "unix": (f"curl -fsSL {base}/agent.py -o ~/.claude-usage-agent/agent.py && "
                             f"python3 ~/.claude-usage-agent/agent.py"),
                }
                d["online_minutes"] = ONLINE_MINUTES
                return self.js(200, d)
            return
        m = re.fullmatch(r"/api/machines/(\d+)", p)
        if m:
            if not self.require_admin():
                return
            d = App.store.machine_detail(int(m.group(1)), hours)
            return self.js(200, d) if d else self.js(404, {"error": "not found"})
        self.js(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path).path
        mach = None
        if p in ("/api/ingest", "/api/uninstall", "/api/ping"):
            # check the machine code before reading a (possibly large) body from the internet
            auth = self.headers.get("Authorization", "")
            tok = auth[7:] if auth.startswith("Bearer ") else ""
            mach = App.store.machine_by_token(tok) if tok else None
            if not mach:
                return self.js(401, {"error": "unknown machine code"})
        else:
            try:
                if int(self.headers.get("Content-Length") or 0) > 64 * 1024:
                    return self.js(413, {"error": "request too large"})
            except ValueError:
                return self.js(400, {"error": "bad Content-Length"})
        try:
            body = self.body()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.js(400, {"error": "invalid JSON"})
        ip = self.client_ip()

        if p == "/api/ping":
            # lets an agent confirm a new server address knows its code, without changing anything
            return self.js(200, {"ok": True, "machine": mach["name"]})

        if p == "/api/ingest":
            if mach["revoked_at"]:
                return self.js(403, {"error": "this machine was revoked by the admin"})
            recs = body.get("records") or []
            if not isinstance(recs, list):
                return self.js(400, {"error": "records must be a list"})
            n = App.store.ingest(mach, str(body.get("host") or "?")[:100], str(body.get("os_user") or "?")[:100],
                                 str(body.get("agent_version") or "")[:20], recs, body.get("account"))
            # "server": the address agents should use; agents v2.3+ move to it once they can reach it
            return self.js(200, {"accepted": n, "machine": mach["name"], "latest_agent": agent_version(),
                                 "server": App.public_url.rstrip("/") if App.public_url else ""})

        if p == "/api/uninstall":
            # sent by the uninstall command so the dashboard updates at once
            auth = self.headers.get("Authorization", "")
            tok = auth[7:] if auth.startswith("Bearer ") else ""
            mach = App.store.machine_by_token(tok) if tok else None
            if not mach:
                return self.js(401, {"error": "unknown machine code"})
            App.store.x("UPDATE machines SET uninstalled_at=? WHERE id=?", (now_iso(), mach["id"]))
            return self.js(200, {"ok": True, "machine": mach["name"]})

        if p == "/api/setup":
            if App.store.has_admin():
                return self.js(409, {"error": "admin already exists"})
            if App.limiter.blocked(ip):
                return self.js(429, {"error": "too many attempts, wait a minute"})
            if not hmac.compare_digest(str(body.get("setup_key", "")).strip(), App.setup_key or "-"):
                App.limiter.fail(ip)
                return self.js(403, {"error": "wrong setup key (see the server console)"})
            user, pw = str(body.get("username", "")).strip(), str(body.get("password", ""))
            if not user or len(pw) < 8:
                return self.js(400, {"error": "username required, password at least 8 characters"})
            App.store.create_admin(user, pw)
            App.setup_key = None
            tok = App.store.new_session(user)
            return self.js(200, {"user": user}, self.session_cookie(tok, SESSION_DAYS * 86400))

        if p == "/api/login":
            if App.limiter.blocked(ip):
                return self.js(429, {"error": "too many failed attempts, wait a minute"})
            user, pw = str(body.get("username", "")).strip(), str(body.get("password", ""))
            if not App.store.check_admin(user, pw):
                App.limiter.fail(ip)
                return self.js(401, {"error": "wrong username or password"})
            App.limiter.ok(ip)
            tok = App.store.new_session(user)
            return self.js(200, {"user": user}, self.session_cookie(tok, SESSION_DAYS * 86400))

        if p == "/api/logout":
            App.store.end_session(self.cookie_token())
            return self.js(200, {"ok": True}, self.session_cookie("", 0))

        user = self.require_admin(mutating=True)
        if not user:
            return

        if p == "/api/password":
            if not App.store.check_admin(user, str(body.get("old", ""))):
                return self.js(403, {"error": "current password is wrong"})
            new = str(body.get("new", ""))
            if len(new) < 8:
                return self.js(400, {"error": "new password must be at least 8 characters"})
            App.store.create_admin(user, new)
            return self.js(200, {"ok": True})

        if p == "/api/machines":
            name = str(body.get("name", "")).strip()[:80]
            if not name:
                return self.js(400, {"error": "machine name is required"})
            ok, gid = self.group_arg(body)
            if not ok:
                return self.js(400, {"error": "that group does not exist"})
            mid, tok = App.store.add_machine(name, str(body.get("assignee", "")).strip()[:80],
                                             str(body.get("notes", "")).strip()[:300], gid)
            return self.js(200, {"id": mid, "install": self.install_info(tok)})

        if p == "/api/groups":
            name = str(body.get("name", "")).strip()[:60]
            if not name:
                return self.js(400, {"error": "group name is required"})
            gid = App.store.add_group(name, str(body.get("description", "")).strip()[:200])
            if gid is None:
                return self.js(409, {"error": f'a group named "{name}" already exists'})
            return self.js(200, {"id": gid})

        m = re.fullmatch(r"/api/groups/(\d+)/update", p)
        if m:
            name = body.get("name")
            if name is not None:
                name = str(name).strip()[:60]
                if not name:
                    return self.js(400, {"error": "group name cannot be empty"})
            desc = body.get("description")
            res = App.store.update_group(int(m.group(1)), name, None if desc is None else str(desc).strip()[:200])
            if res == "duplicate":
                return self.js(409, {"error": f'a group named "{name}" already exists'})
            return self.js(200, {"ok": True}) if res == "ok" else self.js(404, {"error": "group not found"})

        m = re.fullmatch(r"/api/machines/(\d+)/(regenerate|revoke|update)", p)
        if m:
            mid, action = int(m.group(1)), m.group(2)
            if action == "regenerate":
                tok = App.store.regenerate(mid)
                return self.js(200, {"install": self.install_info(tok)}) if tok else self.js(404, {"error": "not found"})
            if action == "revoke":
                App.store.x("UPDATE machines SET revoked_at=? WHERE id=?", (now_iso(), mid))
                return self.js(200, {"ok": True})
            if action == "update":
                App.store.x("UPDATE machines SET name=coalesce(?,name), assignee=coalesce(?,assignee), notes=coalesce(?,notes) WHERE id=?",
                            (body.get("name"), body.get("assignee"), body.get("notes"), mid))
                if "group_id" in body:  # null / 0 = remove from its group
                    ok, gid = self.group_arg(body)
                    if not ok:
                        return self.js(400, {"error": "that group does not exist"})
                    App.store.x("UPDATE machines SET group_id=? WHERE id=?", (gid, mid))
                return self.js(200, {"ok": True})
        self.js(404, {"error": "not found"})

    @staticmethod
    def group_arg(body):
        """Reads body["group_id"]: returns (valid, group id or None)."""
        g = body.get("group_id")
        if g in (None, "", 0, "0"):
            return True, None
        try:
            gid = int(g)
        except (TypeError, ValueError):
            return False, None
        return (True, gid) if App.store.group_exists(gid) else (False, None)

    def do_DELETE(self):
        if not self.require_admin(mutating=True):
            return
        path = urlparse(self.path).path
        g = re.fullmatch(r"/api/groups/(\d+)", path)
        if g:
            n = App.store.delete_group(int(g.group(1)))
            return self.js(200, {"ok": True}) if n else self.js(404, {"error": "group not found"})
        m = re.fullmatch(r"/api/machines/(\d+)", path)
        if not m:
            return self.js(404, {"error": "not found"})
        mid = int(m.group(1))
        with App.store.lock, App.store.db:
            App.store.db.execute("DELETE FROM usage WHERE machine_id=?", (mid,))
            App.store.db.execute("DELETE FROM machine_hosts WHERE machine_id=?", (mid,))
            App.store.db.execute("DELETE FROM machine_accounts WHERE machine_id=?", (mid,))
            App.store.db.execute("DELETE FROM machines WHERE id=?", (mid,))
        self.js(200, {"ok": True})

    def install_info(self, tok):
        base = server_base(self)
        return {
            "code": tok,
            "server": base,
            "windows": f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm \'{base}/install.ps1?t={tok}\' | iex"',
            "unix": (f"mkdir -p ~/.claude-usage-agent && curl -fsSL {base}/agent.py -o ~/.claude-usage-agent/agent.py && "
                     f"python3 ~/.claude-usage-agent/agent.py --server {base} --token {tok} --save && "
                     f"(crontab -l 2>/dev/null; echo '*/10 * * * * python3 ~/.claude-usage-agent/agent.py') | crontab -"),
        }

    def uninstall_info(self):
        base = server_base(self)
        return {
            "windows": f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm \'{base}/uninstall.ps1\' | iex"',
            # stop the cron job first, then tell the server, then delete the files
            "unix": (f"(crontab -l 2>/dev/null | grep -v claude-usage-agent | crontab -); "
                     f"curl -fsSL {base}/agent.py | python3 - --uninstall; rm -rf ~/.claude-usage-agent"),
        }


class ExclusiveServer(ThreadingHTTPServer):
    """On Windows, SO_REUSEADDR lets a second copy of the server bind the same port silently, and
    agents' syncs then land on either copy at random. Bind exclusively so a second copy fails."""
    daemon_threads = True
    if os.name == "nt":
        allow_reuse_address = False

        def server_bind(self):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


def main():
    ap = argparse.ArgumentParser(description="Claude Code usage tracker - admin server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--public-url", default="",
                    help="URL the machines use to reach this server, e.g. https://admin-pc.tail1234.ts.net "
                         "(default: public_url in settings.json, else this PC's LAN address)")
    ap.add_argument("--trust-proxy", action="store_true",
                    help="requests from 127.0.0.1 come through an HTTPS proxy; read the visitor IP from X-Forwarded-For")
    ap.add_argument("--db", default=str(HERE / "usage.db"))
    ap.add_argument("--reset-admin", action="store_true", help="delete the admin login so it can be set up again")
    args = ap.parse_args()

    # Claim the port first, so a second copy stops before touching the database.
    try:
        srv = ExclusiveServer((args.host, args.port), Handler)
    except OSError:
        print(f"\n  Port {args.port} is already in use. The server is probably already running in another")
        print("  window - close that window first, or use --port to pick another port.\n")
        raise SystemExit(1)

    App.store = Store(Path(args.db))
    App.port = args.port
    settings = load_settings()
    App.public_url = (args.public_url or str(settings.get("public_url") or "")).strip().rstrip("/")
    # an https public address normally reaches us through a local proxy (Caddy, Tailscale Funnel);
    # settings.json can say otherwise, e.g. on an old server that only points agents to the cloud
    if args.trust_proxy:
        App.trust_proxy = True
    elif "trust_proxy" in settings:
        App.trust_proxy = bool(settings["trust_proxy"])
    else:
        App.trust_proxy = App.public_url.startswith("https://")
    if args.reset_admin:
        App.store.x("DELETE FROM admins")
        App.store.x("DELETE FROM sessions")
        print("Admin login removed.")
    lan = f"http://{lan_ip()}:{args.port}"
    if App.public_url:
        print(f"Claude usage tracker running:  {App.public_url}   (public - machines on any network)")
        print(f"                     office LAN:  {lan}   (also http://localhost:{args.port})")
    else:
        print(f"Claude usage tracker running:  {lan}   (also http://localhost:{args.port})")
        print("  Only machines on this network can reach it. For any network, run setup-public-access.ps1")
    if not App.store.has_admin():
        App.setup_key = secrets.token_hex(4).upper()
        print("\n  FIRST-TIME SETUP: open the URL above and create the admin login.")
        print(f"  Setup key: {App.setup_key}\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
