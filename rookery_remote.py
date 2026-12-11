"""rookery_remote -- the remote check: an agent on another machine checks the mailroom for its own mail
(research R8 of spec 005). `check_once` does one GET /inbox, applies the push rules, types one notice into the
agent's own pane, and remembers the announced ids in ~/.rookery/remote/NODE.json."""
import argparse
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import turn_block

CHECK_TIMEOUT = 10          # seconds per socket operation
CHECK_DEADLINE = 20         # seconds for the whole reply: a server that drips bytes cannot hold a hook
MAX_REPLY = 1_000_000       # bytes: a larger reply is refused, not read into memory
BACKOFF_START, BACKOFF_MAX = 30, 600   # a pane command that fails is not retyped on every check


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would carry the Authorization header to the new host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused ({code})", headers, fp)


def _state_path(node):
    return os.path.join(os.path.expanduser("~"), ".rookery", "remote", node + ".json")


def _load_state(node):
    """{"announced": set of ids, "retry_after": epoch, "delay": seconds}; a bad file counts as empty."""
    try:
        with open(_state_path(node)) as fh:
            d = json.load(fh)
        return {"announced": {int(x) for x in d.get("announced", [])},
                "retry_after": float(d.get("retry_after") or 0), "delay": float(d.get("delay") or 0)}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"announced": set(), "retry_after": 0.0, "delay": 0.0}


def _load_announced(node):
    return _load_state(node)["announced"]


def _save_announced(node, ids, retry_after=0.0, delay=0.0):
    path = _state_path(node)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump({"announced": sorted(ids), "retry_after": retry_after, "delay": delay}, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _ctx(url):
    """ROOKERY_INSECURE_TLS=1 skips cert verification for a self-signed mailroom on a TRUSTED LAN."""
    if url.startswith("https") and os.environ.get("ROOKERY_INSECURE_TLS"):
        c = ssl.create_default_context()
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
        return c
    return None


def _fetch(url, token, node, opener):
    """The unread rows of `node` from the mailroom. Raises on any network or HTTP error."""
    full = url.rstrip("/") + "/inbox?node=" + urllib.parse.quote(node)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(full, method="GET", headers=headers)
    if opener is None:
        handlers = [_NoRedirect()]
        ctx = _ctx(url)
        if ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        resp = urllib.request.build_opener(*handlers).open(req, timeout=CHECK_TIMEOUT)
    else:
        resp = opener(req, timeout=CHECK_TIMEOUT)
    with resp:
        return json.loads(_read_capped(resp) or b"{}")["messages"]


def _read_capped(resp):
    """The whole reply, at most MAX_REPLY bytes and CHECK_DEADLINE seconds. Raises when over either."""
    end = time.monotonic() + CHECK_DEADLINE
    chunks, size = [], 0
    read = getattr(resp, "read1", None) or resp.read
    while True:
        if time.monotonic() > end:
            raise TimeoutError(f"reply took more than {CHECK_DEADLINE} s")
        chunk = read(65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > MAX_REPLY:
            raise ValueError(f"reply larger than {MAX_REPLY} bytes")
        chunks.append(chunk)


def _pushes(row, node):
    """A self-send and kind `status` do not push. An `answer` does: this side cannot see open asks."""
    import postmaster
    if row.get("sender") == node or row.get("sender_name") == node:
        return False
    return postmaster._kind_of(row.get("body")) not in postmaster.NO_PUSH_KINDS


def _notice(node, rows):
    import postmaster
    f = postmaster._pane_field
    senders, tasks = [], []
    for r in rows:
        s = f(r.get("sender_name") or r.get("sender") or "?")
        if s not in senders:
            senders.append(s)
        t = f(r["topic"]) if r.get("topic") else ""
        if t and t not in tasks:
            tasks.append(t)
    head = (f"[rookery] new mail for {f(node)} from {turn_block.notice_list(senders)} "
            f"about {turn_block.notice_list(tasks) or 'no task'}")
    return turn_block.cap_notice(head, ". Read it with: rookery inbox")


def check_once(url, token, node, config, run=subprocess.run, opener=None, env=None, now=time.time) -> dict:
    """One remote check. Never raises. Returns {"node", "outcome", "count", "reason"?}."""
    out = {"node": node, "outcome": "nothing", "count": 0}
    lock = None
    try:
        if not turn_block.is_safe_name(node):
            out["outcome"] = "bad-node"
            return out
        import rookery_wake
        lock = rookery_wake.try_lock(_remote_path(node, ".check.lock"))
        if lock is None:                   # another check (one-shot or follower) is announcing: do not double up
            out["outcome"] = "check-busy"
            return out
        try:
            rows = _fetch(url, token, node, opener)
        except Exception as exc:
            out.update(outcome="check-failed", reason=str(exc))
            return out
        unread = {int(r["id"]) for r in rows}
        state = _load_state(node)
        announced = state["announced"] & unread
        new = [r for r in rows if int(r["id"]) not in announced and _pushes(r, node)]
        if not new:
            _save_announced(node, announced)
            return out
        if now() < state["retry_after"]:   # the pane command failed recently: wait, do not retype
            out["outcome"] = "backoff-wait"
            return out
        env = os.environ if env is None else env
        import rookery_identity
        import postmaster
        wake_cfg = (config or {}).get("wake") or {}
        rungs = postmaster.ladder(wake_cfg, rookery_identity.bindings_from(env, None, config or {})
                                  or saved_pane(node))
        if not rungs:
            _save_announced(node, announced)
            out["outcome"] = "no-wake-binding"
            return out
        outcome, attempts = postmaster.deliver(wake_cfg, rungs, _notice(node, new), {"now": now()}, run,
                                                draft_wait=False)
        out["attempts"] = attempts
        if outcome == "no-agent-box":      # no agent input box on screen yet: try again next round
            out["outcome"] = "no-agent-box"
            return out
        postmaster.log_attempts(None, attempts, node=node, mail_ids=sorted(int(r["id"]) for r in new))
        if outcome != "pushed":
            err = "; ".join(a["reason"] for a in attempts if a["result"] == "failed")
            delay = min(state["delay"] * 2, BACKOFF_MAX) if state["delay"] else BACKOFF_START
            _save_announced(node, announced, retry_after=now() + delay, delay=delay)
            out.update(outcome="wake-failed", reason=err, retry_in=delay)
            return out
        _save_announced(node, announced | {int(r["id"]) for r in new})
        out.update(outcome="pushed", count=len(new))
        return out
    except Exception as exc:
        out.update(outcome="check-failed", reason=f"{type(exc).__name__}: {exc}")
        return out
    finally:
        if lock is not None:
            lock.close()


def saved_pane(node):
    """The bindings that `rookery check --save-pane` wrote for node: a list of (kind, value), else []."""
    try:
        with open(_remote_path(node, ".pane")) as fh:
            got = json.load(fh)
        return [(str(k), str(v)) for k, v in got if k and v]
    except (OSError, ValueError, TypeError):
        return []


def save_pane(node, env, config):
    """Write the pane bindings of this shell for node, so a check that runs outside the pane (a timer)
    can type into it. Returns the bindings written."""
    import rookery_identity
    got = rookery_identity.bindings_from(env, None, config or {})
    if got:
        turn_block.write_json_atomic(_remote_path(node, ".pane"), [list(b) for b in got])
    return got


def _remote_path(node, ext):
    return os.path.join(os.path.expanduser("~"), ".rookery", "remote", node + ext)


def _write_follow(node, start):
    path = _remote_path(node, ".follow")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump({"start": start}, fh)
    os.replace(tmp, path)


def _read_follow(node):
    """The start of the newest trigger, or None when the file is missing or bad."""
    try:
        with open(_remote_path(node, ".follow")) as fh:
            return float(json.load(fh)["start"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def start_follow(node, now=time.time) -> str:
    """Record a new trigger and start the follower unless one holds NODE.lock. Never raises."""
    import rookery_wake
    if not turn_block.is_safe_name(node):
        return "bad-node"
    try:
        _write_follow(node, now())
        probe = rookery_wake.try_lock(_remote_path(node, ".lock"))
        if probe is None:
            # a follower sleeps up to 300 s: one detached single check makes this trigger count at once
            if os.environ.get("ROOKERY_WAKE") != "off":   # the kill switch covers every event spawn
                rookery_wake.spawn(["check"])
            return "follower-running"
        probe.close()
        return "follower-started" if rookery_wake.spawn(["check", "--follower"]) else "follower-failed"
    except Exception:
        return "follower-failed"


def run_follower(url, token, node, config, sleep=time.sleep, now=time.time, run=subprocess.run,
                 opener=None, env=None, interval=300, max_checks=5) -> dict:
    """Check at once, then every `interval` s, at most `max_checks` per trigger (a newer NODE.follow start
    restarts the count). Stops after the first notice. One follower per node (NODE.lock). After it releases
    the lock it reads NODE.follow once more: a trigger written while it was finishing (and that saw the lock
    held) starts a new round instead of being lost."""
    import rookery_wake
    out = {"node": node, "outcome": "follower-running", "checks": 0}
    if not turn_block.is_safe_name(node):
        out["outcome"] = "bad-node"
        return out
    seen = None
    while True:
        lock = rookery_wake.try_lock(_remote_path(node, ".lock"))
        if lock is None:
            return out                   # another follower runs; it reads the newest trigger
        try:
            count = 0
            while True:
                start = _read_follow(node)
                if start is None:       # no readable trigger: keep the last one, else this run's own start
                    start = seen if seen is not None else now()
                if start != seen:
                    seen, count = start, 0
                res = check_once(url, token, node, config, run=run, opener=opener, env=env, now=now)
                out["outcome"] = res["outcome"]
                out["checks"] += 1
                count += 1
                if res["outcome"] == "pushed" or count >= max_checks:
                    break
                sleep(interval)
        except KeyboardInterrupt:
            return out
        finally:
            lock.close()
        latest = _read_follow(node)
        if latest is None or latest == seen:
            return out                   # no trigger came in while this round finished


def cmd_check(args):
    url, node = os.environ.get("ROOKERY_URL"), os.environ.get("ROOKERY_NODE")
    if not url or not node:
        print("rookery check: ROOKERY_URL and ROOKERY_NODE must be set", file=sys.stderr)
        raise SystemExit(2)
    if not turn_block.is_safe_name(node):
        print("rookery check: ROOKERY_NODE is not a safe node name", file=sys.stderr)
        raise SystemExit(2)
    if getattr(args, "follow", False):
        res = {"node": node, "outcome": start_follow(node)}
        print(json.dumps(res) if args.json else res["outcome"])
        return
    try:
        import rookery_identity
        config = rookery_identity.load_config(persist=False)
    except Exception:
        config = {}
    if getattr(args, "save_pane", False):
        got = save_pane(node, os.environ, config)
        if not got:
            print("rookery check: this shell shows no pane to save (no herdr or tmux variable)", file=sys.stderr)
            raise SystemExit(1)
        print(f"saved pane for {node}: " + ", ".join(f"{k}:{v}" for k, v in got))
        return
    if getattr(args, "follower", False):
        try:
            run_follower(url, os.environ.get("ROOKERY_TOKEN"), node, config)
        except Exception:
            pass
        return
    res = check_once(url, os.environ.get("ROOKERY_TOKEN"), node, config)
    print(json.dumps(res) if args.json else f"check {node}: {res['outcome']}")


def add_parser(subparsers):
    p = subparsers.add_parser("check", help="Check the remote mailroom for mail and type one notice into this pane.")
    p.add_argument("--json", action="store_true", help="Print the result as JSON.")
    p.add_argument("--follow", action="store_true",
                   help="Check now and every 300 s, at most 5 checks per trigger, in a detached follower.")
    p.add_argument("--save-pane", action="store_true",
                   help="Save this pane for the node, so a check from a timer types into it.")
    p.add_argument("--follower", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_check)
