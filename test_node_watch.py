#!/usr/bin/env python3
"""The node watcher (`rookery watch`), the saved pane of `rookery check`, and remote last-seen.

    python3 -m unittest test_node_watch -v

Tests use a temp HOME, ROOKERY_DB and ROOKERY_ROOT. Nothing types into a pane: wake_identities and the
remote fetch are stubs.
"""
import os
import time
import unittest
from unittest import mock

import address_book as AB
import mailroom_server as MS
import node_watch as NW
import rookery_identity as RI
import rookery_remote as RR
from test_wake import WakeBase


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class TestWatch(WakeBase):
    def setUp(self):
        super().setUp()
        self.conn.execute("INSERT INTO bindings(session_id, owner_type, owner_id, kind, value, created_at) "
                          "VALUES(?, 'session', ?, 'rookery-root', ?, 'now')",
                          (self.sid, self.sid, self.root))
        self.conn.commit()
        self.cfg = {"watch": {"tick_s": 2, "sweep_s": 60}}

    def run_watch(self, rounds, on_tick=None):
        clock = Clock()
        calls = []

        def fake_wake(conn, root, config, **kw):
            if kw["session_id"] == self.sid:             # the open "legacy" session also gets a pass
                calls.append((clock.t, root, kw["session_id"]))
            return 0

        def sleep(s):
            clock.sleep(s)
            if on_tick:
                on_tick(clock.t)

        with mock.patch.object(NW.postmaster, "wake_identities", side_effect=fake_wake):
            rc = NW.run(self.root, sleep=sleep, now=clock.now, rounds=rounds, config=self.cfg)
        return rc, calls

    def test_sweep_every_60_s(self):
        rc, calls = self.run_watch(rounds=61)      # 61 ticks of 2 s = 122 s
        self.assertEqual(rc, 0)
        self.assertEqual([t for t, _, _ in calls], [0.0, 60.0, 120.0])
        self.assertTrue(all(r == self.root and s == self.sid for _, r, s in calls))

    def test_new_mail_wakes_within_one_tick(self):
        sent = []

        def on_tick(t):
            if t == 10 and not sent:
                sent.append(self.mail())
        rc, calls = self.run_watch(rounds=10, on_tick=on_tick)
        self.assertEqual([t for t, _, _ in calls], [0.0, 10.0])

    def test_session_without_root_is_skipped_and_logged_once(self):
        other = RI.new_session(self.conn, name="noroot")
        RI.new_identity(self.conn, other["session_id"], "x")
        self.conn.commit()
        os.environ.pop("ROOKERY_ROOT", None)
        rc, calls = self.run_watch(rounds=61)
        self.assertEqual([t for t, _, _ in calls], [0.0, 60.0, 120.0])   # its root binding still counts
        lines = [x for x in self.log_lines() if x.get("outcome") == "watch-no-root"]
        self.assertEqual([x["session"] for x in lines].count("noroot"), 1)

    def test_one_watcher_per_node(self):
        import rookery_wake
        held = rookery_wake.try_lock(os.path.join(self.root, "postmaster", "lock", "watch.lock"))
        try:
            self.assertEqual(NW.run(self.root, rounds=1, config=self.cfg), 3)
        finally:
            held.close()

    def test_a_failing_session_does_not_stop_the_loop(self):
        with mock.patch.object(NW.postmaster, "wake_identities", side_effect=RuntimeError("boom")):
            clock = Clock()
            self.assertEqual(NW.run(self.root, sleep=clock.sleep, now=clock.now, rounds=3,
                                    config=self.cfg), 0)
        self.assertTrue(any(x.get("outcome") == "watch-pass-error" for x in self.log_lines()))

    def test_settings_ignore_bad_values(self):
        self.assertEqual(NW.settings({"watch": {"tick_s": 0, "sweep_s": True}}), NW.DEFAULTS)
        self.assertEqual(NW.settings({"watch": {"sweep_s": 30}})["sweep_s"], 30)


class TestSavedPane(WakeBase):
    def test_save_and_use_the_pane(self):
        got = RR.save_pane("duly", {"HERDR_PANE_ID": "w2:p5"}, self.config)
        self.assertEqual(got, [("herdr-pane", "w2:p5")])
        self.assertEqual(RR.saved_pane("duly"), [("herdr-pane", "w2:p5")])

    def test_no_pane_saves_nothing(self):
        self.assertEqual(RR.save_pane("duly", {}, self.config), [])
        self.assertEqual(RR.saved_pane("duly"), [])

    def test_check_from_a_timer_types_into_the_saved_pane(self):
        RR.save_pane("duly", {"HERDR_PANE_ID": "w2:p5"}, self.config)
        rows = [{"id": 7, "sender": "razer", "topic": "t", "body": '{"kind":"ask","say":"hi"}'}]
        calls = []

        def run(argv, **kw):
            calls.append(argv)

            class R:
                returncode = 0
            return R()
        with mock.patch.object(RR, "_fetch", return_value=rows):
            out = RR.check_once("https://x", "tok", "duly", self.config, run=run, env={})
        self.assertEqual(out["outcome"], "pushed", out)
        self.assertIn("w2:p5", calls[-1])


class TestRemoteSeen(WakeBase):
    def test_token_identity_reading_its_inbox_sets_last_seen(self):
        with mock.patch.object(MS, "token_principal", return_value=(self.sess, self.lc)):
            MS._seen_remote(self.conn, "bearer", "law-counsel")
        seen = AB.lookup(self.conn, agent_id=self.lc["agent_id"])[0]["last_seen"]
        self.assertIsNotNone(seen)
        self.assertLess(abs(seen - time.time()), 5)

    def test_other_node_name_sets_nothing(self):
        with mock.patch.object(MS, "token_principal", return_value=(self.sess, self.lc)):
            MS._seen_remote(self.conn, "bearer", "someone-else")
        self.assertIsNone(AB.lookup(self.conn, agent_id=self.lc["agent_id"])[0]["last_seen"])

    def test_failure_never_raises(self):
        with mock.patch.object(MS, "token_principal", side_effect=RuntimeError("x")):
            MS._seen_remote(self.conn, "bearer", "law-counsel")


class TestWatchDbFailure(TestWatch):
    def test_a_failing_pass_does_not_kill_the_loop(self):
        with mock.patch.object(NW, "one_pass", side_effect=RuntimeError("sessions query broke")):
            clock = Clock()
            rc = NW.run(self.root, sleep=clock.sleep, now=clock.now, rounds=3, config=self.cfg)
        self.assertEqual(rc, 0)
        self.assertTrue(any(x.get("outcome") == "watch-pass-error" for x in self.log_lines()))

    def test_persistent_db_errors_exit_for_a_restart(self):
        with mock.patch.object(NW, "newest_mail",
                               side_effect=RuntimeError("database is gone")):
            clock = Clock()
            rc = NW.run(self.root, sleep=clock.sleep, now=clock.now, config=self.cfg)
        self.assertEqual(rc, 4)
        lines = self.log_lines()
        self.assertEqual(len([x for x in lines if x.get("outcome") == "watch-read-error"]), 1)
        self.assertTrue(any(x.get("outcome") == "watch-db-lost" for x in lines))

    def test_a_recovered_db_clears_the_error_streak(self):
        calls = {"n": 0}

        def flaky(conn):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise RuntimeError("locked")
            return 0

        with mock.patch.object(NW, "newest_mail", side_effect=flaky):
            clock = Clock()
            rc = NW.run(self.root, sleep=clock.sleep, now=clock.now, rounds=10, config=self.cfg)
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
