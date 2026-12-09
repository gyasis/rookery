"""address_book -- where each agent lives, so the postmaster can reach it (`rookery addresses`).

One row per identity in table `addresses`: the host it runs on, its harness, its working folder and
its contract file. Other facts about an agent keep their own homes, and lookup() joins them.
The transports are the identity's rows in `bindings`. Last seen is `nodes.last_seen`.
The task is `up_agents.task_id`. Standard library only.
"""
import json
import os
import socket
import time

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS addresses (
  agent_id   TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  host       TEXT NOT NULL,
  harness    TEXT,
  cwd        TEXT,
  contract   TEXT,
  updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def host_name() -> str:
    """This machine's name in the address book: $ROOKERY_HOST, else the short hostname."""
    return (os.environ.get("ROOKERY_HOST") or "").strip() or socket.gethostname().split(".")[0]


def host_names() -> set:
    """Every name this machine's rows may have been written with: the short hostname, plus
    $ROOKERY_HOST when set. A row written before the override was set (or without it) still
    counts as local, as long as writer and reader share at least one name."""
    names = {socket.gethostname().split(".")[0]}
    env = (os.environ.get("ROOKERY_HOST") or "").strip()
    if env:
        names.add(env)
    return names


def harness_from_env(env) -> str | None:
    """The harness that runs this hook: $ROOKERY_HARNESS, else 'claude' when Claude Code gives
    the hook CLAUDE_PROJECT_DIR. None when unknown."""
    name = (env.get("ROOKERY_HARNESS") or "").strip()
    if name:
        return name
    return "claude" if env.get("CLAUDE_PROJECT_DIR") else None


def register(conn, session_id, agent_id, host, harness=None, cwd=None, contract=None) -> None:
    """Insert or update the agent's row. A None field keeps the value already stored. No commit."""
    conn.execute(
        "INSERT INTO addresses(agent_id, session_id, host, harness, cwd, contract, updated_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
        "session_id=excluded.session_id, host=excluded.host, "
        "harness=COALESCE(excluded.harness, addresses.harness), "
        "cwd=COALESCE(excluded.cwd, addresses.cwd), "
        "contract=COALESCE(excluded.contract, addresses.contract), "
        "updated_at=excluded.updated_at",
        (agent_id, session_id, host, harness, cwd, contract, _now()))


def seed(conn, host=None) -> int:
    """Give a row to each identity of an open session that has none and holds a binding.
    A binding (a pane, a Claude session) shows that the agent runs on this host. An identity with
    no binding (a remote node's) gets no row. The row takes the harness and repo from up_agents
    when it has them. Returns the rows added. No commit."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO addresses(agent_id, session_id, host, harness, cwd, contract, updated_at) "
        "SELECT i.agent_id, i.session_id, ?, u.harness, u.repo, NULL, ? FROM identities i "
        "JOIN rookery_sessions s ON s.session_id = i.session_id AND s.state = 'open' "
        "LEFT JOIN up_agents u ON u.agent_id = i.agent_id "
        "WHERE i.agent_id NOT IN (SELECT agent_id FROM addresses) "
        "AND EXISTS (SELECT 1 FROM bindings b WHERE b.owner_type='identity' "
        "AND b.owner_id = i.agent_id)",
        (host or host_name(), _now()))
    return cur.rowcount


def touch(conn, agent_id) -> None:
    """Set nodes.last_seen of a remote agent to now. Makes its nodes row when it has none.
    Commits."""
    conn.execute(
        "INSERT INTO nodes(node_id, kind, status, lifecycle, last_seen) VALUES(?, 'remote', 'idle', "
        "'persistent', ?) ON CONFLICT(node_id) DO UPDATE SET last_seen=excluded.last_seen",
        (agent_id, int(time.time())))
    conn.commit()


def _row(cur, r):
    return {d[0]: r[i] for i, d in enumerate(cur.description)}


def lookup(conn, session_id=None, agent_id=None) -> list:
    """Address-book entries, joined from their homes. Filters by session and/or agent when given.
    Each entry: agent_id, name, session, host, harness, cwd, contract, task_id, last_seen, and
    transports = [{kind, value}] in binding order."""
    where, params = ["s.state = 'open'"], []
    if session_id:
        where.append("i.session_id = ?"); params.append(session_id)
    if agent_id:
        where.append("i.agent_id = ?"); params.append(agent_id)
    cur = conn.execute(
        "SELECT i.agent_id, i.name, s.name AS session, a.host, "
        "COALESCE(u.harness, a.harness) AS harness, a.cwd, a.contract, u.task_id, "
        "n.last_seen FROM identities i "
        "JOIN rookery_sessions s ON s.session_id = i.session_id "
        "LEFT JOIN addresses a ON a.agent_id = i.agent_id "
        "LEFT JOIN up_agents u ON u.agent_id = i.agent_id "
        "LEFT JOIN nodes n ON n.node_id = i.agent_id "
        "WHERE " + " AND ".join(where) + " ORDER BY s.name, i.name", params)
    out = [_row(cur, r) for r in cur.fetchall()]
    for e in out:
        e["transports"] = [{"kind": k, "value": v} for k, v in conn.execute(
            "SELECT kind, value FROM bindings WHERE owner_type='identity' AND owner_id=? "
            "ORDER BY created_at, rowid", (e["agent_id"],))]
    return out


def _fmt_seen(ts) -> str:
    if ts is None:
        return "never"
    if isinstance(ts, (int, float)):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    return str(ts)


def cmd_addresses(args):
    import cli_rookery_session as cs

    def go(conn):
        sid = None
        if args.session:
            import rookery_identity
            s = rookery_identity.get_session(conn, args.session)
            if not s:
                cs._die(f'No session "{args.session}".')
            sid = s["session_id"]
        rows = lookup(conn, session_id=sid)
        for e in rows:
            e["last_seen"] = _fmt_seen(e["last_seen"])
        lines = [f"{e['session']}/{e['name']} ({e['agent_id']}) host={e['host'] or '?'} "
                 f"harness={e['harness'] or '?'} cwd={e['cwd'] or '?'} seen={e['last_seen']} "
                 f"via={','.join(t['kind'] + ':' + t['value'] for t in e['transports']) or 'none'}"
                 for e in rows] or ["No agents in open sessions."]
        cs._out(args, rows, "\n".join(lines))

    cs._run(args, go)


def add_parser(subparsers):
    p = subparsers.add_parser("addresses", help="List where each agent of the open sessions lives.")
    p.add_argument("--session", default=None, help="Only this session (name or ID).")
    p.add_argument("--json", action="store_true", help="Print a JSON list.")
    p.set_defaults(func=cmd_addresses)
