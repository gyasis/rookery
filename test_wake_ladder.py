#!/usr/bin/env python3
"""The wake ladder: tier order, fall-down to the next transport, and the delivery log.

    python3 -m unittest test_wake_ladder -v

Tests use a temp HOME, ROOKERY_DB and ROOKERY_ROOT. Typing goes through a stub `run`, so no
herdr or tmux runs.
"""
import json
import os
import unittest
from unittest import mock

import postmaster as PM
from test_wake import WakeBase


class Res:
    def __init__(self, rc):
        self.returncode = rc


class Stub:
    """A `run` that records argv and exits 1 for each program named in `fail`."""

    def __init__(self, fail=()):
        self.fail, self.calls = set(fail), []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return Res(1 if argv[0] in self.fail else 0)


class TestLadderOrder(unittest.TestCase):
    def test_herdr_first_then_binding_order_and_no_entry_dropped(self):
        cfg = {"herdr-pane": [["x"]], "tmux-pane": [["y"]], "other-pane": [["z"]]}
        rungs = PM.ladder(cfg, [("tmux-pane", "%1"), ("claude-session", "c"), ("other-pane", "o"),
                                ("herdr-pane", "w1:p1")])
        self.assertEqual(rungs, [("herdr-pane", "w1:p1"), ("tmux-pane", "%1"), ("other-pane", "o")])


class TestFallDown(WakeBase):
    def setUp(self):
        super().setUp()
        # binding order puts tmux first; the ladder must still try herdr (tier 1) first
        self.conn.execute("DELETE FROM bindings WHERE owner_id=?", (self.lc["agent_id"],))
        import rookery_identity as RI
        RI.bind(self.conn, self.sid, self.lc["agent_id"], "tmux-pane", "%3")
        RI.bind(self.conn, self.sid, self.lc["agent_id"], "herdr-pane", "w1:p2")
        self.conn.commit()

    def deliveries(self):
        p = os.path.join(self.root, "postmaster", "deliveries.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(x) for x in fh if x.strip()]

    def wake(self, run):
        ident = self.conn.execute(
            "SELECT i.agent_id, i.name, i.session_id, s.name AS sname FROM identities i "
            "JOIN rookery_sessions s ON s.session_id=i.session_id WHERE i.agent_id=?",
            (self.lc["agent_id"],)).fetchone()
        return PM.wake_one(self.conn, self.root, self.config, ident, run=run, backoff={})

    def test_failed_tier_1_falls_to_tier_2(self):
        mid = self.mail()
        run = Stub(fail={"herdr"})
        self.assertEqual(self.wake(run), "pushed")
        self.assertEqual([c[0] for c in run.calls], ["herdr", "tmux", "tmux"])
        self.assertTrue(os.path.exists(self.pushed(self.lc)))
        d = self.deliveries()
        self.assertEqual([(x["tier"], x["kind"], x["result"]) for x in d],
                         [(1, "herdr-pane", "failed"), (2, "tmux-pane", "pushed")])
        self.assertTrue(all(x["mail_id"] == mid for x in d))
        pushed = [x for x in self.log_lines() if x.get("outcome") == "pushed"][-1]
        self.assertEqual((pushed["kind"], pushed["tier"]), ("tmux-pane", 2))

    def test_tier_1_success_never_tries_tier_2(self):
        self.mail()
        run = Stub()
        self.assertEqual(self.wake(run), "pushed")
        self.assertEqual([c[0] for c in run.calls], ["herdr"])
        self.assertEqual([x["result"] for x in self.deliveries()], ["pushed"])

    def test_every_tier_fails_backs_off_and_logs_each(self):
        self.mail()
        run = Stub(fail={"herdr", "tmux"})
        backoff = {}
        ident = self.conn.execute(
            "SELECT i.agent_id, i.name, i.session_id, s.name AS sname FROM identities i "
            "JOIN rookery_sessions s ON s.session_id=i.session_id WHERE i.agent_id=?",
            (self.lc["agent_id"],)).fetchone()
        self.assertEqual(PM.wake_one(self.conn, self.root, self.config, ident, run=run,
                                     backoff=backoff), "wake-failed")
        self.assertIn(self.lc["agent_id"], backoff)
        self.assertFalse(os.path.exists(self.pushed(self.lc)))
        self.assertEqual([x["result"] for x in self.deliveries()], ["failed", "failed"])
        fail = [x for x in self.log_lines() if x.get("outcome") == "wake-failed"][-1]
        self.assertEqual(fail["reason"], "herdr exited 1; tmux exited 1")
        # in backoff: the next round types nothing and logs no new delivery
        self.assertEqual(PM.wake_one(self.conn, self.root, self.config, ident, run=run,
                                     backoff=backoff), "backoff-wait")
        self.assertEqual(len(self.deliveries()), 2)

    def test_no_agent_box_on_tier_1_falls_to_tier_2(self):
        self.mail()
        run = Stub()
        with mock.patch.object(PM.plugins, "probe_status",
                               side_effect=lambda k, v, c: "undetected" if k == "herdr-pane" else None), \
                mock.patch.object(PM.plugins, "probe_input", return_value=None):
            self.assertEqual(self.wake(run), "pushed")
        self.assertEqual([c[0] for c in run.calls], ["tmux", "tmux"])
        self.assertEqual([(x["kind"], x["result"]) for x in self.deliveries()],
                         [("herdr-pane", "no-agent-box"), ("tmux-pane", "pushed")])

    def test_draft_stops_the_ladder(self):
        self.mail()
        run = Stub()
        with mock.patch.object(PM.plugins, "probe_input", return_value="half a sentence"):
            self.assertEqual(self.wake(run), "draft-in-box")
        self.assertEqual(run.calls, [])
        self.assertFalse(os.path.exists(self.pushed(self.lc)))
        self.assertEqual(self.deliveries(), [])      # a wait is not a delivery


if __name__ == "__main__":
    unittest.main()
