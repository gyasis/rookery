#!/usr/bin/env python3
"""Wake tiers 3 and 4 (last_resort): a headless session, then a notice to the human.

    python3 -m unittest test_last_resort -v

Tests use a temp HOME, ROOKERY_DB and ROOKERY_ROOT. No process starts: spawn and the notice
command are stubs.
"""
import json
import os
import time
import unittest
from unittest import mock

import address_book as AB
import turn_block
import last_resort as LR
import postmaster as PM
from test_wake import WakeBase


class Res:
    def __init__(self, rc):
        self.returncode = rc


class Stub:
    def __init__(self, rc=0):
        self.rc, self.calls = rc, []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return Res(self.rc)


class LastResortBase(WakeBase):
    def setUp(self):
        super().setUp()
        self.conn.execute("DELETE FROM bindings WHERE owner_id=?", (self.lc["agent_id"],))
        self.conn.commit()
        self.cwd = os.path.join(self.tmp.name, "work")
        os.makedirs(self.cwd)
        AB.register(self.conn, self.sid, self.lc["agent_id"], AB.host_name(), harness="claude",
                    cwd=self.cwd)
        self.conn.commit()
        self.config = dict(self.config)

    def headless_on(self, **over):
        h = dict(LR.DEFAULTS["headless"], enabled=True, **over)
        self.config["last_resort"] = {"headless": h}

    def wake(self, run, at):
        ident = self.conn.execute(
            "SELECT i.agent_id, i.name, i.session_id, s.name AS sname FROM identities i "
            "JOIN rookery_sessions s ON s.session_id=i.session_id WHERE i.agent_id=?",
            (self.lc["agent_id"],)).fetchone()
        return PM.wake_one(self.conn, self.root, self.config, ident, run=run, backoff={},
                           now=lambda: at)

    def deliveries(self):
        p = os.path.join(self.root, "postmaster", "deliveries.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(x) for x in fh if x.strip()]


class TestTier4(LastResortBase):
    def test_unbound_agent_needs_no_wait(self):
        self.mail()                                  # no pane binding: after_s_unbound (0) applies
        run = Stub()
        self.assertEqual(self.wake(run, time.time() + 10), "human-notified")
        self.assertEqual(run.calls[0][0], "notify-send")

    def test_bound_agent_waits_after_s(self):
        import rookery_identity as RI
        RI.bind(self.conn, self.sid, self.lc["agent_id"], "tmux-pane", "%3")
        self.conn.commit()
        self.mail()
        run = Stub(rc=1)                             # the tmux rung fails; the mail is 10 s old
        self.assertEqual(self.wake(run, time.time() + 10), "wake-failed")
        self.assertEqual({c[0] for c in run.calls}, {"tmux"})

    def test_remote_agent_keeps_the_grace(self):
        AB.register(self.conn, self.sid, self.lc["agent_id"], "duly")   # another node polls it
        self.conn.commit()
        self.mail()
        run = Stub()
        self.assertEqual(self.wake(run, time.time() + 10), "no-wake-binding")
        self.assertEqual(run.calls, [])

    def test_agent_with_no_address_keeps_the_grace(self):
        self.conn.execute("DELETE FROM addresses WHERE agent_id=?", (self.lc["agent_id"],))
        self.conn.commit()
        self.mail()
        run = Stub()
        self.assertEqual(self.wake(run, time.time() + 10), "no-wake-binding")
        self.assertEqual(run.calls, [])

    def test_host_override_mismatch_still_counts_as_local(self):
        # the row was written with the short hostname; the reader knows the machine as ROOKERY_HOST.
        # Either name alone must count as local, or the instant path silently keeps after_s.
        import address_book
        with mock.patch.dict(os.environ, {"ROOKERY_HOST": "razer"}):
            self.assertIn(address_book.host_name(), address_book.host_names())
            self.mail()
            run = Stub()
            self.assertEqual(self.wake(run, time.time() + 10), "human-notified")

    def test_unbound_wait_is_configurable(self):
        self.config["last_resort"] = {"after_s_unbound": 120}
        self.mail()
        run = Stub()
        self.assertEqual(self.wake(run, time.time() + 10), "no-wake-binding")
        self.assertEqual(run.calls, [])

    def test_aged_mail_notifies_the_human_once(self):
        self.mail()
        run = Stub()
        at = time.time() + 400
        self.assertEqual(self.wake(run, at), "human-notified")
        self.assertEqual(run.calls[0][0], "notify-send")
        self.assertIn("law-counsel", run.calls[0][3])
        self.assertIn("ROOKERY_SESSION=alpha ROOKERY_NODE=law-counsel rookery inbox",
                      run.calls[0][-1])            # the human gets the full command (env form)
        self.assertEqual([(d["tier"], d["result"], d["reason"]) for d in self.deliveries()],
                         [(3, "skipped", "headless:off"), (4, "pushed", None)])
        self.assertFalse(os.path.exists(self.pushed(self.lc)))    # the agent itself still waits
        self.assertEqual(self.wake(run, at + 60), "no-wake-binding")
        self.assertEqual(len(run.calls), 1)
        self.mail(topic="TASK-8")                                    # a newer mail notifies again
        self.assertEqual(self.wake(run, at + 800), "human-notified")
        self.assertEqual(len(run.calls), 2)

    def test_too_old_mail_is_left_alone(self):
        self.mail()
        run = Stub()
        self.assertEqual(self.wake(run, time.time() + 90000), "no-wake-binding")
        self.assertEqual(run.calls, [])

    def test_failed_notice_is_logged_and_not_repeated(self):
        self.mail()
        run = Stub(rc=1)
        at = time.time() + 400
        self.assertEqual(self.wake(run, at), "human-notice-failed")
        self.assertEqual(self.deliveries()[-1]["reason"], "notify-send exited 1")
        self.assertEqual(self.wake(run, at + 60), "no-wake-binding")
        self.assertEqual(len(run.calls), 1)

    def test_typing_failure_escalates(self):
        import rookery_identity as RI
        RI.bind(self.conn, self.sid, self.lc["agent_id"], "tmux-pane", "%3")
        self.conn.commit()
        self.mail()
        run = Stub(rc=1)                    # tmux and notify-send both fail
        self.assertEqual(self.wake(run, time.time() + 400), "human-notice-failed")
        self.assertEqual([d["tier"] for d in self.deliveries()], [2, 3, 4])


class TestTier3(LastResortBase):
    def test_headless_starts_in_the_agent_folder(self):
        self.headless_on()
        self.mail()
        run = Stub()
        with mock.patch.object(LR, "spawn") as sp, mock.patch.object(LR, "free_mb", return_value=9000):
            self.assertEqual(self.wake(run, time.time() + 400), "headless-started")
        argv, cwd, env, log_path = sp.call_args[0]
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertIn("Read it with: rookery inbox", argv[2])     # no env prefix: the permission rule matches "rookery"
        self.assertNotIn("ROOKERY_SESSION=", argv[2])             # env comes from the spawn env, not the prompt
        self.assertEqual(cwd, self.cwd)
        self.assertEqual((env["ROOKERY_SESSION"], env["ROOKERY_NODE"]), ("alpha", "law-counsel"))
        self.assertEqual(run.calls, [])                   # no human notice
        self.assertTrue(os.path.exists(self.pushed(self.lc)))    # the mail counts as announced

    def test_low_memory_falls_to_tier_4(self):
        self.headless_on()
        self.mail()
        run = Stub()
        with mock.patch.object(LR, "spawn") as sp, mock.patch.object(LR, "free_mb", return_value=100):
            self.assertEqual(self.wake(run, time.time() + 400), "human-notified")
        sp.assert_not_called()
        self.assertEqual(self.deliveries()[0]["reason"], "headless:memory (100 MB free)")

    def test_hourly_cap(self):
        self.headless_on(max_per_hour=1)
        self.mail()
        run = Stub()
        at = time.time() + 400
        with mock.patch.object(LR, "spawn"), mock.patch.object(LR, "free_mb", return_value=9000):
            self.assertEqual(self.wake(run, at), "headless-started")
            self.mail(topic="TASK-8")
            self.assertEqual(self.wake(run, at + 400), "human-notified")
        self.assertTrue(self.deliveries()[-2]["reason"].startswith("headless:cap"))

    def test_unknown_harness_falls_to_tier_4(self):
        self.headless_on()
        AB.register(self.conn, self.sid, self.lc["agent_id"], "razer", harness="kimi")
        self.conn.commit()
        self.mail()
        with mock.patch.object(LR, "spawn") as sp, mock.patch.object(LR, "free_mb", return_value=9000):
            self.assertEqual(self.wake(Stub(), time.time() + 400), "human-notified")
        sp.assert_not_called()

    def test_settings_merge_keeps_defaults(self):
        got = LR.settings({"last_resort": {"headless": {"enabled": True}}})
        self.assertTrue(got["headless"]["enabled"])
        self.assertIn("claude", got["headless"]["argv"])
        self.assertEqual(got["after_s"], 300)


class TestDiskFailure(LastResortBase):
    """A failing disk under postmaster/last_resort must not break the wake (claim 6)."""

    def _disk_full_in_last_resort(self):
        real = turn_block.write_json_atomic

        def fake(path, obj):
            if "last_resort" in str(path):
                raise OSError(28, "No space left on device")
            return real(path, obj)

        return mock.patch.object(turn_block, "write_json_atomic", side_effect=fake)

    def test_tier4_record_failure_is_a_delivery_line_not_an_exception(self):
        self.mail()
        with self._disk_full_in_last_resort():
            self.assertEqual(self.wake(Stub(), time.time() + 400), "human-notified")
        rec = [d for d in self.deliveries() if d["kind"] == "record"]
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["result"], "failed")

    def test_tier3_record_failure_still_marks_the_mail_announced(self):
        self.headless_on()
        self.mail()
        with mock.patch.object(LR, "spawn"), mock.patch.object(LR, "free_mb", return_value=9000),                 self._disk_full_in_last_resort():
            self.assertEqual(self.wake(Stub(), time.time() + 400), "headless-started")
        self.assertTrue(os.path.exists(self.pushed(self.lc)))
        self.assertTrue(any(d["reason"] and "starts-record-failed" in str(d["reason"])
                            for d in self.deliveries()))

    def test_unexpected_error_returns_the_original_outcome(self):
        self.mail()
        with mock.patch.object(LR, "run", side_effect=ValueError("boom")):
            self.assertEqual(self.wake(Stub(), time.time() + 400), "no-wake-binding")
        errs = [x for x in self.log_lines() if x.get("outcome") == "last-resort-error"]
        self.assertEqual(len(errs), 1)
        self.assertIn("boom", errs[0]["reason"])


if __name__ == "__main__":
    unittest.main()
