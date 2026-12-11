"""node_watch -- one wake watcher per node (`rookery watch`).

It reads the newest mail ID every `tick_s` seconds. When a new mail arrives, it runs a wake pass at
once. It also runs a pass every `sweep_s` seconds, as a safety net. A pass runs the postmaster wake
step for each open session that has a root: its rookery-root binding, else $ROOKERY_ROOT.
A session with no root gets no pass, and the watcher logs it once.

Only one watcher runs on a node: a second one finds the lock held and exits with status 3.
The table "watch" of the config holds tick_s (default 2) and sweep_s (default 60).
Standard library only.
"""
import os
import signal
import sys
import time

import postmaster
import rookery_identity
import rookery_wake
import turn_block

DEFAULTS = {"tick_s": 2, "sweep_s": 60}
DB_ERR_EXIT = 30   # consecutive read errors before the watcher exits for a restart
_stop = False


def settings(config) -> dict:
    got = (config or {}).get("watch") or {}
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        v = got.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            out[k] = v
    return out


def newest_mail(conn):
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM inbox").fetchone()[0]


def one_pass(conn, config, state, log_root):
    """Run the wake step for each open session with a root. Returns {session name: pushed}."""
    out = {}
    for sid, name in conn.execute(
            "SELECT session_id, name FROM rookery_sessions WHERE state='open' ORDER BY name").fetchall():
        root = rookery_wake.resolve_root(conn, sid)
        if not root or not os.path.isdir(root):
            if sid not in state["no_root"]:
                state["no_root"].add(sid)
                turn_block.log_event(log_root, "postmaster", outcome="watch-no-root", session=name)
            continue
        try:
            out[name] = postmaster.wake_identities(
                conn, root, config, skip_logged=state["skip_logged"], nopush=state["nopush"],
                probe_state=state["probe"], session_id=sid)
        except Exception as exc:          # one session's failure never stops the others or the loop
            turn_block.log_event(root, "postmaster", outcome="watch-pass-error", session=name,
                                 reason=f"{type(exc).__name__}: {exc}")
    return out


def run(log_root=None, sleep=time.sleep, now=time.monotonic, rounds=None, config=None):
    """The watcher loop. `rounds` stops it after that many ticks (tests)."""
    log_root = log_root or turn_block.gate_root()
    lock = rookery_wake.try_lock(os.path.join(log_root, "postmaster", "lock", "watch.lock"),
                                 log_root=log_root)
    if lock is None:
        print("rookery watch: another watcher runs on this node", file=sys.stderr)
        return 3
    conn = turn_block.open_db()
    state = {"skip_logged": {}, "nopush": {}, "probe": {}, "no_root": set()}
    try:
        last_id, next_sweep, n, errors = None, 0.0, 0, 0
        turn_block.log_event(log_root, "postmaster", outcome="watch-start", pid=os.getpid())
        while not _stop and (rounds is None or n < rounds):
            n += 1
            cfg = config if config is not None else rookery_identity.load_config(persist=False)
            s = settings(cfg)
            try:
                top = newest_mail(conn)
            except Exception as exc:
                errors += 1
                if errors == 1:
                    turn_block.log_event(log_root, "postmaster", outcome="watch-read-error",
                                         reason=str(exc))
                if errors >= DB_ERR_EXIT:        # about a minute of failure: a replaced or lost DB.
                    turn_block.log_event(log_root, "postmaster", outcome="watch-db-lost",
                                         reason=str(exc), errors=errors)
                    return 4                     # nonzero: the supervisor restarts us with a fresh DB handle
                sleep(s["tick_s"])
                continue
            errors = 0
            t = now()
            if top != last_id or t >= next_sweep:
                why = "mail" if last_id is not None and top != last_id else "sweep"
                try:
                    pushed = one_pass(conn, cfg, state, log_root)
                except Exception as exc:         # a failing pass (e.g. the sessions query) never kills the loop
                    turn_block.log_event(log_root, "postmaster", outcome="watch-pass-error",
                                         reason=f"{type(exc).__name__}: {exc}")
                    pushed = {}
                if any(pushed.values()):
                    turn_block.log_event(log_root, "postmaster", outcome="watch-pass", why=why,
                                         mail_id=top, pushed=pushed)
                last_id, next_sweep = top, t + s["sweep_s"]
            sleep(s["tick_s"])
        turn_block.log_event(log_root, "postmaster", outcome="watch-stop")
        return 0
    finally:
        conn.close()
        lock.close()


def _on_term(_signum, _frame):
    global _stop
    _stop = True


def cmd_watch(args):
    signal.signal(signal.SIGTERM, _on_term)
    try:
        raise SystemExit(run(args.root))
    except KeyboardInterrupt:
        raise SystemExit(0)


def add_parser(subparsers):
    p = subparsers.add_parser("watch", help="Watch this node's mail and wake idle agents (one per node).")
    p.add_argument("--root", default=None, help="Folder for the watcher's lock and log (default ~/.rookery).")
    p.set_defaults(func=cmd_watch)
