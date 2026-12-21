#!/usr/bin/env python3
"""Mail gate, T024: HTTP status codes and A2A answers of mailroom_server.py for each gate outcome.

    python3 -m unittest test_mailroom_gate -v

Each test starts mailroom_server.py (with a token) on a free local port against the test's temp DB.
"""
import json
import os
import sqlite3
import unittest
import urllib.error
import urllib.request

import mailroom_server
from test_hooks import Base
from test_paths_mailroom import ServerMixin, TOKEN


class GateHttpBase(ServerMixin, Base):
    def env(self, **kw):
        return super().env(ROOKERY_SECURITY="fixtures.policy_gate_http:GateHttpPolicy", **kw)

    def raw(self, path, payload, token=TOKEN):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                     method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def count(self):
        with sqlite3.connect(self.db) as c:
            return c.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]

    def gate_log(self):
        path = os.path.join(self.tmp.name, ".rookery", "logs", "gate.jsonl")   # one gate log (003 D2)
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(line) for line in f]

    def send(self, sender="human", body="please review", **kw):
        return self.raw("/send", {"sender": sender, "recipient": "researcher", "body": body}, **kw)


class SendStatus(GateHttpBase):
    def test_no_token_and_bad_token_get_401_and_store_nothing(self):
        for token in (None, "wrong"):
            code, ans = self.send(token=token)
            self.assertEqual((code, ans), (401, {"error": "unauthorized"}))
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.gate_log(), [])

    def test_every_send_gets_403_no_session_and_stores_nothing(self):
        for kw in ({}, {"sender": "rookery"}, {"sender": "swe"}, {"body": "DENY-ME please"},
                   {"body": "BOOM-ME"}):
            code, ans = self.send(**kw)
            self.assertEqual((code, ans["error"]), (403, "no-session"), kw)
            self.assertEqual(ans["detail"], mailroom_server._SEND_ERRORS["no-session"][1])
        self.assertEqual(self.count(), 0)

    def test_one_log_record_per_refusal(self):
        self.send(sender="rookery")
        self.send(sender="swe")
        recs = self.gate_log()
        self.assertEqual([(r["outcome"], r["reason"], r["asked_sender"]) for r in recs],
                         [("refused", "no-session", "rookery"), ("refused", "no-session", "swe")])


class A2aMapping(GateHttpBase):
    """Contract "A2A outcomes" for a remote sender: authorize first, then the no-session refusal."""

    def rpc(self, text, sender="human", recipient="researcher", method="message/send"):
        return self.raw("/a2a", {
            "jsonrpc": "2.0", "id": 1, "method": method,
            "params": {"message": {"parts": [{"kind": "text", "text": text}],
                                   "metadata": {"recipient": recipient, "from": sender}}}})[1]

    def test_no_session_is_32602_on_send_and_stream(self):
        for method in ("message/send", "message/stream"):
            for text in ("hello", "", "DENY-ME", "BOOM-ME"):
                ans = self.rpc(text, method=method)
                self.assertEqual(ans["error"]["code"], -32602, ans)
                self.assertIn("no-session", ans["error"]["message"])
        self.assertEqual(self.count(), 0)

    def test_authorize_deny_is_32003(self):
        for method in ("message/send", "message/stream"):
            ans = self.rpc("hello", recipient="forbidden", method=method)
            self.assertEqual(ans["error"]["code"], -32003, ans)
        self.assertEqual(self.count(), 0)


class A2aTaskReads(GateHttpBase):
    """tasks/get shows replies that were delivered, never held mail, and only A2A tasks."""

    def rpc(self, method, params):
        return self.raw("/a2a", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})[1]

    def mail(self, sender, recipient, body, status):
        import rookery as R
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        try:
            sid = c.execute("SELECT session_id FROM inbox LIMIT 1").fetchone()
            mid = R.send(c, sender, recipient, body, session_id=sid[0] if sid else "legacy", hold=False)
            c.execute("UPDATE inbox SET status=? WHERE id=?", (status, mid))
            c.commit()
        finally:
            c.close()
        return mid

    def start_task(self):
        mid = self.mail("a2a-x", "researcher", "hi", "pending")
        return f"a2a-{mid}", mid

    def test_held_replies_are_not_returned(self):
        tid, _ = self.start_task()
        for st in ("held", "quarantined", "escalated"):
            self.mail("researcher", "a2a-x", "SECRET-" + st, st)
        self.mail("researcher", "a2a-x", "VISIBLE", "pending")
        text = json.dumps(self.rpc("tasks/get", {"id": tid}))
        self.assertIn("VISIBLE", text)
        self.assertNotIn("SECRET-", text)

    def test_only_held_replies_leaves_task_unfinished(self):
        tid, _ = self.start_task()
        self.mail("researcher", "a2a-x", "SECRET-held", "held")
        ans = self.rpc("tasks/get", {"id": tid})
        self.assertNotEqual(ans["result"]["status"]["state"], "completed", ans)

    def test_non_a2a_row_is_refused(self):
        first = self.mail("alice", "bob", "x", "done")
        self.mail("bob", "alice", "SECRET-private", "pending")
        ans = self.rpc("tasks/get", {"id": f"a2a-{first}"})
        self.assertEqual(ans["error"]["code"], -32001, ans)
        self.assertNotIn("SECRET-private", json.dumps(ans))


class ReadsByName(GateHttpBase):
    """T033: /inbox, /claim, /ack by node name; SC-009 read paths change no status."""

    def get(self, path):
        req = urllib.request.Request(self.url + path,
                                     headers={"Authorization": f"Bearer {TOKEN}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    def put(self, recipient, sid, body="b"):
        import rookery as R
        return R.send(self.conn, "x", recipient, body, hold=False, session_id=sid)

    def snap(self):
        with sqlite3.connect(self.db) as c:
            return c.execute("SELECT id, status, delivered, claimed_at, delivered_at "
                             "FROM inbox ORDER BY id").fetchall()

    def status(self, i):
        return {r[0]: r[1] for r in self.snap()}[i]

    def setUp(self):
        super().setUp()
        self.sid = self.alpha["session_id"]
        self.legacy = self.put("N", "legacy")
        self.sess = self.put("N", self.sid)
        self.byid = self.put(self.researcher["agent_id"], self.sid)
        self.other = self.put("M", "legacy")

    def test_malformed_ids_get_400_bad_input(self):
        before = self.snap()
        for path in ("/claim", "/ack"):
            for node in ({}, {"node": "N"}):
                for ids in ([[1]], "1", {"a": 1}, [True], [1.5], ["1"], 7):
                    code, ans = self.raw(path, {**node, "ids": ids})
                    self.assertEqual((code, ans["error"]), (400, "bad-input"), (path, node, ids))
                    self.assertTrue(ans["detail"])
        self.assertEqual(self.snap(), before)

    def test_claim_and_ack_without_node_act_on_the_ids(self):
        with sqlite3.connect(self.db) as c:
            mid = c.execute("INSERT INTO inbox(sender, recipient, body, status, delivered, created_at,"
                            " session_id) VALUES('x','oldpeer','hi','pending',0,'2026-01-01','legacy')"
                            ).lastrowid
        self.assertEqual(self.post("/claim", {"ids": [mid]}), {"ok": True})
        self.assertEqual(self.post("/ack", {"ids": [mid]}), {"ok": True})
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT status FROM inbox WHERE id=?", (mid,)).fetchone()[0],
                             "done")

    def spill_mail(self, say, n=0):
        path = os.path.join(self.root, "T1", f"say-20261220-120000-{n}-abcd.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(say + "\n")
        short = json.dumps({"say": say[:50] + f"\n\n[Message cut. The full text is in {path}]",
                            "read": [path], "to": "N"}, separators=(",", ":"), sort_keys=True)
        return self.put("N", self.sid, body=short)

    def test_inbox_and_thread_serve_a_spilled_say_in_full(self):
        say = " ".join(f"w{i}" for i in range(600))
        mid = self.spill_mail(say)
        for route in ("/inbox?node=N", "/thread?node=N"):
            with self.subTest(route=route):
                (row,) = [r for r in self.get(route)["messages"] if r["id"] == mid]
                body = json.loads(row["body"])
                self.assertEqual(body["say"], say)
                self.assertNotIn("read", body)

    def test_one_reply_puts_back_at_most_the_budget(self):
        say = "y" * (60 * 1024)       # under the 64 KiB file cap; 9 of them exceed 512 KiB
        mids = [self.spill_mail(say, n) for n in range(9)]
        rows = {r["id"]: r for r in self.get("/inbox?node=N")["messages"]}
        full = [m for m in mids if json.loads(rows[m]["body"])["say"] == say]
        self.assertEqual(len(full), 8)
        (short,) = [m for m in mids if m not in full]
        self.assertIn("[Message cut.", json.loads(rows[short]["body"])["say"])

    def test_thread_serves_a_spilled_say_in_full(self):
        say = " ".join(f"w{i}" for i in range(600))
        path = os.path.join(self.root, "T1", "say-20261220-120000-1-abcd.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(say + "\n")
        short = json.dumps({"say": say[:50] + f"\n\n[Message cut. The full text is in {path}]",
                            "read": [path], "to": "N"}, separators=(",", ":"), sort_keys=True)
        mid = self.put("N", self.sid, body=short)
        (row,) = [r for r in self.get("/thread?node=N")["messages"] if r["id"] == mid]
        body = json.loads(row["body"])
        self.assertEqual(body["say"], say)
        self.assertNotIn("read", body)

    def test_a_shrinking_spill_does_not_refund_the_budget(self):
        # an empty spill file makes the inlined body SHORTER than the pointer body
        path = os.path.join(self.root, "T1", "say-20261220-120000-9-abcd.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
        body = json.dumps({"say": "x" * 300 + f"\n\n[Message cut. The full text is in {path}]",
                           "read": [path]}, separators=(",", ":"), sort_keys=True)
        budget = mailroom_server._SpillBudget(limit=100)
        out = budget.body(body)
        self.assertLess(len(out), len(body))   # it really shrank
        self.assertEqual(budget.left, 100)     # and nothing was refunded

    def test_a_spent_budget_keeps_the_pointer(self):
        say = "y" * 2000
        path = os.path.join(self.root, "T1", "say-20261220-120000-8-abcd.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(say + "\n")
        body = json.dumps({"say": "y" * 50 + f"\n\n[Message cut. The full text is in {path}]"},
                          separators=(",", ":"), sort_keys=True)
        budget = mailroom_server._SpillBudget(limit=0)
        self.assertEqual(budget.body(body), body)

    def test_inbox_returns_rows_to_name_and_agent_id_only_and_changes_nothing(self):
        before = self.snap()
        rows = self.get("/inbox?node=N")["messages"]
        self.assertEqual({r["id"] for r in rows}, {self.legacy, self.sess})
        for r in rows:
            self.assertEqual((r["recipient"], r["status"]), ("N", "pending"))
            self.assertIn("body", r)
        rows = self.get("/inbox?node=researcher")["messages"]
        self.assertEqual([r["id"] for r in rows], [self.byid])
        self.assertEqual(self.snap(), before)

    def test_claim_and_ack_skip_ids_of_other_names(self):
        before = self.snap()
        self.assertEqual(self.post("/claim", {"node": "N", "ids": [self.other]})["skipped"],
                         [self.other])
        self.assertEqual(self.post("/ack", {"node": "N", "ids": [self.other]})["skipped"],
                         [self.other])
        self.assertEqual(self.snap(), before)

    def test_claim_all_then_ack_leaves_none_inflight(self):
        ids = [m["id"] for m in self.get("/inbox?node=N")["messages"]]
        self.assertEqual(sorted(self.post("/claim", {"node": "N", "ids": ids})["ok"]), sorted(ids))
        self.assertEqual(self.status(self.legacy), "inflight")
        self.assertEqual(self.status(self.other), "pending")
        res = self.post("/ack", {"node": "N", "ids": ids})
        self.assertEqual(sorted(res["ok"]), sorted(ids))
        self.assertEqual([r for r in self.snap() if r[1] == "inflight"], [])
        self.assertEqual(self.status(self.legacy), "done")

    def test_claim_without_ids_takes_all_pending_of_name(self):
        self.post("/claim", {"node": "N"})
        self.assertEqual({self.status(self.legacy), self.status(self.sess)}, {"inflight"})
        self.assertEqual(self.status(self.byid), "pending")

    def test_read_paths_change_no_row(self):
        before = self.snap()
        self.get("/inbox?node=N")
        res = self.raw("/a2a", {"jsonrpc": "2.0", "id": 1, "method": "tasks/get",
                                "params": {"id": f"task-{self.legacy}"}})[1]
        self.assertEqual(res["error"]["code"], -32001)   # a mailbox row that is not an A2A task
        self.assertEqual(self.snap(), before)


if __name__ == "__main__":
    unittest.main()
