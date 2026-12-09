"""last_resort -- wake tiers 3 and 4, for an agent that no pane can reach.

Tier 3 starts a fresh headless session of the agent's harness in its working folder.
The session gets ROOKERY_SESSION and ROOKERY_NODE, and reads its mail with `rookery inbox`.
Tier 4 sends a notice to the human. Tier 4 runs when tier 3 is off or cannot start.

Both run only when the oldest new mail has waited `after_s` seconds and is younger than
`max_age_s`, and at most once for each (agent, newest mail). An agent with no pane binding at
all, on this machine, has no route a wait could save. For it the wait is `after_s_unbound`
(default 0). A remote agent polls on its own, so it waits `after_s`. Tier 3 is off by default: each
start is a paid model call. It also needs `min_free_mb` of free memory and stays under a cap
of `max_per_hour` starts across all agents. Standard library only.
"""
import json
import os
import re
import subprocess
import time

import address_book
import turn_block

DEFAULTS = {
    "after_s": 300,
    "after_s_unbound": 0,
    "max_age_s": 86400,
    "headless": {
        "enabled": False,
        "min_free_mb": 4096,
        "max_per_hour": 4,
        "argv": {"claude": ["claude", "-p", "{text}", "--allowedTools", "Bash(rookery:*)",
                            "--setting-sources", "project,local"]},
    },
    "human": [["notify-send", "-a", "rookery", "Rookery: {name} cannot be reached", "{text}"]],
}

_TOKEN = re.compile(r"\{(text|name|session)\}")


def settings(config) -> dict:
    """The "last_resort" table of the config, laid over DEFAULTS."""
    got = (config or {}).get("last_resort") or {}
    out = dict(DEFAULTS, **got)
    out["headless"] = dict(DEFAULTS["headless"], **(got.get("headless") or {}))
    return out


def _fill(argv, vals):
    return [_TOKEN.sub(lambda m: vals[m.group(1)], a) for a in argv]


def free_mb():
    """MemAvailable from /proc/meminfo in MB, or None when the file gives no value."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _record_path(root, agent_id):
    return os.path.join(root, "postmaster", "last_resort", agent_id + ".json")


def _read(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _starts_in_last_hour(root, now_ts):
    d = _read(os.path.join(root, "postmaster", "last_resort", "starts.json"), {})
    starts = d.get("starts") if isinstance(d, dict) else None
    return [t for t in (starts or []) if isinstance(t, (int, float)) and now_ts - t < 3600]


def spawn(argv, cwd, env, log_path):
    """Start argv detached from this process. Its output goes to log_path."""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "ab") as out:
        subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                         stderr=subprocess.STDOUT, start_new_session=True)


def _headless(cfg, root, ident, addr, text, newest, now_ts):
    """Start tier 3. Returns (result, reason). The result takes one of: pushed, skipped, failed."""
    h = cfg["headless"]
    if not h.get("enabled"):
        return "skipped", "headless:off"
    harness = (addr or {}).get("harness")
    argv = (h.get("argv") or {}).get(harness)
    if not argv:
        return "skipped", f"headless:no-argv-for-{harness or 'unknown'}"
    cwd = (addr or {}).get("cwd")
    if not cwd or not os.path.isdir(cwd):
        return "skipped", "headless:no-cwd"
    mb = free_mb()
    if mb is None or mb < h.get("min_free_mb", 0):
        return "skipped", f"headless:memory ({mb} MB free)"
    starts = _starts_in_last_hour(root, now_ts)
    if len(starts) >= h.get("max_per_hour", 0):
        return "skipped", f"headless:cap ({len(starts)} starts in the last hour)"
    prompt = (f"You are agent {ident['name']} of Rookery session {ident['sname']}. No pane could "
              f"reach you, so this fresh session was started for your mail. {text} "
              f"Read the mail, then do what it asks and reply with rookery.")
    env = dict(os.environ, ROOKERY_SESSION=ident["sname"], ROOKERY_NODE=ident["name"],
               ROOKERY_HARNESS=harness)
    log_path = os.path.join(root, "postmaster", "last_resort", f"{ident['agent_id']}-{newest}.log")
    try:
        spawn(_fill(argv, {"text": prompt, "name": ident["name"], "session": ident["sname"]}),
              cwd, env, log_path)
    except OSError as exc:
        return "failed", f"headless:{exc.strerror or exc}"
    try:
        turn_block.write_json_atomic(os.path.join(root, "postmaster", "last_resort", "starts.json"),
                                     {"starts": starts + [now_ts]})
    except OSError as exc:        # the start happened; only the cap record is missing
        return "pushed", f"headless:starts-record-failed ({exc.strerror or exc})"
    return "pushed", None


def _human(cfg, ident, text, run):
    """Run tier 4. Returns (result, reason)."""
    entries = cfg.get("human") or []
    if not entries:
        return "skipped", "human:off"
    vals = {"text": text, "name": ident["name"], "session": ident["sname"]}
    errors = []
    for argv in entries:
        try:
            r = run(_fill(argv, vals), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{argv[0]}: {exc}")
            continue
        if r.returncode == 0:
            return "pushed", None
        errors.append(f"{argv[0]} exited {r.returncode}")
    return "failed", "; ".join(errors)


def run(conn, root, config, ident, rows, text, now_ts, run=subprocess.run, human_text=None,
        unbound=False):
    """Try tier 3, then tier 4, for an agent that no pane reached. `rows` are its new mail rows,
    oldest first. Returns (outcome, tries). The outcome is headless-started, human-notified,
    or None when nothing ran (too early, too old, already done for this mail, both tiers off).
    Each try in the list has the shape that postmaster.deliver gives.
    `text` goes to the headless session, which has ROOKERY_SESSION and ROOKERY_NODE set.
    `human_text`, when given, goes to the human notice instead.
    `unbound` is True when the agent has no pane binding: the wait is then `after_s_unbound`.
    """
    cfg = settings(config)
    aid, newest = ident["agent_id"], rows[-1]["id"]
    if not turn_block.is_safe_name(aid):
        return None, []
    rec_path = _record_path(root, aid)
    rec = _read(rec_path, {})
    if isinstance(rec, dict) and isinstance(rec.get("newest"), int) and rec["newest"] >= newest:
        return None, []
    marks = ",".join("?" * len(rows))
    oldest = conn.execute(f"SELECT MIN(created_at) FROM inbox WHERE id IN ({marks})",
                          [r["id"] for r in rows]).fetchone()[0]
    if oldest is None:
        return None, []
    age = now_ts - oldest
    found = address_book.lookup(conn, agent_id=aid)
    addr = found[0] if found else None
    # only an agent that runs on this machine counts as unbound: a remote node polls on its own
    local = bool(addr) and addr.get("host") in address_book.host_names()
    wait = cfg["after_s_unbound"] if unbound and local else cfg["after_s"]
    if age < wait or age > cfg["max_age_s"]:
        return None, []
    attempts = []
    result, reason = _headless(cfg, root, ident, addr, text, newest, now_ts)
    attempts.append({"tier": 3, "kind": "headless", "value": (addr or {}).get("cwd"),
                     "result": result, "reason": reason})
    outcome = "headless-started" if result == "pushed" else None
    if outcome is None:
        result, reason = _human(cfg, ident, human_text or text, run)
        attempts.append({"tier": 4, "kind": "human", "value": None, "result": result,
                         "reason": reason})
        if result != "skipped":
            outcome = "human-notified" if result == "pushed" else "human-notice-failed"
    if outcome is None:
        return None, attempts
    # one try per newest mail: a failed tier-4 notice is in the delivery log, and the next mail tries again
    try:
        turn_block.write_json_atomic(rec_path, {"newest": newest, "outcome": outcome, "at": now_ts})
    except OSError as exc:        # the tier ran; only the once-per-mail record is missing
        attempts.append({"tier": 0, "kind": "record", "value": rec_path, "result": "failed",
                         "reason": str(exc)})
    return outcome, attempts
