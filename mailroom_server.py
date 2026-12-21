#!/usr/bin/env python3
"""Rookery mailroom sidecar — exposes the SQLite mailroom over HTTP so nodes on
OTHER machines (e.g. the Mac Studio) can join the mesh over the LAN. Stdlib only.

  python3 mailroom_server.py --host 0.0.0.0 --port 8765

Run it on the box that holds the DB; bind 0.0.0.0 so peers reach it. Peers use
any HTTP client. A send needs a Rookery session, and this server has none for a remote
sender, so /send and A2A message/send refuse with `no-session`. One exception: with
`--token-node SESSION:NAME`, a /send that carries the bearer token sends as identity NAME in the open
session SESSION (the duly node). NEVER put the SQLite file on a network share —
locking is broken; peers talk to THIS service over TCP instead.
"""

import argparse
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import rookery as R
import security  # swappable auth/authz/credential/inspection policy
import mailroom_handshake
import mailroom_bootstrap
import turn_block
import mail_gate  # the one door for mail from a local sender
import rookery_identity
import address_book

# Set from CLI in main(). PUBLIC_URL is what goes in the Agent Card (how peers
# reach us); DEFAULT_NODE routes A2A messages with no explicit recipient.
# ALL security decisions go through security.get_policy().
PUBLIC_URL = "http://localhost:8765"
DEFAULT_NODE = "mailroom"
CARD_KEY = None  # Ed25519 private-key path -> sign the agent card
TOKEN_NODE = None  # (session, name) from --token-node: the identity a bearer-token /send uses


# One reply puts back at most this many bytes of spilled text. rookery_remote refuses a reply
# over 1 MB. A mail over the budget keeps its say short, with the spill path.
MAX_SPILL_REPLY_BYTES = 512 * 1024


class _SpillBudget:
    """The spilled text that one reply may still put back."""

    def __init__(self, limit=MAX_SPILL_REPLY_BYTES):
        self.left = limit

    def body(self, body):
        """A mail body as a remote node gets it. A spilled say comes back in full while the
        budget lasts, because the spill file is on this host and the remote node cannot open it."""
        if not isinstance(body, str) or self.left <= 0:
            return body
        out = turn_block.inline_spill(body)
        if out is body:
            return body
        grew = len(out.encode("utf-8")) - len(body.encode("utf-8"))
        if grew > self.left:
            return body
        self.left -= max(0, grew)   # a spill that SHRINKS the body pays nothing, never refunds
        return out


def _rows(rs):
    return [dict(r) for r in rs]


# --- A2A (Agent2Agent) interop -------------------------------------------
def _a2a_text(parts):
    """Pull text out of A2A message parts (v0.3 `{kind:text,text}` and v1.0
    `{text,mediaType}` both carry a `text` field)."""
    return "\n".join(
        p["text"] for p in (parts or []) if isinstance(p, dict) and p.get("text")
    )


def agent_card(conn):
    """A2A Agent Card — published at /.well-known/agent-card.json so external,
    cross-vendor agents can DISCOVER Rookery. Each registered node is a skill;
    route to one with message metadata.recipient=<node>."""
    skills = []
    for n in conn.execute(
        "SELECT node_id, kind, lifecycle FROM nodes ORDER BY node_id"
    ).fetchall():
        skills.append(
            {
                "id": n["node_id"],
                "name": n["node_id"],
                "description": f"Rookery {n['lifecycle'] or 'node'} ({n['kind'] or 'node'}); "
                f"route with metadata.recipient='{n['node_id']}'.",
                "tags": ["rookery", n["kind"] or "node"],
                "examples": [f"Send a task to {n['node_id']}"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
            }
        )
    if not skills:
        skills.append(
            {
                "id": "mailroom",
                "name": "Rookery mailroom",
                "description": "Send a message into the Rookery mesh (metadata.recipient selects the node).",
                "tags": ["rookery"],
                "examples": ["hello"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
            }
        )
    card = {
        "protocolVersion": "0.3.0",
        "name": "Rookery Mesh",
        "description": "A local-first agent mesh (SQLite mailroom). Send a task via message/send; "
        "route to a node with message metadata.recipient.",
        "url": f"{PUBLIC_URL}/a2a",
        "preferredTransport": "JSONRPC",
        "version": "0.1.0",
        "provider": {"organization": "Rookery", "url": PUBLIC_URL},
        "capabilities": {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": skills,
    }
    schemes = security.get_policy().security_schemes()
    if schemes:
        card.update(schemes)
    if CARD_KEY:
        security.sign_card(card, CARD_KEY)  # Ed25519 signature over the whole card
    return card


_A2A_STATE = {"pending": "submitted", "inflight": "working", "done": "completed"}


def _card_pubkey():
    """Return base64 Ed25519 public key of CARD_KEY, or None if no card signing."""
    if not CARD_KEY:
        return None
    try:
        import base64
        from cryptography.hazmat.primitives import serialization

        with open(CARD_KEY, "rb") as fh:
            priv = serialization.load_pem_private_key(fh.read(), password=None)
        pub = priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return base64.b64encode(pub).decode()
    except Exception:
        return None


def mint_invite_response(pol, body):
    """Mint a per-node invite -> {url, node_id, token, card_pubkey, may_task, expires_at}.
    Auth is enforced upstream (do_POST gate); any authenticated principal may mint."""
    node_id = body.get("node_id") or f"node-{int(time.time())}"
    may_task = body.get("may_task") or []
    ttl = int(body.get("ttl_minutes") or 60)
    info = pol.mint_invite(node_id, may_task=may_task, ttl_minutes=ttl)
    return {
        "url": PUBLIC_URL,
        "node_id": info["node_id"],
        "token": info["token"],
        "may_task": info.get("may_task"),
        "expires_at": info.get("expires_at"),
        "card_pubkey": _card_pubkey(),
    }


def _post_webhook(url, payload, token=None):
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=15):
        pass


# Contract "Calls": the HTTP status and the fixed `detail` text for a /send that stored nothing.
_SEND_ERRORS = {
    "no-session": (403, "Rookery sends mail only from a sender in a Rookery session. This mailroom "
                        "has no session for a remote sender. Send from a session on this machine "
                        "with `rookery send`."),
    "wrong-sender": (403, "This token sends mail only under its own node name. Send with that "
                          "sender name, or with no sender."),
    "system-name": (403, "This sender name is for the system. Use a different sender name."),
    "bad-input": (400, "The sender, the recipient or the body is not valid. Check all three, "
                       "then send the mail again."),
    "db-busy": (503, "The database is busy. Send the mail again."),
    "send-failed": (500, "The mail was not sent."),
}


def token_principal(conn, principal):
    """(session, identity) that a /send with the bearer token acts as, or None.

    Only when --token-node is set and the caller passed the token (principal `bearer`). The session must
    be open and hold the identity, else None, so the send is refused with `no-session`."""
    if TOKEN_NODE is None or principal != "bearer":
        return None
    session_ref, name = TOKEN_NODE
    session = rookery_identity.get_session(conn, session_ref)
    if session is None or session["state"] != "open":
        return None
    identity = rookery_identity.get_identity(conn, name, session["session_id"])
    return (session, identity) if identity else None


def _seen_remote(conn, principal, node):
    """Set last_seen of the token identity when it reads its own inbox. A failure only logs:
    the inbox read goes on."""
    try:
        tp = token_principal(conn, principal)
        if tp and tp[1]["name"] == node:
            address_book.touch(conn, tp[1]["agent_id"])
    except Exception as exc:
        print(f"[mailroom] last-seen write failed: {exc!r}", flush=True)


def _send_error(res):
    """(status, body) for a gate outcome that stored nothing, or None when /send answers 200."""
    out = res["outcome"]
    key = res["reason"] if out == "refused" else out if out in ("db-busy", "send-failed") else None
    if key not in _SEND_ERRORS:
        return None
    code, detail = _SEND_ERRORS[key]
    return code, {"error": key, "detail": detail}


_BAD_IDS = "The ids must be a list of whole numbers. Check the list, then send the call again."

_A2A_ERRORS = {"refused": -32602, "db-busy": -32006, "send-failed": -32603}


def _a2a_gate_answer(res, msg, ctx):
    """Contract "A2A outcomes": (error code, message) for a gate outcome that stored nothing, or a
    `rejected` task result for a held mail, or None when the mail was sent."""
    out = res["outcome"]
    if out in _A2A_ERRORS:
        # fixed text for db-busy and send-failed: a reason there can carry exception text
        text = res["reason"] if out == "refused" else _SEND_ERRORS[out][1]
        return ("error", _A2A_ERRORS[out], f"{out}: {text}")
    if out in ("quarantined", "loop-held"):
        return ("result", {"id": f"a2a-{res['msg_id']}", "contextId": ctx,
                           "status": {"state": "rejected",
                                      "message": f"{out}: {res['reason']}"},
                           "history": [msg]})
    return None


def _a2a_meta(msg, params):
    """The metadata dict of an A2A request ({} when it is not an object)."""
    meta = msg.get("metadata") or params.get("metadata") or {}
    return meta if isinstance(meta, dict) else {}


def _a2a_sender(meta):
    """`a2a-<from>` with `from` cleaned to [A-Za-z0-9._-] (no ':' since it is the MAILTO
    delimiter), at most 64 characters in all; `client` when nothing is left."""
    raw = meta.get("from")
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", "" if raw is None else str(raw)).strip("-")
    clean = clean[: 64 - len("a2a-")].strip("-")
    return "a2a-" + (clean or "client")


def _push_watch(sender, mid, tid, ctx, url, token, timeout=120):
    """Background: when the node replies, POST the completed Task to the client's
    webhook (A2A push notifications) instead of the client polling/streaming."""
    conn = R.connect()
    deadline = time.time() + timeout
    while time.time() < deadline:
        replies = conn.execute(
            "SELECT * FROM inbox WHERE recipient=? AND id>? AND status IN ('pending','inflight','done') ORDER BY id", (sender, mid)
        ).fetchall()
        if replies:
            budget = _SpillBudget()
            task = {
                "id": tid,
                "contextId": ctx,
                "status": {"state": "completed"},
                "artifacts": [
                    {
                        "artifactId": f"reply-{r['id']}",
                        "parts": [{"text": budget.body(r["body"]), "mediaType": "text/plain"}],
                    }
                    for r in replies
                ],
            }
            try:
                _post_webhook(url, task, token)
            except Exception:
                pass
            return
        time.sleep(0.5)


def a2a_rpc(conn, rpc, principal="a2a"):
    """Handle one A2A JSON-RPC request. Supports message/send and tasks/get."""
    rid = rpc.get("id")
    method = rpc.get("method")
    params = rpc.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code, msg):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}

    if method == "message/send":
        msg = params.get("message") or {}
        meta = _a2a_meta(msg, params)
        recipient = meta.get("recipient") or DEFAULT_NODE
        sender = _a2a_sender(meta)
        text = _a2a_text(msg.get("parts"))
        pol = security.get_policy()
        if not pol.authorize(principal, "task", recipient):
            return err(
                -32003, f"principal '{principal}' not authorized to task '{recipient}'"
            )
        res = mail_gate.submit(conn, path="a2a", principal=None, raw_sender=sender,
                               to=recipient, body=text)
        mid = res["msg_id"]
        ctx = msg.get("contextId") or f"ctx-{mid}"
        gate = _a2a_gate_answer(res, msg, ctx)
        if gate is not None:                 # not sent: no push watcher for a task that is not live
            return err(gate[1], gate[2]) if gate[0] == "error" else ok(gate[1])
        # A2A push notifications: if the client gave a webhook, POST the result later
        pn = (params.get("configuration") or {}).get(
            "pushNotificationConfig"
        ) or meta.get("pushNotification")
        if isinstance(pn, dict) and pn.get("url"):
            threading.Thread(
                target=_push_watch,
                args=(sender, mid, f"a2a-{mid}", ctx, pn["url"], pn.get("token")),
                daemon=True,
            ).start()
        return ok(
            {
                "id": f"a2a-{mid}",
                "contextId": ctx,
                "status": {"state": "submitted"},
                "history": [msg],
            }
        )

    if method == "tasks/get":
        tid = str(params.get("id") or "")
        tail = tid.rsplit("-", 1)[-1]
        if not tail.isdigit():
            return err(-32602, "bad task id")
        mid = int(tail)
        row = conn.execute("SELECT * FROM inbox WHERE id=?", (mid,)).fetchone()
        if not row or not str(row["sender"]).startswith("a2a-"):
            return err(-32001, "task not found")
        # replies are mail addressed back to the original A2A sender
        replies = conn.execute(
            "SELECT * FROM inbox WHERE recipient=? AND id>? AND status IN ('pending','inflight','done') ORDER BY id",
            (row["sender"], mid),
        ).fetchall()
        state = "completed" if replies else _A2A_STATE.get(row["status"], "unknown")
        budget = _SpillBudget()
        artifacts = [
            {
                "artifactId": f"reply-{r['id']}",
                "name": "reply",
                "parts": [{"text": budget.body(r["body"]), "mediaType": "text/plain"}],
            }
            for r in replies
        ]
        return ok(
            {
                "id": tid,
                "contextId": row["topic"] or f"ctx-{mid}",
                "status": {"state": state},
                "artifacts": artifacts,
            }
        )

    return err(-32601, f"method not supported: {method}")


MAX_BODY = 1024 * 1024   # 1 MiB: the largest request body the mailroom reads

_BAD_REQUEST = "The call is not valid. Check the JSON and the fields, then send the call again."
_TOO_LARGE = "The body is too large. Send a smaller body."
_SERVER_ERROR = "The mailroom could not do the call. Send the call again."


class _BadInput(Exception):
    pass


class _TooLarge(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass  # quiet

    _answered = False

    def _reply(self, obj, code=200):
        self._answered = True
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _json_body(self):
        """The JSON object of the request body. Raises _BadInput (400) or _TooLarge (413)."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise _BadInput()
        if n < 0:
            raise _BadInput()
        if n > MAX_BODY:
            raise _TooLarge()
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:                   # bad JSON and bad UTF-8
            raise _BadInput()
        if not isinstance(d, dict):
            raise _BadInput()
        return d

    def _guarded(self, handle):
        """Run one request. A shape error answers 400, a too-large body 413, any other failure 500;
        the text is fixed and the exception goes to the server log only."""
        try:
            handle()
        except _TooLarge:
            self.close_connection = True     # the body was not read
            self._fail(413, "too-large", _TOO_LARGE)
        except (_BadInput, KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            print(f"[mailroom] bad input on {self.command} {self.path}: {e!r}", flush=True)
            self._fail(400, "bad-input", _BAD_REQUEST)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(f"[mailroom] error on {self.command} {self.path}: {e!r}", flush=True)
            self._fail(500, "server-error", _SERVER_ERROR)

    def _fail(self, code, error, detail):
        if self._answered:
            return                           # a reply or a stream is under way
        self._reply({"error": error, "detail": detail}, code)

    def do_GET(self):
        self._guarded(self._get)

    def do_POST(self):
        self._guarded(self._post)

    def _get(self):
        u = urlparse(self.path)
        pol = security.get_policy()
        path_public = (
            pol.is_public_path(u.path)
            or u.path.startswith("/join/")
            or u.path == "/approve"
        )
        principal = None if path_public else pol.authenticate(self.headers)
        if not path_public and principal is None:
            return self._reply({"error": "unauthorized"}, 401)
        q = parse_qs(u.query)
        c = R.connect()
        if u.path == "/health":
            return self._reply({"ok": True, "db": R.DB_PATH})
        if u.path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            return self._reply(agent_card(c))
        if u.path == "/inbox":
            budget = _SpillBudget()
            _seen_remote(c, principal, q["node"][0])
            return self._reply(
                {"messages": [dict(m, body=budget.body(m["body"]))
                              for m in mail_gate.unread_by_name(c, q["node"][0], with_body=True)]}
            )
        if u.path == "/thread":
            budget = _SpillBudget()
            return self._reply({"messages": [dict(r, body=budget.body(r["body"]))
                                             for r in _rows(R.fetch_thread(c, q["node"][0]))]})
        if u.path == "/approve":
            return mailroom_handshake.handle_approve_form(self, c, None, None)
        if u.path == "/pending":
            return mailroom_handshake.handle_pending(self, c, None, None)
        if u.path.startswith("/join/"):
            request_id = u.path[len("/join/") :]
            return mailroom_handshake.handle_join_poll(
                self, c, None, request_id, _card_pubkey
            )
        if u.path == "/bootstrap":
            return mailroom_bootstrap.handle_bootstrap(self, PUBLIC_URL)
        self._reply({"error": "not found"}, 404)

    def _a2a_stream(self, conn, rpc, principal="a2a"):
        """A2A message/stream over Server-Sent Events: submitted -> artifact(s)
        -> completed, as the target node replies. Falls to 'working' on timeout."""
        rid = rpc.get("id")
        params = rpc.get("params") or {}
        msg = params.get("message") or {}
        meta = _a2a_meta(msg, params)
        recipient = meta.get("recipient") or DEFAULT_NODE
        sender = _a2a_sender(meta)
        text = _a2a_text(msg.get("parts"))
        pol = security.get_policy()
        if not pol.authorize(principal, "task", recipient):
            return self._reply(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {
                        "code": -32003,
                        "message": f"principal '{principal}' not authorized to task '{recipient}'",
                    },
                }
            )
        res = mail_gate.submit(conn, path="a2a", principal=None, raw_sender=sender,
                               to=recipient, body=text)
        mid = res["msg_id"]
        tid, ctx = f"a2a-{mid}", (msg.get("contextId") or f"ctx-{mid}")
        gate = _a2a_gate_answer(res, msg, ctx)
        if gate is not None:                 # not sent: answer once, do not poll 60 s for it
            body = ({"error": {"code": gate[1], "message": gate[2]}} if gate[0] == "error"
                    else {"result": gate[1]})
            return self._reply({"jsonrpc": "2.0", "id": rid, **body})

        self._answered = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def emit(result):
            self.wfile.write(
                f"data: {json.dumps({'jsonrpc':'2.0','id':rid,'result':result})}\n\n".encode()
            )
            self.wfile.flush()

        try:
            emit({"id": tid, "contextId": ctx, "status": {"state": "submitted"}})
            budget = _SpillBudget()   # the whole stream is one logical reply
            deadline, seen = time.time() + 60, set()
            while time.time() < deadline:
                replies = conn.execute(
                    "SELECT * FROM inbox WHERE recipient=? AND id>? AND status IN ('pending','inflight','done') ORDER BY id",
                    (sender, mid),
                ).fetchall()
                new = [r for r in replies if r["id"] not in seen]
                for r in new:
                    seen.add(r["id"])
                    emit(
                        {
                            "taskId": tid,
                            "contextId": ctx,
                            "kind": "artifact-update",
                            "artifact": {
                                "artifactId": f"reply-{r['id']}",
                                "parts": [
                                    {"text": budget.body(r["body"]), "mediaType": "text/plain"}
                                ],
                            },
                        }
                    )
                if new:
                    emit(
                        {
                            "taskId": tid,
                            "contextId": ctx,
                            "kind": "status-update",
                            "status": {"state": "completed"},
                            "final": True,
                        }
                    )
                    return
                time.sleep(0.5)
            emit(
                {
                    "taskId": tid,
                    "contextId": ctx,
                    "kind": "status-update",
                    "status": {"state": "working"},
                    "final": True,
                }
            )
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _post(self):
        u = urlparse(self.path)
        pol = security.get_policy()
        principal = pol.authenticate(self.headers)
        if not pol.is_public_path(u.path) and principal is None:
            return self._reply({"error": "unauthorized"}, 401)
        d = self._json_body()
        c = R.connect()
        if u.path == "/a2a":
            if d.get("method") == "message/stream":
                return self._a2a_stream(c, d, principal)
            return self._reply(a2a_rpc(c, d, principal))
        if u.path == "/send":
            node = token_principal(c, principal)
            if node and d.get("sender") not in (None, "", node[1]["name"]):
                code, detail = _SEND_ERRORS["wrong-sender"]
                return self._reply({"error": "wrong-sender", "detail": detail}, code)
            if node:
                res = mail_gate.submit(
                    c, path="mailroom", principal=node, raw_sender=node[1]["agent_id"],
                    to=d.get("recipient", d.get("to")), body=d.get("body"),
                    topic=d.get("topic") or "", asked_sender=None)
            else:
                res = mail_gate.submit(
                    c, path="mailroom", principal=None, raw_sender=d.get("sender") or "anon",
                    to=d.get("recipient", d.get("to")), body=d.get("body"),
                    topic=d.get("topic") or "", asked_sender=d.get("sender") or None)
            failed = _send_error(res)
            if failed:
                return self._reply(failed[1], failed[0])
            return self._reply(
                {"id": res["msg_id"], "outcome": res["outcome"], "reason": res["reason"]})
        if u.path in ("/claim", "/ack"):
            ids = d.get("ids")
            if ids is not None and not (isinstance(ids, list) and all(
                    isinstance(i, int) and not isinstance(i, bool) for i in ids)):
                return self._reply({"error": "bad-input", "detail": _BAD_IDS}, 400)
        if u.path in ("/claim", "/ack") and not d.get("node"):
            # A call with no node acts on the given IDs and answers {"ok": true} (FR-027).
            # The token holder is trusted (D24).
            (R.claim if u.path == "/claim" else R.ack)(c, d.get("ids") or [])
            return self._reply({"ok": True})
        if u.path == "/claim":
            res = mail_gate.claim_by_name(c, d["node"], d.get("ids"))
            return self._reply(res)
        if u.path == "/ack":
            res = mail_gate.ack_by_name(c, d["node"], d.get("ids") or [])
            return self._reply(res)
        if u.path == "/register":
            R.register_node(
                c,
                d["node_id"],
                d.get("kind", "remote"),
                d.get("pid"),
                d.get("lifecycle", "ephemeral"),
            )
            return self._reply({"ok": True})
        if u.path == "/heartbeat":
            R.heartbeat(c, d["node_id"])
            return self._reply({"ok": True})
        if u.path == "/status":
            R.set_status(c, d["node_id"], d["status"])
            return self._reply({"ok": True})
        if u.path == "/request_credential":
            rid = R.request_credential(c, d["node_id"], d["resource"])
            return self._reply({"id": rid})
        if u.path == "/invite":
            return self._reply(mint_invite_response(pol, d or {}))
        if u.path == "/approve":
            return mailroom_handshake.handle_approve(self, c, principal, d)
        if u.path == "/join":
            return mailroom_handshake.handle_join(self, c, principal, d)
        self._reply({"error": "not found"}, 404)


LOCAL_HOSTS = ("127.0.0.1", "::1", "localhost")


class _Server6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def server_class(host):
    """The HTTP server class for `host`: IPv6 when the host holds a ':', else IPv4."""
    return _Server6 if ":" in host else ThreadingHTTPServer


def check_start(args):
    """The start rules (contract: HTTP, Start). `args` needs host, token, allow_public, allow_no_auth.

    A local host needs no token: any program on this machine can already write the database. A host
    other than a local one needs --allow-public and a token. --allow-no-auth has no effect; it stays
    so that old start commands still parse.

    Returns the list of NOTE and WARNING lines (also printed). On a refusal it prints the reason to
    stderr and raises SystemExit(2). A token comes from args.token, else from $ROOKERY_TOKEN.
    """
    token = getattr(args, "token", None) or os.environ.get("ROOKERY_TOKEN")
    allow_public = getattr(args, "allow_public", False)
    host = (getattr(args, "host", None) or "").strip() or "127.0.0.1"
    args.host = host                         # the bind sites use the checked value
    local = host in LOCAL_HOSTS
    problems = []
    if not local and not allow_public:
        problems.append(
            f"ERROR: --host {host} is not a local address. "
            "Give --allow-public to serve other hosts."
        )
    if not local and not token:
        problems.append(
            f"ERROR: --host {host} is not a local address, so it needs a token. "
            "Give one with --token or $ROOKERY_TOKEN."
        )
    if problems:
        for line in problems:
            print(line, file=sys.stderr, flush=True)
        raise SystemExit(2)
    lines = []
    if not token:
        lines.append(
            "NOTE: local mailroom with no token. Programs on this machine can send and read mail. "
            "Give --token to require one."
        )
    if allow_public:
        lines.append(
            "WARNING: --allow-public lets other hosts reach this mailroom. "
            "Anyone with the token can use it."
        )
    for line in lines:
        print(line, flush=True)
    return lines


def main():
    ap = argparse.ArgumentParser(description="Rookery mailroom HTTP sidecar.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument(
        "--public-url",
        default=None,
        help="how peers reach this sidecar (goes in the A2A Agent Card)",
    )
    ap.add_argument(
        "--default-node",
        default="mailroom",
        help="A2A message recipient when none is given in metadata.recipient",
    )
    ap.add_argument(
        "--tls-cert", default=None, help="PEM cert -> serve HTTPS (with --tls-key)"
    )
    ap.add_argument("--tls-key", default=None, help="PEM private key for --tls-cert")
    ap.add_argument(
        "--token",
        default=os.environ.get("ROOKERY_TOKEN"),
        help="require Authorization: Bearer <token> on non-public endpoints "
        "(default $ROOKERY_TOKEN). /health + agent-card stay public.",
    )
    ap.add_argument(
        "--card-key",
        default=None,
        help="Ed25519 private key (PEM) -> sign the agent card",
    )
    ap.add_argument(
        "--allow-public",
        action="store_true",
        help="allow a --host other than 127.0.0.1, ::1 or localhost",
    )
    ap.add_argument(
        "--allow-no-auth",
        action="store_true",
        help="no effect: a local mailroom needs no token, and any other host needs one",
    )
    ap.add_argument(
        "--token-node",
        default=None,
        metavar="SESSION:NAME",
        help="a /send with the bearer token sends as identity NAME in the open session SESSION. "
        "Needs a token. Create the session and the identity first.",
    )
    a = ap.parse_args()
    check_start(a)
    global PUBLIC_URL, DEFAULT_NODE, CARD_KEY, TOKEN_NODE
    if a.token_node:
        session_ref, _, name = a.token_node.partition(":")
        if not (session_ref and name and (a.token or os.environ.get("ROOKERY_TOKEN"))):
            print("ERROR: --token-node needs the form SESSION:NAME and a token "
                  "(--token or $ROOKERY_TOKEN).", file=sys.stderr, flush=True)
            raise SystemExit(2)
        TOKEN_NODE = (session_ref, name)
    PUBLIC_URL = a.public_url or f"http://{a.host}:{a.port}"
    DEFAULT_NODE = a.default_node
    CARD_KEY = a.card_key
    policy = security.get_policy(token=a.token)  # seed the swappable security policy
    R.connect()  # ensure DB + schema exist
    srv = server_class(a.host)((a.host, a.port), Handler)
    scheme = "http"
    if a.tls_cert and a.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(a.tls_cert, a.tls_key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    auth_on = policy.security_schemes() is not None
    print(
        f"[mailroom] serving {R.DB_PATH} on {scheme}://{a.host}:{a.port}  "
        f"auth={'ON' if auth_on else 'OFF'}  policy={type(policy).__name__}",
        flush=True,
    )
    if TOKEN_NODE:
        print(f"[mailroom] token-node: a /send with the token sends as {TOKEN_NODE[1]!r} "
              f"in session {TOKEN_NODE[0]!r}", flush=True)
    if scheme == "https" and auth_on:
        print("[mailroom] TLS + token = auth + encryption (internet-safe).", flush=True)
    elif auth_on and a.host == "0.0.0.0":
        print(
            "[mailroom] NOTE: the token authenticates but does NOT encrypt. Over the internet, "
            "add TLS (--tls-cert/--tls-key) or a tunnel (Tailscale/SSH -L/Cloudflare).",
            flush=True,
        )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
