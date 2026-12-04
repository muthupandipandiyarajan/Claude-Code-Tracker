#!/usr/bin/env python3
"""
Claude Code usage agent - installed on each machine the admin gave access to.

Reads Claude Code's local session logs (~/.claude/projects/**/*.jsonl) and sends the token
usage of every assistant message to the admin's server, identified by this machine's
install code. Only token counts and metadata are sent (model, time, session id, project
folder name, and which Claude account is signed in: email, name, organization, plan) -
never prompt or response text, and never login tokens or API keys.

Python 3.8+ standard library only. Normally installed by the admin's install command; manual use:
    python agent.py --server http://10.0.0.5:8787 --token cut_xxx --save   # store config + sync
    python agent.py                                                       # sync using saved config
"""

import argparse
import getpass
import json
import os
import platform
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "2.4"
BATCH_SIZE = 500


def home_dir() -> Path:
    base = os.environ.get("CUT_STATE_DIR")
    return Path(base) if base else Path.home() / ".claude-usage-agent"


def claude_projects_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "projects"


# Profile fields copied from Claude Code's config. Login tokens live elsewhere
# (.credentials.json / the OS keychain) and are never read.
ACCOUNT_FIELDS = {
    "accountUuid": "uuid", "emailAddress": "email", "displayName": "name", "fullName": "full_name",
    "organizationUuid": "org_uuid", "organizationName": "org_name", "organizationType": "org_type",
    "organizationRole": "org_role", "planDisplayName": "plan", "billingType": "billing_type",
    "organizationRateLimitTier": "rate_tier",
}


def claude_account() -> dict:
    """The Claude account Claude Code is signed in with on this machine."""
    candidates = []
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        candidates.append(Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json")
    candidates.append(Path.home() / ".claude.json")
    for path in candidates:
        cfg = read_json(path, None)
        if not isinstance(cfg, dict):
            continue
        oa = cfg.get("oauthAccount")
        if isinstance(oa, dict) and oa.get("accountUuid"):
            acc = {"auth": "claude_account"}
            for src, dst in ACCOUNT_FIELDS.items():
                if isinstance(oa.get(src), str) and oa[src]:
                    acc[dst] = oa[src][:200]
            return acc
        break
    # Not signed in with a Claude account: either an API key or nothing (the key itself is never sent).
    return {"auth": "api_key" if os.environ.get("ANTHROPIC_API_KEY") else "none"}


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    os.replace(tmp, path)


def parse_line(line: bytes, is_subagent_file: bool):
    if b'"usage"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    if d.get("type") != "assistant":
        return None
    msg = d.get("message") or {}
    usage = msg.get("usage")
    model = msg.get("model") or ""
    if not usage or not model or model.startswith("<"):
        return None
    key = msg.get("id") or d.get("requestId") or d.get("uuid")
    if not key:
        return None
    cc = usage.get("cache_creation") or {}
    cw_total = int(usage.get("cache_creation_input_tokens") or 0)
    cw_1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
    cw_5m = int(cc.get("ephemeral_5m_input_tokens") or 0)
    if cw_1h + cw_5m == 0 and cw_total:
        cw_5m = cw_total
    cwd = d.get("cwd") or ""
    return {
        "key": key,
        "ts": d.get("timestamp") or "",
        "model": model,
        "session": d.get("sessionId") or "",
        "project": cwd.replace("\\", "/").rstrip("/").split("/")[-1] if cwd else "",
        "subagent": bool(d.get("isSidechain")) or is_subagent_file,
        "input": int(usage.get("input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
        "cw5m": cw_5m,
        "cw1h": cw_1h,
        "cread": int(usage.get("cache_read_input_tokens") or 0),
    }


def merge(records: dict, rec: dict) -> None:
    # one log line per content block -> the same message id repeats; keep the largest counts
    old = records.get(rec["key"])
    if old is None:
        records[rec["key"]] = rec
        return
    for f in ("input", "output", "cw5m", "cw1h", "cread"):
        old[f] = max(old[f], rec[f])


def collect(state: dict):
    root = claude_projects_dir()
    records, new_offsets = {}, {}
    if not root.is_dir():
        return records, new_offsets
    files_state = state.setdefault("files", {})
    for path in root.rglob("*.jsonl"):
        sp = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        offset = files_state.get(sp, 0)
        if size < offset:
            offset = 0
        if size == offset:
            continue
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(size - offset)
        except OSError:
            continue
        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            continue
        is_sub = "subagents" in path.parts
        for line in chunk[: last_nl + 1].splitlines():
            rec = parse_line(line, is_sub)
            if rec:
                merge(records, rec)
        new_offsets[sp] = offset + last_nl + 1
    return records, new_offsets


def post(server: str, token: str, payload: dict, path: str = "/api/ingest") -> dict:
    req = urllib.request.Request(
        server.rstrip("/") + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", "")
        except ValueError:
            msg = ""
        raise RuntimeError(f"server refused ({e.code}) {msg}".strip()) from None


def sync(server: str, token: str) -> tuple:
    state_file = home_dir() / "state.json"
    state = read_json(state_file, {"files": {}})
    records, new_offsets = collect(state)
    recs = list(records.values())
    meta = {"host": socket.gethostname(), "os_user": getpass.getuser(),
            "agent_version": VERSION, "os": platform.platform(terse=True),
            "account": claude_account()}
    name = ""
    # always send at least one (possibly empty) batch: doubles as a heartbeat + token check
    for i in range(0, max(len(recs), 1), BATCH_SIZE):
        res = post(server, token, dict(meta, records=recs[i:i + BATCH_SIZE]))
        name = res.get("machine", name)
    state["files"].update(new_offsets)
    state["last_sync"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    write_json(state_file, state)
    if res.get("latest_agent") and res["latest_agent"] != VERSION:
        self_update(server)
    follow_server(server, token, res.get("server"))
    return len(recs), name


def follow_server(current: str, token: str, new) -> None:
    """The admin gave the server a new address (e.g. a public HTTPS one, so this machine can report
    from any network). Switch the saved address - but only after the new address accepts this
    machine's code, so a wrong address can never cut the agent off."""
    new = str(new or "").strip().rstrip("/")
    if not new.startswith(("https://", "http://")) or new == current.rstrip("/"):
        return
    cfg_file = home_dir() / "config.json"
    cfg = read_json(cfg_file, {})
    if str(cfg.get("server") or "").rstrip("/") != current.rstrip("/"):
        return  # this run used a --server / env override; leave the saved settings alone
    try:
        if not post(new, token, {}, "/api/ping").get("ok"):
            return
    except (urllib.error.URLError, OSError, RuntimeError, ValueError):
        return  # not reachable yet; try again on the next sync
    cfg["server"] = new
    write_json(cfg_file, cfg)
    # Re-send the whole history once to the new address: whatever reached only the old server
    # since it was copied is not lost. The server ignores duplicates.
    try:
        (home_dir() / "state.json").unlink()
    except OSError:
        pass
    print(f"server address changed to {new}; history will be re-sent once", flush=True)


def self_update(server: str) -> None:
    """Replace this installed agent with the server's newer copy (used from the next run on)."""
    me = Path(__file__).resolve()
    if me.parent != home_dir().resolve():
        return  # only update the installed copy, not a script run from elsewhere
    try:
        with urllib.request.urlopen(server.rstrip("/") + "/agent.py", timeout=60) as resp:
            code = resp.read()
        if b"def main()" not in code:
            return
        tmp = me.with_suffix(".new")
        tmp.write_bytes(code)
        os.replace(tmp, me)
        print("agent updated from server", flush=True)
    except (urllib.error.URLError, OSError):
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Send Claude Code token usage to the admin's server")
    ap.add_argument("--server", help="admin server URL, e.g. http://10.0.0.5:8787")
    ap.add_argument("--token", help="this machine's install code (cut_...)")
    ap.add_argument("--save", action="store_true", help="store --server/--token for later runs")
    ap.add_argument("--interval", type=int, default=0, help="keep running, sync every N seconds")
    ap.add_argument("--reset", action="store_true", help="resend all history (server de-duplicates)")
    ap.add_argument("--uninstall", action="store_true",
                    help="tell the server this machine's agent is being removed (the dashboard shows 'Uninstalled')")
    args = ap.parse_args()

    cfg_file = home_dir() / "config.json"
    cfg = read_json(cfg_file, {})
    server = args.server or os.environ.get("CUT_SERVER") or cfg.get("server")
    token = args.token or os.environ.get("CUT_TOKEN") or cfg.get("token")
    if args.uninstall:
        if not server or not token:
            print("No saved agent settings found, so the server could not be told.", file=sys.stderr)
            sys.exit(1)
        try:
            post(server, token, {}, "/api/uninstall")
            print("Server told: this machine now shows as Uninstalled.")
        except (urllib.error.URLError, OSError, RuntimeError) as e:
            print(f"Could not reach the server ({e}); the dashboard will show Offline instead.", file=sys.stderr)
            sys.exit(1)
        return
    if not server or not token:
        ap.error("no saved config: pass --server and --token (use --save to remember them)")
    if args.save:
        write_json(cfg_file, {"server": server, "token": token})
    if args.reset:
        try:
            (home_dir() / "state.json").unlink()
        except OSError:
            pass

    while True:
        try:
            n, name = sync(server, token)
            print(f"[{time.strftime('%H:%M:%S')}] synced {n} new messages as machine '{name}'", flush=True)
        except (urllib.error.URLError, OSError, RuntimeError) as e:
            print(f"[{time.strftime('%H:%M:%S')}] sync failed: {e}", file=sys.stderr, flush=True)
            if not args.interval:
                sys.exit(1)
        if not args.interval:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
